"""Verwaltung → Documenso: Anbindung für Unterschriften einstellen und prüfen (ADR-014).

Die Einstellungen gelten für alle Mandanten der Installation, deshalb nur für globale
Administratoren. Gespeicherte Geheimnisse zeigt die Seite nie an.
"""

from __future__ import annotations

from flask import current_app, flash, make_response, redirect, render_template, request, url_for

from app.auth import ROLE_ADMIN, current_user
from app.services.documenso import DocumensoError
from app.services.documenso_settings import (
    DocumensoSettingsError,
    check_connection,
    clear_settings,
    effective_settings,
    settings_summary,
    update_settings,
)
from app.web.blueprint import main_bp
from app.web.helpers import changed_by, company_context, get_session_factory

_CONNECTION_FIELDS = ("base_url", "public_url", "api_token")


def _is_global_admin() -> bool:
    user = current_user()
    return user is not None and user["role"] == ROLE_ADMIN and user.get("tenant_id") is None


def _page():
    return redirect(url_for("main.documenso_settings_page"))


def _denied():
    flash("Documenso einrichten kann nur ein globaler Administrator.", "error")
    return _page()


def _render(*, form: dict | None = None, new_webhook_secret: str | None = None, status: int = 200):
    allowed = _is_global_admin()
    with get_session_factory()() as session:
        companies, selected_company_id = company_context(session)
        settings = (
            settings_summary(session, current_app.config, public_app_url=request.url_root)
            if allowed
            else None
        )
        response = make_response(
            render_template(
                "documenso.html",
                companies=companies,
                selected_company_id=selected_company_id,
                settings=settings,
                form=form or {},
                new_webhook_secret=new_webhook_secret,
            ),
            status,
        )
    if new_webhook_secret:
        response.headers["Cache-Control"] = "no-store"
    return response


def _flash_check(session) -> None:
    try:
        check_connection(session, current_app.config)
    except DocumensoError as exc:
        flash(f"Verbindung zu Documenso fehlgeschlagen: {exc}", "error")
    else:
        flash("Verbindung zu Documenso steht: Adresse und API-Token sind in Ordnung.", "success")


@main_bp.get("/verwaltung/documenso")
def documenso_settings_page():
    return _render()


@main_bp.post("/verwaltung/documenso")
def update_documenso_settings_action():
    if not _is_global_admin():
        return _denied()
    # Durch die Umgebung vorgegebene Felder enthält das Formular nicht.
    data = {field: request.form[field] for field in _CONNECTION_FIELDS if field in request.form}
    if not data.get("api_token", "").strip():
        data.pop("api_token", None)  # leer = gespeicherten Token behalten
    with get_session_factory()() as session:
        try:
            update_settings(session, current_app.config, data=data, actor=changed_by())
        except DocumensoSettingsError as exc:
            session.rollback()
            flash(str(exc), "error")
            return _render(form=data, status=422)
        session.commit()
        flash("Die Einstellungen wurden gespeichert.", "success")
        if effective_settings(session, current_app.config).enabled:
            _flash_check(session)
    return _page()


@main_bp.post("/verwaltung/documenso/webhook-geheimnis")
def set_documenso_webhook_secret_action():
    if not _is_global_admin():
        return _denied()
    action = request.form.get("action")
    data = {}
    if action == "remove":
        data["webhook_secret"] = None
    elif action != "generate":
        data["webhook_secret"] = request.form.get("webhook_secret", "")
    with get_session_factory()() as session:
        try:
            generated = update_settings(
                session,
                current_app.config,
                data=data,
                actor=changed_by(),
                generate_webhook_secret=action == "generate",
            )
        except DocumensoSettingsError as exc:
            session.rollback()
            flash(str(exc), "error")
            return _page()
        session.commit()
    if generated:
        # Direkt in der Seite, nicht per flash(): Das Session-Cookie ist signiert, aber lesbar.
        return _render(new_webhook_secret=generated)
    flash(
        "Das Webhook-Geheimnis wurde entfernt."
        if action == "remove"
        else "Das Webhook-Geheimnis wurde gespeichert.",
        "success",
    )
    return _page()


@main_bp.post("/verwaltung/documenso/pruefen")
def check_documenso_connection_action():
    if not _is_global_admin():
        return _denied()
    with get_session_factory()() as session:
        _flash_check(session)
    return _page()


@main_bp.post("/verwaltung/documenso/entfernen")
def clear_documenso_settings_action():
    if not _is_global_admin():
        return _denied()
    with get_session_factory()() as session:
        removed = clear_settings(session, actor=changed_by())
        session.commit()
    if removed:
        flash("Die gespeicherten Einstellungen für Documenso wurden entfernt.", "success")
    else:
        flash("Es sind keine Einstellungen gespeichert.", "error")
    return _page()
