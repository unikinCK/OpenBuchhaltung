"""Unterschriften zu Belegen über Documenso: anfordern, Stand, zurückziehen, Webhook (ADR-014)."""

from __future__ import annotations

from flask import current_app, jsonify, request

from app.api.blueprint import api_bp
from app.api.helpers import api_can_write, api_scoped_company, forbidden, get_session_factory
from app.auth import constant_time_equals, current_api_user
from app.services.documenso_settings import webhook_secret
from app.services.document_signatures import (
    PLACEMENT_PAGE,
    STATUS_LABELS,
    DocumentSignatureError,
    DocumentSignatureServiceError,
    cancel_signature,
    find_by_external_id,
    list_signatures,
    refresh_signature,
    request_signature,
    signature_dict,
)
from domain.models import Document, DocumentSignature

WEBHOOK_ACTOR = "documenso"


def _api_changed_by() -> str:
    return (current_api_user() or {}).get("username", "api")


def _error(exc: DocumentSignatureError):
    status = 502 if isinstance(exc, DocumentSignatureServiceError) else 422
    return jsonify({"error": str(exc)}), status


def _scoped_signature(session, signature_id: int) -> DocumentSignature | None:
    signature = session.get(DocumentSignature, signature_id)
    if signature is None or api_scoped_company(session, signature.company_id) is None:
        return None
    return signature


def _not_found():
    return jsonify({"error": "Document signature not found."}), 404


@api_bp.get("/document-signatures")
def list_document_signatures_via_api():
    company_id = request.args.get("company_id", type=int)
    if not company_id:
        return jsonify({"error": "company_id is required."}), 400
    status = (request.args.get("status") or "").strip() or None
    if status and status != "open" and status not in STATUS_LABELS:
        return jsonify({"error": f"status must be open or one of {sorted(STATUS_LABELS)}."}), 400
    with get_session_factory()() as session:
        if api_scoped_company(session, company_id) is None:
            return jsonify({"error": "Company not found."}), 404
        items = [
            signature_dict(signature)
            for signature in list_signatures(
                session,
                company_id,
                status=status,
                document_id=request.args.get("document_id", type=int),
                limit=request.args.get("limit", default=50, type=int),
            )
        ]
        return jsonify({"items": items, "count": len(items)})


@api_bp.post("/document-signatures")
def request_document_signature_via_api():
    if not api_can_write():
        return forbidden()
    payload = request.get_json(silent=True) or {}
    document_id = payload.get("document_id")
    if not isinstance(document_id, int) or isinstance(document_id, bool):
        return jsonify({"error": "document_id is required."}), 400
    sequential = payload.get("sequential", False)
    if not isinstance(sequential, bool):
        return jsonify({"error": "sequential must be a boolean."}), 400
    for name in ("title", "message", "placement"):
        if payload.get(name) is not None and not isinstance(payload[name], str):
            return jsonify({"error": f"{name} must be a string."}), 400
    with get_session_factory()() as session:
        document = session.get(Document, document_id)
        if document is None or api_scoped_company(session, document.company_id) is None:
            return jsonify({"error": "Document not found."}), 404
        try:
            signature = request_signature(
                session=session,
                document=document,
                recipients=payload.get("recipients"),
                title=payload.get("title"),
                message=payload.get("message"),
                sequential=sequential,
                placement=payload.get("placement") or PLACEMENT_PAGE,
                changed_by=_api_changed_by(),
                app_config=current_app.config,
            )
        except DocumentSignatureError as exc:
            return _error(exc)
        return jsonify(signature_dict(signature)), 201


@api_bp.get("/document-signatures/<int:signature_id>")
def get_document_signature_via_api(signature_id: int):
    with get_session_factory()() as session:
        signature = _scoped_signature(session, signature_id)
        return _not_found() if signature is None else jsonify(signature_dict(signature))


@api_bp.post("/document-signatures/<int:signature_id>/refresh")
def refresh_document_signature_via_api(signature_id: int):
    if not api_can_write():
        return forbidden()
    with get_session_factory()() as session:
        signature = _scoped_signature(session, signature_id)
        if signature is None:
            return _not_found()
        try:
            refresh_signature(
                session=session,
                signature=signature,
                changed_by=_api_changed_by(),
                app_config=current_app.config,
            )
        except DocumentSignatureError as exc:
            return _error(exc)
        return jsonify(signature_dict(signature))


@api_bp.post("/document-signatures/<int:signature_id>/cancel")
def cancel_document_signature_via_api(signature_id: int):
    if not api_can_write():
        return forbidden()
    reason = (request.get_json(silent=True) or {}).get("reason")
    if reason is not None and not isinstance(reason, str):
        return jsonify({"error": "reason must be a string."}), 400
    with get_session_factory()() as session:
        signature = _scoped_signature(session, signature_id)
        if signature is None:
            return _not_found()
        try:
            cancel_signature(
                session=session,
                signature=signature,
                reason=reason,
                changed_by=_api_changed_by(),
                app_config=current_app.config,
            )
        except DocumentSignatureError as exc:
            return _error(exc)
        return jsonify(signature_dict(signature))


@api_bp.post("/document-signatures/webhook")
def document_signature_webhook():
    """Benachrichtigung von Documenso; weist sich mit ``X-Documenso-Secret`` aus.

    Aus der Nachricht zählt nur, welche Anforderung gemeint ist. Den Stand und das PDF holt
    OpenBuchhaltung selbst über die API ab. Bei einem Fehler antwortet der Endpunkt mit 502,
    damit Documenso die Zustellung als fehlgeschlagen zeigt und wiederholen kann.
    """
    with get_session_factory()() as session:
        secret = webhook_secret(session, current_app.config)
    if not secret:
        return jsonify({"error": "Webhook is not configured."}), 404
    if not constant_time_equals(request.headers.get("X-Documenso-Secret", ""), secret):
        return jsonify({"error": "Unauthorized."}), 401
    body = request.get_json(silent=True)
    data = body.get("payload") if isinstance(body, dict) else None
    external_id = data.get("externalId") if isinstance(data, dict) else None
    if not isinstance(external_id, str):
        return jsonify({"handled": False})
    with get_session_factory()() as session:
        signature = find_by_external_id(session, external_id)
        if signature is None:
            return jsonify({"handled": False})
        try:
            refresh_signature(
                session=session,
                signature=signature,
                changed_by=WEBHOOK_ACTOR,
                app_config=current_app.config,
                missing_means_cancelled=True,
            )
        except DocumentSignatureError as exc:
            return jsonify({"error": str(exc)}), 502
        return jsonify({"handled": True})
