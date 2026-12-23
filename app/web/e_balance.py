"""E-Bilanz: Konten zuordnen, Angaben prüfen, festhalten, mit ERiC prüfen und senden."""

from __future__ import annotations

from collections.abc import Mapping
from datetime import date

from flask import abort, current_app, flash, redirect, render_template, request, url_for
from sqlalchemy import select

from app.services.ebilanz import (
    ASSET_FIELD_LABELS,
    KIND,
    SPECIAL_CASES,
    EBalanceBlocked,
    asset_schedule_table,
    compute_e_balance_sheet,
    e_balance_positions,
    list_e_balance_sheets,
    position_label,
    propose_e_balance_sheet,
    save_e_balance_sheet,
    set_account_position,
    statement_tables,
)
from app.services.ebilanz_taxonomy import FIXED_ASSETS, TAXONOMIES, is_part_of, taxonomy_for
from app.services.elster import (
    EBILANZ_CORRECTION_NOTE,
    EBILANZ_DISPLAY_NAME,
    ELSTER_PROCEDURE_EBILANZ,
    elster_readiness,
    preflight_e_balance_sheet,
    submit_e_balance_sheet,
)
from app.services.income_taxes import IncomeTaxError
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
    require_company_access,
)
from app.web.tax_declarations import service_amount, shown_amount
from domain.models import EBalanceSheet, FiscalYear

AMOUNT_FIELDS = {
    "previous_equity": "Eigenkapital am Ende des Vorjahres",
    "distributions": "Ausschüttungen",
    "contributions": "Einlagen",
}
BASIS_FIELDS = ("legal_form", "chart")


def _form_values(inputs: Mapping[str, object]) -> dict[str, object]:
    """Vorgeschlagene Angaben, wie sie in den Eingabefeldern stehen."""
    return {
        **{key: inputs.get(key) or "" for key in BASIS_FIELDS},
        "founded": bool(inputs.get("founded")),
        **{key: shown_amount(inputs.get(key), keep_zero=True) for key in AMOUNT_FIELDS},
        "asset_schedule": [
            {
                "position": item["position"],
                **{key: shown_amount(item.get(key)) for key in ASSET_FIELD_LABELS},
            }
            for item in inputs.get("asset_schedule") or []
        ],
        "special_cases": [],
    }


def _submitted_values() -> dict[str, object]:
    """Eingaben unverändert, damit bei einem Fehler nichts verloren geht."""
    form = request.form
    columns = [form.getlist(f"asset-{key}") for key in ASSET_FIELD_LABELS]
    schedule = [
        {
            "position": position,
            **dict(zip(ASSET_FIELD_LABELS, (raw.strip() for raw in amounts), strict=True)),
        }
        for position, *amounts in zip(form.getlist("asset-position"), *columns, strict=False)
    ]
    return {
        **{key: (form.get(key) or "").strip() for key in (*BASIS_FIELDS, *AMOUNT_FIELDS)},
        "founded": form.get("founded") == "1",
        # Ohne Position ist die Zeile leer oder soll entfallen.
        "asset_schedule": [item for item in schedule if item["position"]],
        "special_cases": form.getlist("special_case"),
    }


def _service_values(values: Mapping[str, object]) -> dict[str, object]:
    return {
        **values,
        **{key: service_amount(str(values[key]), label) for key, label in AMOUNT_FIELDS.items()},
        "asset_schedule": [
            {
                "position": item["position"],
                **{
                    key: service_amount(item[key], f"Anlagenspiegel, {label}") or "0"
                    for key, label in ASSET_FIELD_LABELS.items()
                },
            }
            for item in values["asset_schedule"]
        ],
    }


def _page_url(company_id: int, fiscal_year_id: int | None, **more: object) -> str:
    return url_for(
        "main.e_balance_page", company_id=company_id, fiscal_year_id=fiscal_year_id, **more
    )


def _problems(exc: IncomeTaxError) -> list[str]:
    return exc.problems if isinstance(exc, EBalanceBlocked) else [str(exc)]


@main_bp.route("/e-bilanz", methods=["GET", "POST"])
def e_balance_page():
    """Vorschlag aus der Buchhaltung; ``action=save`` hält fest, sonst wird nur gerechnet."""
    source = request.form if request.method == "POST" else request.args
    with get_session_factory()() as session:
        companies, company_id = company_context(session)
        fiscal_years = []
        if company_id:
            require_company_access(session, company_id)
            fiscal_years = [
                item
                for item in session.scalars(
                    select(FiscalYear)
                    .where(FiscalYear.company_id == company_id)
                    .order_by(FiscalYear.start_date.desc())
                )
                if taxonomy_for(item.start_date) is not None
            ]
        fiscal_year_id = source.get("fiscal_year_id", type=int)
        if fiscal_year_id not in {item.id for item in fiscal_years}:
            # Zu erstellen ist die E-Bilanz des zuletzt beendeten Jahres, nicht des laufenden.
            ended = [item for item in fiscal_years if item.end_date < date.today()]
            fiscal_year_id = next((item.id for item in ended or fiscal_years), None)
        context = {
            "companies": companies,
            "selected_company_id": company_id,
            "fiscal_years": fiscal_years,
            "fiscal_year_id": fiscal_year_id,
            "supported_years": [item.fiscal_year_start for item in TAXONOMIES],
        }
        if fiscal_year_id is None:
            return render_template("ebilanz.html", proposal=None, **context)

        scope = {"company_id": company_id, "fiscal_year_id": fiscal_year_id}
        problems: list[str] = []
        try:
            proposal = propose_e_balance_sheet(
                session=session,
                chart=source.get("chart") or None,
                legal_form=source.get("legal_form") or None,
                # Mit „basis“ hat der Benutzer die Grundlagen selbst gewählt.
                founded=source.get("founded") == "1" if source.get("basis") else None,
                from_books=source.get("from_books") == "1",
                **scope,
            )
        except IncomeTaxError as exc:
            return render_template("ebilanz.html", proposal=None, error=str(exc), **context)
        preview = None
        values = _form_values(proposal["inputs"])
        if request.method == "POST":
            values = _submitted_values()
            try:
                if request.form.get("action") == "save":
                    item = save_e_balance_sheet(
                        session=session,
                        values=_service_values(values),
                        confirmed=request.form.get("confirmed") == "1",
                        changed_by=changed_by(),
                        **scope,
                    )
                    flash(
                        f"{KIND.name} {item.period_label} festgehalten (Fassung {item.version}). "
                        "Gesendet ist noch nichts.",
                        "success",
                    )
                    return redirect(_page_url(**scope))
                preview = compute_e_balance_sheet(
                    session=session, values=_service_values(values), **scope
                )
            except IncomeTaxError as exc:
                session.rollback()
                problems = _problems(exc)

        version = proposal["taxonomy"]
        positions = e_balance_positions(version)
        shown = preview or proposal
        return render_template(
            "ebilanz.html",
            proposal=proposal,
            values=values,
            # Nach einer Eingabe zählen nur deren Fehler, vorher die des Vorschlags.
            problems=problems if request.method == "POST" else proposal["problems"],
            notes=shown["notes"],
            checked=preview is not None,
            tables=statement_tables(version, shown["values"]),
            reconciliation=shown["reconciliation"],
            positions=positions,
            asset_positions=[
                item for item in positions if is_part_of(item["position"], FIXED_ASSETS)
            ],
            asset_field_labels=ASSET_FIELD_LABELS,
            special_cases=SPECIAL_CASES,
            selected_account_id=request.args.get("account_id", type=int),
            versions=list_e_balance_sheets(session, company_id, fiscal_year_id),
            eric_available=elster_readiness(current_app.config)["eric_validation_available"],
            **context,
        )


@main_bp.post("/e-bilanz/konto-zuordnen")
def e_balance_account_position_action():
    form = request.form
    company_id = form.get("company_id", type=int)
    account_id = form.get("account_id", type=int)
    if not company_id or not account_id:
        flash("Bitte ein Konto auswählen.", "error")
        return redirect(url_for("main.e_balance_page", company_id=company_id))
    with get_session_factory()() as session:
        require_company_access(session, company_id)
        position = (form.get("position") or "").strip() or None
        try:
            set_account_position(
                session=session,
                company_id=company_id,
                account_id=account_id,
                position=position,
                side=form.get("side") or None,
                changed_by=changed_by(),
            )
        except IncomeTaxError as exc:
            session.rollback()
            flash(str(exc), "error")
        else:
            flash(
                "Zuordnung gespeichert." if position else "Es gilt wieder der Vorschlag.",
                "success",
            )
    return redirect(
        _page_url(
            company_id,
            form.get("fiscal_year_id", type=int),
            chart=form.get("chart") or None,
            legal_form=form.get("legal_form") or None,
            founded="1" if form.get("founded") == "1" else None,
            basis="1",
            _anchor="konten",
        )
    )


def _scoped_sheet(session, e_balance_sheet_id: int) -> EBalanceSheet:
    item = session.get(EBalanceSheet, e_balance_sheet_id)
    if item is None:
        abort(404)
    require_company_access(session, item.company_id)
    return item


@main_bp.get("/e-bilanz/<int:e_balance_sheet_id>/elster-senden")
def e_balance_elster_send_page(e_balance_sheet_id: int):
    """Prüft die festgehaltene E-Bilanz mit ERiC (lokal, ohne Senden) und bietet das Senden an."""
    with get_session_factory()() as session:
        item = _scoped_sheet(session, e_balance_sheet_id)
        if redirection := notices_redirect(session, item.company_id):
            return redirection
        result = preflight_e_balance_sheet(
            session=session,
            e_balance_sheet_id=item.id,
            environment=instance_environment(),
            transport="eric",
            requested_by=changed_by(),
            config=current_app.config,
        )
        calculation = item.calculation
        version = calculation["taxonomy"]
        return render_send_page(
            session,
            "elster_senden_ebilanz.html",
            record=item,
            result=result,
            display_name=EBILANZ_DISPLAY_NAME,
            procedure=ELSTER_PROCEDURE_EBILANZ,
            send_url=url_for("main.e_balance_elster_send_page", e_balance_sheet_id=item.id),
            back_url=_page_url(item.company_id, item.fiscal_year_id),
            back_label="Zurück zur E-Bilanz",
            correction_note=EBILANZ_CORRECTION_NOTE,
            calculation=calculation,
            tables=statement_tables(version, calculation["values"]),
            accounts=[
                {**row, "label": position_label(version, row["position"])}
                for row in calculation["accounts"]
            ],
            asset_rows=asset_schedule_table(version, calculation["inputs"]["asset_schedule"]),
            reconciliation=calculation["reconciliation"],
        )


@main_bp.post("/e-bilanz/<int:e_balance_sheet_id>/elster-senden")
def e_balance_elster_send_action(e_balance_sheet_id: int):
    page = redirect(
        url_for("main.e_balance_elster_send_page", e_balance_sheet_id=e_balance_sheet_id)
    )
    with get_session_factory()() as session:
        item = _scoped_sheet(session, e_balance_sheet_id)
        return handle_send(
            page,
            company_id=item.company_id,
            submit=lambda environment: submit_e_balance_sheet(
                session=session,
                e_balance_sheet_id=item.id,
                environment=environment,
                transport="eric",
                changed_by=changed_by(),
                config=current_app.config,
            ),
        )
