"""Nachrichten ans Finanzamt: Entwürfe über die API; Prüfen und Senden liegen unter ``/elster``."""

from __future__ import annotations

from collections.abc import Callable

from flask import jsonify, request

from app.api.blueprint import api_bp
from app.api.helpers import (
    api_can_write,
    api_scoped_company,
    forbidden,
    get_session_factory,
)
from app.auth import current_api_user
from app.services.tax_office_messages import (
    TaxOfficeMessageError,
    create_message,
    delete_message,
    list_messages,
    message_options,
    objection_proposal,
    serialize_message,
    update_message,
)
from domain.models import TaxOfficeMessage


def _payload() -> dict[str, object]:
    payload = request.get_json(silent=True)
    return payload if isinstance(payload, dict) else {}


def _changed_by() -> str:
    return (current_api_user() or {}).get("username", "api")


def _company_response(company_id: object, handle: Callable, *, status: int = 200):
    """Prüft Gesellschaft und Zugriff und übersetzt Fehler."""
    try:
        company_id = int(company_id)
    except (TypeError, ValueError):
        return jsonify({"error": "company_id is required."}), 400
    with get_session_factory()() as session:
        if api_scoped_company(session, company_id) is None:
            return jsonify({"error": "Company not found."}), 404
        try:
            return jsonify(handle(session, company_id)), status
        except TaxOfficeMessageError as exc:
            return jsonify({"error": str(exc)}), 422


def _message_response(message_id: int, handle: Callable):
    with get_session_factory()() as session:
        message = session.get(TaxOfficeMessage, message_id)
        if message is None or api_scoped_company(session, message.company_id) is None:
            return jsonify({"error": "Tax office message not found."}), 404
        try:
            return jsonify(handle(session, message)), 200
        except TaxOfficeMessageError as exc:
            return jsonify({"error": str(exc)}), 422


@api_bp.get("/tax-office-messages/options")
def get_tax_office_message_options_via_api():
    return jsonify(message_options()), 200


@api_bp.get("/tax-office-messages")
def list_tax_office_messages_via_api():
    return _company_response(
        request.args.get("company_id"),
        lambda session, company_id: {
            "company_id": company_id,
            "messages": [
                serialize_message(session, item, details=False)
                for item in list_messages(
                    session,
                    company_id,
                    kind=(request.args.get("kind") or "").strip() or None,
                    status=(request.args.get("status") or "").strip() or None,
                )
            ],
        },
    )


@api_bp.get("/tax-office-messages/objection-proposal")
def get_objection_proposal_via_api():
    document_id = request.args.get("document_id", type=int)
    if not document_id:
        return jsonify({"error": "document_id is required."}), 400
    return _company_response(
        request.args.get("company_id"),
        lambda session, company_id: objection_proposal(session, company_id, document_id),
    )


@api_bp.get("/tax-office-messages/<int:tax_office_message_id>")
def get_tax_office_message_via_api(tax_office_message_id: int):
    return _message_response(tax_office_message_id, serialize_message)


@api_bp.post("/tax-office-messages")
def create_tax_office_message_via_api():
    if not api_can_write():
        return forbidden()
    payload = _payload()
    return _company_response(
        payload.get("company_id"),
        lambda session, company_id: serialize_message(
            session,
            create_message(
                session=session,
                company_id=company_id,
                kind=payload.get("kind"),
                content=payload.get("content"),
                attachments=payload.get("attachments") or (),
                notice_document_id=payload.get("notice_document_id"),
                objection_id=payload.get("objection_id"),
                changed_by=_changed_by(),
            ),
        ),
        status=201,
    )


@api_bp.patch("/tax-office-messages/<int:tax_office_message_id>")
def update_tax_office_message_via_api(tax_office_message_id: int):
    if not api_can_write():
        return forbidden()
    changes = _payload()
    return _message_response(
        tax_office_message_id,
        lambda session, message: serialize_message(
            session,
            update_message(
                session=session,
                message_id=message.id,
                changes=changes,
                changed_by=_changed_by(),
            ),
        ),
    )


@api_bp.post("/tax-office-messages/<int:tax_office_message_id>/delete")
def delete_tax_office_message_via_api(tax_office_message_id: int):
    if not api_can_write():
        return forbidden()

    def remove(session, message) -> dict[str, object]:
        delete_message(session=session, message_id=message.id, changed_by=_changed_by())
        return {"id": tax_office_message_id, "deleted": True}

    return _message_response(tax_office_message_id, remove)
