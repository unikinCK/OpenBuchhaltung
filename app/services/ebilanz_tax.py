"""E-Bilanz aus der Steuerbilanz: Unterschiede des Steuerbuchs und eigene Abstimmung (ADR-016).

Bestehen Unterschiede, gilt der Standard „deutsches Steuerrecht“ (``AO``), sonst bleibt es bei der
Einheitsbilanz (``HAOE``). ERiC beanstandet einen falsch gewählten Standard nicht; deshalb prüft
``consistency_problems`` jede Fassung, bevor sie festgehalten wird und bevor der Datensatz entsteht.
"""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from decimal import Decimal
from typing import Any

from sqlalchemy.orm import Session

from app.services.annual_declaration import amount_text, german_amount
from app.services.ebilanz_books import AccountBalance, AssetRow, TaxDifferences
from app.services.ebilanz_taxonomy import (
    APPROPRIATION,
    ASSETS,
    BALANCING_CURRENT,
    BALANCING_ITEM,
    BALANCING_PREVIOUS,
    CAPITAL_COMPARISON,
    COST_REDUCTION_7G,
    EQUITY,
    FIXED_ASSETS,
    LIABILITIES,
    NET_INCOME,
    SPECIAL_DEPRECIATION,
    is_part_of,
    positions,
)
from app.services.income_taxes import IncomeTaxError
from app.services.tax_ledger import TaxLedgerError
from app.services.tax_profit import ZERO
from app.services.tax_result import TaxResult, tax_result_with_report
from domain.models import FiscalYear

UNIFORM, TAX_LAW = "HAOE", "AO"
STANDARD_LABELS = {
    UNIFORM: "Einheitsbilanz (deutsches Handelsrecht)",
    TAX_LAW: "Steuerbilanz (deutsches Steuerrecht)",
}


@dataclass(frozen=True, slots=True)
class TaxBooks:
    """Steuerbilanz eines Wirtschaftsjahres mit Steuerbuch, wie die E-Bilanz sie braucht."""

    # Dieselbe Quelle wie bei Körperschaft- und Gewerbesteuer.
    result: TaxResult
    differences: TaxDifferences
    # Bilanzsumme laut Steuerbilanz minus Handelsbilanz, nach Kontoart.
    assets_difference: Decimal

    @property
    def standard(self) -> str:
        return TAX_LAW if self.differences.exist else UNIFORM

    def as_json(self) -> dict[str, object]:
        """Eintrag in der Fassung; ohne Steuerbuch fehlt er."""
        previous, current = self.differences.previous_effect, self.differences.current_effect
        return {
            "accounting_standard": self.standard,
            "tax_basis": self.result.as_json(),
            "balancing_item": {
                "previous": amount_text(previous),
                "current": amount_text(current),
                "closing": amount_text(previous + current),
            },
        }


def _rows(rows: Iterable[Mapping[str, Any]], key: str) -> tuple[AccountBalance, ...]:
    return tuple(
        AccountBalance(
            account_id=row["account_id"],
            code=row["code"],
            name=row["name"],
            account_type=row["account_type"],
            balance=row[key] if row["account_type"] in ("asset", "expense") else -row[key],
        )
        for row in rows
        if row[key]
    )


def tax_books(session: Session, fiscal_year: FiscalYear) -> TaxBooks | None:
    """``None`` ohne Steuerbuch; ein Fehler, solange die Steuerbilanz nicht verlässlich ist."""
    try:
        found = tax_result_with_report(
            session,
            fiscal_year.company_id,
            fiscal_year_id=fiscal_year.id,
            date_from=fiscal_year.start_date,
            date_to=fiscal_year.end_date,
        )
    except TaxLedgerError as exc:
        raise IncomeTaxError(str(exc)) from exc
    if found is None:
        return None
    result, report = found
    sheet, statement = report["balance_sheet"], report["income_statement"]
    balance = [*sheet["assets"], *sheet["liabilities"]]
    return TaxBooks(
        result=result,
        differences=TaxDifferences(
            opening=_rows(balance, "previous_difference"),
            current=_rows(
                [*balance, *statement["revenues"], *statement["expenses"]], "current_difference"
            ),
            previous_effect=report["balancing_item"]["previous"],
            current_effect=report["balancing_item"]["current"],
        ),
        assets_difference=(
            sheet["totals"]["tax"]["assets"] - sheet["totals"]["commercial"]["assets"]
        ),
    )


def accounting_standard(calculation: Mapping[str, Any]) -> str:
    return str(calculation.get("accounting_standard", UNIFORM))


def consistency_problems(calculation: Mapping[str, Any]) -> list[str]:
    """Widersprüche innerhalb einer Fassung, unabhängig von ERiC."""
    values = {name: Decimal(amount) for name, amount in calculation["values"].items()}
    standard, basis = accounting_standard(calculation), calculation.get("tax_basis")
    if standard not in STANDARD_LABELS:
        return [f"Der Bilanzierungsstandard „{standard}“ ist unbekannt."]
    if standard == UNIFORM:
        booked = (calculation.get("balancing_item") or {}).values()
        if any(name in values for name in (BALANCING_ITEM, BALANCING_PREVIOUS, BALANCING_CURRENT)) \
                or any(Decimal(amount) for amount in booked):
            return [
                "Es gibt Unterschiede zwischen Handels- und Steuerbilanz; eine Einheitsbilanz "
                "wäre falsch."
            ]
        return []
    if basis is None:
        return ["Die Steuerbilanz ist nicht mit dem Steuerbuch verknüpft."]
    return _tax_law_problems(calculation, values, basis)


def _tax_law_problems(
    calculation: Mapping[str, Any], values: Mapping[str, Decimal], basis: Mapping[str, str]
) -> list[str]:
    def value(name: str) -> Decimal:
        return values.get(name, ZERO)

    item = {key: Decimal(amount) for key, amount in calculation["balancing_item"].items()}
    appropriation = Decimal(calculation["reconciliation"]["appropriation"])
    net_income = value(NET_INCOME)
    source = APPROPRIATION if calculation["with_appropriation"] else EQUITY
    commercial = value(f"{source}.netIncome")
    equity = value(EQUITY) - value(f"{EQUITY}.deficitNotCoveredByCapital")
    schedule = calculation["inputs"]["asset_schedule"]

    def shown(key: str) -> Decimal:
        return sum((Decimal(row[key]) for row in schedule), ZERO)

    checks = [
        ("Bilanzsumme Aktiva und Passiva", value(ASSETS), value(LIABILITIES)),
        ("Ausgleichsposten aus Vorjahren", value(BALANCING_PREVIOUS), item["previous"]),
        ("Ausgleichsposten des laufenden Jahres", value(BALANCING_CURRENT), item["current"]),
        ("Unterschied im Ergebnis laut Steuerbuch", item["current"], Decimal(basis["difference"])),
        (
            "Ergebnis laut Steuerbilanz",
            net_income + appropriation,
            Decimal(basis["net_income"]),
        ),
        (
            "Ergebnis laut Handelsbilanz",
            commercial + appropriation,
            Decimal(basis["commercial_net_income"]),
        ),
        ("Ergebnis mit Ausgleichsposten", commercial + value(BALANCING_CURRENT), net_income),
        ("Betriebsvermögensvergleich", value(CAPITAL_COMPARISON), net_income),
        (
            "Eigenkapital im Betriebsvermögensvergleich",
            value(f"{CAPITAL_COMPARISON}.assetsCurrentYear"),
            equity,
        ),
        (
            "Sonderabschreibung in GuV und Anlagenspiegel",
            value(SPECIAL_DEPRECIATION),
            shown("depreciation_special"),
        ),
        (
            "Kürzung nach § 7g Abs. 2 EStG in GuV und Anlagenspiegel",
            value(COST_REDUCTION_7G),
            shown("deduction_7g"),
        ),
    ]
    checks += _asset_checks(calculation, values)
    checks += _account_checks(calculation, values)
    return [
        f"{label}: {german_amount(first)} € und {german_amount(second)} € müssten gleich sein."
        for label, first, second in checks
        if first != second
    ]


def _asset_checks(
    calculation: Mapping[str, Any], values: Mapping[str, Decimal]
) -> list[tuple[str, Decimal, Decimal]]:
    """Buchwerte im Anlagenspiegel gegen die Bilanz, insgesamt."""
    shown = sum(
        (
            AssetRow(
                **{key: Decimal(amount) for key, amount in row.items() if key != "position"}
            ).book_value_end
            for row in calculation["inputs"]["asset_schedule"]
        ),
        ZERO,
    )
    return [("Anlagevermögen in Anlagenspiegel und Bilanz", shown, values.get(FIXED_ASSETS, ZERO))]


def _account_checks(
    calculation: Mapping[str, Any], values: Mapping[str, Decimal]
) -> list[tuple[str, Decimal, Decimal]]:
    """Der Kontennachweis ergibt jede unterste Position, die sich nicht rechnerisch ergibt."""
    by_position: dict[str, Decimal] = defaultdict(lambda: ZERO)
    for row in calculation["accounts"]:
        by_position[row["position"]] += Decimal(row["amount"])
    tree = positions(calculation["taxonomy"])
    parents = {item.parent for item in tree.values()}
    computed = {
        f"{EQUITY}.netIncome",
        f"{EQUITY}.profitLoss",
        f"{EQUITY}.deficitNotCoveredByCapital",
        f"{ASSETS}.deficitNotCoveredByCapital",
        f"{APPROPRIATION}.netIncome",
        BALANCING_PREVIOUS,
        BALANCING_CURRENT,
    }
    names = [
        name
        for name in values
        if name not in parents
        and name not in computed
        and not is_part_of(name, CAPITAL_COMPARISON)
    ]
    return [
        (
            f"Kontennachweis zu „{tree[name].label or name}“",
            by_position.get(name, ZERO),
            values.get(name, ZERO),
        )
        for name in sorted({*names, *by_position})
    ]
