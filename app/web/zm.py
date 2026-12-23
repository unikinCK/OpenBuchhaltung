"""Zusammenfassende Meldung: festhalten, mit ERiC prüfen und über ELSTER senden."""

from __future__ import annotations

from flask import abort, current_app, flash, redirect, request, url_for

from app.services.elster import (
    ELSTER_PROCEDURE_ZM,
    ZM_DISPLAY_NAME,
    preflight_zm_return,
    submit_zm_return,
)
from app.services.zm import ZM_KIND_LABELS, ZmReturnError, save_zm_return
from app.web.blueprint import main_bp
from app.web.elster_sending import (
    handle_send,
    instance_environment,
    notices_redirect,
    render_send_page,
)
from app.web.helpers import changed_by, get_session_factory, require_company_access
from domain.models import ZmReturn


def _scoped_zm_return(session, zm_return_id: int) -> ZmReturn:
    zm_return = session.get(ZmReturn, zm_return_id)
    if zm_return is None:
        abort(404)
    require_company_access(session, zm_return.company_id)
    return zm_return


@main_bp.post("/zm/festhalten")
def save_zm_return_action():
    company_id = request.form.get("company_id", type=int)
    period_label = request.form.get("period", "").strip()
    if not company_id or not period_label:
        flash("Gesellschaft und Zeitraum sind Pflichtfelder.", "error")
        return redirect(url_for("main.vat_returns_page", company_id=company_id))
    with get_session_factory()() as session:
        require_company_access(session, company_id)
        try:
            zm_return = save_zm_return(
                session=session,
                company_id=company_id,
                period_label=period_label,
                changed_by=changed_by(),
            )
        except ZmReturnError as exc:
            session.rollback()
            flash(str(exc), "error")
        else:
            flash(f"{ZM_DISPLAY_NAME} {zm_return.period_label} wurde festgehalten.", "success")
    return redirect(
        url_for(
            "main.vat_returns_page", company_id=company_id, period=period_label, _anchor="zm"
        )
    )


@main_bp.get("/zm/<int:zm_return_id>/elster-senden")
def zm_elster_send_page(zm_return_id: int):
    """Prüft die festgehaltene Meldung mit ERiC (lokal, ohne Senden) und bietet das Senden an."""
    with get_session_factory()() as session:
        zm_return = _scoped_zm_return(session, zm_return_id)
        if redirection := notices_redirect(session, zm_return.company_id):
            return redirection
        result = preflight_zm_return(
            session=session,
            zm_return_id=zm_return.id,
            environment=instance_environment(),
            transport="eric",
            requested_by=changed_by(),
            config=current_app.config,
        )
        return render_send_page(
            session,
            "elster_senden_zm.html",
            record=zm_return,
            result=result,
            display_name=ZM_DISPLAY_NAME,
            procedure=ELSTER_PROCEDURE_ZM,
            send_url=url_for("main.zm_elster_send_page", zm_return_id=zm_return.id),
            kind_labels=ZM_KIND_LABELS,
        )


@main_bp.post("/zm/<int:zm_return_id>/elster-senden")
def zm_elster_send_action(zm_return_id: int):
    page = redirect(url_for("main.zm_elster_send_page", zm_return_id=zm_return_id))
    with get_session_factory()() as session:
        zm_return = _scoped_zm_return(session, zm_return_id)
        return handle_send(
            page,
            company_id=zm_return.company_id,
            submit=lambda environment: submit_zm_return(
                session=session,
                zm_return_id=zm_return.id,
                environment=environment,
                transport="eric",
                changed_by=changed_by(),
                config=current_app.config,
            ),
        )
