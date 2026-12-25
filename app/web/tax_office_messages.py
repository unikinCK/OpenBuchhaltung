"""Nachrichten ans Finanzamt: Entwürfe, Vorschau mit ERiC, Senden und gesendete Nachrichten."""

from __future__ import annotations

import re
from itertools import zip_longest
from typing import Any

from flask import abort, current_app, flash, redirect, render_template, request, url_for
from sqlalchemy import select

from app.auth import WRITE_ROLES, current_user
from app.services.elster import (
    MESSAGE_CORRECTION_NOTE,
    preflight_tax_office_message,
    submit_tax_office_message,
)
from app.services.elster_nachricht_xml import (
    ADVANCE_PERIODS,
    ASSESSMENT_TYPES,
    CLAIM_PERIODS,
    DOCUMENT_TAX_TYPES,
    EXTENSION_TAX_TYPES,
    KIND_DEFERRAL,
    KIND_DOCUMENTS,
    KIND_OBJECTION,
    KIND_WITHDRAWAL,
    MESSAGE_KINDS,
    PERIOD_LABELS,
    WAGE_TAX_YEAR,
)
from app.services.tax_office_messages import (
    CONTENT_FIELDS,
    DEFERRAL_NOTE,
    STATUS_DRAFT,
    STATUS_SENT,
    TaxOfficeMessageError,
    create_message,
    delete_message,
    list_messages,
    message_details,
    message_kind,
    message_notices,
    message_options,
    message_problems,
    message_subject,
    message_submission,
    normalize_content,
    objection_proposal,
    serialize_deadline,
    update_message,
)
from app.web.blueprint import main_bp
from app.web.elster_sending import (
    handle_send,
    instance_environment,
    notices_redirect,
    render_send_page,
    transmission_label,
)
from app.web.helpers import (
    changed_by,
    company_context,
    get_session_factory,
    require_company_access,
)
from domain.models import Company, Document, TaxOfficeMessage

_ROW_FIELDS = {
    "items": ("tax_type", "quarter", "year"),
    "taxes": ("tax_type", "period", "year", "due_date", "amount"),
    "refunds": ("tax_type", "period", "year", "amount"),
}


def _can_write() -> bool:
    user = current_user()
    return user is None or user["role"] in WRITE_ROLES


def _scoped_message(session, message_id: int) -> TaxOfficeMessage:
    message = session.get(TaxOfficeMessage, message_id)
    if message is None:
        abort(404)
    require_company_access(session, message.company_id)
    return message


def _document_label(document: Document) -> str:
    day = document.document_date or document.uploaded_at.date()
    return f"#{document.id} {document.file_name} ({day:%d.%m.%Y})"


def _document_id(value: str) -> str | None:
    """ID aus dem Auswahltext „#12 Rechnung.pdf (01.02.2026)“."""
    match = re.match(r"\s*#?(\d+)\b", value or "")
    return match.group(1) if match else None


def _form_content(kind_key: str) -> dict[str, Any]:
    """Angaben des Formulars, unverändert für eine erneute Anzeige nach Fehlern."""
    form = request.form
    content: dict[str, Any] = {}
    for name in CONTENT_FIELDS[kind_key]:
        if name in _ROW_FIELDS:
            columns = _ROW_FIELDS[name]
            content[name] = [
                dict(zip(columns, row, strict=True))
                for row in zip_longest(
                    *(form.getlist(f"{name}_{column}") for column in columns), fillvalue=""
                )
            ]
        elif name == "tax_types":
            content[name] = form.getlist(name)
        else:
            content[name] = form.get(name, "")
    if kind_key in (KIND_OBJECTION, KIND_WITHDRAWAL):
        # Ausgeblendete Felder gehen im Formular mit, gehören aber nicht zu diesem Bescheid.
        assessment = ASSESSMENT_TYPES.get(content["assessment_type"])
        for name in ("year", "period", "reference_date"):
            if assessment and getattr(assessment, name) is False:
                content[name] = ""
        if assessment and assessment is not ASSESSMENT_TYPES["57"]:
            content["assessment_name"] = ""
    if kind_key == KIND_DEFERRAL and content["refund_reason"] != "2":
        content["refund_request"] = ""
    return content


def _form_attachments() -> list[dict[str, str]]:
    return [
        {"document": document, "name": name}
        for document, name in zip_longest(
            request.form.getlist("attachment"),
            request.form.getlist("attachment_name"),
            fillvalue="",
        )
        if document.strip()
    ]


def _attachment_input(rows: list[dict[str, str]]) -> list[dict[str, str | None]]:
    result = []
    for row in rows:
        document_id = _document_id(row["document"])
        if document_id is None:
            raise TaxOfficeMessageError(
                f"„{row['document'][:60]}“: Bitte einen Beleg aus der Liste auswählen."
            )
        result.append({"document_id": document_id, "name": row["name"]})
    return result


def _notice_input() -> str | None:
    value = request.form.get("notice_document", "")
    if value.strip() and _document_id(value) is None:
        raise TaxOfficeMessageError("Bitte den Bescheid aus der Liste auswählen.")
    return _document_id(value)


def _render_form(
    session,
    company: Company,
    kind_key: str,
    *,
    content: dict[str, Any],
    attachments: list[dict[str, str]],
    notice_document: str = "",
    objection_id: int | None = None,
    message: TaxOfficeMessage | None = None,
    status: int = 200,
):
    kind = message_kind(kind_key)
    documents = session.scalars(
        select(Document)
        .where(
            Document.company_id == company.id,
            Document.is_current.is_(True),
            Document.mime_type == "application/pdf",
        )
        .order_by(Document.id.desc())
    ).all()
    options = message_options()
    advance = {key: PERIOD_LABELS[key] for key in PERIOD_LABELS if key in ADVANCE_PERIODS}
    return (
        render_template(
            "finanzamt_nachricht.html",
            selected_company_id=company.id,
            company=company,
            kind=kind,
            message=message,
            values=content,
            attachments=attachments,
            notice_document=notice_document,
            objection_id=objection_id,
            objections=list_messages(
                session, company.id, kind=KIND_OBJECTION, status=STATUS_SENT
            )
            if kind_key == KIND_WITHDRAWAL
            else [],
            message_subject=message_subject,
            options=options,
            tax_types=DOCUMENT_TAX_TYPES if kind_key == KIND_DOCUMENTS else EXTENSION_TAX_TYPES,
            periods={**advance, WAGE_TAX_YEAR: "Kalenderjahr (nur Lohnsteuer)"}
            if kind_key == KIND_DOCUMENTS
            else advance,
            claim_periods={
                key: PERIOD_LABELS[key]
                for key in PERIOD_LABELS
                if any(key in periods for periods in CLAIM_PERIODS.values())
            },
            deferral_note=DEFERRAL_NOTE,
            document_labels=[_document_label(document) for document in documents],
            problems=message_problems(message) if message and status == 200 else [],
            deadline=serialize_deadline(message) if message and status == 200 else None,
            can_write=_can_write(),
        ),
        status,
    )


@main_bp.get("/finanzamt")
def tax_office_messages_page():
    with get_session_factory()() as session:
        companies, company_id = company_context(session)
        messages = list_messages(session, company_id) if company_id else []
        rows = [
            {
                "message": message,
                "kind": MESSAGE_KINDS[message.kind],
                "subject": message_subject(message),
                "label": transmission_label(message.status, message.elster_submissions),
                "submission": message_submission(message),
            }
            for message in messages
        ]
        return render_template(
            "finanzamt.html",
            companies=companies,
            selected_company_id=company_id,
            kinds=MESSAGE_KINDS.values(),
            drafts=[row for row in rows if row["message"].status == STATUS_DRAFT],
            sent=[row for row in rows if row["message"].status == STATUS_SENT],
            can_write=_can_write(),
        )


@main_bp.get("/finanzamt/neu")
def new_tax_office_message_page():
    kind_key = request.args.get("kind", "")
    if kind_key not in MESSAGE_KINDS:
        abort(404)
    with get_session_factory()() as session:
        _, company_id = company_context(session)
        if not company_id:
            abort(404)
        company = require_company_access(session, company_id)
        content = normalize_content(MESSAGE_KINDS[kind_key], None)
        notice_document = ""
        document_id = request.args.get("document_id", type=int)
        if document_id and kind_key == KIND_OBJECTION:
            try:
                content = objection_proposal(session, company.id, document_id)["content"]
            except TaxOfficeMessageError:
                abort(404)
            notice_document = _document_label(session.get(Document, document_id))
            flash("Vorschlag aus dem Bescheid. Bitte Datum, Jahr und Bescheidart prüfen.", "info")
        return _render_form(
            session,
            company,
            kind_key,
            content=content,
            attachments=[],
            notice_document=notice_document,
            objection_id=request.args.get("objection_id", type=int),
        )


@main_bp.post("/finanzamt/neu")
def create_tax_office_message_action():
    kind_key = request.form.get("kind", "")
    if kind_key not in MESSAGE_KINDS:
        abort(404)
    with get_session_factory()() as session:
        company = require_company_access(session, request.form.get("company_id", type=int))
        return _save(session, company, kind_key, None)


@main_bp.post("/finanzamt/<int:message_id>")
def update_tax_office_message_action(message_id: int):
    with get_session_factory()() as session:
        message = _scoped_message(session, message_id)
        return _save(session, message.company, message.kind, message)


def _save(session, company: Company, kind_key: str, message: TaxOfficeMessage | None):
    content = _form_content(kind_key)
    attachments = _form_attachments()
    objection_id = request.form.get("objection_id", type=int)
    company_id, message_id = company.id, message.id if message else None
    try:
        values = {
            "content": {
                **content,
                **({"complete": content["complete"] == "1"} if "complete" in content else {}),
            },
            "attachments": _attachment_input(attachments),
            "notice_document_id": _notice_input(),
            "objection_id": objection_id,
        }
        if message is None:
            message = create_message(
                session=session,
                company_id=company_id,
                kind=kind_key,
                changed_by=changed_by(),
                **values,
            )
        else:
            message = update_message(
                session=session, message_id=message.id, changes=values, changed_by=changed_by()
            )
    except TaxOfficeMessageError as exc:
        session.rollback()
        flash(str(exc), "error")
        message = session.get(TaxOfficeMessage, message_id) if message_id else None
        if message is not None and message.status == STATUS_SENT:
            return redirect(url_for("main.tax_office_message_page", message_id=message.id))
        return _render_form(
            session,
            session.get(Company, company_id),
            kind_key,
            content=content,
            attachments=attachments,
            notice_document=request.form.get("notice_document", ""),
            objection_id=objection_id,
            message=message,
            status=422,
        )
    if request.form.get("action") == "check":
        if not message_problems(message):
            return redirect(
                url_for("main.tax_office_message_elster_send_page", message_id=message.id)
            )
        flash("Entwurf gespeichert. Zum Senden fehlt noch etwas, siehe unten.", "warning")
    else:
        flash("Entwurf gespeichert. Gesendet wurde nichts.", "success")
    return redirect(url_for("main.tax_office_message_page", message_id=message.id))


@main_bp.get("/finanzamt/<int:message_id>")
def tax_office_message_page(message_id: int):
    """Entwurf zum Bearbeiten oder, nach dem Versand, die unveränderliche Nachricht."""
    with get_session_factory()() as session:
        message = _scoped_message(session, message_id)
        if message.status == STATUS_DRAFT:
            return _render_form(
                session,
                message.company,
                message.kind,
                content=message.content,
                attachments=[
                    {"document": _document_label(item.document), "name": item.name}
                    for item in message.attachments
                ],
                notice_document=_document_label(message.notice_document)
                if message.notice_document
                else "",
                objection_id=message.objection_id,
                message=message,
            )
        return render_template(
            "finanzamt_gesendet.html",
            selected_company_id=message.company_id,
            submission=message_submission(message),
            submissions=[item for item in message.elster_submissions if item.transport == "eric"],
            can_withdraw=message.kind == KIND_OBJECTION and _can_write(),
            correction_note=MESSAGE_CORRECTION_NOTE,
            **_message_context(message),
        )


def _message_context(message: TaxOfficeMessage) -> dict[str, Any]:
    return {
        "message": message,
        "company": message.company,
        "kind": MESSAGE_KINDS[message.kind],
        "details": message_details(message),
        "deadline": serialize_deadline(message),
    }


@main_bp.post("/finanzamt/<int:message_id>/loeschen")
def delete_tax_office_message_action(message_id: int):
    with get_session_factory()() as session:
        message = _scoped_message(session, message_id)
        company_id = message.company_id
        try:
            delete_message(session=session, message_id=message.id, changed_by=changed_by())
        except TaxOfficeMessageError as exc:
            flash(str(exc), "error")
            return redirect(url_for("main.tax_office_message_page", message_id=message_id))
    flash("Entwurf gelöscht.", "success")
    return redirect(url_for("main.tax_office_messages_page", company_id=company_id))


@main_bp.get("/finanzamt/<int:message_id>/elster-senden")
def tax_office_message_elster_send_page(message_id: int):
    """Vorschau: zeigt Text und Dateien, prüft mit ERiC und bietet das Senden an."""
    with get_session_factory()() as session:
        message = _scoped_message(session, message_id)
        if message.status == STATUS_SENT:
            return redirect(url_for("main.tax_office_message_page", message_id=message.id))
        if redirection := notices_redirect(session, message.company_id):
            return redirection
        result = preflight_tax_office_message(
            session=session,
            tax_office_message_id=message.id,
            environment=instance_environment(),
            transport="eric",
            requested_by=changed_by(),
            config=current_app.config,
        )
        context = _message_context(message)
        context.pop("company")
        return render_send_page(
            session,
            "elster_senden_nachricht.html",
            record=message,
            result=result,
            display_name=MESSAGE_KINDS[message.kind].label,
            procedure=message.kind,
            send_url=url_for("main.tax_office_message_elster_send_page", message_id=message.id),
            hidden_inputs={"payload_hash": (result["elster_xml"] or {}).get("payload_hash") or ""},
            back_url=url_for("main.tax_office_message_page", message_id=message.id),
            back_label="Bearbeiten",
            correction_note=MESSAGE_CORRECTION_NOTE,
            notices=message_notices(session, message),
            selected_company_id=message.company_id,
            **context,
        )


@main_bp.post("/finanzamt/<int:message_id>/elster-senden")
def tax_office_message_elster_send_action(message_id: int):
    page = redirect(url_for("main.tax_office_message_elster_send_page", message_id=message_id))
    with get_session_factory()() as session:
        message = _scoped_message(session, message_id)
        return handle_send(
            page,
            company_id=message.company_id,
            submit=lambda environment: submit_tax_office_message(
                session=session,
                tax_office_message_id=message.id,
                environment=environment,
                transport="eric",
                changed_by=changed_by(),
                confirmed=request.form.get("confirmed") == "1",
                payload_hash=request.form.get("payload_hash"),
                config=current_app.config,
            ),
        )
