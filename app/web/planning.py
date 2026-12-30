"""Seiten „Fristen“ (Steueranmeldungen) und „Liquidität“ (Vorschau je Woche)."""

from __future__ import annotations

from flask import render_template, request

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
        return render_template(
            "fristen.html",
            companies=companies,
            selected_company_id=company_id,
            company=company,
            pending=[item for item in deadlines if item.status != STATUS_FILED],
            filed=[item for item in reversed(deadlines) if item.status == STATUS_FILED],
            notes=result["notes"] if result else [],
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
