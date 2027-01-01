"""Belegpostfach: IMAP-Zugang einrichten, Belege abrufen, Protokoll ansehen (ADR-018)."""

from __future__ import annotations

from collections.abc import Mapping
from datetime import datetime
from typing import Any

from flask import abort, current_app, flash, jsonify, redirect, render_template, request, url_for
from sqlalchemy import select

from app.auth import ROLE_ADMIN, WRITE_ROLES, current_user
from app.services.document_mailbox import (
    LOCAL_TIMEZONE,
    STATUS_OK,
    DocumentMailboxError,
    check_mailbox,
    delete_mailbox,
    fetch_mailbox,
    list_mailbox_messages,
    mailbox_status,
    save_mailbox,
    serialize_mailbox_message,
    set_auto_fetch,
)
from app.services.imap_client import SECURITY_LABELS
from app.web.blueprint import main_bp
from app.web.helpers import (
    changed_by,
    company_context,
    get_session_factory,
    pagination_args,
    require_company_access,
)
from domain.models import Document

_FORM_FIELDS = ("host", "port", "security", "username", "password", "folder", "fetch_since")


def _is_admin() -> bool:
    user = current_user()
    return user is not None and user["role"] == ROLE_ADMIN


def _form_settings() -> dict[str, str]:
    return {field: request.form[field] for field in _FORM_FIELDS if field in request.form}


def _render_page(submitted: Mapping[str, Any] | None = None) -> str:
    limit, offset = pagination_args()
    document_id = request.args.get("document_id", type=int)
    with get_session_factory()() as session:
        companies, company_id = company_context(session)
        company = require_company_access(session, company_id) if company_id else None
        status: dict[str, Any] = {}
        messages: list[dict[str, Any]] = []
        total = 0
        documents: dict[int, str] = {}
        if company is not None:
            status = mailbox_status(session, company.id, current_app.config)
            rows, total = list_mailbox_messages(
                session, company_id=company.id, document_id=document_id, limit=limit, offset=offset
            )
            messages = [serialize_mailbox_message(row) for row in rows]
            ids = {item["document_id"] for row in messages for item in row["attachments"]} - {None}
            documents = {
                row.id: row.file_name
                for row in session.execute(
                    select(Document.id, Document.file_name).where(
                        Document.company_id == company.id, Document.id.in_(ids)
                    )
                )
            }
        # Abgelehnte Eingaben bleiben stehen, das Passwort nie.
        values = {
            "security": "ssl",
            "fetch_since": datetime.now(LOCAL_TIMEZONE).date().isoformat(),
            **(status if status.get("configured") else {}),
            **{key: value for key, value in (submitted or {}).items() if key != "password"},
        }
        user = current_user()
        return render_template(
            "belegpostfach.html",
            companies=companies,
            selected_company_id=company_id,
            company=company,
            mailbox=status,
            values=values,
            rejected_input=submitted is not None,
            security_labels=SECURITY_LABELS,
            is_admin=_is_admin(),
            can_write=user is None or user["role"] in WRITE_ROLES,
            messages=messages,
            messages_total=total,
            documents=documents,
            document_id=document_id,
            limit=limit,
            offset=offset,
        )


def _company_from_form(session, *, admin: bool):
    if admin and not _is_admin():
        abort(403)
    company_id = request.form.get("company_id", type=int)
    if not company_id:
        abort(404)
    return require_company_access(session, company_id)


def _redirect(company_id: int, anchor: str | None = None):
    return redirect(url_for("main.document_mailbox_page", company_id=company_id, _anchor=anchor))


@main_bp.get("/belegpostfach")
def document_mailbox_page():
    return _render_page()


@main_bp.post("/belegpostfach")
def save_document_mailbox_action():
    settings = _form_settings()
    with get_session_factory()() as session:
        company = _company_from_form(session, admin=True)
        company_id = company.id
        try:
            save_mailbox(
                session,
                company=company,
                settings=settings,
                changed_by=changed_by(),
                config=current_app.config,
            )
        except DocumentMailboxError as exc:
            session.rollback()
            flash(str(exc), "error")
            return _render_page(settings), 422
    flash("Anmeldung und Ordner sind geprüft, der Zugang ist gespeichert.", "success")
    return _redirect(company_id)


@main_bp.post("/belegpostfach/pruefen")
def check_document_mailbox_action():
    """Verbindung prüfen ohne zu speichern (JSON für das Formular)."""
    with get_session_factory()() as session:
        company = _company_from_form(session, admin=True)
        try:
            return jsonify(
                check_mailbox(
                    session,
                    company_id=company.id,
                    settings=_form_settings(),
                    config=current_app.config,
                )
            )
        except DocumentMailboxError as exc:
            return jsonify({"error": str(exc)}), 422


@main_bp.post("/belegpostfach/abrufen")
def fetch_document_mailbox_action():
    with get_session_factory()() as session:
        company_id = _company_from_form(session, admin=False).id
        try:
            result = fetch_mailbox(
                session,
                company_id=company_id,
                changed_by=changed_by(),
                config=current_app.config,
            )
        except DocumentMailboxError as exc:
            flash(str(exc), "error")
            return _redirect(company_id)
    flash(result.text(), "success" if result.status == STATUS_OK else "error")
    return _redirect(company_id, "protokoll")


@main_bp.post("/belegpostfach/automatik")
def document_mailbox_auto_fetch_action():
    enabled = request.form.get("action") == "enable"
    with get_session_factory()() as session:
        company_id = _company_from_form(session, admin=True).id
        try:
            set_auto_fetch(
                session, company_id=company_id, enabled=enabled, changed_by=changed_by()
            )
        except DocumentMailboxError as exc:
            flash(str(exc), "error")
            return _redirect(company_id)
    flash(f"Automatischer Abruf ist {'ein' if enabled else 'aus'}geschaltet.", "success")
    return _redirect(company_id)


@main_bp.post("/belegpostfach/entfernen")
def delete_document_mailbox_action():
    with get_session_factory()() as session:
        company_id = _company_from_form(session, admin=True).id
        deleted = delete_mailbox(session, company_id=company_id, changed_by=changed_by())
    if deleted:
        flash("Zugang und Passwort sind gelöscht. Belege und Protokoll bleiben.", "success")
    return _redirect(company_id)
