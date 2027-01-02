"""Laufende Sachbezüge der Mitarbeiter über die API."""

from __future__ import annotations

from datetime import date
from decimal import Decimal

from flask import jsonify, request

from app.api.blueprint import api_bp
from app.api.helpers import (
    api_can_write,
    api_scoped_company,
    forbidden,
    get_session_factory,
    validation_error,
)
from app.auth import current_api_user
from app.services.payroll import PayrollError, decimal_from_payload
from app.services.payroll_benefit_values import BENEFIT_KINDS, benefit_value
from app.services.payroll_benefits import (
    BENEFIT_FIELDS,
    create_payroll_benefit,
    delete_payroll_benefit,
    list_payroll_benefits,
    update_payroll_benefit,
)
from domain.models import PayrollBenefit, PayrollEmployee

_DATE_FIELDS = {"valid_from", "valid_to", "first_provided_on"}
_DECIMAL_FIELDS = {"monthly_value", "list_price"}
_TEXT_FIELDS = {"kind", "description", "drive_type"}


def _value(field: str, value: object) -> object:
    if value in (None, ""):
        return None
    if field in _DATE_FIELDS:
        return date.fromisoformat(str(value))
    if field in _DECIMAL_FIELDS:
        return decimal_from_payload(value)
    if field in _TEXT_FIELDS:
        return str(value)
    return int(value)  # type: ignore[call-overload]


def _payload_values(ignored: str) -> dict[str, object]:
    """Felder aus dem JSON in den Typen des Service; ``ignored`` steht schon in der URL."""
    payload = request.get_json(silent=True) or {}
    fields = {key: value for key, value in payload.items() if key != ignored}
    unknown = sorted(set(fields) - set(BENEFIT_FIELDS))
    if unknown:
        raise PayrollError(f"Unbekannte Felder: {', '.join(unknown)}.")
    try:
        return {key: _value(key, value) for key, value in fields.items()}
    except (TypeError, ValueError) as exc:
        raise PayrollError("Ein Datum, Betrag oder eine ID ist ungültig.") from exc


def _benefit_dict(benefit: PayrollBenefit) -> dict[str, object]:
    result = benefit_value(benefit)
    data: dict[str, object] = {"id": benefit.id, "employee_id": benefit.employee_id}
    for field in BENEFIT_FIELDS:
        value = getattr(benefit, field)
        if isinstance(value, date):
            value = value.isoformat()
        elif isinstance(value, Decimal):
            value = str(value)
        data[field] = value
    return {
        **data,
        "kind_label": BENEFIT_KINDS[benefit.kind],
        "taxable_monthly_value": str(result.value),
        "explanation": result.explanation,
    }


def _scoped(session, model, record_id: int):
    record = session.get(model, record_id)
    if record is None or api_scoped_company(session, record.company_id) is None:
        return None
    return record


def _changed_by() -> str:
    return (current_api_user() or {}).get("username", "api")


@api_bp.get("/payroll/employees/<int:employee_id>/benefits")
def list_payroll_benefits_via_api(employee_id: int):
    with get_session_factory()() as session:
        if _scoped(session, PayrollEmployee, employee_id) is None:
            return jsonify({"error": "Employee not found."}), 404
        items = list_payroll_benefits(session=session, employee_id=employee_id)
        return jsonify(
            {"employee_id": employee_id, "benefits": [_benefit_dict(item) for item in items]}
        )


@api_bp.post("/payroll/employees/<int:employee_id>/benefits")
def create_payroll_benefit_via_api(employee_id: int):
    if not api_can_write():
        return forbidden()
    with get_session_factory()() as session:
        if _scoped(session, PayrollEmployee, employee_id) is None:
            return jsonify({"error": "Employee not found."}), 404
        try:
            benefit = create_payroll_benefit(
                session=session,
                employee_id=employee_id,
                values=_payload_values("employee_id"),
                changed_by=_changed_by(),
            )
        except PayrollError as exc:
            session.rollback()
            return validation_error(str(exc))
        return jsonify(_benefit_dict(benefit)), 201


@api_bp.patch("/payroll/benefits/<int:benefit_id>")
def update_payroll_benefit_via_api(benefit_id: int):
    if not api_can_write():
        return forbidden()
    with get_session_factory()() as session:
        if _scoped(session, PayrollBenefit, benefit_id) is None:
            return jsonify({"error": "Benefit not found."}), 404
        try:
            changes = _payload_values("benefit_id")
            if not changes:
                return validation_error("Keine Änderungen übergeben.")
            benefit = update_payroll_benefit(
                session=session,
                benefit_id=benefit_id,
                changes=changes,
                changed_by=_changed_by(),
            )
        except PayrollError as exc:
            session.rollback()
            return validation_error(str(exc))
        return jsonify(_benefit_dict(benefit))


@api_bp.delete("/payroll/benefits/<int:benefit_id>")
# Die MCP-Tools sprechen nur GET, POST und PATCH.
@api_bp.post("/payroll/benefits/<int:benefit_id>/delete")
def delete_payroll_benefit_via_api(benefit_id: int):
    if not api_can_write():
        return forbidden()
    with get_session_factory()() as session:
        if _scoped(session, PayrollBenefit, benefit_id) is None:
            return jsonify({"error": "Benefit not found."}), 404
        delete_payroll_benefit(session=session, benefit_id=benefit_id, changed_by=_changed_by())
        return jsonify({"deleted": True, "id": benefit_id})
