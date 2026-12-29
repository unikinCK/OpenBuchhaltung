"""Gemeinsame Teile der Ertragsteuererklärungen: Zeitraum, Fassungen, Sperren, Sonderfälle.

Gewerbesteuer und Körperschaftsteuer unterscheiden sich in Angaben und Rechenweg, nicht im Ablauf:
Vorschlag, Probeberechnung, Festhalten als neue Fassung, eine Abgabe je Kalenderjahr.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import date
from decimal import Decimal

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.services.income_taxes import (
    DECLARATION_TYPE_DECLARATION,
    TAX_TYPE_TRADE_TAX,
    IncomeTaxConflict,
    IncomeTaxError,
    IncomeTaxPeriod,
    compute_income_tax_return,
    filed_income_tax_return,
    income_tax_versions,
    lock_company_for_snapshot,
    resolve_income_tax_period,
    store_income_tax_return,
)
from app.services.tax_ledger_rules import ledger_block
from app.services.tax_profit import ZERO
from domain.models import Company, FiscalYear, IncomeTaxReturn

LEGAL_FORMS = {
    "gmbh": "GmbH",
    "ug": "UG (haftungsbeschränkt)",
    "ag": "AG",
    "se": "SE",
}


@dataclass(frozen=True, slots=True)
class DeclarationKind:
    """Eine Erklärung, deren Angaben als ``declaration`` im Snapshot stehen."""

    tax_type: str
    # Kennung des Vordrucks; Schätzungen ohne diese Angaben sind nicht sendbar.
    form: str
    name: str
    # Hinweis für nicht abgebildete Fälle, wenn Mein ELSTER die Meldung nicht anbietet.
    elsewhere: str | None = None

    @property
    def use_mein_elster(self) -> str:
        return self.elsewhere or f"Bitte geben Sie diese {self.name} in Mein ELSTER ab."


def parse_legal_form(values: Mapping[str, object], kind: DeclarationKind) -> str:
    legal_form = str(values.get("legal_form") or "").strip().lower()
    if legal_form not in LEGAL_FORMS:
        raise IncomeTaxError(
            "Rechtsform: Möglich sind GmbH, UG (haftungsbeschränkt), AG und SE (gmbh, ug, ag, "
            f"se). Bei anderen Rechtsformen: {kind.use_mein_elster}"
        )
    return legal_form


def check_special_cases(
    values: Mapping[str, object], special_cases: Mapping[str, str], kind: DeclarationKind
) -> None:
    """Lehnt nicht abgebildete Fälle ab; die Angabe ist Pflicht, auch wenn keiner zutrifft."""
    cases = values.get("special_cases")
    if not isinstance(cases, list):
        raise IncomeTaxError(
            "special_cases: Bitte angeben, welche Sonderfälle zutreffen; eine leere Liste, wenn "
            "keiner zutrifft."
        )
    unknown = [str(case) for case in cases if str(case) not in special_cases]
    if unknown:
        raise IncomeTaxError(
            f"special_cases: Unbekannt ist {', '.join(unknown)}. Möglich sind "
            f"{', '.join(special_cases)}."
        )
    if cases:
        names = "; ".join(special_cases[str(case)] for case in cases)
        raise IncomeTaxError(f"Nicht abgebildet: {names}. {kind.use_mein_elster}")


def company_and_period(
    session: Session,
    company_id: int,
    year: object,
    fiscal_year_id: int | None,
    kind: DeclarationKind,
) -> tuple[Company, IncomeTaxPeriod]:
    """Gesellschaft und Zeitraum; ein Jahr mit Steuerbuch lehnt die Erklärung ab (ADR-016)."""
    company = session.get(Company, company_id)
    if company is None:
        raise IncomeTaxError("Gesellschaft nicht gefunden.")
    period = resolve_income_tax_period(
        session=session,
        company=company,
        year=year,
        fiscal_year_id=fiscal_year_id,
    )
    if problem := ledger_block(
        session, company.id, period.date_from, period.date_to, subject=f"Die {kind.name}"
    ):
        raise IncomeTaxError(problem)
    return company, period


def booked_net_income(
    session: Session, company_id: int, year: int, fiscal_year_id: int | None
) -> str:
    """Jahresergebnis laut GuV einschließlich der Abschlussbuchungen."""
    result = compute_income_tax_return(
        session=session,
        company_id=company_id,
        year=year,
        fiscal_year_id=fiscal_year_id,
        # Das Ergebnis der GuV hängt nicht von der Steuerart ab.
        tax_type=TAX_TYPE_TRADE_TAX,
        include_closing_entries=True,
    )
    return result["basis"]["net_income"]


def declared_inputs(item: IncomeTaxReturn, kind: DeclarationKind) -> Mapping[str, object] | None:
    """Festgehaltene Angaben für den Vordruck; ``None`` bei einer reinen Schätzung."""
    declaration = (item.calculation or {}).get("declaration") or {}
    if item.tax_type != kind.tax_type or declaration.get("form") != kind.form:
        return None
    return declaration.get("inputs")


def latest_declaration(
    session: Session, company_id: int, kind: DeclarationKind, period_label: str
) -> IncomeTaxReturn | None:
    versions = income_tax_versions(
        session, company_id, kind.tax_type, DECLARATION_TYPE_DECLARATION, period_label
    )
    return next((item for item in versions if declared_inputs(item, kind) is not None), None)


def proposal_header(
    company: Company, period: IncomeTaxPeriod, booked: str, latest: IncomeTaxReturn | None
) -> dict[str, object]:
    return {
        "company_id": company.id,
        "period_label": period.label,
        "fiscal_year_id": period.fiscal_year_id,
        "assessment_year": period.date_to.year,
        "date_from": period.date_from.isoformat(),
        "date_to": period.date_to.isoformat(),
        "booked_net_income": booked,
        "latest_return_id": latest.id if latest else None,
        "latest_version": latest.version if latest else None,
        "latest_status": latest.status if latest else None,
        "legal_forms": LEGAL_FORMS,
    }


def several_fiscal_years(
    session: Session, company_id: int, year: int, kind: DeclarationKind
) -> str | None:
    count = session.scalar(
        select(func.count())
        .select_from(FiscalYear)
        .where(
            FiscalYear.company_id == company_id,
            FiscalYear.end_date.between(date(year, 1, 1), date(year, 12, 31)),
        )
    )
    if (count or 0) < 2:
        return None
    return (
        f"{year} enden mehrere Wirtschaftsjahre; das bildet OpenBuchhaltung in der "
        f"{kind.name} nicht ab. {kind.use_mein_elster}"
    )


def save_declaration(
    *,
    session: Session,
    kind: DeclarationKind,
    company_id: int,
    values: Mapping[str, object],
    changed_by: str,
    confirmed: bool,
    year: object,
    fiscal_year_id: int | None,
    compute: Callable[..., dict[str, object]],
) -> IncomeTaxReturn:
    """Hält die bestätigten Angaben fest; bis zur Abgabe ersetzt eine neue Fassung die alte."""
    if confirmed is not True:
        raise IncomeTaxError("Bitte bestätigen Sie, dass die Angaben geprüft und vollständig sind.")
    lock_company_for_snapshot(session, company_id)
    company, period = company_and_period(session, company_id, year, fiscal_year_id, kind)
    calculation = compute(
        session=session,
        company_id=company_id,
        values=values,
        year=period.date_to.year,
        fiscal_year_id=period.fiscal_year_id,
    )
    filed = filed_income_tax_return(session, company_id, kind.tax_type, period.date_to.year)
    if filed is not None:
        raise IncomeTaxConflict(
            f"Die {kind.name} {period.date_to.year} ist schon abgegeben. Eine "
            "Berichtigung geben Sie in Mein ELSTER ab."
        )
    versions = income_tax_versions(
        session, company_id, kind.tax_type, DECLARATION_TYPE_DECLARATION, period.label
    )
    if versions and versions[0].calculation == calculation:
        raise IncomeTaxConflict(
            f"Die {kind.name} {period.label} ist mit genau diesen Angaben schon festgehalten."
        )
    return store_income_tax_return(
        session=session,
        company=company,
        period=period,
        tax_type=kind.tax_type,
        declaration_type=DECLARATION_TYPE_DECLARATION,
        calculation=calculation,
        changed_by=changed_by,
        version=versions[0].version + 1 if versions else 1,
    )


def ledger_problem(session: Session, item: IncomeTaxReturn, kind: DeclarationKind) -> str | None:
    """Sperre einer vor dem Einschalten des Steuerbuchs festgehaltenen Erklärung (ADR-016)."""
    return ledger_block(
        session, item.company_id, item.date_from, item.date_to, subject=f"Die {kind.name}"
    )


def filing_problem(session: Session, item: IncomeTaxReturn, kind: DeclarationKind) -> str | None:
    """Warum dieser Stand nicht verbindlich abgegeben werden darf (sonst ``None``)."""
    if declared_inputs(item, kind) is None:
        return None  # Den Grund nennt schon der Bau des Datensatzes.
    if problem := ledger_problem(session, item, kind):
        return problem
    versions = income_tax_versions(
        session, item.company_id, item.tax_type, item.declaration_type, item.period_label
    )
    if versions and versions[0].id != item.id:
        return f"Für diesen Zeitraum gibt es eine neuere Fassung der {kind.name}."
    year = item.date_to.year
    filed = filed_income_tax_return(session, item.company_id, item.tax_type, year)
    if filed is not None and filed.id != item.id:
        return f"Für {year} ist schon eine {kind.name} abgegeben."
    if problem := several_fiscal_years(session, item.company_id, year, kind):
        return problem
    booked = booked_net_income(session, item.company_id, year, item.fiscal_year_id)
    if booked != item.calculation["declaration"]["booked_net_income"]:
        return (
            "Das Jahresergebnis der Buchhaltung hat sich seit dem Festhalten geändert. Bitte die "
            "Angaben prüfen und neu festhalten."
        )
    return None


def amount_text(amount: Decimal) -> str:
    return str(amount.quantize(ZERO))


def german_amount(amount: Decimal) -> str:
    return f"{amount:,.2f}".translate(str.maketrans(",.", ".,"))


def adjustment_rows(items: list[tuple[str, str, Decimal]]) -> list[dict[str, str]]:
    return [
        {"code": code, "label": label, "amount": amount_text(amount)}
        for code, label, amount in items
        if amount != 0
    ]


def adjustment_total(items: list[tuple[str, str, Decimal]]) -> str:
    return amount_text(sum((amount for _, _, amount in items), ZERO))
