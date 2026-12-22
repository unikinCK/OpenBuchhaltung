"""Dokumente aus dem ELSTER-Postfach abholen und als Belege ablegen (ADR-011).

Reihenfolge je Dokument: herunterladen, als Beleg speichern und committen, erst dann bei ELSTER
bestätigen. ELSTER verlangt die Bestätigung binnen 24 Stunden nach dem Herunterladen; bleibt sie
aus, holt sie der nächste Abruf (oder ``confirm_postbox``) nach.

Ein Zertifikat kann Dokumente mehrerer Steuernummern sehen, auch private. Von selbst übernommen
wird deshalb nur, was die Steuernummer der Gesellschaft trägt. Fremde Steuernummern werden weder
geladen noch gespeichert; fehlt die Steuernummer, entscheidet ein Mensch.
"""

from __future__ import annotations

import re
import time
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from uuid import uuid4

from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.services.audit_log import log_audit_event
from app.services.document_categories import (
    create_document_category,
    find_document_category_by_name,
)
from app.services.documents import (
    CAPTURE_SOURCE_ELSTER,
    document_file_metadata,
    find_current_document_by_hash,
)
from app.services.elster import (
    ElsterError,
    ElsterNoticeRequiredError,
    EricElsterTransport,
    elster_eric_transport,
    elster_readiness,
    elster_xml_options,
)
from app.services.elster_certificates import (
    get_company_elster_certificate,
    serialize_company_elster_certificate,
)
from app.services.elster_notices import NOTICE_REQUIRED_MESSAGE, eric_notice_missing
from app.services.elster_postbox_xml import (
    CONFIRM_DATENART,
    CONFIRM_MAX_ITEMS,
    DOCUMENT_TYPES,
    POSTBOX_VERSION,
    QUERY_DATENART,
    PostboxEntry,
    build_postbox_confirm_xml,
    build_postbox_query_xml,
    parse_postbox_confirmation,
    parse_postbox_page,
)
from app.services.elster_xml import ElsterXmlError, elster_tax_number
from domain.models import Company, Document, DocumentCategory, ElsterPostboxItem

DOCUMENT_CATEGORY_NAME = "Steuerbescheid / Finanzamt"
# Ein Abruf läuft in einem Web-Request; der Rest folgt beim nächsten Abruf.
MAX_ITEMS_PER_RUN = 20
TIME_BUDGET_SECONDS = 60
MAX_PAGES = 20


@dataclass(slots=True)
class PostboxResult:
    environment: str
    stored: list[ElsterPostboxItem] = field(default_factory=list)
    # Wartet auf eine Entscheidung (Steuernummer unklar) bzw. ist eine Nachricht ohne Datei.
    review: int = 0
    messages: int = 0
    other_tax_numbers: int = 0
    remaining: int = 0
    unconfirmed: int = 0
    errors: list[str] = field(default_factory=list)


@dataclass(frozen=True, slots=True)
class _Access:
    company: Company
    environment: str
    transport: EricElsterTransport
    config: Mapping[str, object]
    changed_by: str

    @property
    def options(self):
        return elster_xml_options(environment=self.environment, config=self.config)


def _access(
    session: Session, company_id: int, changed_by: str, config: Mapping[str, object]
) -> _Access:
    company = session.get(Company, company_id)
    if company is None:
        raise ElsterError("Gesellschaft nicht gefunden.")
    status = serialize_company_elster_certificate(
        get_company_elster_certificate(session, company_id), company_id=company_id
    )
    readiness = elster_readiness(config, status)
    if not readiness["eric_validation_available"]:
        raise ElsterError(
            "Der Abruf braucht ERiC und die Hersteller-ID; beides richtet der Betreiber ein."
        )
    if eric_notice_missing(session, changed_by, config):
        raise ElsterNoticeRequiredError(NOTICE_REQUIRED_MESSAGE)
    if not readiness["certificate_exists"]:
        raise ElsterError("Für diese Gesellschaft fehlt ein gültiges ELSTER-Zertifikat.")
    return _Access(
        company=company,
        environment=str(readiness["environment"]),
        transport=elster_eric_transport(session, company_id, config),
        config=config,
        changed_by=changed_by,
    )


def _request(access: _Access, datenart: str, payload_xml: str) -> str:
    response = access.transport.execute(
        mode="send",
        payload_xml=payload_xml,
        datenart_version=f"{datenart}_{POSTBOX_VERSION}",
    )
    xml = str(response.get("server_response_xml") or "")
    # Bei abgelehnten Anfragen steht der Grund in der Antwort des Servers.
    if response.get("status") != "transmitted" and "<" not in xml:
        raise ElsterError(
            f"ELSTER-Postfach nicht erreichbar: {response.get('response_protocol') or 'Fehler'}"
        )
    if not xml:
        raise ElsterError("Der ERiC-Aufruf hat keine Antwort des Postfachs geliefert.")
    return xml


def _query(access: _Access, *, include_fetched: bool) -> list[PostboxEntry]:
    entries: dict[str, PostboxEntry] = {}
    after_id: str | None = None
    for _ in range(MAX_PAGES):
        page = parse_postbox_page(
            _request(
                access,
                QUERY_DATENART,
                build_postbox_query_xml(
                    sender=access.company.name[:100],
                    options=access.options,
                    include_fetched=include_fetched,
                    after_id=after_id,
                ),
            )
        )
        entries.update((entry.external_id, entry) for entry in page.entries)
        if not page.entries or not page.next_page_id or page.next_page_id == after_id:
            return list(entries.values())
        after_id = page.next_page_id
    raise ElsterError("Das ELSTER-Postfach enthält zu viele Einträge für einen Abruf.")


def _belongs_to_company(entry: PostboxEntry, company: Company, tax_number: str) -> bool | None:
    """``True`` eigene, ``False`` fremde Steuernummer, ``None`` nicht entscheidbar."""
    if entry.tax_number is None:
        return None
    if entry.tax_number in {tax_number, re.sub(r"\D", "", company.tax_number or "")}:
        return True
    # Gemeinden verwenden eigene Nummern; vergleichbar ist nur das 13-stellige ELSTER-Format.
    return False if len(entry.tax_number) == 13 else None


# ---------------------------------------------------------------------------
# Ablegen
# ---------------------------------------------------------------------------

_SIGNATURES = (
    (b"%PDF-", "application/pdf", ".pdf"),
    (b"\xff\xd8\xff", "image/jpeg", ".jpg"),
    (b"\x89PNG\r\n\x1a\n", "image/png", ".png"),
)


def _file_type(content: bytes, declared: str) -> tuple[str, str]:
    """MIME-Typ und Endung nach dem Inhalt; die Angabe des Absenders zählt nur bei Text."""
    for signature, mime_type, suffix in _SIGNATURES:
        if content.startswith(signature):
            return mime_type, suffix
    if content.removeprefix(b"\xef\xbb\xbf").lstrip().startswith(b"<?xml"):
        return "application/xml", ".xml"
    if declared == "text/csv":
        return "text/csv", ".csv"
    # Nichts wegwerfen: Mit dem Herunterladen muss der Empfang bestätigt werden.
    return "application/octet-stream", ".bin"


def _file_name(entry: PostboxEntry, index: int, suffix: str) -> str:
    name = entry.title if index == 0 else entry.files[index].name or f"{entry.title} {index + 1}"
    name = re.sub(r"\.\w{2,4}$", "", name)
    if entry.document_date:
        name = f"{name[:120]} vom {entry.document_date:%d.%m.%Y}"
    name = re.sub(r'[\x00-\x1f<>:"/\\|?*]+', "-", name).strip(" .-")
    return f"{name[:140] or 'ELSTER-Dokument'}{suffix}"


def _category(session: Session, company: Company, changed_by: str) -> DocumentCategory | None:
    category = find_document_category_by_name(
        session=session, company_id=company.id, name=DOCUMENT_CATEGORY_NAME
    )
    if category is not None:
        return category
    deactivated = session.scalar(
        select(DocumentCategory.id).where(
            DocumentCategory.company_id == company.id,
            func.lower(DocumentCategory.name) == DOCUMENT_CATEGORY_NAME.lower(),
        )
    )
    if deactivated is not None:
        return None
    return create_document_category(
        session=session, company=company, name=DOCUMENT_CATEGORY_NAME, changed_by=changed_by
    )


def _apply_entry(item: ElsterPostboxItem, entry: PostboxEntry) -> None:
    item.document_type = entry.document_type
    item.title = entry.title
    item.tax_number = (entry.tax_number or "")[:20] or None
    item.document_date = entry.document_date
    item.available_until = entry.available_until
    item.message = entry.message


def _new_item(access: _Access, entry: PostboxEntry, status: str) -> ElsterPostboxItem:
    item = ElsterPostboxItem(
        tenant_id=access.company.tenant_id,
        company_id=access.company.id,
        external_id=entry.external_id,
        environment=access.environment,
        status=status,
        document_ids=[],
    )
    _apply_entry(item, entry)
    return item


def _store(session: Session, access: _Access, entry: PostboxEntry) -> ElsterPostboxItem | None:
    """Lädt die Dateien und legt sie als Belege ab (mit Commit).

    ``None``, wenn ein gleichzeitiger Abruf schneller war.
    """
    contents = access.transport.fetch(
        [(file.object_id, file.size) for file in entry.files],
        hersteller_id=access.options.hersteller_id,
    )
    if not all(contents):
        raise ElsterError("ELSTER hat eine leere Datei geliefert.")
    company = access.company
    target_dir = (
        Path(str(access.config["DOCUMENT_UPLOAD_DIR"])) / str(company.tenant_id) / str(company.id)
    )
    written: list[Path] = []
    try:
        item = session.scalar(
            select(ElsterPostboxItem)
            .where(
                ElsterPostboxItem.company_id == company.id,
                ElsterPostboxItem.external_id == entry.external_id,
            )
            .with_for_update()
            .execution_options(populate_existing=True)
        )
        if item is None:
            item = _new_item(access, entry, "stored")
            session.add(item)
        elif item.status == "stored":
            session.rollback()
            return None
        else:
            _apply_entry(item, entry)
            item.environment = access.environment
            item.status = "stored"
        # Der eindeutige Schlüssel entscheidet zwischen gleichzeitigen Abrufen.
        session.flush()

        category = _category(session, company, access.changed_by)
        document_ids = []
        for index, (file, content) in enumerate(zip(entry.files, contents, strict=True)):
            metadata = document_file_metadata(content)
            # Schon von Hand hochgeladen: denselben Beleg verwenden.
            document = find_current_document_by_hash(
                session, company_id=company.id, file_sha256=metadata.file_sha256
            )
            if document is None:
                mime_type, suffix = _file_type(content, file.mime_type)
                target_dir.mkdir(parents=True, exist_ok=True)
                path = target_dir / f"{uuid4().hex}{suffix}"
                written.append(path)
                path.write_bytes(content)
                document = Document(
                    tenant_id=company.tenant_id,
                    company_id=company.id,
                    category_id=category.id if category else None,
                    file_name=_file_name(entry, index, suffix),
                    storage_key=str(path),
                    mime_type=mime_type,
                    file_sha256=metadata.file_sha256,
                    file_size_bytes=metadata.file_size_bytes,
                    document_date=entry.document_date,
                    capture_source=CAPTURE_SOURCE_ELSTER,
                )
                session.add(document)
                session.flush()
            if document.id not in document_ids:
                document_ids.append(document.id)
        item.document_ids = document_ids
        item.fetched_at = datetime.now(timezone.utc)
        item.fetched_by = access.changed_by
        session.flush()
        log_audit_event(
            session=session,
            tenant_id=company.tenant_id,
            company_id=company.id,
            entity_type="elster_postbox_item",
            entity_id=str(item.id),
            action="stored",
            changed_by=access.changed_by,
            payload={
                "external_id": item.external_id,
                "document_type": item.document_type,
                "title": item.title,
                "environment": item.environment,
                "document_ids": document_ids,
            },
        )
        session.commit()
        return item
    except IntegrityError:
        session.rollback()
        _unlink(written)
        return None
    except BaseException:
        session.rollback()
        _unlink(written)
        raise


def _unlink(paths: Sequence[Path]) -> None:
    for path in paths:
        path.unlink(missing_ok=True)


# ---------------------------------------------------------------------------
# Bestätigen
# ---------------------------------------------------------------------------


def _unconfirmed(session: Session, access: _Access) -> list[ElsterPostboxItem]:
    return list(
        session.scalars(
            select(ElsterPostboxItem)
            .where(
                ElsterPostboxItem.company_id == access.company.id,
                ElsterPostboxItem.environment == access.environment,
                ElsterPostboxItem.status == "stored",
                ElsterPostboxItem.confirmed_at.is_(None),
            )
            .order_by(ElsterPostboxItem.id)
        )
    )


def _confirm(session: Session, access: _Access, result: PostboxResult) -> None:
    """Bestätigt alle abgelegten Dokumente; Fehler bleiben am Eintrag für den nächsten Versuch."""
    items = _unconfirmed(session, access)
    for start in range(0, len(items), CONFIRM_MAX_ITEMS):
        batch = items[start : start + CONFIRM_MAX_ITEMS]
        try:
            outcome = parse_postbox_confirmation(
                _request(
                    access,
                    CONFIRM_DATENART,
                    build_postbox_confirm_xml(
                        sender=access.company.name[:100],
                        options=access.options,
                        external_ids=[item.external_id for item in batch],
                    ),
                )
            )
        except (ElsterError, ElsterXmlError) as exc:
            outcome = {item.external_id: str(exc) for item in batch}
        now = datetime.now(timezone.utc)
        for item in batch:
            error = outcome.get(item.external_id, "ELSTER hat den Empfang nicht bestätigt.")
            item.confirmed_at = None if error else now
            item.confirm_error = error[:300] if error else None
        session.commit()
    result.unconfirmed = sum(item.confirmed_at is None for item in items)


def confirm_postbox(
    *, session: Session, company_id: int, changed_by: str, config: Mapping[str, object]
) -> PostboxResult:
    """Holt nur ausstehende Bestätigungen nach."""
    access = _access(session, company_id, changed_by, config)
    result = PostboxResult(environment=access.environment)
    _confirm(session, access, result)
    return result


# ---------------------------------------------------------------------------
# Abruf
# ---------------------------------------------------------------------------


def fetch_postbox(
    *,
    session: Session,
    company_id: int,
    changed_by: str,
    config: Mapping[str, object],
    include_fetched: bool = False,
    take_over_ids: Sequence[int] = (),
) -> PostboxResult:
    """Fragt das Postfach ab und legt neue Dokumente als Belege ab. Mit Commits.

    ``take_over_ids``: nur diese Einträge mit Status ``review`` übernehmen, nichts sonst.
    ``include_fetched``: auch Dokumente, die schon jemand (z. B. ein anderes Programm mit
    demselben Zertifikat) abgeholt hat.
    """
    access = _access(session, company_id, changed_by, config)
    company = access.company
    result = PostboxResult(environment=access.environment)
    try:
        tax_number = elster_tax_number(company.tax_number, company.tax_office_number)
    except ElsterXmlError as exc:
        raise ElsterError(
            f"{exc} Ohne sie lassen sich die Dokumente der Gesellschaft nicht zuordnen."
        ) from exc

    wanted: set[str] | None = None
    if take_over_ids:
        wanted = set(
            session.scalars(
                select(ElsterPostboxItem.external_id).where(
                    ElsterPostboxItem.company_id == company.id,
                    ElsterPostboxItem.environment == access.environment,
                    ElsterPostboxItem.status == "review",
                    ElsterPostboxItem.id.in_(list(take_over_ids)),
                )
            )
        )
        if not wanted:
            raise ElsterError("Die gewählten Dokumente warten nicht mehr auf eine Übernahme.")

    # Beendet die Lesetransaktion, bevor der Netzaufruf beginnt.
    session.commit()
    try:
        entries = _query(access, include_fetched=include_fetched or wanted is not None)
    except ElsterXmlError as exc:
        raise ElsterError(str(exc)) from exc

    known = {
        item.external_id: item
        for item in session.scalars(
            select(ElsterPostboxItem).where(ElsterPostboxItem.company_id == company.id)
        )
    }
    to_store: list[PostboxEntry] = []
    waiting: set[str] = set()
    for entry in entries:
        item = known.get(entry.external_id)
        if item is not None and item.status == "stored":
            continue
        own = _belongs_to_company(entry, company, tax_number)
        if own is False:
            result.other_tax_numbers += 1
            continue
        if wanted is not None:
            if entry.external_id in wanted and entry.files:
                to_store.append(entry)
            continue
        if own and entry.files:
            to_store.append(entry)
            continue
        status = "review" if entry.files else "message"
        waiting.add(entry.external_id)
        if item is None:
            session.add(_new_item(access, entry, status))
        else:
            _apply_entry(item, entry)
            item.status = status
            item.environment = access.environment
    if wanted is None:
        keep = waiting | {entry.external_id for entry in to_store}
        # Was ELSTER nicht mehr anbietet, wartet auch hier nicht mehr.
        gone = [
            item
            for external_id, item in known.items()
            if item.status != "stored" and external_id not in keep
        ]
        for item in gone:
            session.delete(item)
    elif missing := wanted - {entry.external_id for entry in to_store}:
        result.errors.append(f"{len(missing)} Dokument(e) bietet ELSTER nicht mehr an.")
    try:
        session.commit()
    except IntegrityError:
        # Ein gleichzeitiger Abruf hat dieselben Einträge vorgemerkt.
        session.rollback()

    started = time.monotonic()
    for index, entry in enumerate(to_store):
        if index >= MAX_ITEMS_PER_RUN or time.monotonic() - started > TIME_BUDGET_SECONDS:
            result.remaining = len(to_store) - index
            break
        try:
            if (stored := _store(session, access, entry)) is not None:
                result.stored.append(stored)
        except (ElsterError, OSError) as exc:
            result.errors.append(f"{entry.title}: {exc}")
    _confirm(session, access, result)
    for item in list_postbox_items(session, company_id=company.id):
        result.review += item.status == "review"
        result.messages += item.status == "message"
    return result


# ---------------------------------------------------------------------------
# Lesen
# ---------------------------------------------------------------------------


def list_postbox_items(session: Session, *, company_id: int) -> list[ElsterPostboxItem]:
    return list(
        session.scalars(
            select(ElsterPostboxItem)
            .where(ElsterPostboxItem.company_id == company_id)
            .order_by(ElsterPostboxItem.id.desc())
        )
    )


def serialize_postbox_item(item: ElsterPostboxItem) -> dict[str, object]:
    def iso(value):
        return value.isoformat() if value else None

    return {
        "id": item.id,
        "company_id": item.company_id,
        "external_id": item.external_id,
        "environment": item.environment,
        "document_type": item.document_type,
        "document_type_label": DOCUMENT_TYPES.get(item.document_type, item.document_type),
        "title": item.title,
        "tax_number": item.tax_number,
        "document_date": iso(item.document_date),
        "available_until": iso(item.available_until),
        "message": item.message,
        "status": item.status,
        "document_ids": list(item.document_ids or []),
        "fetched_at": iso(item.fetched_at),
        "fetched_by": item.fetched_by,
        "confirmed_at": iso(item.confirmed_at),
        "confirm_error": item.confirm_error,
    }


def serialize_postbox_result(result: PostboxResult) -> dict[str, object]:
    return {
        "environment": result.environment,
        "stored": [serialize_postbox_item(item) for item in result.stored],
        "review": result.review,
        "messages": result.messages,
        "other_tax_numbers": result.other_tax_numbers,
        "remaining": result.remaining,
        "unconfirmed": result.unconfirmed,
        "errors": result.errors,
    }
