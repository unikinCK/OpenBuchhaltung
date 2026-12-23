"""Gewerbesteuererklärung: Angaben ausfüllen, festhalten, mit ERiC prüfen und senden."""

from __future__ import annotations

import re
from collections.abc import Mapping

from flask import abort, current_app, flash, redirect, render_template, request, url_for
from sqlalchemy import select

from app.services.elster import (
    ELSTER_PROCEDURE_GEWST,
    GEWST_DISPLAY_NAME,
    preflight_trade_tax_return,
    submit_trade_tax_return,
)
from app.services.elster_gewst_xml import gewst_display_value, gewst_rows
from app.services.income_taxes import IncomeTaxError
from app.services.trade_tax import (
    FINANCING_ITEMS,
    MAX_PURPOSE_LENGTH,
    PROPERTY_TAX_FROM_YEAR,
    compute_trade_tax_declaration,
    save_trade_tax_declaration,
    trade_tax_declaration_proposal,
    trade_tax_inputs_json,
)
from app.web.blueprint import main_bp
from app.web.elster_sending import (
    handle_send,
    instance_environment,
    notices_redirect,
    render_send_page,
)
from app.web.helpers import (
    changed_by,
    company_context,
    get_session_factory,
    parse_form_amount,
    require_company_access,
)
from domain.formatting import format_amount
from domain.models import FiscalYear, IncomeTaxReturn

TEXT_FIELDS = (
    "legal_form",
    "business_purpose",
    "municipality_postal_code",
    "municipality_city",
)
REQUIRED_AMOUNTS = ("net_income", "income_tax_expense", "trade_tax_expense")
# (Feld, Bezeichnung für Fehlermeldungen)
AMOUNT_FIELDS = {
    "municipality_multiplier": "Hebesatz der Gemeinde",
    "net_income": "Jahresergebnis",
    "income_tax_expense": "Körperschaftsteuer und Solidaritätszuschlag im Aufwand",
    "trade_tax_expense": "Gewerbesteuer im Aufwand",
    "other_non_deductible": "Weitere nicht abziehbare Aufwendungen",
    "tax_free_income": "Steuerfreie Erträge und andere Abzüge",
    **{key: label for key, label, _ in FINANCING_ITEMS},
    "licence_fees_50a": "Darin Vergütungen mit Steuerabzug nach § 50a EStG",
    "property_tax": "Als Betriebsausgabe erfasste Grundsteuer",
    "revenue_and_wages": "Umsätze, Löhne und Gehälter",
    "loss_carryforward": "Festgestellter Gewerbeverlust des Vorjahres",
    "donation_carryforward": "Festgestellter Spendenvortrag des Vorjahres",
    "prepayments": "Vorauszahlungen",
}
EMPTY_DONATION_ROWS = 3
# „300.000“ sind hier dreihunderttausend Euro; Beträge mit drei Nachkommastellen gibt es nicht.
_GROUPED_WHOLE_AMOUNT = re.compile(r"[-−+]?\d{1,3}(\.\d{3})+")


def _form_values(inputs: Mapping[str, object]) -> dict[str, object]:
    """Gespeicherte oder vorgeschlagene Angaben, wie sie in den Eingabefeldern stehen."""
    values: dict[str, object] = {key: inputs.get(key) or "" for key in TEXT_FIELDS}
    for key in AMOUNT_FIELDS:
        raw = inputs.get(key)
        is_empty = raw is None or (key not in REQUIRED_AMOUNTS and float(str(raw)) == 0)
        values[key] = "" if is_empty else format_amount(raw)
    values["donations"] = [
        {**item, "amount": format_amount(item["amount"])} for item in inputs.get("donations") or []
    ]
    values["special_cases"] = []
    return values


def _submitted_values() -> dict[str, object]:
    """Eingaben unverändert, damit bei einem Fehler nichts verloren geht."""
    form = request.form
    values: dict[str, object] = {
        key: (form.get(key) or "").strip() for key in (*TEXT_FIELDS, *AMOUNT_FIELDS)
    }
    abroad = set(form.getlist("donation_abroad"))
    values["donations"] = [
        {"recipient": recipient.strip(), "amount": amount.strip(), "abroad": str(index) in abroad}
        for index, (recipient, amount) in enumerate(
            zip(form.getlist("donation_recipient"), form.getlist("donation_amount"), strict=False)
        )
        if recipient.strip() or amount.strip()
    ]
    values["special_cases"] = form.getlist("special_case")
    return values


def _service_values(values: Mapping[str, object]) -> dict[str, object]:
    """Übersetzt deutsche Beträge; leere Felder bleiben leer und gelten nicht als 0."""

    def amount(raw: str, label: str) -> str:
        if not raw:
            return ""
        if _GROUPED_WHOLE_AMOUNT.fullmatch(raw):
            raw = raw.replace(".", "")
        try:
            return str(parse_form_amount(raw))
        except ValueError as exc:
            raise IncomeTaxError(f"{label}: {exc}") from exc

    return {
        **values,
        **{key: amount(str(values[key]), label) for key, label in AMOUNT_FIELDS.items()},
        "donations": [
            {**item, "amount": amount(item["amount"], f"Spende an {item['recipient'] or '…'}")}
            for item in values["donations"]
        ],
    }


@main_bp.route("/ertragsteuern/gewerbesteuererklaerung", methods=["GET", "POST"])
def trade_tax_declaration_page():
    """Formular mit Vorschlag; ``action=save`` hält fest, sonst wird nur gerechnet."""
    source = request.form if request.method == "POST" else request.args
    with get_session_factory()() as session:
        companies, company_id = company_context(session)
        if not company_id:
            return redirect(url_for("main.income_taxes_page"))
        require_company_access(session, company_id)
        fiscal_years = session.scalars(
            select(FiscalYear)
            .where(FiscalYear.company_id == company_id)
            .order_by(FiscalYear.end_date.desc())
        ).all()
        fiscal_year_id = source.get("fiscal_year_id", type=int)
        if fiscal_year_id is None and fiscal_years and not source.get("year"):
            fiscal_year_id = fiscal_years[0].id
        scope = {
            "company_id": company_id,
            "fiscal_year_id": fiscal_year_id,
            "year": source.get("year"),
        }
        try:
            proposal = trade_tax_declaration_proposal(session=session, **scope)
        except IncomeTaxError as exc:
            flash(str(exc), "error")
            return redirect(url_for("main.income_taxes_page", company_id=company_id))

        error = preview = None
        values = _form_values(proposal["inputs"])
        if request.method == "POST":
            values = _submitted_values()
            try:
                service_values = _service_values(values)
                if request.form.get("action") == "save":
                    item = save_trade_tax_declaration(
                        session=session,
                        values=service_values,
                        confirmed=request.form.get("confirmed") == "1",
                        changed_by=changed_by(),
                        **scope,
                    )
                    flash(
                        f"Gewerbesteuererklärung {item.period_label} festgehalten "
                        f"(Fassung {item.version}). Abgegeben ist noch nichts.",
                        "success",
                    )
                    return redirect(
                        url_for(
                            "main.trade_tax_declaration_page",
                            company_id=company_id,
                            fiscal_year_id=fiscal_year_id,
                            year=scope["year"],
                        )
                    )
                preview = compute_trade_tax_declaration(
                    session=session, values=service_values, **scope
                )
            except IncomeTaxError as exc:
                session.rollback()
                error = str(exc)
        elif proposal["latest_return_id"]:
            preview = session.get(IncomeTaxReturn, proposal["latest_return_id"]).calculation

        return render_template(
            "gewerbesteuererklaerung.html",
            companies=companies,
            selected_company_id=company_id,
            fiscal_years=fiscal_years,
            fiscal_year_id=fiscal_year_id,
            year=scope["year"] or proposal["assessment_year"],
            proposal=proposal,
            values=values,
            error=error,
            preview=preview,
            financing_items=[(key, label) for key, label, _ in FINANCING_ITEMS],
            with_property_tax=proposal["assessment_year"] >= PROPERTY_TAX_FROM_YEAR,
            max_purpose_length=MAX_PURPOSE_LENGTH,
            empty_donation_rows=EMPTY_DONATION_ROWS,
        )


def _scoped_trade_tax_return(session, income_tax_return_id: int) -> IncomeTaxReturn:
    item = session.get(IncomeTaxReturn, income_tax_return_id)
    if item is None:
        abort(404)
    require_company_access(session, item.company_id)
    if trade_tax_inputs_json(item) is None:
        abort(404)
    return item


@main_bp.get("/ertragsteuern/gewerbesteuererklaerung/<int:income_tax_return_id>/elster-senden")
def trade_tax_elster_send_page(income_tax_return_id: int):
    """Prüft die festgehaltene Erklärung mit ERiC (lokal, ohne Senden) und bietet das Senden an."""
    with get_session_factory()() as session:
        item = _scoped_trade_tax_return(session, income_tax_return_id)
        if redirection := notices_redirect(session, item.company_id):
            return redirection
        result = preflight_trade_tax_return(
            session=session,
            income_tax_return_id=item.id,
            environment=instance_environment(),
            transport="eric",
            requested_by=changed_by(),
            config=current_app.config,
        )
        return render_send_page(
            session,
            "elster_senden_gewst.html",
            record=item,
            result=result,
            display_name=GEWST_DISPLAY_NAME,
            procedure=ELSTER_PROCEDURE_GEWST,
            send_url=url_for("main.trade_tax_elster_send_page", income_tax_return_id=item.id),
            back_url=url_for(
                "main.trade_tax_declaration_page",
                company_id=item.company_id,
                fiscal_year_id=item.fiscal_year_id,
                year=item.date_to.year,
            ),
            back_label="Zurück zu den Angaben",
            rows=[
                (row.label, gewst_display_value(row), row.is_amount)
                for row in gewst_rows(item, item.company)
            ],
            inputs=trade_tax_inputs_json(item),
            calculation=item.calculation,
        )


@main_bp.post("/ertragsteuern/gewerbesteuererklaerung/<int:income_tax_return_id>/elster-senden")
def trade_tax_elster_send_action(income_tax_return_id: int):
    page = redirect(
        url_for("main.trade_tax_elster_send_page", income_tax_return_id=income_tax_return_id)
    )
    with get_session_factory()() as session:
        item = _scoped_trade_tax_return(session, income_tax_return_id)
        return handle_send(
            page,
            company_id=item.company_id,
            submit=lambda environment: submit_trade_tax_return(
                session=session,
                income_tax_return_id=item.id,
                environment=environment,
                transport="eric",
                changed_by=changed_by(),
                config=current_app.config,
            ),
        )
