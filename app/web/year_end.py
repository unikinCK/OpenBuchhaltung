"""Jahresabschluss: Checkliste, Steuerbuch festschreiben und wieder öffnen (ADR-016)."""

from __future__ import annotations

from collections.abc import Callable

from flask import abort, current_app, flash, redirect, render_template, request, url_for

from app.auth import ROLE_ADMIN, current_user
from app.services.tax_ledger import TaxLedgerNotFound
from app.services.tax_ledger_closing import (
    close_tax_ledger_year,
    closing_status,
    reopen_tax_ledger_year,
)
from app.services.tax_ledger_rules import TaxLedgerError
from app.services.year_end_checklist import year_end_checklist
from app.web.blueprint import main_bp
from app.web.helpers import (
    changed_by,
    company_context,
    get_session_factory,
    require_company_access,
)
from app.web.tax_ledger import company_fiscal_years, pick_fiscal_year


def _is_admin() -> bool:
    user = current_user()
    return bool(user and user["role"] == ROLE_ADMIN)


def _links(company_id: int, fiscal_year_id: int) -> dict[str, list[tuple[str, str]]]:
    """Wohin es bei jedem Schritt geht."""
    year = {"company_id": company_id, "fiscal_year_id": fiscal_year_id}
    pages = {
        "bookings": (
            ("main.journal_page", "Buchungen", {}),
            ("main.bank_page", "Bank", {}),
            ("main.fixed_assets_page", "Anlagen", {}),
        ),
        "tax_values": (
            ("main.tax_ledger_page", "Steuerbilanz", year),
            ("main.asset_tax_register_page", "Verzeichnis der Anlagegüter", year),
        ),
        "tax_calculation": (("main.income_taxes_page", "Ertragsteuern", {}),),
        "tax_provision": (("main.journal_page", "Buchungen", {}),),
        "commercial_close": (
            ("main.reports_page", "Berichte", {}),
            ("main.periods_page", "Perioden", {}),
        ),
        "tax_ledger_close": (),
        "filings": (
            ("main.e_balance_page", "E-Bilanz", year),
            ("main.income_taxes_page", "Ertragsteuern", {}),
        ),
        "disclosure": (("main.reports_page", "Berichte", {}),),
    }
    return {
        key: [
            (url_for(endpoint, **{"company_id": company_id, **values}), label)
            for endpoint, label, values in items
        ]
        for key, items in pages.items()
    }


@main_bp.get("/jahresabschluss")
def year_end_page():
    with get_session_factory()() as session:
        companies, company_id = company_context(session)
        context = {"companies": companies, "selected_company_id": company_id}
        fiscal_years = []
        if company_id:
            require_company_access(session, company_id)
            fiscal_years = company_fiscal_years(session, company_id)
        if not fiscal_years:
            return render_template("jahresabschluss.html", checklist=None, **context)
        fiscal_year_id = pick_fiscal_year(
            fiscal_years, request.args.get("fiscal_year_id", type=int)
        )
        return render_template(
            "jahresabschluss.html",
            checklist=year_end_checklist(session, company_id, fiscal_year_id),
            closing=closing_status(session, company_id, fiscal_year_id),
            links=_links(company_id, fiscal_year_id),
            fiscal_years=fiscal_years,
            fiscal_year_id=fiscal_year_id,
            is_admin=_is_admin(),
            **context,
        )


def _closing_action(action: Callable, done: str, **options: object):
    company_id = request.form.get("company_id", type=int)
    fiscal_year_id = request.form.get("fiscal_year_id", type=int)
    if not company_id or not fiscal_year_id:
        abort(400)
    target = url_for(
        "main.year_end_page",
        company_id=company_id,
        fiscal_year_id=fiscal_year_id,
        _anchor="steuerbuch",
    )
    if not _is_admin():
        flash("Das Steuerbuch festschreiben oder öffnen darf nur ein Administrator.", "error")
        return redirect(target)
    with get_session_factory()() as session:
        require_company_access(session, company_id)
        try:
            status = action(
                session=session,
                company_id=company_id,
                fiscal_year_id=fiscal_year_id,
                changed_by=changed_by(),
                confirmed=request.form.get("confirmed") == "1",
                checksum=request.form.get("checksum"),
                **options,
            )
        except TaxLedgerNotFound:
            abort(404)
        except TaxLedgerError as exc:
            session.rollback()
            flash(str(exc), "error")
        else:
            flash(f"Das Steuerbuch {status['period_label']} ist {done}.", "success")
    return redirect(target)


@main_bp.post("/jahresabschluss/steuerbuch/festschreiben")
def close_tax_ledger_year_action():
    return _closing_action(
        close_tax_ledger_year,
        "festgeschrieben",
        upload_dir=current_app.config["DOCUMENT_UPLOAD_DIR"],
    )


@main_bp.post("/jahresabschluss/steuerbuch/oeffnen")
def reopen_tax_ledger_year_action():
    return _closing_action(
        reopen_tax_ledger_year, "wieder geöffnet", reason=request.form.get("reason")
    )
