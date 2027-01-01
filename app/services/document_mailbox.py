"""Belegpostfach: Anhänge aus einem IMAP-Ordner als Belege übernehmen (ADR-018).

Ein Administrator richtet je Gesellschaft einen Ordner ein. Der Abruf (von Hand oder durch
``flask document-mailbox-fetch --loop``, Compose-Dienst ``document-mailbox``) liest neue Mails
und legt PDF-, JPEG- und PNG-Anhänge sowie XML-Rechnungen als Belege ohne Buchung ab. Im
Postfach ändert er nichts; was verarbeitet ist, steht in ``document_mailbox_message``.

Mails stammen von Fremden. Deshalb gilt: Was eine Datei ist, entscheidet ihr Inhalt, nicht ihr
Name. Größe und Anzahl sind begrenzt, Archive werden nicht entpackt, Links nie abgerufen, der
Mailtext wird weder gespeichert noch angezeigt. Absender und Betreff stehen nur im Protokoll
des Belegpostfachs, nicht an den Belegen, damit sie nicht über die Belegliste in den Kontext
von Obi geraten.
"""

from __future__ import annotations

import base64
import hashlib
import logging
import re
import time
import unicodedata
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, timezone
from email import message_from_bytes, policy
from email.message import EmailMessage
from pathlib import Path
from typing import Any
from uuid import uuid4
from zoneinfo import ZoneInfo

from cryptography.fernet import Fernet, InvalidToken
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.kdf.hkdf import HKDF
from sqlalchemy import func, select
from sqlalchemy.orm import Session, selectinload

from app.services.audit_log import log_audit_event
from app.services.documents import (
    CAPTURE_SOURCE_EMAIL,
    document_content_error_code,
    document_file_metadata,
)
from app.services.einvoice_import import parse_einvoice
from app.services.imap_client import (
    DEFAULT_PORTS,
    SECURITY_LABELS,
    SECURITY_SSL,
    ImapAccess,
    ImapAuthError,
    ImapError,
    ImapSession,
    MessageInfo,
)
from domain.models import (
    Company,
    Document,
    DocumentMailbox,
    DocumentMailboxAttachment,
    DocumentMailboxMessage,
)

logger = logging.getLogger(__name__)

AUDIT_ENTITY = "document_mailbox"
LOCAL_TIMEZONE = ZoneInfo("Europe/Berlin")
_HKDF_INFO = b"openbuchhaltung:document-mailbox-password:v1"

STATUS_OK = "ok"
STATUS_ERROR = "error"
STATUS_LABELS = {STATUS_OK: "erfolgreich", STATUS_ERROR: "Fehler"}
PAUSE_AUTH_FAILED = "auth_failed"
PAUSE_PASSWORD_UNREADABLE = "password_unreadable"
PAUSE_LABELS = {
    PAUSE_AUTH_FAILED: "Anmeldung abgelehnt",
    PAUSE_PASSWORD_UNREADABLE: "Passwort nicht lesbar",
}
MESSAGE_STATUS_LABELS = {
    "stored": "übernommen",
    "duplicate": "schon vorhanden",
    "rejected": "nicht übernommen",
    "empty": "ohne Anhang",
}

DEFAULT_INTERVAL_MINUTES = 60
MIN_INTERVAL_MINUTES = 5
MAX_INTERVAL_MINUTES = 24 * 60
CHECK_INTERVAL_SECONDS = 60
# Ohne Lauf seit so langer Zeit läuft der Dienst offenbar nicht.
STALE_AFTER = timedelta(hours=30)

# Ein Abruf von Hand läuft in einem Web-Request; der Rest folgt beim nächsten Abruf.
MANUAL_MAX_MESSAGES = 50
MANUAL_TIME_BUDGET_SECONDS = 60.0
AUTO_MAX_MESSAGES = 1000
AUTO_TIME_BUDGET_SECONDS = 900.0
# Base64 macht Anhänge um ein Drittel größer; Platz für mehrere Anhänge in einer Mail.
MAX_MESSAGE_BYTES = 40 * 1024 * 1024
MAX_PARTS = 200
MAX_ATTACHMENTS = 30
MESSAGE_LIMIT = 1000


class DocumentMailboxError(ValueError):
    """Das Belegpostfach lässt sich so nicht einrichten oder abrufen."""


@dataclass(slots=True)
class MailboxResult:
    """Ergebnis eines Abrufs."""

    status: str = STATUS_OK
    messages: int = 0
    stored: int = 0
    duplicates: int = 0
    rejected: int = 0
    remaining: int = 0
    # Mails im Ordner, die vor dem eingestellten Beginn eingingen.
    older: int = 0
    errors: list[str] = field(default_factory=list)
    document_ids: list[int] = field(default_factory=list)

    def text(self) -> str:
        parts = list(self.errors)
        if self.stored:
            parts.append(f"{self.stored} neue(r) Beleg(e) aus {self.messages} E-Mail(s).")
        elif self.messages:
            parts.append(f"{self.messages} E-Mail(s) gelesen, keine neuen Belege.")
        elif not self.errors:
            parts.append("Keine neuen E-Mails.")
        if self.duplicates:
            parts.append(f"{self.duplicates} Anhang/Anhänge schon vorhanden.")
        if self.rejected:
            parts.append(f"{self.rejected} Anhang/Anhänge nicht übernommen, siehe Protokoll.")
        if self.older:
            parts.append(f"{self.older} ältere E-Mail(s) vor dem Beginn ausgelassen.")
        if self.remaining:
            parts.append(f"{self.remaining} E-Mail(s) folgen beim nächsten Abruf.")
        return " ".join(parts)

    def to_dict(self) -> dict[str, Any]:
        return {
            "status": self.status,
            "message": self.text(),
            "messages": self.messages,
            "stored": self.stored,
            "duplicates": self.duplicates,
            "rejected": self.rejected,
            "remaining": self.remaining,
            "older": self.older,
            "document_ids": self.document_ids,
        }


# ---------------------------------------------------------------------------
# Hilfen
# ---------------------------------------------------------------------------


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _aware(value: datetime) -> datetime:
    # SQLite liefert naive Zeitstempel (UTC).
    return value if value.tzinfo else value.replace(tzinfo=timezone.utc)


def _iso(value: datetime | None) -> str | None:
    return _aware(value).isoformat() if value is not None else None


def _fernet(secret_key: str | None) -> Fernet:
    if not secret_key:
        raise DocumentMailboxError(
            "SECRET_KEY fehlt, das Passwort kann nicht verschlüsselt werden."
        )
    derived = HKDF(algorithm=hashes.SHA256(), length=32, salt=None, info=_HKDF_INFO).derive(
        str(secret_key).encode("utf-8")
    )
    return Fernet(base64.urlsafe_b64encode(derived))


def _encrypt(password: str, secret_key: str | None) -> str:
    return _fernet(secret_key).encrypt(password.encode("utf-8")).decode("ascii")


def _decrypt(token: str, secret_key: str | None) -> str | None:
    try:
        return _fernet(secret_key).decrypt(token.encode("ascii")).decode("utf-8")
    except (InvalidToken, ValueError):
        return None


def _clean(value: object, limit: int) -> str | None:
    """Fremder Text für Anzeige und Datenbank: ohne Steuer- und Richtungszeichen, gekürzt."""
    text = "".join(
        " " if char in "\t\r\n" else char
        for char in str(value or "")
        if char in "\t\r\n" or not unicodedata.category(char).startswith("C")
    )
    return " ".join(text.split())[:limit] or None


def _session(access: ImapAccess, config: Mapping[str, Any]) -> ImapSession:
    return ImapSession(access, allowed_hosts=config.get("DOCUMENT_MAILBOX_ALLOWED_HOSTS"))


def fetch_interval(config: Mapping[str, Any]) -> timedelta:
    """Abstand der automatischen Abrufe."""
    raw = config.get("DOCUMENT_MAILBOX_INTERVAL_MINUTES") or DEFAULT_INTERVAL_MINUTES
    try:
        minutes = int(raw)
    except (TypeError, ValueError):
        minutes = 0
    if not MIN_INTERVAL_MINUTES <= minutes <= MAX_INTERVAL_MINUTES:
        raise DocumentMailboxError(
            f"DOCUMENT_MAILBOX_INTERVAL_MINUTES „{raw}“ muss eine Zahl von "
            f"{MIN_INTERVAL_MINUTES} bis {MAX_INTERVAL_MINUTES} sein."
        )
    return timedelta(minutes=minutes)


# ---------------------------------------------------------------------------
# Einrichten
# ---------------------------------------------------------------------------


def get_mailbox(session: Session, company_id: int) -> DocumentMailbox | None:
    return session.scalar(select(DocumentMailbox).where(DocumentMailbox.company_id == company_id))


def _audit(
    session: Session, mailbox: DocumentMailbox, action: str, changed_by: str, **payload
) -> None:
    log_audit_event(
        session=session,
        tenant_id=mailbox.tenant_id,
        company_id=mailbox.company_id,
        entity_type=AUDIT_ENTITY,
        entity_id=str(mailbox.id),
        action=action,
        changed_by=changed_by,
        payload=payload,
    )


def _text_setting(settings: Mapping[str, Any], name: str, label: str, default: str | None) -> str:
    value = settings.get(name)
    if value is not None and not isinstance(value, str):
        raise DocumentMailboxError(f"{label} muss ein Text sein.")
    value = (value or "").strip() or (default or "")
    if not value:
        raise DocumentMailboxError(f"{label} fehlt.")
    if len(value) > 255 or any(unicodedata.category(char).startswith("C") for char in value):
        raise DocumentMailboxError(f"{label} ist ungültig.")
    return value


def _resolve_access(
    mailbox: DocumentMailbox | None, settings: Mapping[str, Any], secret_key: str | None
) -> ImapAccess:
    """Zugang aus den Eingaben, fehlende Felder aus dem gespeicherten Postfach.

    Das gespeicherte Passwort gilt nur für Server, Port, Verschlüsselung und Benutzer, für die
    es eingegeben wurde. Sonst ließe es sich an einen fremden Server schicken.
    """
    host = _text_setting(settings, "host", "Der Mailserver", mailbox and mailbox.host).lower()
    username = _text_setting(
        settings, "username", "Der Benutzer", mailbox and mailbox.username
    )
    security = settings.get("security") or (mailbox.security if mailbox else SECURITY_SSL)
    if security not in DEFAULT_PORTS:
        raise DocumentMailboxError("Die Verschlüsselung muss ssl (TLS) oder starttls sein.")
    port = settings.get("port")
    if port in (None, ""):
        same = mailbox is not None and mailbox.security == security
        port = mailbox.port if same else DEFAULT_PORTS[security]
    try:
        port = int(port)
    except (TypeError, ValueError):
        port = 0
    if not 1 <= port <= 65535:
        raise DocumentMailboxError("Der Port ist ungültig.")

    password = settings.get("password")
    if password is not None and not isinstance(password, str):
        raise DocumentMailboxError("Das Passwort muss ein Text sein.")
    if password:
        if len(password) > 500 or any(char in password for char in "\0\r\n"):
            raise DocumentMailboxError("Das Passwort enthält unzulässige Zeichen.")
    elif mailbox is None:
        raise DocumentMailboxError("Das Passwort fehlt.")
    elif (host, port, security, username) != (
        mailbox.host,
        mailbox.port,
        mailbox.security,
        mailbox.username,
    ):
        raise DocumentMailboxError(
            "Server, Port, Verschlüsselung oder Benutzer sind geändert. Bitte dafür das Passwort "
            "neu eingeben."
        )
    else:
        password = _decrypt(mailbox.password_encrypted, secret_key)
        if password is None:
            raise DocumentMailboxError(
                "Das gespeicherte Passwort ist nicht mehr lesbar. Bitte neu eingeben."
            )
    return ImapAccess(host=host, port=port, security=security, username=username, password=password)


def _fetch_since(settings: Mapping[str, Any], mailbox: DocumentMailbox | None) -> date | None:
    if "fetch_since" not in settings:
        return mailbox.fetch_since if mailbox else datetime.now(LOCAL_TIMEZONE).date()
    value = settings["fetch_since"]
    if value in (None, ""):
        return None
    try:
        return date.fromisoformat(str(value))
    except ValueError as exc:
        raise DocumentMailboxError("Der Beginn muss ein Datum sein (JJJJ-MM-TT).") from exc


def check_mailbox(
    session: Session, *, company_id: int, settings: Mapping[str, Any], config: Mapping[str, Any]
) -> dict[str, Any]:
    """Meldet sich probeweise an und liefert die Ordner; speichert nichts."""
    mailbox = get_mailbox(session, company_id)
    access = _resolve_access(mailbox, settings, config.get("SECRET_KEY"))
    folder = str(settings.get("folder") or "").strip()
    # Beendet die Lesetransaktion, bevor der Netzaufruf beginnt.
    session.commit()
    messages = None
    try:
        with _session(access, config) as imap:
            folders = imap.folders()
            if folder and folder in folders:
                messages = imap.open_folder(folder)[1]
    except ImapError as exc:
        raise DocumentMailboxError(str(exc)) from exc
    return {
        "company_id": company_id,
        "ok": True,
        "folders": folders,
        "folder": folder or None,
        "folder_exists": folder in folders if folder else None,
        "messages": messages,
    }


def save_mailbox(
    session: Session,
    *,
    company: Company,
    settings: Mapping[str, Any],
    changed_by: str,
    config: Mapping[str, Any],
) -> DocumentMailbox:
    """Prüft Anmeldung und Ordner und speichert den Zugang erst danach. Mit Commit."""
    company_id, tenant_id = company.id, company.tenant_id
    mailbox = get_mailbox(session, company_id)
    secret_key = config.get("SECRET_KEY")
    access = _resolve_access(mailbox, settings, secret_key)
    folder = _text_setting(settings, "folder", "Der Ordner", mailbox and mailbox.folder)
    fetch_since = _fetch_since(settings, mailbox)
    encrypted = _encrypt(access.password, secret_key)
    session.commit()
    try:
        with _session(access, config) as imap:
            imap.open_folder(folder)
    except ImapError as exc:
        raise DocumentMailboxError(f"Nicht gespeichert: {exc}") from exc

    mailbox = session.scalar(
        select(DocumentMailbox)
        .where(DocumentMailbox.company_id == company_id)
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    created = mailbox is None
    if mailbox is None:
        mailbox = DocumentMailbox(tenant_id=tenant_id, company_id=company_id, auto_fetch=False)
        session.add(mailbox)
    password_changed = created or bool(settings.get("password"))
    mailbox.host = access.host
    mailbox.port = access.port
    mailbox.security = access.security
    mailbox.username = access.username
    mailbox.password_encrypted = encrypted
    mailbox.folder = folder
    mailbox.fetch_since = fetch_since
    # Die Anmeldung hat gerade geklappt.
    mailbox.paused_reason = None
    if mailbox.last_status == STATUS_ERROR:
        mailbox.last_status = mailbox.last_message = None
    mailbox.changed_by = changed_by[:120]
    mailbox.changed_at = _now()
    session.flush()
    _audit(
        session,
        mailbox,
        "created" if created else "updated",
        changed_by,
        host=mailbox.host,
        port=mailbox.port,
        security=mailbox.security,
        username=mailbox.username,
        folder=mailbox.folder,
        fetch_since=fetch_since.isoformat() if fetch_since else None,
        password_changed=password_changed,
    )
    session.commit()
    return mailbox


def delete_mailbox(session: Session, *, company_id: int, changed_by: str) -> bool:
    """Entfernt den Zugang samt Passwort. Belege und Protokoll bleiben. Mit Commit."""
    mailbox = session.scalar(
        select(DocumentMailbox).where(DocumentMailbox.company_id == company_id).with_for_update()
    )
    if mailbox is None:
        return False
    _audit(
        session,
        mailbox,
        "deleted",
        changed_by,
        host=mailbox.host,
        username=mailbox.username,
        folder=mailbox.folder,
    )
    session.delete(mailbox)
    session.commit()
    return True


def set_auto_fetch(
    session: Session, *, company_id: int, enabled: bool, changed_by: str
) -> DocumentMailbox:
    """Schaltet den automatischen Abruf ein oder aus. Mit Commit."""
    mailbox = session.scalar(
        select(DocumentMailbox).where(DocumentMailbox.company_id == company_id).with_for_update()
    )
    if mailbox is None:
        raise DocumentMailboxError("Für diese Gesellschaft ist kein Belegpostfach eingerichtet.")
    if mailbox.auto_fetch != enabled:
        mailbox.auto_fetch = enabled
        mailbox.changed_by = changed_by[:120]
        mailbox.changed_at = _now()
        _audit(session, mailbox, "auto_fetch_on" if enabled else "auto_fetch_off", changed_by)
    session.commit()
    return mailbox


# ---------------------------------------------------------------------------
# Stand
# ---------------------------------------------------------------------------


def _stale(mailbox: DocumentMailbox, at: datetime) -> bool:
    if not mailbox.auto_fetch or mailbox.paused_reason:
        return False
    reference = _aware(mailbox.changed_at)
    if mailbox.last_run_at is not None:
        reference = max(reference, _aware(mailbox.last_run_at))
    return at - reference > STALE_AFTER


def mailbox_failing(session: Session, company_id: int, *, now: datetime | None = None) -> bool:
    """Automatischer Abruf eingeschaltet, aber angehalten, gescheitert oder ohne Läufe."""
    mailbox = get_mailbox(session, company_id)
    return bool(
        mailbox
        and mailbox.auto_fetch
        and (
            mailbox.paused_reason
            or mailbox.last_status == STATUS_ERROR
            or _stale(mailbox, now or _now())
        )
    )


def mailbox_status(
    session: Session, company_id: int, config: Mapping[str, Any], *, now: datetime | None = None
) -> dict[str, Any]:
    """Zugang ohne Passwort und Stand des letzten Abrufs; für Oberfläche, REST und MCP."""
    try:
        interval = int(fetch_interval(config).total_seconds() // 60)
    except DocumentMailboxError:
        interval = None
    mailbox = get_mailbox(session, company_id)
    if mailbox is None:
        return {"company_id": company_id, "configured": False, "interval_minutes": interval}
    return {
        "company_id": company_id,
        "configured": True,
        "host": mailbox.host,
        "port": mailbox.port,
        "security": mailbox.security,
        "security_label": SECURITY_LABELS.get(mailbox.security, mailbox.security),
        "username": mailbox.username,
        "password_stored": True,
        "folder": mailbox.folder,
        "fetch_since": mailbox.fetch_since.isoformat() if mailbox.fetch_since else None,
        "auto_fetch": mailbox.auto_fetch,
        "interval_minutes": interval,
        "paused": mailbox.paused_reason is not None,
        "paused_reason": mailbox.paused_reason,
        "paused_label": PAUSE_LABELS.get(mailbox.paused_reason or ""),
        "stale": _stale(mailbox, now or _now()),
        "last_run_at": _iso(mailbox.last_run_at),
        "last_status": mailbox.last_status,
        "last_status_label": STATUS_LABELS.get(mailbox.last_status or ""),
        "last_message": mailbox.last_message,
        "changed_by": mailbox.changed_by,
        "changed_at": _iso(mailbox.changed_at),
    }


def list_mailbox_messages(
    session: Session,
    *,
    company_id: int,
    document_id: int | None = None,
    limit: int = 50,
    offset: int = 0,
) -> tuple[list[DocumentMailboxMessage], int]:
    """Protokoll der verarbeiteten Mails, neueste zuerst, und ihre Gesamtzahl.

    ``document_id``: nur Mails, aus denen dieser Beleg stammt oder die ihn erneut enthielten.
    """
    scope = DocumentMailboxMessage.company_id == company_id
    if document_id is not None:
        scope &= DocumentMailboxMessage.attachments.any(
            DocumentMailboxAttachment.document_id == document_id
        )
    total = session.scalar(select(func.count(DocumentMailboxMessage.id)).where(scope)) or 0
    rows = session.scalars(
        select(DocumentMailboxMessage)
        .where(scope)
        .options(selectinload(DocumentMailboxMessage.attachments))
        .order_by(DocumentMailboxMessage.id.desc())
        .limit(limit)
        .offset(offset)
    )
    return list(rows), total


def serialize_mailbox_message(message: DocumentMailboxMessage) -> dict[str, Any]:
    return {
        "id": message.id,
        "folder": message.folder,
        "message_id": message.message_id,
        "sender": message.sender,
        "subject": message.subject,
        "sent_at": _iso(message.sent_at),
        "received_at": _iso(message.received_at),
        "status": message.status,
        "status_label": MESSAGE_STATUS_LABELS.get(message.status, message.status),
        "reason": message.reason,
        "fetched_at": _iso(message.fetched_at),
        "fetched_by": message.fetched_by,
        "attachments": [
            {
                "file_name": item.file_name,
                "size_bytes": item.size_bytes,
                "status": item.status,
                "status_label": MESSAGE_STATUS_LABELS.get(item.status, item.status),
                "reason": item.reason,
                "document_id": item.document_id,
            }
            for item in message.attachments
        ],
    }


# ---------------------------------------------------------------------------
# Mail auswerten
# ---------------------------------------------------------------------------

_SIGNATURES = (
    (b"%PDF-", "application/pdf", (".pdf",)),
    (b"\xff\xd8\xff", "image/jpeg", (".jpg", ".jpeg")),
    (b"\x89PNG\r\n\x1a\n", "image/png", (".png",)),
)
_XML_TYPES = {"application/xml", "text/xml"}
# Technische Teile, die niemand als Anhang sieht.
_TECHNICAL_TYPES = {
    "application/pkcs7-signature",
    "application/x-pkcs7-signature",
    "application/pgp-signature",
    "application/pgp-encrypted",
    "message/delivery-status",
}
_SIZE_REASONS = {
    "too_large": "Die Datei ist zu groß.",
    "too_small": "Die Datei ist zu klein für einen Beleg.",
    "signature_mismatch": "Der Inhalt passt nicht zum Dateityp.",
}


@dataclass(slots=True)
class _Attachment:
    file_name: str
    content: bytes = b""
    mime_type: str = ""
    document_date: date | None = None
    # Gesetzt: nicht übernehmen.
    reason: str | None = None


@dataclass(slots=True)
class _Mail:
    message_key: str
    message_id: str | None = None
    sender: str | None = None
    subject: str | None = None
    sent_at: datetime | None = None
    attachments: list[_Attachment] = field(default_factory=list)
    reason: str | None = None


def _header(message: EmailMessage, name: str) -> str:
    try:
        return str(message.get(name) or "")
    except Exception:  # fehlerhafte Kopfzeilen lassen den Parser scheitern
        return ""


def _sent_at(message: EmailMessage) -> datetime | None:
    try:
        value = message["date"].datetime
        return _aware(value).astimezone(timezone.utc) if value else None
    except Exception:  # fehlt, unlesbar oder außerhalb des Kalenders
        return None


def _file_name(raw: object, suffixes: tuple[str, ...]) -> str:
    name = _clean(raw, 1000) or ""
    name = re.split(r"[\\/]", name)[-1]
    name = re.sub(r'[<>:"|?*]+', "-", name).strip(" .")
    stem, dot, extension = name.rpartition(".")
    if dot and len(extension) <= 5:
        name, extension = stem, f".{extension.lower()}"
    else:
        extension = ""
    if suffixes and extension not in suffixes:
        # Die Endung folgt dem Inhalt: aus „rechnung.exe“ mit PDF-Inhalt wird „rechnung.exe.pdf“.
        name, extension = f"{name}{extension}", suffixes[0]
    return f"{name[:140].strip(' .') or 'Anhang'}{extension}"


def _classify(content: bytes, declared: str, raw_name: object, config) -> _Attachment:
    """Bestimmt den Dateityp am Inhalt und prüft Größe und Lesbarkeit."""
    mime_type, suffixes, document_date = "", (), None
    for signature, candidate, endings in _SIGNATURES:
        if content.startswith(signature):
            mime_type, suffixes = candidate, endings
            break
    if not mime_type and (
        declared in _XML_TYPES or str(raw_name or "").strip().lower().endswith(".xml")
    ):
        mime_type, suffixes = "application/xml", (".xml",)
    attachment = _Attachment(
        file_name=_file_name(raw_name, suffixes), content=content, mime_type=mime_type
    )
    if not mime_type:
        attachment.reason = "Nur PDF, JPG, PNG und XML-Rechnungen werden übernommen."
        return attachment
    error = document_content_error_code(
        mime_type=mime_type,
        content_head=content[:8],
        content_size=len(content),
        max_bytes=config.get("DOCUMENT_MAX_UPLOAD_BYTES"),
        min_bytes=config.get("DOCUMENT_MIN_UPLOAD_BYTES"),
    )
    if error:
        attachment.reason = _SIZE_REASONS[error]
    elif mime_type == "application/xml":
        if b"<!DOCTYPE" in content or b"<!ENTITY" in content:
            attachment.reason = "XML-Dateien mit DOCTYPE werden nicht gelesen."
            return attachment
        try:
            document_date = parse_einvoice(content).issue_date
        except (ValueError, ArithmeticError, LookupError, RecursionError):
            attachment.reason = "Die XML-Datei ist keine lesbare E-Rechnung."
    attachment.document_date = document_date
    return attachment


def _embedded_images(message: EmailMessage) -> set[int]:
    """Bilder, die der HTML-Text einbettet (Logos, Signaturen): keine Anhänge."""
    embedded: set[int] = set()
    for part in message.walk():
        if part.get_content_type() != "multipart/related":
            continue
        for child in part.iter_parts():
            if child.get_content_maintype() == "image" and child.get("content-id"):
                embedded.add(id(child))
    return embedded


def _parse_attachments(message: EmailMessage, config) -> list[_Attachment]:
    attachments: list[_Attachment] = []
    embedded = _embedded_images(message)
    for index, part in enumerate(message.walk()):
        if index >= MAX_PARTS or len(attachments) >= MAX_ATTACHMENTS:
            attachments.append(
                _Attachment(
                    file_name="weitere Anhänge",
                    reason="Die E-Mail hat zu viele Anhänge; die übrigen wurden nicht gelesen.",
                )
            )
            break
        if part.is_multipart() or id(part) in embedded:
            continue
        declared = part.get_content_type()
        name = part.get_filename()
        if declared in _TECHNICAL_TYPES:
            continue
        if not name and declared.startswith("text/") and declared not in _XML_TYPES:
            continue  # der Mailtext selbst
        content = part.get_payload(decode=True) or b""
        attachments.append(_classify(content, declared, name, config))
    return attachments


def _parse_mail(raw: bytes, info: MessageInfo, config: Mapping[str, Any]) -> _Mail:
    """Kopfdaten und Anhänge. Wirft nie: Eine kaputte Mail darf den Abruf nicht aufhalten."""
    message = None
    try:
        message = message_from_bytes(raw, _class=EmailMessage, policy=policy.default)
        headers = [_header(message, name) for name in ("message-id", "date", "from", "subject")]
    except Exception:
        logger.warning("E-Mail UID %s ist nicht lesbar.", info.uid, exc_info=True)
        headers = ["", "", "", ""]
    # Manche Programme vergeben dieselbe Message-ID mehrfach; deshalb zählen auch Datum,
    # Absender und Betreff. Ohne jede Kopfzeile entscheidet der Inhalt.
    identity = "\n".join(headers) if any(headers) else hashlib.sha256(raw).hexdigest()
    mail = _Mail(
        message_key=hashlib.sha256(identity.encode("utf-8", "replace")).hexdigest(),
        message_id=_clean(headers[0], 500),
        sender=_clean(headers[2], 320),
        subject=_clean(headers[3], 500),
    )
    if message is None:
        mail.reason = "Die E-Mail ist nicht lesbar."
        return mail
    mail.sent_at = _sent_at(message)
    try:
        mail.attachments = _parse_attachments(message, config)
    except Exception:
        logger.warning("Anhänge der E-Mail UID %s sind nicht lesbar.", info.uid, exc_info=True)
        mail.reason = "Die Anhänge der E-Mail sind nicht lesbar."
    return mail


# ---------------------------------------------------------------------------
# Abruf
# ---------------------------------------------------------------------------


class _MailboxChangedError(Exception):
    """Der Zugang wurde während des Abrufs geändert oder entfernt."""


def _source_key(mailbox: DocumentMailbox) -> str:
    identity = "\n".join((mailbox.host, mailbox.username.casefold(), mailbox.folder))
    return hashlib.sha256(identity.encode("utf-8")).hexdigest()


def _known_document(session: Session, company_id: int, file_sha256: str) -> Document | None:
    """Beleg mit diesem Inhalt, auch wenn ihn inzwischen eine neue Version ersetzt hat."""
    return session.scalar(
        select(Document)
        .where(Document.company_id == company_id, Document.file_sha256 == file_sha256)
        .order_by(Document.is_current.desc(), Document.id)
        .limit(1)
    )


def _store(
    session: Session,
    *,
    mailbox_id: int,
    source_key: str,
    uid_validity: int,
    info: MessageInfo,
    mail: _Mail,
    changed_by: str,
    config: Mapping[str, Any],
    result: MailboxResult,
) -> None:
    """Legt Belege und Protokolleintrag einer Mail gemeinsam ab. Mit Commit."""
    written: list[Path] = []
    try:
        # Die Sperre reiht gleichzeitige Abrufe desselben Postfachs hintereinander.
        mailbox = session.scalar(
            select(DocumentMailbox)
            .where(DocumentMailbox.id == mailbox_id)
            .with_for_update()
            .execution_options(populate_existing=True)
        )
        if mailbox is None or _source_key(mailbox) != source_key:
            raise _MailboxChangedError
        company_id, tenant_id = mailbox.company_id, mailbox.tenant_id
        scope = DocumentMailboxMessage.company_id == company_id
        if session.scalar(
            select(DocumentMailboxMessage.id).where(
                scope,
                DocumentMailboxMessage.source_key == source_key,
                DocumentMailboxMessage.uid_validity == uid_validity,
                DocumentMailboxMessage.uid == info.uid,
            )
        ):
            session.rollback()
            return
        seen_before = session.scalar(
            select(DocumentMailboxMessage.id)
            .where(scope, DocumentMailboxMessage.message_key == mail.message_key)
            .limit(1)
        )
        entry = DocumentMailboxMessage(
            tenant_id=tenant_id,
            company_id=company_id,
            source_key=source_key,
            folder=mailbox.folder,
            uid_validity=uid_validity,
            uid=info.uid,
            message_key=mail.message_key,
            message_id=mail.message_id,
            sender=mail.sender,
            subject=mail.subject,
            sent_at=mail.sent_at,
            received_at=info.received_at,
            size_bytes=info.size,
            status="empty",
            reason=mail.reason,
            fetched_by=changed_by[:120],
        )
        session.add(entry)
        session.flush()

        new_documents: list[Document] = []
        if seen_before is not None:
            entry.status = "duplicate"
            entry.reason = "Diese E-Mail wurde schon verarbeitet."
        else:
            target_dir = (
                Path(str(config["DOCUMENT_UPLOAD_DIR"])) / str(tenant_id) / str(company_id)
            )
            received = info.received_at or mail.sent_at or _now()
            mail_date = received.astimezone(LOCAL_TIMEZONE).date()
            for attachment in mail.attachments:
                row = DocumentMailboxAttachment(
                    file_name=attachment.file_name,
                    size_bytes=len(attachment.content),
                    status="rejected",
                    reason=attachment.reason,
                )
                entry.attachments.append(row)
                if attachment.reason:
                    continue
                metadata = document_file_metadata(attachment.content)
                row.file_sha256 = metadata.file_sha256
                document = _known_document(session, company_id, metadata.file_sha256)
                if document is not None:
                    row.status, row.document_id = "duplicate", document.id
                    continue
                target_dir.mkdir(parents=True, exist_ok=True)
                path = target_dir / f"{uuid4().hex}{Path(attachment.file_name).suffix}"
                written.append(path)
                path.write_bytes(attachment.content)
                document = Document(
                    tenant_id=tenant_id,
                    company_id=company_id,
                    file_name=attachment.file_name,
                    storage_key=str(path),
                    mime_type=attachment.mime_type,
                    file_sha256=metadata.file_sha256,
                    file_size_bytes=metadata.file_size_bytes,
                    document_date=attachment.document_date or mail_date,
                    capture_source=CAPTURE_SOURCE_EMAIL,
                )
                session.add(document)
                session.flush()
                row.status, row.document_id = "stored", document.id
                new_documents.append(document)
            states = {row.status for row in entry.attachments}
            if mail.reason:
                states.add("rejected")
            # Was neu ist, zählt vor dem, was fehlt; die Gründe stehen je Anhang.
            entry.status = next(
                (state for state in ("stored", "rejected", "duplicate") if state in states), "empty"
            )
        session.flush()
        for document in new_documents:
            log_audit_event(
                session=session,
                tenant_id=tenant_id,
                company_id=company_id,
                entity_type="document",
                entity_id=str(document.id),
                action="uploaded",
                changed_by=changed_by,
                payload={
                    "file_name": document.file_name,
                    "mime_type": document.mime_type,
                    "file_sha256": document.file_sha256,
                    "file_size_bytes": document.file_size_bytes,
                    "document_date": document.document_date.isoformat(),
                    "capture_source": CAPTURE_SOURCE_EMAIL,
                    # Absender und Betreff stehen nur im Protokoll des Belegpostfachs.
                    "document_mailbox_message_id": entry.id,
                },
            )
        counts = {
            state: sum(row.status == state for row in entry.attachments)
            for state in ("stored", "duplicate", "rejected")
        }
        document_ids = [document.id for document in new_documents]
        unreadable = int(bool(mail.reason) and seen_before is None)
        session.commit()
    except BaseException:
        session.rollback()
        for path in written:
            path.unlink(missing_ok=True)
        raise
    result.messages += 1
    result.stored += counts["stored"]
    result.duplicates += counts["duplicate"]
    result.rejected += counts["rejected"] + unreadable
    result.document_ids.extend(document_ids)


def _read_new_messages(
    session: Session,
    imap: ImapSession,
    *,
    mailbox_id: int,
    company_id: int,
    source_key: str,
    folder: str,
    fetch_since: date | None,
    changed_by: str,
    config: Mapping[str, Any],
    result: MailboxResult,
    max_messages: int,
    time_budget: float,
) -> None:
    uid_validity, total = imap.open_folder(folder)
    found = imap.search_since(fetch_since)
    result.older = max(total - len(found), 0) if fetch_since else 0
    known = set(
        session.scalars(
            select(DocumentMailboxMessage.uid).where(
                DocumentMailboxMessage.company_id == company_id,
                DocumentMailboxMessage.source_key == source_key,
                DocumentMailboxMessage.uid_validity == uid_validity,
            )
        )
    )
    session.commit()
    new = [uid for uid in found if uid not in known]
    started = time.monotonic()
    done = 0
    for info in imap.message_infos(new[:max_messages]):
        if time.monotonic() - started > time_budget:
            break
        done += 1
        if info.size > MAX_MESSAGE_BYTES:
            raw = None
        else:
            raw = imap.message(info.uid, max_bytes=MAX_MESSAGE_BYTES)
            if raw is None:
                continue  # inzwischen verschoben oder gelöscht
        if raw is None or len(raw) > MAX_MESSAGE_BYTES:
            mail = _Mail(
                message_key=hashlib.sha256(
                    f"{source_key}:{uid_validity}:{info.uid}".encode()
                ).hexdigest(),
                reason=f"Die E-Mail ist größer als {MAX_MESSAGE_BYTES // (1024 * 1024)} MB.",
            )
        else:
            mail = _parse_mail(raw, info, config)
        try:
            _store(
                session,
                mailbox_id=mailbox_id,
                source_key=source_key,
                uid_validity=uid_validity,
                info=info,
                mail=mail,
                changed_by=changed_by,
                config=config,
                result=result,
            )
        except OSError:
            # Nicht vermerkt: Der nächste Abruf versucht es wieder.
            logger.exception("Belege aus E-Mail UID %s nicht abgelegt", info.uid)
            result.errors.append("Ein Beleg ließ sich nicht speichern. Details im Server-Log.")
            break
    result.remaining = len(new) - done


def fetch_mailbox(
    session: Session,
    *,
    company_id: int,
    changed_by: str,
    config: Mapping[str, Any],
    max_messages: int = MANUAL_MAX_MESSAGES,
    time_budget: float = MANUAL_TIME_BUDGET_SECONDS,
    now: datetime | None = None,
) -> MailboxResult:
    """Liest neue Mails und legt ihre Anhänge als Belege ab. Mit Commits.

    Ein Fehler des Mailservers steht im Ergebnis und am Postfach, er wird nicht geworfen.
    """
    mailbox = get_mailbox(session, company_id)
    if mailbox is None:
        raise DocumentMailboxError("Für diese Gesellschaft ist kein Belegpostfach eingerichtet.")
    mailbox_id, source_key = mailbox.id, _source_key(mailbox)
    folder, fetch_since = mailbox.folder, mailbox.fetch_since
    result = MailboxResult()
    pause: str | None = None
    password = _decrypt(mailbox.password_encrypted, config.get("SECRET_KEY"))
    if password is None:
        pause = PAUSE_PASSWORD_UNREADABLE
        result.errors.append(
            "Das gespeicherte Passwort ist nicht mehr lesbar. Bitte den Zugang neu speichern."
        )
    else:
        access = ImapAccess(
            host=mailbox.host,
            port=mailbox.port,
            security=mailbox.security,
            username=mailbox.username,
            password=password,
        )
        session.commit()  # keine offene Transaktion während der Netzaufrufe
        try:
            with _session(access, config) as imap:
                _read_new_messages(
                    session,
                    imap,
                    mailbox_id=mailbox_id,
                    company_id=company_id,
                    source_key=source_key,
                    folder=folder,
                    fetch_since=fetch_since,
                    changed_by=changed_by,
                    config=config,
                    result=result,
                    max_messages=max_messages,
                    time_budget=time_budget,
                )
        except ImapAuthError as exc:
            pause = PAUSE_AUTH_FAILED
            result.errors.append(str(exc))
        except ImapError as exc:
            result.errors.append(str(exc))
        except _MailboxChangedError:
            result.errors.append("Der Zugang wurde während des Abrufs geändert.")
    if result.errors:
        result.status = STATUS_ERROR
    _finish(
        session,
        mailbox_id=mailbox_id,
        source_key=source_key,
        result=result,
        pause=pause,
        changed_by=changed_by,
        at=now or _now(),
    )
    return result


def _finish(
    session: Session,
    *,
    mailbox_id: int,
    source_key: str,
    result: MailboxResult,
    pause: str | None,
    changed_by: str,
    at: datetime,
) -> None:
    session.rollback()
    mailbox = session.scalar(
        select(DocumentMailbox)
        .where(DocumentMailbox.id == mailbox_id)
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    # Ein inzwischen geänderter Zugang bekommt das Ergebnis des alten nicht.
    if mailbox is None or _source_key(mailbox) != source_key:
        session.rollback()
        return
    mailbox.last_run_at = at
    mailbox.last_status = result.status
    mailbox.last_message = result.text()[:MESSAGE_LIMIT]
    # Nur eine gelungene Anmeldung hebt die Pause auf, kein bloßer Netzfehler.
    if result.status == STATUS_OK or pause is not None:
        if mailbox.paused_reason != pause:
            _audit(
                session,
                mailbox,
                "paused" if pause else "resumed",
                changed_by,
                paused_reason=pause or mailbox.paused_reason,
            )
            mailbox.paused_reason = pause
    session.commit()


def run_auto_fetches(
    session_factory: Callable[[], Session],
    *,
    config: Mapping[str, Any],
    company_id: int | None = None,
    only_due: bool = False,
    now: datetime | None = None,
) -> list[dict[str, Any]]:
    """Ruft alle Postfächer mit eingeschaltetem automatischem Abruf ab, jedes in eigener Sitzung.

    Angehaltene bleiben außen vor. ``only_due``: nur, wenn der letzte Abruf länger zurückliegt
    als das eingestellte Intervall.
    """
    at = now or _now()
    interval = fetch_interval(config)
    with session_factory() as session:
        query = select(DocumentMailbox).where(
            DocumentMailbox.auto_fetch.is_(True), DocumentMailbox.paused_reason.is_(None)
        )
        if company_id is not None:
            query = query.where(DocumentMailbox.company_id == company_id)
        company_ids = [
            mailbox.company_id
            for mailbox in session.scalars(query.order_by(DocumentMailbox.id))
            if not only_due
            or mailbox.last_run_at is None
            or at - _aware(mailbox.last_run_at) >= interval
        ]
    runs: list[dict[str, Any]] = []
    for current in company_ids:
        with session_factory() as session:
            try:
                result = fetch_mailbox(
                    session,
                    company_id=current,
                    changed_by="Belegpostfach (automatisch)",
                    config=config,
                    max_messages=AUTO_MAX_MESSAGES,
                    time_budget=AUTO_TIME_BUDGET_SECONDS,
                    now=now,
                )
            except DocumentMailboxError:
                continue  # inzwischen entfernt
            except Exception:  # ein Postfach darf die anderen nie aufhalten
                logger.exception("Abruf des Belegpostfachs der Gesellschaft %s", current)
                result = MailboxResult(
                    status=STATUS_ERROR,
                    errors=["Unerwarteter Fehler beim Abruf. Details stehen im Server-Log."],
                )
                session.rollback()
                mailbox = get_mailbox(session, current)
                if mailbox is not None:
                    _finish(
                        session,
                        mailbox_id=mailbox.id,
                        source_key=_source_key(mailbox),
                        result=result,
                        pause=None,
                        changed_by="Belegpostfach (automatisch)",
                        at=at,
                    )
        logger.info(
            "Belegpostfach Gesellschaft %s: %s, %s neue Belege",
            current,
            result.status,
            result.stored,
        )
        runs.append({"company_id": current, **result.to_dict()})
    return runs
