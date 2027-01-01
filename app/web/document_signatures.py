"""Unterschriften in der Oberfläche: Beleg versenden, Stand verfolgen, zurückziehen (ADR-014)."""

from __future__ import annotations

from flask import abort, current_app, flash, redirect, render_template, request, url_for

from app.services.documenso_settings import signing_enabled
from app.services.document_signatures import (
    MAX_MESSAGE_LENGTH,
    MAX_RECIPIENTS,
    MAX_TITLE_LENGTH,
    PLACEMENT_PAGE,
    RECIPIENT_LABELS,
    STATUS_COMPLETED,
    STATUS_DRAFT,
    STATUS_LABELS,
    DocumentSignatureError,
    cancel_signature,
    list_signatures,
    refresh_signature,
    request_signature,
    signature_block_reason,
)
from app.services.documents import OPEN_SIGNATURE_STATUSES
from app.web.blueprint import main_bp
from app.web.helpers import (
    changed_by,
    company_context,
    get_session_factory,
    require_company_access,
)
from domain.models import Document, DocumentSignature

# Sofort sichtbare Zeilen im Formular; weitere stehen eingeklappt darunter.
VISIBLE_RECIPIENT_ROWS = 2


def _template_labels() -> dict:
    return {
        "status_labels": STATUS_LABELS,
        "recipient_labels": RECIPIENT_LABELS,
        "open_statuses": OPEN_SIGNATURE_STATUSES,
    }


@main_bp.get("/belege/unterschriften")
def document_signatures_page():
    with get_session_factory()() as session:
        companies, selected_company_id = company_context(session)
        signatures = (
            list_signatures(session, selected_company_id, limit=200) if selected_company_id else []
        )
        return render_template(
            "unterschriften.html",
            companies=companies,
            selected_company_id=selected_company_id,
            signatures=signatures,
            **_template_labels(),
        )


def _form_recipients() -> list[dict[str, str]]:
    rows = zip(
        request.form.getlist("recipient_name"),
        request.form.getlist("recipient_email"),
        strict=False,
    )
    return [
        {"name": name.strip(), "email": email.strip()}
        for name, email in rows
        if name.strip() or email.strip()
    ]


def _load_document(session, document_id: int) -> Document:
    document = session.get(Document, document_id)
    if document is None:
        abort(404)
    require_company_access(session, document.company_id)
    return document


def _render_document_page(session, document: Document, form: dict, status_code: int = 200):
    companies, _selected = company_context(session)
    signatures = list_signatures(session, document.company_id, document_id=document.id)
    recipients = list(form.get("recipients") or [])
    recipients += [{"name": "", "email": ""}] * (MAX_RECIPIENTS - len(recipients))
    is_open = any(signature.status in OPEN_SIGNATURE_STATUSES for signature in signatures)
    return (
        render_template(
            "beleg_unterschrift.html",
            companies=companies,
            selected_company_id=document.company_id,
            document=document,
            signatures=signatures,
            block_reason=None if is_open else signature_block_reason(document),
            is_open=is_open,
            enabled=signing_enabled(session, current_app.config),
            form=form,
            recipients=recipients,
            visible_rows=max(VISIBLE_RECIPIENT_ROWS, len(form.get("recipients") or [])),
            max_title_length=MAX_TITLE_LENGTH,
            max_message_length=MAX_MESSAGE_LENGTH,
            **_template_labels(),
        ),
        status_code,
    )


@main_bp.get("/belege/<int:document_id>/unterschrift")
def document_signature_page(document_id: int):
    with get_session_factory()() as session:
        return _render_document_page(session, _load_document(session, document_id), {})


@main_bp.post("/belege/<int:document_id>/unterschrift")
def request_document_signature_action(document_id: int):
    form = {
        "recipients": _form_recipients(),
        "title": request.form.get("title", ""),
        "message": request.form.get("message", ""),
        "sequential": request.form.get("sequential") == "1",
        "placement": request.form.get("placement") or PLACEMENT_PAGE,
    }
    with get_session_factory()() as session:
        document = _load_document(session, document_id)
        try:
            signature = request_signature(
                session=session,
                document=document,
                changed_by=changed_by(),
                app_config=current_app.config,
                **form,
            )
        except DocumentSignatureError as exc:
            flash(str(exc), "error")
            return _render_document_page(session, document, form, 422)
        if signature.status == STATUS_DRAFT:
            flash(
                "Der Entwurf liegt in Documenso. Bitte dort die Felder platzieren und versenden.",
                "success",
            )
        else:
            flash("Der Beleg wurde zur Unterschrift versandt.", "success")
    return redirect(url_for("main.document_signature_page", document_id=document_id))


def _load_signature(session, signature_id: int) -> DocumentSignature:
    signature = session.get(DocumentSignature, signature_id)
    if signature is None:
        abort(404)
    require_company_access(session, signature.company_id)
    return signature


@main_bp.post("/belege/unterschriften/<int:signature_id>/stand")
def refresh_document_signature_action(signature_id: int):
    with get_session_factory()() as session:
        signature = _load_signature(session, signature_id)
        document_id = signature.document_id
        try:
            refresh_signature(
                session=session,
                signature=signature,
                changed_by=changed_by(),
                app_config=current_app.config,
            )
            text = f"Stand: {STATUS_LABELS[signature.status]}."
            if signature.status == STATUS_COMPLETED:
                text += " Das unterschriebene PDF ist die neue Belegversion."
            flash(text, "success")
        except DocumentSignatureError as exc:
            flash(str(exc), "error")
    return redirect(url_for("main.document_signature_page", document_id=document_id))


@main_bp.post("/belege/unterschriften/<int:signature_id>/zurueckziehen")
def cancel_document_signature_action(signature_id: int):
    with get_session_factory()() as session:
        signature = _load_signature(session, signature_id)
        document_id = signature.document_id
        try:
            cancel_signature(
                session=session,
                signature=signature,
                reason=request.form.get("reason"),
                changed_by=changed_by(),
                app_config=current_app.config,
            )
            flash("Die Anforderung wurde zurückgezogen.", "success")
        except DocumentSignatureError as exc:
            flash(str(exc), "error")
    return redirect(url_for("main.document_signature_page", document_id=document_id))
