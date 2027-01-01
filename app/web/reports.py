"""Berichte: SuSa, GuV, Bilanz, CSV- und DATEV-Download."""

from __future__ import annotations

import csv
from datetime import date
from io import StringIO

from flask import flash, make_response, redirect, render_template, request, url_for

from app.services.account_chart_check import detect_company_chart
from app.services.datev_export import (
    DatevExportError,
    DatevFiscalYear,
    datev_fiscal_years,
    resolve_datev_export_period,
)
from app.services.report_periods import ReportPeriod, report_periods
from app.services.report_structure import (
    COMMERCIAL,
    TAX,
    ReportStructureError,
    parse_basis,
    structured_balance_sheet,
    structured_income_statement,
)
from app.services.reports import trial_balance_for_company
from app.web.blueprint import main_bp
from app.web.helpers import (
    company_context,
    filter_url_args,
    get_session_factory,
    require_company_access,
    search_args,
)
from domain.models import Company


def _include_closing_entries() -> bool:
    """Schalter „inkl. Abschlussbuchungen“ (Checkbox bzw. Query-Parameter)."""
    raw = (request.args.get("include_closing_entries") or "").strip().lower()
    return raw in {"1", "true", "on", "yes", "ja"}


REPORT_TABS = (
    ("bilanz", "Bilanz"),
    ("guv", "GuV"),
    ("susa", "Summen und Salden"),
    ("exporte", "Exporte"),
)


def _basis() -> str:
    """Handels- oder Steuerbilanz; Unbekanntes zeigt die Handelsbilanz."""
    try:
        return parse_basis(request.args.get("basis"))
    except ReportStructureError:
        return COMMERCIAL


def _active_tab() -> str:
    tab = (request.args.get("tab") or "").strip().lower()
    return tab if tab in dict(REPORT_TABS) else REPORT_TABS[0][0]


def _statements(session, company_id: int, basis: str, **period) -> tuple[dict, dict]:
    balance_period = {key: value for key, value in period.items() if key != "date_from"}
    return (
        structured_balance_sheet(
            session=session, company_id=company_id, basis=basis, **balance_period
        ),
        structured_income_statement(
            session=session, company_id=company_id, basis=basis, **period
        ),
    )


def _datev_selection(
    fiscal_years: list[DatevFiscalYear], date_from: date | None, date_to: date | None
) -> dict[str, object]:
    """Vorauswahl des DATEV-Exports auf der Berichte-Seite.

    Die zuletzt abgeschickte Auswahl (nach einem Fehler), sonst das
    Wirtschaftsjahr des Auswertungszeitraums, sonst das jüngste mit Buchungen.
    """
    by_id = {fiscal_year.id: fiscal_year for fiscal_year in fiscal_years}
    selected = by_id.get(request.args.get("datev_fiscal_year_id", type=int))
    anchor = date_to or date_from
    if selected is None and anchor:
        selected = next(
            (year for year in fiscal_years if year.start_date <= anchor <= year.end_date), None
        )
    if selected is None:
        selected = next((year for year in fiscal_years if year.entry_count), None)
    if selected is None and fiscal_years:
        selected = fiscal_years[0]
    return {
        "fiscal_year_id": selected.id if selected else None,
        "date_from": (request.args.get("datev_date_from") or "").strip(),
        "date_to": (request.args.get("datev_date_to") or "").strip(),
    }


@main_bp.get("/berichte")
def reports_page():
    _, date_from, date_to = search_args()
    include_closing_entries = _include_closing_entries()
    session_factory = get_session_factory()
    with session_factory() as session:
        companies, selected_company_id = company_context(session)

        trial_balance = []
        income_statement = balance_sheet = None
        basis = _basis()
        basis_error = None
        datev_chart = None
        datev_years: list[DatevFiscalYear] = []
        periods: list[ReportPeriod] = []
        if selected_company_id:
            periods = report_periods(
                session=session,
                company=session.get(Company, selected_company_id),
                today=date.today(),
            )
            # Schnellauswahl geht vor: Die Datumsfelder desselben Formulars kommen immer mit.
            wanted = request.args.get("zeitraum")
            for item in periods:
                if item.key == wanted:
                    date_from, date_to = item.date_from, item.date_to
            trial_balance = trial_balance_for_company(
                session=session,
                company_id=selected_company_id,
                date_from=date_from,
                date_to=date_to,
                include_closing_entries=include_closing_entries,
            )
            period = {
                "date_from": date_from,
                "date_to": date_to,
                "include_closing_entries": include_closing_entries,
            }
            try:
                balance_sheet, income_statement = _statements(
                    session, selected_company_id, basis, **period
                )
            except ReportStructureError as exc:
                # Die Steuerbilanz lässt sich nicht bilden: Grund nennen, Handelsbilanz zeigen.
                basis_error = str(exc)
                basis = COMMERCIAL
                balance_sheet, income_statement = _statements(
                    session, selected_company_id, basis, **period
                )
            # Kontenrahmen, nach dem der DATEV-Export Automatikkonten setzt.
            datev_chart = detect_company_chart(session=session, company_id=selected_company_id)
            datev_years = datev_fiscal_years(session=session, company_id=selected_company_id)

    return render_template(
        "berichte.html",
        companies=companies,
        selected_company_id=selected_company_id,
        trial_balance=trial_balance,
        income_statement=income_statement,
        balance_sheet=balance_sheet,
        datev_chart=datev_chart,
        datev_fiscal_years=datev_years,
        datev_selection=_datev_selection(datev_years, date_from, date_to),
        basis=basis,
        basis_error=basis_error,
        is_tax=basis == TAX,
        report_tabs=REPORT_TABS,
        active_tab=_active_tab(),
        report_periods=periods,
        date_from=date_from,
        date_to=date_to,
        include_closing_entries=include_closing_entries,
        report_args=filter_url_args(
            None,
            date_from,
            date_to,
            include_closing_entries="1" if include_closing_entries else None,
        ),
    )


@main_bp.get("/reports/trial-balance.csv")
def download_trial_balance_csv():
    company_id = request.args.get("company_id", type=int)
    if not company_id:
        flash("Gesellschaft für Export fehlt.", "error")
        return redirect(url_for("main.reports_page"))
    _, date_from, date_to = search_args()
    include_closing_entries = _include_closing_entries()

    session_factory = get_session_factory()
    with session_factory() as session:
        require_company_access(session, company_id)
        rows = trial_balance_for_company(
            session=session,
            company_id=company_id,
            date_from=date_from,
            date_to=date_to,
            include_closing_entries=include_closing_entries,
        )

    output = StringIO()
    writer = csv.writer(output)
    writer.writerow(["Konto", "Name", "Soll", "Haben", "Saldo"])
    for row in rows:
        writer.writerow(
            [
                row["code"],
                row["name"],
                f"{row['debit_total']:.2f}",
                f"{row['credit_total']:.2f}",
                f"{row['balance']:.2f}",
            ]
        )

    csv_content = output.getvalue()
    response = make_response(csv_content)
    response.headers["Content-Type"] = "text/csv; charset=utf-8"
    response.headers["Content-Disposition"] = (
        f"attachment; filename=susa-{company_id}-{date.today().isoformat()}.csv"
    )
    return response


@main_bp.get("/reports/datev.csv")
def download_datev_csv():
    """DATEV-Export der Berichte-Seite: Auswahl prüfen, dann Download über die API.

    Fehler (Zeitraum außerhalb des Wirtschaftsjahres) erscheinen als Hinweis auf
    der Berichte-Seite statt als JSON-Antwort der API.
    """
    company_id = request.args.get("company_id", type=int)
    if not company_id:
        flash("Gesellschaft für Export fehlt.", "error")
        return redirect(url_for("main.reports_page"))
    fiscal_year_id = request.args.get("fiscal_year_id", type=int)
    _, date_from, date_to = search_args()

    session_factory = get_session_factory()
    with session_factory() as session:
        require_company_access(session, company_id)
        try:
            period = resolve_datev_export_period(
                session=session,
                company_id=company_id,
                fiscal_year_id=fiscal_year_id,
                date_from=date_from,
                date_to=date_to,
            )
        except DatevExportError as exc:
            flash(f"DATEV-Export: {exc}", "error")
            return redirect(
                url_for(
                    "main.reports_page",
                    company_id=company_id,
                    **filter_url_args(
                        None,
                        None,
                        None,
                        datev_fiscal_year_id=fiscal_year_id,
                        datev_date_from=date_from.isoformat() if date_from else None,
                        datev_date_to=date_to.isoformat() if date_to else None,
                        tab="exporte",
                    ),
                )
            )

    return redirect(
        url_for(
            "api.export_datev_csv",
            company_id=company_id,
            **filter_url_args(
                None,
                date_from,
                date_to,
                fiscal_year_id=period.fiscal_year_id,
                # Personenkonten sind Standard; der Haken lässt die Zeilen auf den Sammelkonten.
                personal_accounts="0" if request.args.get("collective_accounts") else None,
            ),
        )
    )
