"""Steuerkonto beim Finanzamt abfragen und der Buchhaltung gegenüberstellen."""

from __future__ import annotations

from datetime import date

from flask import current_app, flash, redirect, render_template, request, url_for

from app.auth import WRITE_ROLES, current_user
from app.services.elster import ElsterError, ElsterNoticeRequiredError, elster_readiness
from app.services.elster_certificates import (
    get_company_elster_certificate,
    serialize_company_elster_certificate,
)
from app.services.elster_notices import eric_notice_missing
from app.services.elster_tax_account import (
    DUE_SOON_DAYS,
    MAX_YEARS,
    error_help,
    fetch_tax_account,
    latest_answered_query,
    list_tax_account_queries,
    tax_account_comparison,
    tax_account_overview,
)
from app.services.elster_tax_account_xml import TAX_TYPES
from app.web.blueprint import main_bp
from app.web.helpers import (
    changed_by,
    company_context,
    get_session_factory,
    require_company_access,
)


@main_bp.get("/steuerkonto")
def elster_tax_account_page():
    today = date.today()
    with get_session_factory()() as session:
        companies, company_id = company_context(session)
        company = require_company_access(session, company_id) if company_id else None
        certificate = (
            serialize_company_elster_certificate(
                get_company_elster_certificate(session, company_id), company_id=company_id
            )
            if company_id
            else None
        )
        readiness = elster_readiness(current_app.config, certificate)
        queries, account, overview, comparison = [], None, None, None
        if company:
            scope = {"company_id": company.id, "environment": readiness["environment"]}
            queries = list_tax_account_queries(session, **scope)
            account = latest_answered_query(session, **scope)
        if account:
            overview = tax_account_overview(account, today=today)
            comparison = tax_account_comparison(session, account, overview)
        rejected = queries[0] if queries and queries[0].status == "rejected" else None
        user = current_user()
        return render_template(
            "elster_steuerkonto.html",
            companies=companies,
            selected_company_id=company_id,
            company=company,
            readiness=readiness,
            notice_missing=eric_notice_missing(session, changed_by(), current_app.config),
            can_write=user is None or user["role"] in WRITE_ROLES,
            queries=queries,
            account=account,
            overview=overview,
            comparison=comparison,
            rejected=rejected,
            rejected_help=error_help(rejected) if rejected else None,
            years=range(today.year, today.year - MAX_YEARS, -1),
            default_year=today.year - 1,
            due_soon_days=DUE_SOON_DAYS,
            tax_types=TAX_TYPES,
        )


@main_bp.post("/steuerkonto/abrufen")
def elster_tax_account_fetch_action():
    company_id = request.form.get("company_id", type=int)
    page = redirect(url_for("main.elster_tax_account_page", company_id=company_id))
    with get_session_factory()() as session:
        require_company_access(session, company_id)
        try:
            query = fetch_tax_account(
                session=session,
                company_id=company_id,
                changed_by=changed_by(),
                config=current_app.config,
                year_from=request.form.get("year_from", type=int),
            )
        except ElsterNoticeRequiredError as exc:
            flash(str(exc), "warning")
            return redirect(url_for("main.elster_notices_page", company_id=company_id))
        except ElsterError as exc:
            flash(f"Abruf nicht möglich: {exc}", "error")
        else:
            # Den Grund einer Ablehnung zeigt die Seite mit dem Weg zur Lösung.
            if query.status == "answered":
                flash("Das Steuerkonto ist abgerufen.", "success")
    return page
