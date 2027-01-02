"""Laufende Sachbezüge der Mitarbeiter anlegen, ändern und löschen.

Die Bewertung steht in ``payroll_benefit_values``, den Lohnlauf rechnet ``payroll``.
"""

from __future__ import annotations

from collections.abc import Mapping
from datetime import date
from decimal import Decimal

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.services.audit_log import log_audit_event
from app.services.payroll import PayrollError
from app.services.payroll_benefit_values import (
    BENEFIT_KINDS,
    COMPANY_CAR,
    DRIVE_TYPES,
    BenefitValueError,
    benefit_value,
)
from app.services.standard_accounts import StandardAccount, standard_account_id
from domain.models import TAX_KIND_OUTPUT, Account, PayrollBenefit, PayrollEmployee, TaxCode

BENEFIT_FIELDS = (
    "kind",
    "description",
    "valid_from",
    "valid_to",
    "monthly_value",
    "list_price",
    "first_provided_on",
    "drive_type",
    "commute_km",
    "expense_account_id",
    "offset_account_id",
    "taxed_offset_account_id",
    "tax_code_id",
)
_CAR_FIELDS = ("list_price", "first_provided_on", "drive_type")
_ACCOUNT_FIELDS = {
    "expense_account_id": "Aufwandskonto",
    "offset_account_id": "Gegenkonto ohne Umsatzsteuer",
    "taxed_offset_account_id": "Gegenkonto mit Umsatzsteuer",
}
_MAX_AMOUNT = Decimal("10000000")

# Vorauswahl nach DATEV-Kontenrahmen (SKR04 vor SKR03).
_REVENUE = frozenset({"income", "revenue"})
STANDARD_ACCOUNTS = {
    "expense_account_id": StandardAccount(
        label="Sachzuwendungen und Dienstleistungen an Arbeitnehmer",
        codes=("6072", "4152"),
        name_keyword="sachzuwendungen und dienstleistungen an arbeitnehmer",
        code_account_types=frozenset({"expense"}),
    ),
    "offset_account_id": StandardAccount(
        label="Verrechnete sonstige Sachbezüge ohne Umsatzsteuer",
        codes=("4949", "8614"),
        name_keyword="verrechnete sonstige sachbezüge ohne umsatzsteuer",
        code_account_types=_REVENUE,
    ),
    "taxed_offset_account_id": StandardAccount(
        label="Verrechnete sonstige Sachbezüge aus Fahrzeug-Gestellung 19 % USt",
        codes=("4947", "8611"),
        name_keyword="verrechnete sonstige sachbezüge aus fahrzeug-gestellung",
        code_account_types=_REVENUE,
    ),
}


class PayrollBenefitNotFoundError(PayrollError):
    """Sachbezug oder Mitarbeiter gibt es nicht."""


def suggested_accounts(accounts: list[Account]) -> dict[str, int | None]:
    """Vorauswahl der Konten für die Eingabemaske; ``None``, wenn das Konto fehlt."""
    return {
        field: standard_account_id(accounts, standard)
        for field, standard in STANDARD_ACCOUNTS.items()
    }


def list_payroll_benefits(*, session: Session, employee_id: int) -> list[PayrollBenefit]:
    return list(
        session.scalars(
            select(PayrollBenefit)
            .where(PayrollBenefit.employee_id == employee_id)
            .order_by(PayrollBenefit.valid_from, PayrollBenefit.id)
        )
    )


def create_payroll_benefit(
    *,
    session: Session,
    employee_id: int,
    values: Mapping[str, object],
    changed_by: str = "system",
) -> PayrollBenefit:
    """Legt einen laufenden Sachbezug an; ohne Kontoangabe gelten die Standardkonten."""
    employee = session.get(PayrollEmployee, employee_id)
    if employee is None:
        raise PayrollBenefitNotFoundError("Mitarbeiter nicht gefunden.")
    values = dict(values)
    suggested = suggested_accounts(
        list(session.scalars(select(Account).where(Account.company_id == employee.company_id)))
    )
    if values.get("expense_account_id") is None:
        values["expense_account_id"] = (
            suggested["expense_account_id"] or employee.wage_expense_account_id
        )
    if values.get("offset_account_id") is None:
        values["offset_account_id"] = suggested["offset_account_id"]
    if values.get("tax_code_id") is not None and values.get("taxed_offset_account_id") is None:
        values["taxed_offset_account_id"] = suggested["taxed_offset_account_id"]

    benefit = PayrollBenefit(
        tenant_id=employee.tenant_id,
        company_id=employee.company_id,
        employee_id=employee.id,
        commute_km=0,
        created_by=changed_by,
    )
    _apply(benefit, values)
    _validate(session, benefit)
    session.add(benefit)
    session.flush()
    _log(session, benefit, "created", changed_by, _snapshot(benefit))
    session.commit()
    return benefit


def update_payroll_benefit(
    *,
    session: Session,
    benefit_id: int,
    changes: Mapping[str, object],
    changed_by: str = "system",
) -> PayrollBenefit:
    """Ändert einen Sachbezug; bereits erstellte Lohnläufe bleiben unverändert."""
    benefit = _locked_benefit(session, benefit_id)
    before = _snapshot(benefit)
    with session.no_autoflush:
        _apply(benefit, changes)
        _validate(session, benefit)
    after = _snapshot(benefit)
    changed = {
        key: {"before": before[key], "after": after[key]}
        for key in after
        if before[key] != after[key]
    }
    if changed:
        _log(session, benefit, "updated", changed_by, {"changes": changed})
    session.commit()
    return benefit


def delete_payroll_benefit(
    *, session: Session, benefit_id: int, changed_by: str = "system"
) -> None:
    """Löscht einen Sachbezug; Lohnläufe haben ihre Werte selbst festgehalten."""
    benefit = _locked_benefit(session, benefit_id)
    _log(session, benefit, "deleted", changed_by, _snapshot(benefit))
    session.delete(benefit)
    session.commit()


def _locked_benefit(session: Session, benefit_id: int) -> PayrollBenefit:
    benefit = session.execute(
        select(PayrollBenefit).where(PayrollBenefit.id == benefit_id).with_for_update()
    ).scalar_one_or_none()
    if benefit is None:
        raise PayrollBenefitNotFoundError("Sachbezug nicht gefunden.")
    return benefit


def _apply(benefit: PayrollBenefit, values: Mapping[str, object]) -> None:
    unknown = sorted(set(values) - set(BENEFIT_FIELDS))
    if unknown:
        raise PayrollError(f"Unbekannte Felder: {', '.join(unknown)}.")
    for field, value in values.items():
        setattr(benefit, field, value)
    benefit.description = (benefit.description or "").strip()
    benefit.commute_km = benefit.commute_km or 0
    # Nur die Angaben der gewählten Art behalten, damit nichts Wirkungsloses stehen bleibt.
    if benefit.kind == COMPANY_CAR:
        benefit.monthly_value = None
    else:
        for field in _CAR_FIELDS:
            setattr(benefit, field, None)
        benefit.commute_km = 0
    if benefit.tax_code_id is None:
        benefit.taxed_offset_account_id = None


def _validate(session: Session, benefit: PayrollBenefit) -> None:
    if benefit.kind not in BENEFIT_KINDS:
        raise PayrollError(f"Art muss eine von {', '.join(BENEFIT_KINDS)} sein.")
    if not benefit.description:
        raise PayrollError("Bezeichnung ist Pflicht.")
    if len(benefit.description) > 200:
        raise PayrollError("Die Bezeichnung darf höchstens 200 Zeichen haben.")
    if not isinstance(benefit.valid_from, date):
        raise PayrollError("Gültig ab ist Pflicht.")
    if benefit.valid_to is not None and benefit.valid_to < benefit.valid_from:
        raise PayrollError("Gültig bis darf nicht vor Gültig ab liegen.")
    if benefit.kind == COMPANY_CAR:
        _amount(benefit, "list_price", "Bruttolistenpreis")
        if benefit.drive_type not in DRIVE_TYPES:
            raise PayrollError(f"Antrieb muss einer von {', '.join(DRIVE_TYPES)} sein.")
        if not 0 <= benefit.commute_km <= 1000:
            raise PayrollError("Entfernungskilometer müssen zwischen 0 und 1.000 liegen.")
        if benefit.first_provided_on and benefit.first_provided_on > benefit.valid_from:
            raise PayrollError("Die erste Überlassung darf nicht nach Gültig ab liegen.")
    else:
        _amount(benefit, "monthly_value", "Monatswert")
    try:
        benefit_value(benefit)
    except BenefitValueError as exc:
        raise PayrollError(str(exc)) from exc
    _validate_accounts(session, benefit)


def _amount(benefit: PayrollBenefit, field: str, label: str) -> None:
    value = getattr(benefit, field)
    if value is None or Decimal(value) <= 0:
        raise PayrollError(f"{label} muss größer als 0 sein.")
    if Decimal(value) >= _MAX_AMOUNT:
        raise PayrollError(f"{label} ist zu groß.")
    setattr(benefit, field, Decimal(value).quantize(Decimal("0.01")))


def _validate_accounts(session: Session, benefit: PayrollBenefit) -> None:
    for field, label in _ACCOUNT_FIELDS.items():
        account_id = getattr(benefit, field)
        if account_id is None:
            if field == "taxed_offset_account_id" and benefit.tax_code_id is None:
                continue
            standard = STANDARD_ACCOUNTS[field]
            raise PayrollError(
                f"{label} fehlt. Üblich ist {standard.codes[1]} (SKR03) oder "
                f"{standard.codes[0]} (SKR04) „{standard.label}“."
            )
        account = session.get(Account, account_id)
        if account is None or account.company_id != benefit.company_id:
            raise PayrollError(f"{label} nicht gefunden.")
        if not account.is_active:
            raise PayrollError(f"{label} ist inaktiv.")
        if field == "expense_account_id" and account.account_type != "expense":
            raise PayrollError("Das Aufwandskonto muss ein Aufwandskonto sein.")
        if field == "taxed_offset_account_id" and account.account_type not in _REVENUE:
            raise PayrollError("Das Gegenkonto mit Umsatzsteuer muss ein Erlöskonto sein.")
    if benefit.tax_code_id is None:
        return
    tax_code = session.get(TaxCode, benefit.tax_code_id)
    if tax_code is None or tax_code.company_id != benefit.company_id:
        raise PayrollError("Steuercode nicht gefunden.")
    if not tax_code.is_active or tax_code.kind != TAX_KIND_OUTPUT or not tax_code.rate:
        raise PayrollError("Der Steuercode muss ein aktiver Umsatzsteuercode mit Steuersatz sein.")


def _snapshot(benefit: PayrollBenefit) -> dict[str, object]:
    snapshot: dict[str, object] = {"employee_id": benefit.employee_id}
    for field in BENEFIT_FIELDS:
        value = getattr(benefit, field)
        if isinstance(value, date):
            value = value.isoformat()
        elif isinstance(value, Decimal):
            value = str(value)
        snapshot[field] = value
    return snapshot


def _log(
    session: Session,
    benefit: PayrollBenefit,
    action: str,
    changed_by: str,
    payload: dict[str, object],
) -> None:
    log_audit_event(
        session=session,
        tenant_id=benefit.tenant_id,
        company_id=benefit.company_id,
        entity_type="payroll_benefit",
        entity_id=str(benefit.id),
        action=action,
        changed_by=changed_by,
        payload=payload,
    )
