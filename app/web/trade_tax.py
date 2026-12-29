"""Gewerbesteuererklärung: Angaben ausfüllen, festhalten, mit ERiC prüfen und senden."""

from __future__ import annotations

from collections.abc import Mapping

from flask import current_app, redirect, request, url_for

from app.services.elster import (
    ELSTER_PROCEDURE_GEWST,
    GEWST_DISPLAY_NAME,
    preflight_trade_tax_return,
    submit_trade_tax_return,
)
from app.services.elster_gewst_xml import gewst_display_value, gewst_rows
from app.services.trade_tax import (
    FINANCING_ITEMS,
    KIND,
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
from app.web.helpers import changed_by, get_session_factory
from app.web.tax_declarations import (
    declaration_page,
    scoped_declaration,
    service_amount,
    service_donations,
    shown_amount,
    shown_donations,
    submitted_donations,
)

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
    "investment_deduction": "Investitionsabzugsbetrag dieses Jahres",
    "investment_deduction_reversal": "Hinzurechnung früherer Investitionsabzugsbeträge",
    **{key: label for key, label, _ in FINANCING_ITEMS},
    "licence_fees_50a": "Darin Vergütungen mit Steuerabzug nach § 50a EStG",
    "property_tax": "Als Betriebsausgabe erfasste Grundsteuer",
    "revenue_and_wages": "Umsätze, Löhne und Gehälter",
    "loss_carryforward": "Festgestellter Gewerbeverlust des Vorjahres",
    "donation_carryforward": "Festgestellter Spendenvortrag des Vorjahres",
    "prepayments": "Vorauszahlungen",
}


def _form_values(inputs: Mapping[str, object]) -> dict[str, object]:
    """Gespeicherte oder vorgeschlagene Angaben, wie sie in den Eingabefeldern stehen."""
    return {
        **{key: inputs.get(key) or "" for key in TEXT_FIELDS},
        **{
            key: shown_amount(inputs.get(key), keep_zero=key in REQUIRED_AMOUNTS)
            for key in AMOUNT_FIELDS
        },
        "donations": shown_donations(inputs),
        "special_cases": [],
    }


def _submitted_values() -> dict[str, object]:
    """Eingaben unverändert, damit bei einem Fehler nichts verloren geht."""
    form = request.form
    return {
        **{key: (form.get(key) or "").strip() for key in (*TEXT_FIELDS, *AMOUNT_FIELDS)},
        "donations": submitted_donations(),
        "special_cases": form.getlist("special_case"),
    }


def _service_values(values: Mapping[str, object]) -> dict[str, object]:
    return {
        **values,
        **{key: service_amount(str(values[key]), label) for key, label in AMOUNT_FIELDS.items()},
        "donations": service_donations(values),
    }


@main_bp.route("/ertragsteuern/gewerbesteuererklaerung", methods=["GET", "POST"])
def trade_tax_declaration_page():
    return declaration_page(
        kind=KIND,
        endpoint="main.trade_tax_declaration_page",
        template="gewerbesteuererklaerung.html",
        proposal_for=trade_tax_declaration_proposal,
        compute=compute_trade_tax_declaration,
        save=save_trade_tax_declaration,
        form_values=_form_values,
        submitted_values=_submitted_values,
        service_values=_service_values,
        context=lambda proposal: {
            "financing_items": [(key, label) for key, label, _ in FINANCING_ITEMS],
            "with_property_tax": proposal["assessment_year"] >= PROPERTY_TAX_FROM_YEAR,
            "max_purpose_length": MAX_PURPOSE_LENGTH,
        },
    )


@main_bp.get("/ertragsteuern/gewerbesteuererklaerung/<int:income_tax_return_id>/elster-senden")
def trade_tax_elster_send_page(income_tax_return_id: int):
    """Prüft die festgehaltene Erklärung mit ERiC (lokal, ohne Senden) und bietet das Senden an."""
    with get_session_factory()() as session:
        item = scoped_declaration(session, income_tax_return_id, KIND)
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
        item = scoped_declaration(session, income_tax_return_id, KIND)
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
