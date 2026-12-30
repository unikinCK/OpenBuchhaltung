"""Belege unterschreiben lassen: Anforderung an Documenso, Stand, Rückzug, Ablage (ADR-014).

Ablauf: PDF-Beleg → Entwurf bei Documenso (mit angehängtem Unterschriftenblatt) → Versand der
Einladungen durch Documenso → nach Abschluss holt OpenBuchhaltung das unterschriebene PDF ab und
legt es als neue Version des Belegs ab. Der Webhook stößt nur das Abrufen an; maßgeblich ist immer
der Stand, den die Documenso-API meldet.
"""

from __future__ import annotations

import logging
import re
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from io import BytesIO
from pathlib import Path, PurePath
from typing import Any
from uuid import uuid4

from pypdf import PdfReader, PdfWriter
from reportlab.lib import colors
from reportlab.lib.pagesizes import A4
from reportlab.lib.units import mm
from reportlab.lib.utils import simpleSplit
from reportlab.pdfgen import canvas as pdf_canvas
from sqlalchemy import select, update
from sqlalchemy.orm import Session

from app.services import documenso
from app.services.audit_log import log_audit_event
from app.services.documenso import DocumensoError, signing_enabled
from app.services.documents import (
    CAPTURE_SOURCE_SALES_INVOICE,
    CAPTURE_SOURCE_SIGNATURE,
    CAPTURE_SOURCE_TAX_LEDGER,
    OPEN_SIGNATURE_STATUSES,
    DocumentReplaceError,
    document_file_metadata,
    open_document_signature,
    replace_document_version,
)
from app.services.sales_invoice_pdf import pdf_text
from domain.models import Document, DocumentSignature

logger = logging.getLogger(__name__)

STATUS_SENDING = "sending"
STATUS_DRAFT = "draft"
STATUS_PENDING = "pending"
STATUS_COMPLETED = "completed"
STATUS_REJECTED = "rejected"
STATUS_CANCELLED = "cancelled"
STATUS_FAILED = "failed"
STATUS_LABELS = {
    STATUS_SENDING: "wird übergeben",
    STATUS_DRAFT: "Entwurf in Documenso",
    STATUS_PENDING: "wartet auf Unterschrift",
    STATUS_COMPLETED: "unterschrieben",
    STATUS_REJECTED: "abgelehnt",
    STATUS_CANCELLED: "zurückgezogen",
    STATUS_FAILED: "fehlgeschlagen",
}
PLACEMENT_PAGE = "signature_page"
PLACEMENT_DRAFT = "draft"
PLACEMENTS = (PLACEMENT_PAGE, PLACEMENT_DRAFT)

RECIPIENT_LABELS = {"open": "offen", "signed": "unterschrieben", "rejected": "abgelehnt"}
MAX_RECIPIENTS = 10
MAX_TITLE_LENGTH = 200
MAX_MESSAGE_LENGTH = 2000
# Solange läuft eine Übergabe höchstens; danach darf man sie zurückziehen.
SENDING_GRACE = timedelta(minutes=5)
_EMAIL_RE = re.compile(r"^[^@\s,;<>\"]+@[^@\s,;<>\"]+\.[^@\s,;<>\"]+$")
_REMOTE_STATUS = {
    "DRAFT": STATUS_DRAFT,
    "PENDING": STATUS_PENDING,
    "COMPLETED": STATUS_COMPLETED,
    "REJECTED": STATUS_REJECTED,
    "CANCELLED": STATUS_CANCELLED,
}


class DocumentSignatureError(ValueError):
    """Die Anforderung ist nicht möglich; die Meldung ist für den Benutzer bestimmt."""


class DocumentSignatureServiceError(DocumentSignatureError):
    """Documenso ist nicht erreichbar oder lehnt ab; ein späterer Versuch kann gelingen."""


# ---------------------------------------------------------------------------
# Eingaben
# ---------------------------------------------------------------------------


def parse_recipients(raw: object) -> list[dict[str, Any]]:
    if not isinstance(raw, list) or not raw:
        raise DocumentSignatureError("Bitte mindestens einen Unterzeichner angeben.")
    if len(raw) > MAX_RECIPIENTS:
        raise DocumentSignatureError(f"Höchstens {MAX_RECIPIENTS} Unterzeichner sind möglich.")
    recipients: list[dict[str, Any]] = []
    seen: set[str] = set()
    for position, item in enumerate(raw, start=1):
        if not isinstance(item, dict):
            raise DocumentSignatureError("Unterzeichner brauchen je name und email.")
        name = " ".join(str(item.get("name") or "").split())
        email = str(item.get("email") or "").strip()
        if not name or len(name) > 120:
            raise DocumentSignatureError(
                f"Unterzeichner {position}: Bitte einen Namen angeben (höchstens 120 Zeichen)."
            )
        if len(email) > 254 or not _EMAIL_RE.match(email):
            raise DocumentSignatureError(
                f"Unterzeichner {position}: Die E-Mail-Adresse ist ungültig."
            )
        if email.casefold() in seen:
            raise DocumentSignatureError(
                f"Die E-Mail-Adresse {email} ist doppelt angegeben. Jeder Unterzeichner braucht "
                "eine eigene."
            )
        seen.add(email.casefold())
        recipients.append(
            {
                "name": name,
                "email": email,
                "order": position,
                "status": "open",
                "signed_at": None,
                "rejection_reason": None,
            }
        )
    return recipients


def signature_block_reason(document: Document) -> str | None:
    """Warum sich der Beleg nicht zur Unterschrift senden lässt (sonst ``None``)."""
    if document.mime_type != "application/pdf":
        return "Nur PDF-Belege lassen sich zur Unterschrift senden."
    if not document.is_current:
        return "Nur die aktuelle Belegversion lässt sich zur Unterschrift senden."
    if document.capture_source == CAPTURE_SOURCE_SALES_INVOICE:
        return "Ausgestellte Rechnungen sind unveränderlich und brauchen keine Unterschrift."
    if document.capture_source == CAPTURE_SOURCE_TAX_LEDGER:
        return (
            "Berichte des festgeschriebenen Steuerbuchs sind unveränderlich. Zum Unterschreiben "
            "bitte die PDF-Datei herunterladen und als neuen Beleg hochladen."
        )
    return None


# ---------------------------------------------------------------------------
# Unterschriftenblatt
# ---------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class FieldBox:
    """Feld in Prozent der Seite, Ursprung oben links (Koordinaten von Documenso)."""

    x: float
    y: float
    width: float
    height: float


@dataclass(frozen=True, slots=True)
class SignaturePdf:
    content: bytes
    page: int
    signature_boxes: list[FieldBox]
    date_boxes: list[FieldBox]


def _box(x: float, top: float, width: float, height: float) -> FieldBox:
    """Millimeter ab der linken oberen Ecke → Prozent der A4-Seite."""
    page_width, page_height = A4[0] / mm, A4[1] / mm
    return FieldBox(
        x=round(x / page_width * 100, 3),
        y=round(top / page_height * 100, 3),
        width=round(width / page_width * 100, 3),
        height=round(height / page_height * 100, 3),
    )


def _read_pdf(content: bytes) -> PdfReader:
    try:
        reader = PdfReader(BytesIO(content))
        encrypted = reader.is_encrypted
        pages = 0 if encrypted else len(reader.pages)
        signed = False if encrypted else _has_signature(reader)
    except Exception as exc:  # pypdf wirft bei defekten Dateien sehr verschiedene Fehler
        raise DocumentSignatureError("Das PDF ist nicht lesbar.") from exc
    if encrypted:
        raise DocumentSignatureError("Das PDF ist verschlüsselt und lässt sich nicht versenden.")
    if not pages:
        raise DocumentSignatureError("Das PDF enthält keine Seiten.")
    if signed:
        raise DocumentSignatureError(
            "Das PDF enthält schon eine digitale Signatur; sie würde beim Versand ungültig."
        )
    return reader


def _has_signature(reader: PdfReader) -> bool:
    fields = reader.get_fields() or {}
    return any(field.get("/FT") == "/Sig" and field.get("/V") for field in fields.values())


def build_signature_pdf(
    content: bytes, *, names: list[str], file_name: str, file_sha256: str
) -> SignaturePdf:
    """Hängt ein Blatt mit einem Unterschriftsfeld je Unterzeichner an das PDF an."""
    reader = _read_pdf(content)
    buffer = BytesIO()
    width, height = A4
    pdf = pdf_canvas.Canvas(buffer, pagesize=A4)
    pdf.setTitle("Unterschriften")

    def write(x: float, top: float, text: str, *, size: float, bold: bool = False) -> None:
        pdf.setFont("Helvetica-Bold" if bold else "Helvetica", size)
        pdf.drawString(x * mm, height - top * mm, pdf_text(text))

    write(20, 25, "Unterschriften", size=16, bold=True)
    top = 33.0
    for line in simpleSplit(pdf_text(f"Zum Dokument „{file_name}“"), "Helvetica", 10, 170 * mm)[:3]:
        write(20, top, line, size=10)
        top += 5
    pdf.setFillColor(colors.grey)
    write(20, top, f"SHA-256 des Dokuments ohne dieses Blatt: {file_sha256}", size=7)
    pdf.setFillColor(colors.black)

    signature_boxes: list[FieldBox] = []
    date_boxes: list[FieldBox] = []
    for index, name in enumerate(names):
        left = 20 if index % 2 == 0 else 110
        row_top = 58 + (index // 2) * 44
        signature_boxes.append(_box(left, row_top, 80, 18))
        line_y = height - (row_top + 19) * mm
        pdf.setLineWidth(0.6)
        pdf.line(left * mm, line_y, (left + 80) * mm, line_y)
        caption = simpleSplit(pdf_text(name), "Helvetica-Bold", 9, 80 * mm)[0]
        write(left, row_top + 23, caption, size=9, bold=True)
        write(left, row_top + 30, "Datum:", size=9)
        date_boxes.append(_box(left + 13, row_top + 26, 40, 6))
    pdf.save()

    try:
        # clone_from übernimmt Anhänge (z. B. E-Rechnungs-XML) und Formularfelder.
        writer = PdfWriter(clone_from=reader)
        writer.add_page(PdfReader(BytesIO(buffer.getvalue())).pages[0])
        output = BytesIO()
        writer.write(output)
    except Exception as exc:
        raise DocumentSignatureError(
            "Das Unterschriftenblatt lässt sich nicht an dieses PDF anhängen."
        ) from exc
    return SignaturePdf(
        content=output.getvalue(),
        page=len(reader.pages) + 1,
        signature_boxes=signature_boxes,
        date_boxes=date_boxes,
    )


# ---------------------------------------------------------------------------
# Anfordern
# ---------------------------------------------------------------------------


def _envelope_payload(
    signature: DocumentSignature, prepared: SignaturePdf | None
) -> dict[str, Any]:
    recipients = []
    for index, recipient in enumerate(signature.recipients):
        entry: dict[str, Any] = {
            "name": recipient["name"],
            "email": recipient["email"],
            "role": "SIGNER",
            "signingOrder": recipient["order"],
        }
        if prepared is not None:
            entry["fields"] = [
                {
                    "type": kind,
                    "identifier": 0,
                    "page": prepared.page,
                    "positionX": box.x,
                    "positionY": box.y,
                    "width": box.width,
                    "height": box.height,
                }
                for kind, box in (
                    ("SIGNATURE", prepared.signature_boxes[index]),
                    ("DATE", prepared.date_boxes[index]),
                )
            ]
        recipients.append(entry)
    meta: dict[str, Any] = {
        "subject": f"Bitte unterschreiben: {signature.title}",
        "language": "de",
        "timezone": "Europe/Berlin",
        "dateFormat": "dd.MM.yyyy",
        "distributionMethod": "EMAIL",
        "signingOrder": "SEQUENTIAL" if signature.sequential else "PARALLEL",
    }
    if signature.message:
        meta["message"] = signature.message
    return {
        "title": signature.title,
        "type": "DOCUMENT",
        "externalId": signature.external_id,
        "recipients": recipients,
        "meta": meta,
    }


def request_signature(
    *,
    session: Session,
    document: Document,
    recipients: object,
    changed_by: str,
    app_config: Mapping[str, Any],
    title: str | None = None,
    message: str | None = None,
    sequential: bool = False,
    placement: str = PLACEMENT_PAGE,
) -> DocumentSignature:
    """Übergibt den Beleg an Documenso und versendet die Einladungen. Schreibt mit Commit.

    Bei ``placement="draft"`` bleibt es beim Entwurf: Die Felder platziert der Benutzer im Editor
    von Documenso und versendet dort.
    """
    if not signing_enabled(app_config):
        raise DocumentSignatureError("Unterschriften über Documenso sind nicht eingerichtet.")
    if placement not in PLACEMENTS:
        raise DocumentSignatureError(f"placement muss {' oder '.join(PLACEMENTS)} sein.")
    parsed = parse_recipients(recipients)
    title = " ".join((title or "").split()) or PurePath(document.file_name).stem
    title = title[:MAX_TITLE_LENGTH]
    message = (message or "").strip() or None
    if message and len(message) > MAX_MESSAGE_LENGTH:
        raise DocumentSignatureError(
            f"Die Nachricht ist zu lang (höchstens {MAX_MESSAGE_LENGTH} Zeichen)."
        )
    reason = signature_block_reason(document)
    if reason:
        raise DocumentSignatureError(reason)
    try:
        content = Path(document.storage_key).read_bytes()
    except OSError as exc:
        raise DocumentSignatureError("Die Belegdatei ist nicht lesbar.") from exc
    if document_file_metadata(content).file_sha256 != document.file_sha256:
        raise DocumentSignatureError(
            "Die Belegdatei weicht von ihrem gespeicherten Hash ab und wird nicht versandt."
        )
    prepared = None
    if placement == PLACEMENT_PAGE:
        prepared = build_signature_pdf(
            content,
            names=[recipient["name"] for recipient in parsed],
            file_name=document.file_name,
            file_sha256=document.file_sha256,
        )
    else:
        _read_pdf(content)

    try:
        client = documenso.build_client(app_config)
    except DocumensoError as exc:
        raise DocumentSignatureServiceError(str(exc)) from exc

    # Beleg sperren: Er darf weiterhin nur eine offene Anforderung und keine neue Version haben.
    session.refresh(document, with_for_update=True)
    reason = signature_block_reason(document)
    if reason is None and open_document_signature(session, document.id) is not None:
        reason = "Dieser Beleg ist schon zur Unterschrift versandt."
    if reason:
        session.rollback()
        raise DocumentSignatureError(reason)
    signature = DocumentSignature(
        tenant_id=document.tenant_id,
        company_id=document.company_id,
        document_id=document.id,
        external_id=f"obh-{uuid4().hex}",
        status=STATUS_SENDING,
        placement=placement,
        sequential=sequential,
        title=title,
        message=message,
        recipients=parsed,
        created_by=changed_by,
    )
    session.add(signature)
    session.flush()
    _audit(
        session,
        signature,
        "requested",
        changed_by,
        {
            "document_id": document.id,
            "file_sha256": document.file_sha256,
            "placement": placement,
            "sequential": sequential,
            "recipients": [{"name": r["name"], "email": r["email"]} for r in parsed],
        },
    )
    session.commit()

    try:
        signature.envelope_id = client.create_envelope(
            _envelope_payload(signature, prepared),
            file_name=document.file_name,
            content=prepared.content if prepared else content,
        )
        session.commit()
        if placement == PLACEMENT_PAGE:
            client.distribute(signature.envelope_id)
    except DocumensoError as exc:
        _resolve_failed_handover(session, signature, client, exc, changed_by)
        return signature

    editor_url = (
        None if placement == PLACEMENT_PAGE else _editor_url(client, signature.envelope_id)
    )
    # Nur aus „wird übergeben“ heraus: Der Webhook kann schon einen neueren Stand gemeldet haben.
    _update_if(
        session,
        signature,
        (STATUS_SENDING,),
        status=STATUS_PENDING if placement == PLACEMENT_PAGE else STATUS_DRAFT,
        checked_at=_now(),
        editor_url=editor_url,
    )
    session.commit()
    return signature


def _resolve_failed_handover(
    session: Session,
    signature: DocumentSignature,
    client: documenso.DocumensoClient,
    error: DocumensoError,
    changed_by: str,
) -> None:
    """Nach einem Fehler klären, ob Documenso trotzdem versandt hat (z. B. Timeout der Antwort)."""
    if signature.envelope_id:
        try:
            remote = client.get_envelope(signature.envelope_id)
            if _remote_status(remote) != STATUS_DRAFT:
                _update_if(session, signature, (STATUS_SENDING,), status=STATUS_PENDING)
                session.commit()
                return
            client.delete(signature.envelope_id)
        except DocumensoError:
            # Stand unklar: offen lassen, damit „Stand abrufen“ oder „Zurückziehen“ ihn klärt.
            _update_if(
                session, signature, (STATUS_SENDING,), status=STATUS_DRAFT, error=str(error)
            )
            session.commit()
            raise DocumentSignatureServiceError(
                f"{error} Ob die Einladungen verschickt wurden, ist unklar – bitte später den "
                "Stand abrufen oder die Anforderung zurückziehen."
            ) from error
    signature.status = STATUS_FAILED
    signature.error = str(error)
    signature.finished_at = _now()
    _audit(session, signature, "failed", changed_by, {"error": str(error)})
    session.commit()
    raise DocumentSignatureServiceError(str(error)) from error


def _editor_url(client: documenso.DocumensoClient, envelope_id: str) -> str | None:
    """Adresse des Documenso-Editors; fehlt sie, findet man den Entwurf dort in der Liste."""
    try:
        team = client.get_envelope(envelope_id).get("team") or {}
    except DocumensoError:
        return None
    if not team.get("url"):
        return None
    return f"{client.config.public_url}/t/{team['url']}/documents/{envelope_id}/edit"[:500]


# ---------------------------------------------------------------------------
# Stand abrufen, zurückziehen
# ---------------------------------------------------------------------------


def refresh_signature(
    *,
    session: Session,
    signature: DocumentSignature,
    changed_by: str,
    app_config: Mapping[str, Any],
    missing_means_cancelled: bool = False,
) -> DocumentSignature:
    """Übernimmt den Stand aus Documenso; bei Abschluss auch das unterschriebene PDF.

    Kennt Documenso das Dokument nicht mehr, ist das nur nach einem Webhook ein Rückzug
    (``missing_means_cancelled``); sonst kann auch eine falsche Adresse der Grund sein.
    """
    if signature.status not in OPEN_SIGNATURE_STATUSES:
        return signature
    if not signature.envelope_id:
        if _still_sending(signature):
            return signature
        # Die Übergabe ist abgebrochen, bevor Documenso das Dokument bestätigt hat.
        _finish(session, signature, STATUS_FAILED, "failed", changed_by, {"error": "abgebrochen"})
        session.commit()
        return signature
    client = _client(app_config)
    try:
        remote = client.get_envelope(signature.envelope_id)
        status = _remote_status(remote)
        content = _download(client, remote) if status == STATUS_COMPLETED else None
    except DocumensoError as exc:
        if exc.status != 404:
            raise DocumentSignatureServiceError(str(exc)) from exc
        if not missing_means_cancelled:
            raise DocumentSignatureServiceError(
                "Documenso kennt dieses Dokument nicht mehr. Wurde es dort gelöscht, bitte die "
                "Anforderung zurückziehen."
            ) from exc
        _finish(session, signature, STATUS_CANCELLED, "cancelled", changed_by, {"reason": None})
        session.commit()
        return signature
    _apply_remote(
        session, signature, status, remote, content, changed_by=changed_by, app_config=app_config
    )
    return signature


def cancel_signature(
    *,
    session: Session,
    signature: DocumentSignature,
    changed_by: str,
    app_config: Mapping[str, Any],
    reason: str | None = None,
) -> DocumentSignature:
    """Zieht eine offene Anforderung zurück; Documenso benachrichtigt die Unterzeichner."""
    if signature.status not in OPEN_SIGNATURE_STATUSES:
        raise DocumentSignatureError(
            f"Die Anforderung ist schon {STATUS_LABELS[signature.status]} und lässt sich nicht "
            "zurückziehen."
        )
    if signature.status == STATUS_SENDING and _still_sending(signature):
        raise DocumentSignatureError("Der Beleg wird gerade übergeben. Bitte kurz warten.")
    reason = " ".join((reason or "").split())[:500] or None
    client = _client(app_config) if signature.envelope_id else None
    remote_status = None
    if client is not None:
        try:
            remote_status = _remote_status(client.get_envelope(signature.envelope_id))
        except DocumensoError as exc:
            if exc.status != 404:  # dort schon gelöscht: nur hier abschließen
                raise DocumentSignatureServiceError(str(exc)) from exc
    if remote_status in {STATUS_COMPLETED, STATUS_REJECTED}:
        refresh_signature(
            session=session, signature=signature, changed_by=changed_by, app_config=app_config
        )
        raise DocumentSignatureError(
            f"Zu spät: Das Dokument ist schon {STATUS_LABELS[remote_status]}."
        )
    # Erst hier sperren, dann bei Documenso zurückziehen: Dessen Webhook wartet auf den Commit und
    # findet die Anforderung abgeschlossen vor, Benutzer und Grund bleiben im Audit-Log.
    if not _claim(session, signature, STATUS_CANCELLED):
        session.commit()
        raise DocumentSignatureError(
            f"Die Anforderung ist inzwischen {STATUS_LABELS[signature.status]}."
        )
    try:
        if remote_status == STATUS_PENDING:
            client.cancel(signature.envelope_id, reason)
        elif remote_status == STATUS_DRAFT:
            client.delete(signature.envelope_id)
    except DocumensoError as exc:
        session.rollback()
        raise DocumentSignatureServiceError(str(exc)) from exc
    _audit(
        session,
        signature,
        "cancelled",
        changed_by,
        {"document_id": signature.document_id, "reason": reason},
    )
    session.commit()
    return signature


def _client(app_config: Mapping[str, Any]) -> documenso.DocumensoClient:
    try:
        return documenso.build_client(app_config)
    except DocumensoError as exc:
        raise DocumentSignatureServiceError(str(exc)) from exc


def _still_sending(signature: DocumentSignature) -> bool:
    return _now() - _aware(signature.created_at) < SENDING_GRACE


def _remote_status(remote: dict[str, Any]) -> str:
    status = _REMOTE_STATUS.get(str(remote.get("status") or ""))
    if status is None:
        raise DocumensoError("Documenso meldet einen unbekannten Stand.")
    return status


def _download(client: documenso.DocumensoClient, remote: dict[str, Any]) -> bytes:
    items = remote.get("envelopeItems") or []
    if len(items) != 1 or not isinstance(items[0], dict) or not items[0].get("id"):
        raise DocumensoError("Documenso liefert nicht genau ein Dokument zu dieser Anforderung.")
    return client.download_signed(str(items[0]["id"]))


def _remote_recipients(remote: dict[str, Any]) -> list[dict[str, Any]]:
    """Unterzeichner laut Documenso; im Entwurf kann der Benutzer sie dort geändert haben."""
    result = []
    for position, item in enumerate(remote.get("recipients") or [], start=1):
        if not isinstance(item, dict) or item.get("role") not in {"SIGNER", "APPROVER"}:
            continue
        status = {"SIGNED": "signed", "REJECTED": "rejected"}.get(
            str(item.get("signingStatus")), "open"
        )
        result.append(
            {
                "name": str(item.get("name") or "")[:255],
                "email": str(item.get("email") or "")[:254],
                "order": item.get("signingOrder") or position,
                "status": status,
                "signed_at": item.get("signedAt"),
                "rejection_reason": (str(item.get("rejectionReason") or "")[:1000] or None),
            }
        )
    return sorted(result, key=lambda entry: entry["order"])


def _apply_remote(
    session: Session,
    signature: DocumentSignature,
    status: str,
    remote: dict[str, Any],
    content: bytes | None,
    *,
    changed_by: str,
    app_config: Mapping[str, Any],
) -> None:
    if (
        status == STATUS_DRAFT
        and signature.status == STATUS_SENDING
        and _still_sending(signature)
    ):
        return  # Die Übergabe läuft noch und setzt den Stand selbst.
    recipients = _remote_recipients(remote) or signature.recipients
    if status in OPEN_SIGNATURE_STATUSES:
        _update_if(
            session,
            signature,
            OPEN_SIGNATURE_STATUSES,
            recipients=recipients,
            status=status,
            error=None,
            checked_at=_now(),
        )
        session.commit()
        return

    audit: dict[str, Any] = {
        "document_id": signature.document_id,
        "recipients": [
            {"name": r["name"], "email": r["email"], "status": r["status"]} for r in recipients
        ],
    }
    if not _claim(session, signature, status):
        session.commit()  # Webhook und Abruf gleichzeitig: Der andere Vorgang war schneller.
        return
    signature.recipients = recipients
    if content is not None:
        try:
            signed = _store_signed_document(
                session, signature, content, changed_by=changed_by, app_config=app_config
            )
        except DocumentReplaceError as exc:
            session.rollback()
            raise DocumentSignatureError(
                f"Das unterschriebene PDF lässt sich nicht ablegen: {exc}"
            ) from exc
        signature.signed_document_id = signed.id
        audit["signed_document_id"] = signed.id
        audit["signed_file_sha256"] = signed.file_sha256
    _audit(session, signature, status, changed_by, audit)
    session.commit()


def _claim(session: Session, signature: DocumentSignature, status: str) -> bool:
    """Setzt den Endstand genau einmal, auch wenn Webhook und Abruf gleichzeitig laufen."""
    now = _now()
    return _update_if(
        session,
        signature,
        OPEN_SIGNATURE_STATUSES,
        status=status,
        finished_at=now,
        checked_at=now,
        error=None,
    )


def _update_if(
    session: Session, signature: DocumentSignature, statuses: tuple[str, ...], **values: Any
) -> bool:
    """Schreibt nur, solange der gespeicherte Stand in ``statuses`` liegt.

    Webhooks treffen dicht hintereinander ein und werden parallel bearbeitet; ein verspäteter
    Zwischenstand darf einen Endstand nie überschreiben.
    """
    result = session.execute(
        update(DocumentSignature)
        .where(DocumentSignature.id == signature.id, DocumentSignature.status.in_(statuses))
        .values(**values)
        .execution_options(synchronize_session=False)
    )
    session.refresh(signature)
    return result.rowcount == 1


def _finish(
    session: Session,
    signature: DocumentSignature,
    status: str,
    action: str,
    changed_by: str,
    payload: dict[str, Any],
) -> None:
    if _claim(session, signature, status):
        _audit(
            session, signature, action, changed_by, {"document_id": signature.document_id} | payload
        )


def _store_signed_document(
    session: Session,
    signature: DocumentSignature,
    content: bytes,
    *,
    changed_by: str,
    app_config: Mapping[str, Any],
) -> Document:
    previous = signature.document
    file_name = f"{PurePath(previous.file_name).stem}_unterschrieben.pdf"[-255:]
    return replace_document_version(
        session=session,
        previous=previous,
        content=content,
        file_name=file_name,
        mime_type="application/pdf",
        capture_source=CAPTURE_SOURCE_SIGNATURE,
        changed_by=changed_by,
        upload_dir=app_config["DOCUMENT_UPLOAD_DIR"],
        audit_extra={"document_signature_id": signature.id},
    )


# ---------------------------------------------------------------------------
# Lesen
# ---------------------------------------------------------------------------


def find_by_external_id(session: Session, external_id: str) -> DocumentSignature | None:
    return session.scalar(
        select(DocumentSignature).where(DocumentSignature.external_id == external_id)
    )


def list_signatures(
    session: Session,
    company_id: int,
    *,
    status: str | None = None,
    document_id: int | None = None,
    limit: int = 50,
) -> list[DocumentSignature]:
    stmt = select(DocumentSignature).where(DocumentSignature.company_id == company_id)
    if status == "open":
        stmt = stmt.where(DocumentSignature.status.in_(OPEN_SIGNATURE_STATUSES))
    elif status:
        stmt = stmt.where(DocumentSignature.status == status)
    if document_id:
        stmt = stmt.where(
            (DocumentSignature.document_id == document_id)
            | (DocumentSignature.signed_document_id == document_id)
        )
    stmt = stmt.order_by(DocumentSignature.id.desc()).limit(max(1, min(limit, 200)))
    return list(session.scalars(stmt))


def open_signatures_by_document(
    session: Session, document_ids: list[int]
) -> dict[int, DocumentSignature]:
    if not document_ids:
        return {}
    return {
        signature.document_id: signature
        for signature in session.scalars(
            select(DocumentSignature).where(
                DocumentSignature.document_id.in_(document_ids),
                DocumentSignature.status.in_(OPEN_SIGNATURE_STATUSES),
            )
        )
    }


def signature_dict(signature: DocumentSignature) -> dict[str, Any]:
    return {
        "id": signature.id,
        "company_id": signature.company_id,
        "document_id": signature.document_id,
        "document_file_name": signature.document.file_name,
        "signed_document_id": signature.signed_document_id,
        "status": signature.status,
        "status_label": STATUS_LABELS[signature.status],
        "placement": signature.placement,
        "sequential": signature.sequential,
        "title": signature.title,
        "message": signature.message,
        "recipients": signature.recipients,
        "editor_url": signature.editor_url if signature.status == STATUS_DRAFT else None,
        "error": signature.error,
        "created_by": signature.created_by,
        "created_at": _iso(signature.created_at),
        "checked_at": _iso(signature.checked_at),
        "finished_at": _iso(signature.finished_at),
    }


def _audit(
    session: Session,
    signature: DocumentSignature,
    action: str,
    changed_by: str,
    payload: dict[str, Any],
) -> None:
    log_audit_event(
        session=session,
        tenant_id=signature.tenant_id,
        company_id=signature.company_id,
        entity_type="document_signature",
        entity_id=str(signature.id),
        action=action,
        changed_by=changed_by,
        payload=payload,
    )


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _aware(value: datetime) -> datetime:
    return value if value.tzinfo else value.replace(tzinfo=timezone.utc)


def _iso(value: datetime | None) -> str | None:
    return _aware(value).isoformat() if value else None
