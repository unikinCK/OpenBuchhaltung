"""Seiten „Fristen“ (Steueranmeldungen, Einspruchsfristen) und „Liquidität“ (Vorschau je Woche)."""

from __future__ import annotations

from flask import current_app, render_template, request

from app.auth import WRITE_ROLES, current_user
from app.services.elster import elster_readiness
from app.services.elster_postbox_deadlines import NOTE as NOTICE_NOTE
from app.services.elster_postbox_deadlines import STATUS_LABELS as NOTICE_STATUS_LABELS
from app.services.elster_postbox_deadlines import recent_notice_deadlines
from app.services.liquidity import DEFAULT_WEEKS, MAX_WEEKS, liquidity_forecast
from app.services.tax_deadlines import (
    KIND_VAT,
    KIND_WAGE_TAX,
    KIND_ZM,
    STATUS_FILED,
    STATUS_LABELS,
    tax_deadlines,
)
from app.web.blueprint import main_bp
from app.web.helpers import company_context, get_session_factory
from domain.models import Company

_PAGES = {
    KIND_VAT: "main.vat_returns_page",
    KIND_ZM: "main.vat_returns_page",
    KIND_WAGE_TAX: "main.payroll_page",
}


@main_bp.get("/fristen")
def tax_deadlines_page():
    with get_session_factory()() as session:
        companies, company_id = company_context(session)
        company = session.get(Company, company_id) if company_id else None
        result = tax_deadlines(session, company) if company else None
        deadlines = result["deadlines"] if result else []
        user = current_user()
        notices = (
            recent_notice_deadlines(
                session,
                company.id,
                environment=str(elster_readiness(current_app.config)["environment"]),
            )
            if company
            else []
        )
        return render_template(
            "fristen.html",
            companies=companies,
            selected_company_id=company_id,
            company=company,
            pending=[item for item in deadlines if item.status != STATUS_FILED],
            filed=[item for item in reversed(deadlines) if item.status == STATUS_FILED],
            notes=result["notes"] if result else [],
            notices_running=[item for item in notices if item.running],
            notices_done=[item for item in reversed(notices) if not item.running],
            notice_note=NOTICE_NOTE,
            notice_status_labels=NOTICE_STATUS_LABELS,
            can_write=user is None or user["role"] in WRITE_ROLES,
            status_labels=STATUS_LABELS,
            pages=_PAGES,
        )


@main_bp.get("/liquiditaet")
def liquidity_page():
    weeks = request.args.get("weeks", default=DEFAULT_WEEKS, type=int)
    weeks = max(1, min(weeks, MAX_WEEKS))
    with get_session_factory()() as session:
        companies, company_id = company_context(session)
        company = session.get(Company, company_id) if company_id else None
        return render_template(
            "liquiditaet.html",
            companies=companies,
            selected_company_id=company_id,
            forecast=liquidity_forecast(session, company, weeks=weeks) if company else None,
            weeks=weeks,
        )
