"""Lohnsteuer-Anmeldung: mit ERiC prüfen und über ELSTER senden (Festhalten: ``payroll``)."""

from __future__ import annotations

from flask import abort, current_app, redirect, url_for

from app.services.elster import (
    ELSTER_PROCEDURE_LSTA,
    LSTA_CORRECTION_NOTE,
    LSTA_DISPLAY_NAME,
    preflight_wage_tax_return,
    submit_wage_tax_return,
)
from app.services.wage_tax_returns import compute_wage_tax_return, wage_tax_period_filed
from app.web.blueprint import main_bp
from app.web.elster_sending import (
    handle_send,
    instance_environment,
    notices_redirect,
    render_send_page,
)
from app.web.helpers import changed_by, get_session_factory, require_company_access
from domain.models import WageTaxReturn


def _scoped_wage_tax_return(session, wage_tax_return_id: int) -> WageTaxReturn:
    item = session.get(WageTaxReturn, wage_tax_return_id)
    if item is None:
        abort(404)
    require_company_access(session, item.company_id)
    return item


@main_bp.get("/lohn/lohnsteuer-anmeldung/<int:wage_tax_return_id>/elster-senden")
def wage_tax_elster_send_page(wage_tax_return_id: int):
    """Prüft die festgehaltene Anmeldung mit ERiC (lokal, ohne Senden) und bietet das Senden an."""
    with get_session_factory()() as session:
        item = _scoped_wage_tax_return(session, wage_tax_return_id)
        if redirection := notices_redirect(session, item.company_id):
            return redirection
        result = preflight_wage_tax_return(
            session=session,
            wage_tax_return_id=item.id,
            environment=instance_environment(),
            transport="eric",
            requested_by=changed_by(),
            config=current_app.config,
        )
        current = compute_wage_tax_return(
            session=session, company_id=item.company_id, period_label=item.period_label
        )
        return render_send_page(
            session,
            "elster_senden_lsta.html",
            record=item,
            result=result,
            display_name=LSTA_DISPLAY_NAME,
            procedure=ELSTER_PROCEDURE_LSTA,
            send_url=url_for("main.wage_tax_elster_send_page", wage_tax_return_id=item.id),
            back_url=url_for(
                "main.payroll_page",
                company_id=item.company_id,
                lsta_period=item.period_label,
                _anchor="lohnsteuer-anmeldung",
            ),
            back_label="Zurück zum Lohn",
            correction_note=LSTA_CORRECTION_NOTE,
            original_filed=wage_tax_period_filed(session, item.company_id, item.period_label),
            notes=current.warnings,
        )


@main_bp.post("/lohn/lohnsteuer-anmeldung/<int:wage_tax_return_id>/elster-senden")
def wage_tax_elster_send_action(wage_tax_return_id: int):
    page = redirect(
        url_for("main.wage_tax_elster_send_page", wage_tax_return_id=wage_tax_return_id)
    )
    with get_session_factory()() as session:
        item = _scoped_wage_tax_return(session, wage_tax_return_id)
        return handle_send(
            page,
            company_id=item.company_id,
            submit=lambda environment: submit_wage_tax_return(
                session=session,
                wage_tax_return_id=item.id,
                environment=environment,
                transport="eric",
                changed_by=changed_by(),
                config=current_app.config,
            ),
        )
