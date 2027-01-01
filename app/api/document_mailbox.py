"""Belegpostfach über die API (ADR-018).

Unter ``/companies/<id>/document-mailbox`` liegen Zugang und Stand (``GET``), Einrichten
(``POST``, nur Administratoren; prüft Anmeldung und Ordner vor dem Speichern), ``/check``,
``/delete``, ``/auto-fetch``, ``/fetch`` und das Protokoll ``/messages``. Das Passwort wird nie
ausgegeben.
"""

from __future__ import annotations

from flask import current_app, jsonify, request

from app.api.blueprint import api_bp
from app.api.helpers import api_can_write, api_scoped_company, forbidden, get_session_factory
from app.auth import ROLE_ADMIN, current_api_user
from app.services.document_mailbox import (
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

SETTINGS = (
    "host",
    "port",
    "security",
    "username",
    "password",
    "folder",
    "fetch_since",
)
MAX_MESSAGES = 200


def _changed_by() -> str:
    return (current_api_user() or {}).get("username", "api")


def _is_admin() -> bool:
    user = current_api_user()
    return user is None or user["role"] == ROLE_ADMIN


def _settings() -> dict:
    payload = request.get_json(silent=True)
    payload = payload if isinstance(payload, dict) else {}
    return {key: payload[key] for key in SETTINGS if key in payload}


def _not_found():
    return jsonify({"error": "Company not found."}), 404


@api_bp.get("/companies/<int:company_id>/document-mailbox")
def get_document_mailbox_via_api(company_id: int):
    with get_session_factory()() as session:
        if api_scoped_company(session, company_id) is None:
            return _not_found()
        return jsonify(mailbox_status(session, company_id, current_app.config))


@api_bp.post("/companies/<int:company_id>/document-mailbox")
def set_document_mailbox_via_api(company_id: int):
    """Einrichten oder ändern; fehlende Felder behalten ihren Wert."""
    if not _is_admin():
        return forbidden()
    with get_session_factory()() as session:
        company = api_scoped_company(session, company_id)
        if company is None:
            return _not_found()
        try:
            save_mailbox(
                session,
                company=company,
                settings=_settings(),
                changed_by=_changed_by(),
                config=current_app.config,
            )
        except DocumentMailboxError as exc:
            return jsonify({"error": str(exc)}), 422
        return jsonify(mailbox_status(session, company_id, current_app.config))


@api_bp.post("/companies/<int:company_id>/document-mailbox/check")
def check_document_mailbox_via_api(company_id: int):
    """Verbindung prüfen, ohne zu speichern; liefert die Ordner."""
    if not _is_admin():
        return forbidden()
    with get_session_factory()() as session:
        if api_scoped_company(session, company_id) is None:
            return _not_found()
        try:
            result = check_mailbox(
                session, company_id=company_id, settings=_settings(), config=current_app.config
            )
        except DocumentMailboxError as exc:
            return jsonify({"error": str(exc)}), 422
        return jsonify(result)


@api_bp.post("/companies/<int:company_id>/document-mailbox/delete")
def delete_document_mailbox_via_api(company_id: int):
    if not _is_admin():
        return forbidden()
    with get_session_factory()() as session:
        if api_scoped_company(session, company_id) is None:
            return _not_found()
        deleted = delete_mailbox(session, company_id=company_id, changed_by=_changed_by())
        return jsonify({"company_id": company_id, "configured": False, "deleted": deleted})


@api_bp.post("/companies/<int:company_id>/document-mailbox/auto-fetch")
def set_document_mailbox_auto_fetch_via_api(company_id: int):
    """Automatischen Abruf ein- oder ausschalten (``enabled``)."""
    if not _is_admin():
        return forbidden()
    payload = request.get_json(silent=True)
    enabled = payload.get("enabled") if isinstance(payload, dict) else None
    if not isinstance(enabled, bool):
        return jsonify({"error": "enabled must be a boolean."}), 400
    with get_session_factory()() as session:
        if api_scoped_company(session, company_id) is None:
            return _not_found()
        try:
            set_auto_fetch(
                session, company_id=company_id, enabled=enabled, changed_by=_changed_by()
            )
        except DocumentMailboxError as exc:
            return jsonify({"error": str(exc)}), 422
        return jsonify(mailbox_status(session, company_id, current_app.config))


@api_bp.post("/companies/<int:company_id>/document-mailbox/fetch")
def fetch_document_mailbox_via_api(company_id: int):
    """Sofort abrufen. ``status=error`` im Ergebnis heißt: Der Mailserver hat abgelehnt."""
    if not api_can_write():
        return forbidden()
    with get_session_factory()() as session:
        if api_scoped_company(session, company_id) is None:
            return _not_found()
        try:
            result = fetch_mailbox(
                session,
                company_id=company_id,
                changed_by=_changed_by(),
                config=current_app.config,
            )
        except DocumentMailboxError as exc:
            return jsonify({"error": str(exc)}), 422
        return jsonify({"company_id": company_id, **result.to_dict()})


@api_bp.get("/companies/<int:company_id>/document-mailbox/messages")
def list_document_mailbox_messages_via_api(company_id: int):
    """Protokoll der gelesenen E-Mails mit Herkunft und Anhängen, neueste zuerst."""
    limit = min(max(request.args.get("limit", 50, type=int), 1), MAX_MESSAGES)
    offset = max(request.args.get("offset", 0, type=int), 0)
    with get_session_factory()() as session:
        if api_scoped_company(session, company_id) is None:
            return _not_found()
        messages, total = list_mailbox_messages(
            session,
            company_id=company_id,
            document_id=request.args.get("document_id", type=int),
            limit=limit,
            offset=offset,
        )
        return jsonify(
            {
                "company_id": company_id,
                "total": total,
                "limit": limit,
                "offset": offset,
                "messages": [serialize_mailbox_message(message) for message in messages],
            }
        )
