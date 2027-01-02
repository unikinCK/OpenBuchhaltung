"""Laufende Sachbezüge der Mitarbeiter in der Oberfläche."""

from __future__ import annotations

from datetime import date

from flask import abort, flash, redirect, render_template, request, url_for

from app.services.payroll import PayrollError, decimal_from_payload
from app.services.payroll_benefit_values import BENEFIT_KINDS, DRIVE_TYPES
from app.services.payroll_benefits import (
    create_payroll_benefit,
    delete_payroll_benefit,
    suggested_accounts,
    update_payroll_benefit,
)
from app.services.scoping import scoped_select
from app.web.blueprint import main_bp
from app.web.helpers import changed_by, get_session_factory, require_company_access
from domain.formatting import plain_number
from domain.models import TAX_KIND_OUTPUT, Account, PayrollBenefit, PayrollEmployee, TaxCode


def _form_values() -> dict[str, object]:
    def text(name: str) -> str | None:
        return (request.form.get(name) or "").strip() or None

    def day(name: str) -> date | None:
        return date.fromisoformat(text(name)) if text(name) else None

    def amount(name: str):
        return decimal_from_payload(plain_number(text(name))) if text(name) else None

    return {
        "kind": text("kind"),
        "description": text("description"),
        "valid_from": day("valid_from"),
        "valid_to": day("valid_to"),
        "monthly_value": amount("monthly_value"),
        "list_price": amount("list_price"),
        "first_provided_on": day("first_provided_on"),
        "drive_type": text("drive_type"),
        "commute_km": int(text("commute_km") or 0),
        "expense_account_id": request.form.get("expense_account_id", type=int),
        "offset_account_id": request.form.get("offset_account_id", type=int),
        "taxed_offset_account_id": request.form.get("taxed_offset_account_id", type=int),
        "tax_code_id": request.form.get("tax_code_id", type=int),
    }


def _employee(session, employee_id: int) -> PayrollEmployee:
    employee = session.get(PayrollEmployee, employee_id)
    if employee is None:
        abort(404)
    require_company_access(session, employee.company_id)
    return employee


def _benefit(session, benefit_id: int) -> PayrollBenefit:
    benefit = session.get(PayrollBenefit, benefit_id)
    if benefit is None:
        abort(404)
    require_company_access(session, benefit.company_id)
    return benefit


def _render_form(session, employee: PayrollEmployee, benefit: PayrollBenefit | None, values=None):
    """Eingabemaske; ``values`` sind abgelehnte Eingaben, damit nichts neu zu tippen ist."""
    accounts = list(
        session.scalars(
            scoped_select(Account, company_id=employee.company_id)
            .where(Account.is_active.is_(True))
            .order_by(Account.code)
        )
    )
    tax_codes = list(
        session.scalars(
            scoped_select(TaxCode, company_id=employee.company_id)
            .where(
                TaxCode.is_active.is_(True), TaxCode.kind == TAX_KIND_OUTPUT, TaxCode.rate > 0
            )
            .order_by(TaxCode.code)
        )
    )
    suggested = suggested_accounts(accounts)
    suggested["expense_account_id"] = (
        suggested["expense_account_id"] or employee.wage_expense_account_id
    )
    page = render_template(
        "lohn_sachbezug.html",
        employee=employee,
        benefit=benefit,
        values=values or benefit or {"kind": "company_car", **suggested},
        suggested=suggested,
        accounts=accounts,
        tax_codes=tax_codes,
        benefit_kinds=BENEFIT_KINDS,
        drive_types=DRIVE_TYPES,
        selected_company_id=employee.company_id,
    )
    return (page, 422) if values else page


def _employee_url(employee_id: int) -> str:
    return url_for("main.payroll_employee_page", employee_id=employee_id, _anchor="sachbezuege")


def _save(session, employee: PayrollEmployee, benefit: PayrollBenefit | None):
    employee_id = employee.id
    benefit_id = benefit.id if benefit is not None else None
    try:
        values = _form_values()
    except ValueError:
        flash("Ein Datum oder Betrag ist ungültig.", "error")
        return _render_form(session, employee, benefit, values=request.form)
    try:
        if benefit_id is None:
            saved = create_payroll_benefit(
                session=session, employee_id=employee_id, values=values, changed_by=changed_by()
            )
        else:
            saved = update_payroll_benefit(
                session=session, benefit_id=benefit_id, changes=values, changed_by=changed_by()
            )
    except PayrollError as exc:
        session.rollback()
        flash(str(exc), "error")
        return _render_form(session, employee, benefit, values=values)
    flash(
        f"Sachbezug „{saved.description}“ wurde gespeichert. Er gilt für neu erstellte Lohnläufe.",
        "success",
    )
    return redirect(_employee_url(employee_id))


@main_bp.route(
    "/lohn/mitarbeiter/<int:employee_id>/sachbezuege/neu", methods=["GET", "POST"]
)
def new_payroll_benefit(employee_id: int):
    with get_session_factory()() as session:
        employee = _employee(session, employee_id)
        if request.method == "POST":
            return _save(session, employee, None)
        return _render_form(session, employee, None)


@main_bp.route("/lohn/sachbezuege/<int:benefit_id>", methods=["GET", "POST"])
def edit_payroll_benefit(benefit_id: int):
    with get_session_factory()() as session:
        benefit = _benefit(session, benefit_id)
        if request.method == "POST":
            return _save(session, benefit.employee, benefit)
        return _render_form(session, benefit.employee, benefit)


@main_bp.post("/lohn/sachbezuege/<int:benefit_id>/loeschen")
def delete_payroll_benefit_action(benefit_id: int):
    with get_session_factory()() as session:
        benefit = _benefit(session, benefit_id)
        employee_id, description = benefit.employee_id, benefit.description
        delete_payroll_benefit(session=session, benefit_id=benefit_id, changed_by=changed_by())
    flash(f"Sachbezug „{description}“ wurde gelöscht.", "success")
    return redirect(_employee_url(employee_id))
