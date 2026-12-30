"""Verzeichnis der steuerlichen Werte je Anlagegut (ADR-016).

Es enthält die Angaben nach § 5 Abs. 1 Satz 2 EStG für steuerliche Wahlrechte und nach § 7a Abs. 8
EStG für Sonderabschreibungen und degressive Abschreibung. Güter ohne eigene steuerliche Werte
stehen in einem eigenen Abschnitt, damit die Summe je Konto mit der Steuerbilanz abstimmbar ist.
"""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Iterable, Mapping
from decimal import Decimal
from typing import Any

from sqlalchemy import or_, select
from sqlalchemy.orm import Session, selectinload

from app.services.asset_tax_rules import (
    METHOD_LABELS,
    METHOD_LEGAL_BASIS,
    MOVEMENT_LABELS,
    ZERO,
    asset_tax_valuations,
    commercial_depreciation,
    movements_by_year,
    signed_amount,
    tax_legal_basis,
)
from app.services.tax_ledger import tax_reconciliation
from domain.formatting import format_amount
from domain.models import AssetTaxValuation, FixedAsset
from domain.services.depreciation import (
    DIGITAL,
    LEISTUNG,
    LINEAR,
    SAMMELPOSTEN,
    SAMMELPOSTEN_YEARS,
)

ELECTIONS, USEFUL_LIFE, SAME = "elections", "useful_life", "same"
SECTION_TITLES = {
    ELECTIONS: "Steuerliche Wahlrechte (§ 5 Abs. 1 Satz 2, § 7a Abs. 8 EStG)",
    USEFUL_LIFE: "Abweichende Nutzungsdauer (kein Wahlrecht nach § 5 Abs. 1 EStG)",
    SAME: "Gleicher Wert in beiden Bilanzen",
}
_OTHER_KINDS = ("ausserplanmaessig", "abgang")


def _section(valuation: AssetTaxValuation) -> str:
    """Eine andere Nutzungsdauer ist kein Wahlrecht (BMF 22.02.2022, Rz. 1.1)."""
    plain = not (
        valuation.special_per_year or valuation.cost_reduction or valuation.value_changes
    )
    if plain and valuation.method in (DIGITAL, LINEAR, LEISTUNG):
        return USEFUL_LIFE
    return ELECTIONS


def _reasons(valuation: AssetTaxValuation, until: int) -> str:
    """Begründung der Bewertung und jeder erfassten Wertänderung bis zum Stichtag."""
    changes = sorted(
        (item.fiscal_year.start_date.year, item.id, item) for item in valuation.value_changes
    )
    return "\n".join(
        [
            valuation.reason,
            *(
                f"{year} {MOVEMENT_LABELS[item.kind]} {format_amount(item.amount)} €: {item.reason}"
                for year, _, item in changes
                if year <= until
            ),
        ]
    )


def _in_pool(valuation: AssetTaxValuation | None, year: int) -> bool:
    """Der Sammelposten läuft steuerlich weiter, auch wenn das Gut schon abgegangen ist."""
    return (
        valuation is not None
        and valuation.method == SAMMELPOSTEN
        and year < valuation.acquisition_date.year + SAMMELPOSTEN_YEARS
    )


def _base_row(asset: FixedAsset, commercial_value: Decimal) -> dict[str, Any]:
    return {
        "asset_id": asset.id,
        "asset_number": asset.asset_number,
        "name": asset.name,
        "status": asset.status,
        "acquisition_cost": asset.acquisition_cost,
        # Begründungen am Anlagegut stehen wörtlich im Verzeichnis.
        "asset_notes": asset.notes,
        "asset_account_id": asset.asset_account_id,
        "commercial_book_value": commercial_value,
    }


def _tax_row(valuation: AssetTaxValuation, commercial_value: Decimal, until: int) -> dict[str, Any]:
    """Gut mit eigenen steuerlichen Werten, aus den gebuchten Bewegungen."""
    asset = valuation.fixed_asset
    value = asset.acquisition_cost
    years = []
    for year, movements in sorted(movements_by_year(valuation).items()):
        if year > until:
            continue
        amounts = {item.kind: signed_amount(item.kind, item.amount) for item in movements}
        total = sum(amounts.values(), ZERO)
        value -= total
        named = {key: amounts.get(key, ZERO) for key in ("planned", "special", "cost_reduction")}
        years.append(
            {
                "year": year,
                **named,
                # Abgang, Abwertung und Zuschreibung; negativ, wenn der Wert steigt.
                "other": total - sum(named.values(), ZERO),
                "book_value": value,
            }
        )
    return {
        **_base_row(asset, commercial_value),
        "acquisition_date": valuation.acquisition_date,
        "method": valuation.method,
        "method_label": METHOD_LABELS[valuation.method],
        "useful_life_months": valuation.useful_life_months,
        "degressive_rate": valuation.degressive_rate,
        "cost_reduction": valuation.cost_reduction,
        "legal_basis": tax_legal_basis(valuation),
        "reason": _reasons(valuation, until),
        "years": years,
        "tax_book_value": value,
        "difference": value - commercial_value,
    }


def _same_row(asset: FixedAsset, commercial_value: Decimal, until: int) -> dict[str, Any]:
    """Gut ohne eigene steuerliche Werte: Die gebuchten Abschreibungen gelten in beiden."""
    amounts: dict[int, dict[str, Decimal]] = defaultdict(lambda: defaultdict(lambda: ZERO))
    for entry in asset.depreciation_entries:
        if entry.depreciation_date.year <= until:
            key = "other" if entry.kind in _OTHER_KINDS else "planned"
            amounts[entry.depreciation_date.year][key] += entry.amount
    for item in asset.depreciation_reversals:
        # Ein Storno in einem späteren Jahr lässt das alte Jahr stehen.
        if item.booked_on.year == item.reversed_on.year or not item.amount:
            continue
        key = "other" if item.kind in _OTHER_KINDS else "planned"
        for year, amount in (
            (item.booked_on.year, item.amount),
            (item.reversed_on.year, -item.amount),
        ):
            if year <= until:
                amounts[year][key] += amount
    value = asset.acquisition_cost
    years = []
    for year in sorted(amounts):
        planned, other = amounts[year]["planned"], amounts[year]["other"]
        value -= planned + other
        years.append(
            {
                "year": year,
                "planned": planned,
                "special": ZERO,
                "cost_reduction": ZERO,
                "other": other,
                "book_value": value,
            }
        )
    return {
        **_base_row(asset, commercial_value),
        "acquisition_date": asset.acquisition_date,
        "method": asset.method,
        "method_label": METHOD_LABELS.get(asset.method, "manuell"),
        "useful_life_months": asset.useful_life_months,
        "degressive_rate": asset.degressive_rate,
        "cost_reduction": ZERO,
        "legal_basis": METHOD_LEGAL_BASIS.get(asset.method, ""),
        "reason": "",
        "years": years,
        "tax_book_value": commercial_value,
        "difference": ZERO,
    }


def _totals(rows: Iterable[Mapping[str, Any]]) -> dict[str, Decimal]:
    keys = ("acquisition_cost", "tax_book_value", "commercial_book_value", "difference")
    totals = dict.fromkeys(keys, ZERO)
    for row in rows:
        for key in keys:
            totals[key] += row[key]
    return totals


def _account_rows(
    rows: list[dict[str, Any]], assets: Mapping[int, FixedAsset], report: Mapping[str, Any]
) -> list[dict[str, Any]]:
    """Je Anlagekonto die Summe des Verzeichnisses neben dem Wert in der Steuerbilanz."""
    ledger = {row["account_id"]: row for row in report["balance_sheet"]["assets"]}
    sums: dict[int, dict[str, Decimal]] = defaultdict(lambda: defaultdict(lambda: ZERO))
    accounts = {}
    for row in rows:
        account = assets[row["asset_id"]].asset_account
        accounts[account.id] = account
        sums[account.id]["tax"] += row["tax_book_value"]
        sums[account.id]["commercial"] += row["commercial_book_value"]
    result = []
    for account_id, account in sorted(accounts.items(), key=lambda item: item[1].code):
        booked = ledger.get(account_id, {"commercial": ZERO, "tax": ZERO})
        register = sums[account_id]
        result.append(
            {
                "account_id": account_id,
                "code": account.code,
                "name": account.name,
                "register_tax": register["tax"],
                "ledger_tax": booked["tax"],
                "deviation": register["tax"] - booked["tax"],
                "register_commercial": register["commercial"],
                "ledger_commercial": booked["commercial"],
                "commercial_deviation": register["commercial"] - booked["commercial"],
            }
        )
    return result


def _account_problem(row: Mapping[str, Any]) -> str | None:
    if not row["deviation"]:
        return None
    text = (
        f"Konto {row['code']} {row['name']}: Das Verzeichnis ergibt "
        f"{format_amount(row['register_tax'])} €, die Steuerbilanz "
        f"{format_amount(row['ledger_tax'])} €. "
    )
    if row["deviation"] == row["commercial_deviation"]:
        return text + (
            "Der Unterschied besteht schon in der Handelsbilanz, z. B. weil ein Zugang nicht "
            "gebucht oder ein Gut nicht in der Anlagenbuchhaltung erfasst ist."
        )
    return text + "Bitte die von Hand erfassten Sätze im Steuerbuch zu diesem Konto prüfen."


def tax_asset_register(
    session: Session, company_id: int, fiscal_year_id: int, *, allow_stale: bool = False
) -> dict[str, Any]:
    """Verzeichnis zum Ende des Wirtschaftsjahres samt Abstimmung mit der Steuerbilanz."""
    report = tax_reconciliation(session, company_id, fiscal_year_id, allow_stale=allow_stale)
    date_from, date_to = report["date_from"], report["date_to"]
    until = date_to.year
    valuations = {
        item.fixed_asset_id: item for item in asset_tax_valuations(session, company_id)
    }
    pooled = [asset_id for asset_id, item in valuations.items() if _in_pool(item, until)]
    assets = {
        asset.id: asset
        for asset in session.scalars(
            select(FixedAsset)
            .where(
                FixedAsset.company_id == company_id,
                FixedAsset.status != "cancelled",
                FixedAsset.acquisition_date <= date_to,
                or_(
                    FixedAsset.disposal_date.is_(None),
                    FixedAsset.disposal_date >= date_from,
                    FixedAsset.id.in_(pooled),
                ),
            )
            .options(
                selectinload(FixedAsset.asset_account),
                selectinload(FixedAsset.depreciation_entries),
                selectinload(FixedAsset.depreciation_reversals),
            )
            .order_by(FixedAsset.asset_number, FixedAsset.id)
        )
    }
    booked = commercial_depreciation(session, assets)
    rows: dict[str, list[dict[str, Any]]] = {key: [] for key in SECTION_TITLES}
    for asset in assets.values():
        commercial_value = asset.acquisition_cost - sum(
            (amount for year, amount in booked.get(asset.id, {}).items() if year <= until), ZERO
        )
        valuation = valuations.get(asset.id)
        if valuation is not None and valuation.acquisition_date <= date_to:
            rows[_section(valuation)].append(_tax_row(valuation, commercial_value, until))
        else:
            rows[SAME].append(_same_row(asset, commercial_value, until))
    all_rows = [row for section in rows.values() for row in section]
    accounts = _account_rows(all_rows, assets, report)
    problems = list(report["problems"])
    if not report["blocking"]:
        problems += [text for row in accounts if (text := _account_problem(row))]
    return {
        **{
            key: report[key]
            for key in (
                "company_id",
                "company_name",
                "fiscal_year_id",
                "period_label",
                "date_from",
                "date_to",
                "enabled",
                "closing",
                "blocking",
            )
        },
        "sections": [
            {
                "key": key,
                "title": title,
                "assets": rows[key],
                "totals": _totals(rows[key]),
            }
            for key, title in SECTION_TITLES.items()
        ],
        "totals": _totals(all_rows),
        "accounts": accounts,
        "is_reconciled": all(not row["deviation"] for row in accounts),
        "problems": problems,
    }
