"""Körperschaftsteuererklärung: Angaben ausfüllen, festhalten, mit ERiC prüfen und senden."""

from __future__ import annotations

from collections.abc import Mapping

from flask import current_app, redirect, request, url_for

from app.services.corporate_tax import (
    EXPENSE_ITEMS,
    KIND,
    MAX_PLACE_LENGTH,
    compute_corporate_tax_declaration,
    corporate_tax_declaration_proposal,
    corporate_tax_deviations,
    save_corporate_tax_declaration,
)
from app.services.elster import (
    ELSTER_PROCEDURE_KST,
    KST_DISPLAY_NAME,
    preflight_corporate_tax_return,
    submit_corporate_tax_return,
)
from app.services.elster_kst_xml import kst_form_tables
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

TEXT_FIELDS = ("legal_form", "management_place", "registered_office")
# Hier ist 0 eine Angabe und bleibt deshalb im Feld stehen.
ZERO_IS_AN_ANSWER = (
    "net_income",
    "corporate_tax_expense",
    "solidarity_surcharge_expense",
    "trade_tax_expense",
    "loss_carryback",
    "corona_aid",
    "contribution_account",
)
# (Feld, Bezeichnung für Fehlermeldungen)
AMOUNT_FIELDS = {
    "net_income": "Jahresergebnis",
    **dict(EXPENSE_ITEMS),
    "investment_deduction": "Investitionsabzugsbetrag dieses Jahres",
    "donation_carryforward": "Festgestellter Spendenvortrag des Vorjahres",
    "revenue_and_wages": "Umsätze, Löhne und Gehälter",
    "loss_carryforward": "Festgestellter Verlustvortrag des Vorjahres",
    "loss_carryback": "Verlustrücktrag",
    "capital_yields_tax_withheld": "Einbehaltene Kapitalertragsteuer",
    "solidarity_surcharge_withheld": "Einbehaltener Solidaritätszuschlag",
    "prepayments": "Vorauszahlungen",
    "corona_aid": "Corona-Hilfen",
    "contribution_account": "Einlagekonto zum Ende des Vorjahres",
    "special_statement": "Sonderausweis zum Ende des Vorjahres",
    "equity_previous_year": "Eigenkapital zum Ende des Vorjahres",
    "nominal_capital_previous_year": "Nennkapital zum Ende des Vorjahres",
}
# Listen des Formulars: Feld → Art. Eingabefelder heißen ``<Liste>-<Feld>``.
LISTS: dict[str, dict[str, str]] = {
    "shareholders": {
        "name": "text",
        "street": "text",
        "postal_city": "text",
        "tax_number": "text",
        "tax_id": "text",
        "share_amount": "amount",
        "share_percent": "percent",
        "held_from": "text",
        "held_until": "text",
        "changed": "flag",
    },
    "shareholder_contracts": {
        "kind": "text",
        "agreed_on": "text",
        "partner": "text",
        "amount": "amount",
    },
    "tax_free_income": {
        "legal_basis": "text",
        "description": "text",
        "income": "amount",
        "expenses": "amount",
    },
    "distributions": {
        "resolved_on": "text",
        "paid_on": "text",
        "amount": "amount",
        "certified_contribution": "amount",
    },
    "contributions": {
        "shareholder": "text",
        "paid_on": "text",
        "kind": "choice",
        "description": "text",
        "amount": "amount",
    },
}
LIST_LABELS = {
    "shareholders": "Anteilseigner",
    "shareholder_contracts": "Verträge mit Anteilseignern",
    "tax_free_income": "Steuerfreie Einnahmen",
    "distributions": "Gewinnausschüttungen",
    "contributions": "Einlagen",
}


def _shown_entry(name: str, entry: Mapping[str, object]) -> dict[str, object]:
    shown = {}
    for key, sort in LISTS[name].items():
        raw = entry.get(key)
        if sort == "amount":
            shown[key] = shown_amount(raw, keep_zero=key in ("amount", "income"))
        elif sort == "percent":
            shown[key] = str(raw or "").replace(".", ",")
        else:
            shown[key] = raw or ""
    return shown


def _form_values(inputs: Mapping[str, object]) -> dict[str, object]:
    """Gespeicherte oder vorgeschlagene Angaben, wie sie in den Eingabefeldern stehen."""
    return {
        **{key: inputs.get(key) or "" for key in TEXT_FIELDS},
        "newly_founded": bool(inputs.get("newly_founded")),
        **{
            key: shown_amount(inputs.get(key), keep_zero=key in ZERO_IS_AN_ANSWER)
            for key in AMOUNT_FIELDS
        },
        "investment_deduction_reversals": {
            year: shown_amount(amount)
            for year, amount in (inputs.get("investment_deduction_reversals") or {}).items()
        },
        **{
            name: [_shown_entry(name, entry) for entry in inputs.get(name) or []]
            for name in LISTS
        },
        "donations": shown_donations(inputs),
        "special_cases": [],
    }


def _submitted_entries(name: str) -> list[dict[str, object]]:
    """Ausgefüllte Zeilen einer Liste; angekreuzt wird über die Zeilennummer."""
    form = request.form
    fields = LISTS[name]
    typed = [key for key, sort in fields.items() if sort != "flag"]
    rows = zip(*(form.getlist(f"{name}-{key}") for key in typed), strict=False)
    entries = []
    for index, row in enumerate(rows):
        entry: dict[str, object] = dict(zip(typed, (raw.strip() for raw in row), strict=True))
        if not any(value for key, value in entry.items() if fields[key] != "choice"):
            continue
        for key, sort in fields.items():
            if sort == "flag":
                entry[key] = str(index) in form.getlist(f"{name}-{key}")
        entries.append(entry)
    return entries


def _submitted_values() -> dict[str, object]:
    """Eingaben unverändert, damit bei einem Fehler nichts verloren geht."""
    form = request.form
    prefix = "reversal-"
    return {
        **{key: (form.get(key) or "").strip() for key in (*TEXT_FIELDS, *AMOUNT_FIELDS)},
        "newly_founded": form.get("newly_founded") == "1",
        "investment_deduction_reversals": {
            key.removeprefix(prefix): raw.strip()
            for key, raw in form.items()
            if key.startswith(prefix) and raw.strip()
        },
        **{name: _submitted_entries(name) for name in LISTS},
        "donations": submitted_donations(),
        "special_cases": form.getlist("special_case"),
    }


def _service_entry(name: str, entry: Mapping[str, object]) -> dict[str, object]:
    values = dict(entry)
    for key, sort in LISTS[name].items():
        if sort == "amount":
            values[key] = service_amount(str(entry[key]), LIST_LABELS[name])
        elif sort == "percent":
            values[key] = str(entry[key]).replace("%", "").strip().replace(",", ".")
    return values


def _service_values(values: Mapping[str, object]) -> dict[str, object]:
    return {
        **values,
        **{key: service_amount(str(values[key]), label) for key, label in AMOUNT_FIELDS.items()},
        "investment_deduction_reversals": {
            year: service_amount(raw, f"Investitionsabzugsbetrag aus {year}")
            for year, raw in values["investment_deduction_reversals"].items()
        },
        **{name: [_service_entry(name, entry) for entry in values[name]] for name in LISTS},
        "donations": service_donations(values),
    }


@main_bp.route("/ertragsteuern/koerperschaftsteuererklaerung", methods=["GET", "POST"])
def corporate_tax_declaration_page():
    return declaration_page(
        kind=KIND,
        endpoint="main.corporate_tax_declaration_page",
        template="koerperschaftsteuererklaerung.html",
        proposal_for=corporate_tax_declaration_proposal,
        compute=compute_corporate_tax_declaration,
        save=save_corporate_tax_declaration,
        form_values=_form_values,
        submitted_values=_submitted_values,
        service_values=_service_values,
        context=lambda proposal: {"max_place_length": MAX_PLACE_LENGTH},
    )


@main_bp.get(
    "/ertragsteuern/koerperschaftsteuererklaerung/<int:income_tax_return_id>/elster-senden"
)
def corporate_tax_elster_send_page(income_tax_return_id: int):
    """Prüft die festgehaltene Erklärung mit ERiC (lokal, ohne Senden) und bietet das Senden an."""
    with get_session_factory()() as session:
        item = scoped_declaration(session, income_tax_return_id, KIND)
        if redirection := notices_redirect(session, item.company_id):
            return redirection
        result = preflight_corporate_tax_return(
            session=session,
            income_tax_return_id=item.id,
            environment=instance_environment(),
            transport="eric",
            requested_by=changed_by(),
            config=current_app.config,
        )
        return render_send_page(
            session,
            "elster_senden_kst.html",
            record=item,
            result=result,
            display_name=KST_DISPLAY_NAME,
            procedure=ELSTER_PROCEDURE_KST,
            send_url=url_for("main.corporate_tax_elster_send_page", income_tax_return_id=item.id),
            back_url=url_for(
                "main.corporate_tax_declaration_page",
                company_id=item.company_id,
                fiscal_year_id=item.fiscal_year_id,
                year=item.date_to.year,
            ),
            back_label="Zurück zu den Angaben",
            tables=kst_form_tables(item, item.company),
            deviations=corporate_tax_deviations(session, item),
            calculation=item.calculation,
        )


@main_bp.post(
    "/ertragsteuern/koerperschaftsteuererklaerung/<int:income_tax_return_id>/elster-senden"
)
def corporate_tax_elster_send_action(income_tax_return_id: int):
    page = redirect(
        url_for("main.corporate_tax_elster_send_page", income_tax_return_id=income_tax_return_id)
    )
    with get_session_factory()() as session:
        item = scoped_declaration(session, income_tax_return_id, KIND)
        return handle_send(
            page,
            company_id=item.company_id,
            submit=lambda environment: submit_corporate_tax_return(
                session=session,
                income_tax_return_id=item.id,
                environment=environment,
                transport="eric",
                changed_by=changed_by(),
                config=current_app.config,
            ),
        )
