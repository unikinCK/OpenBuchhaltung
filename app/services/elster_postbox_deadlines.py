"""Bekanntgabe und Rechtsbehelfsfrist der Bescheide aus dem ELSTER-Postfach (ADR-011).

Ein zum Abruf bereitgestellter Bescheid gilt am vierten Tag nach der Bereitstellung als bekannt
gegeben (§ 122a Abs. 4 AO), ob er abgerufen wurde oder nicht. Mit der Bekanntgabe beginnt die
Einspruchsfrist von einem Monat (§ 355 AO). Gerechnet wird mit derselben Funktion wie beim
Einspruch (``tax_office_messages.objection_deadline``), damit beide Stellen dasselbe Datum nennen.

Tag der Bereitstellung: ELSTER liefert im Postfach kein eigenes Feld dafür. Das ``bescheiddatum``
ist das Versanddatum; vorher lässt sich der Bescheid nicht abrufen. Fehlt es, steht am Eintrag das
Erstelldatum des Absenders, das nie nach der Bereitstellung liegt; die Frist endet dann eher zu
früh als zu spät. Liefert ELSTER gar kein Datum, zählt der Tag, an dem OpenBuchhaltung das
Dokument zum ersten Mal im Postfach gesehen hat. Das ist eine Schätzung und so gekennzeichnet.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import asdict, dataclass
from datetime import date, datetime, timedelta, timezone
from typing import Any
from zoneinfo import ZoneInfo

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.services.elster_nachricht_xml import KIND_OBJECTION
from app.services.elster_postbox_xml import DOCUMENT_TYPES
from app.services.tax_office_messages import OBJECTABLE_NOTICES, STATUS_SENT, objection_deadline
from domain.models import ElsterPostboxItem, TaxOfficeMessage

# Verwaltungsakte, gegen die ein Rechtsbehelf mit Monatsfrist läuft. Mitteilungen und
# Rückmeldungen fehlen: Sie setzen keine Frist in Gang.
DEADLINE_NOTICES = OBJECTABLE_NOTICES | {
    "DivaBescheidGrundsteuer",
    "Gewerbesteuerbescheid",
    "DivaAdvVA",
    "DivaErlassVA",
    "VerbindlicheAuskunft",
    "VerbindlicheZusage",
    "WIdNrVA",
}

STATUS_RUNNING = "laeuft"
STATUS_DRAFT = "einspruch_entwurf"
STATUS_OBJECTED = "einspruch_uebermittelt"
STATUS_EXPIRED = "abgelaufen"
STATUS_LABELS = {
    STATUS_RUNNING: "Frist läuft",
    STATUS_DRAFT: "Frist läuft, Einspruch im Entwurf",
    STATUS_OBJECTED: "Einspruch übermittelt",
    STATUS_EXPIRED: "Frist abgelaufen",
}
# So lange bleiben abgelaufene Fristen in der Übersicht.
LOOKBACK_DAYS = 90
TIMEZONE = ZoneInfo("Europe/Berlin")
NOTE = (
    "Einspruchsfristen: Orientierung ohne Gewähr, keine Rechtsberatung. Ein elektronisch "
    "bereitgestellter Bescheid gilt am vierten Tag nach der Bereitstellung als bekannt gegeben "
    "(§ 122a Abs. 4 AO), auch ohne Abruf; danach läuft ein Monat (§ 355 AO). Als Tag der "
    "Bereitstellung gilt das Bescheiddatum, das ELSTER mitliefert. Landesfeiertage können die "
    "Frist verlängern. Fehlt die Rechtsbehelfsbelehrung oder ist sie falsch, gilt ein Jahr "
    "(§ 356 AO). Gegen Bescheide der Gemeinde richtet sich der Rechtsbehelf nach deren Belehrung."
)


@dataclass(frozen=True, slots=True)
class NoticeDeadline:
    item_id: int
    title: str
    document_type: str
    environment: str
    # ``stored`` (als Beleg abgelegt) oder ``review`` (Zuordnung zur Gesellschaft noch offen).
    item_status: str
    provided_on: date
    # ELSTER hat kein Datum geliefert; gerechnet ab dem ersten Abruf.
    provided_on_estimated: bool
    notified_on: date
    ends_on: date
    days_left: int
    status: str
    # Einspruch über „Nachrichten ans Finanzamt“ möglich (nicht bei Bescheiden der Gemeinde).
    objection_possible: bool
    objection_id: int | None
    document_id: int | None

    @property
    def running(self) -> bool:
        return self.status in (STATUS_RUNNING, STATUS_DRAFT)

    def as_dict(self) -> dict[str, Any]:
        return {
            **asdict(self),
            "document_type_label": DOCUMENT_TYPES.get(self.document_type, self.document_type),
            "provided_on": self.provided_on.isoformat(),
            "notified_on": self.notified_on.isoformat(),
            "ends_on": self.ends_on.isoformat(),
            "status_label": STATUS_LABELS[self.status],
            "running": self.running,
        }


def _first_seen(item: ElsterPostboxItem) -> date:
    created = item.created_at or datetime.now(timezone.utc)
    if created.tzinfo is None:  # SQLite liefert naive Zeitstempel (UTC)
        created = created.replace(tzinfo=timezone.utc)
    return created.astimezone(TIMEZONE).date()


def notice_period(item: ElsterPostboxItem) -> tuple[date, bool, date, date] | None:
    """(Bereitstellung, geschätzt?, Bekanntgabe, Fristende); ``None`` ohne Rechtsbehelfsfrist."""
    if item.document_type not in DEADLINE_NOTICES or item.status not in ("stored", "review"):
        return None
    provided = item.document_date or _first_seen(item)
    deadline = objection_deadline({"delivery": "mail", "assessment_date": provided.isoformat()})
    return provided, item.document_date is None, deadline.notified_on, deadline.ends_on


def notice_deadlines(
    session: Session,
    company_id: int,
    *,
    as_of: date | None = None,
    environment: str | None = None,
    items: Sequence[ElsterPostboxItem] | None = None,
) -> list[NoticeDeadline]:
    """Fristen aller Bescheide aus dem Postfach der Gesellschaft, nach Fristende sortiert.

    ``environment``: nur Dokumente dieser ELSTER-Umgebung (Testdokumente gehören nicht in die
    Fristenübersicht eines Echtbetriebs). ``items``: schon geladene Einträge statt aller.
    """
    as_of = as_of or datetime.now(TIMEZONE).date()
    if items is None:
        items = list(
            session.scalars(
                select(ElsterPostboxItem).where(ElsterPostboxItem.company_id == company_id)
            )
        )
    periods = [
        (item, period)
        for item in items
        if (environment is None or item.environment == environment)
        and (period := notice_period(item)) is not None
    ]
    document_ids = {doc_id for item, _ in periods for doc_id in item.document_ids or []}
    objections: dict[int, TaxOfficeMessage] = {}
    if document_ids:
        for message in session.scalars(
            select(TaxOfficeMessage)
            .where(
                TaxOfficeMessage.company_id == company_id,
                TaxOfficeMessage.kind == KIND_OBJECTION,
                TaxOfficeMessage.notice_document_id.in_(document_ids),
            )
            .order_by(TaxOfficeMessage.id)
        ):
            known = objections.get(message.notice_document_id)
            # Ein übermittelter Einspruch zählt vor einem Entwurf.
            if known is None or known.status != STATUS_SENT:
                objections[message.notice_document_id] = message
    result = []
    for item, (provided, estimated, notified, ends) in periods:
        found = [
            objections[doc_id] for doc_id in item.document_ids or [] if doc_id in objections
        ]
        objection = next((m for m in found if m.status == STATUS_SENT), found[0] if found else None)
        if objection is not None and objection.status == STATUS_SENT:
            status = STATUS_OBJECTED
        elif ends < as_of:
            status = STATUS_EXPIRED
        else:
            status = STATUS_DRAFT if objection is not None else STATUS_RUNNING
        result.append(
            NoticeDeadline(
                item_id=item.id,
                title=item.title,
                document_type=item.document_type,
                environment=item.environment,
                item_status=item.status,
                provided_on=provided,
                provided_on_estimated=estimated,
                notified_on=notified,
                ends_on=ends,
                days_left=(ends - as_of).days,
                status=status,
                objection_possible=item.document_type in OBJECTABLE_NOTICES,
                objection_id=objection.id if objection is not None else None,
                document_id=next(iter(item.document_ids or []), None),
            )
        )
    return sorted(result, key=lambda entry: (entry.ends_on, entry.item_id))


def recent_notice_deadlines(
    session: Session,
    company_id: int,
    *,
    as_of: date | None = None,
    environment: str | None = None,
) -> list[NoticeDeadline]:
    """Laufende Fristen und solche, die vor höchstens ``LOOKBACK_DAYS`` Tagen endeten."""
    as_of = as_of or datetime.now(TIMEZONE).date()
    earliest = as_of - timedelta(days=LOOKBACK_DAYS)
    return [
        entry
        for entry in notice_deadlines(
            session, company_id, as_of=as_of, environment=environment
        )
        if entry.ends_on >= earliest
    ]
