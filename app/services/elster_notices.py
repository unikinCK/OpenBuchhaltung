"""Pflichthinweise zu ELSTER/ERiC und ihre Bestätigung je Benutzer (ADR-011).

Der ERiC-Lizenzvertrag verlangt, dass Endnutzer vor der Nutzung das Datenschutzschreiben der
Steuerverwaltung zur Kenntnis nehmen und das bestätigen (§ 5 Abs. 1), dazu Hinweise auf den
Datenschutz (§ 5 Abs. 2), die Datensicherung (§ 5 Abs. 8) und die Protokolldateien (§ 15).

Bestätigt wird je Benutzer und Fassung. Ohne Bestätigung ruft OpenBuchhaltung ERiC für diesen
Benutzer nicht auf, weder zum Prüfen noch zum Senden. Ändert sich ein Text, bekommt
``NOTICE_VERSION`` einen neuen Wert; dann müssen alle neu bestätigen.
"""

from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Mapping
from datetime import datetime, timezone
from functools import lru_cache
from pathlib import Path

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.services.audit_log import log_audit_event
from domain.models import ElsterNoticeAcknowledgement, User

NOTICE_VERSION = "2026-12"
# Wortlaut aus Anhang 2 des ERiC-Lizenzvertrags (Stand des Schreibens: 1. Juli 2021).
_GDPR_LETTER_PATH = (
    Path(__file__).resolve().parents[2] / "data" / "elster" / "dsgvo-information.md"
)

NOTICE_REQUIRED_MESSAGE = (
    "Vor der Nutzung von ERiC muss jeder Benutzer die ELSTER-Hinweise zu Datenschutz und "
    "Protokolldateien selbst bestätigen (Umsatzsteuer → ELSTER-Hinweise)."
)

# Wortlaut nach § 5 Abs. 2 des ERiC-Lizenzvertrags.
_PRIVACY_NOTICE = (
    "Mit dieser Software werden personenbezogene Daten im Sinne des Art. 4 Nr. 1 "
    "Datenschutzgrundverordnung (DSGVO) und Art. 9 Abs. 1 DSGVO zum Zwecke der Verarbeitung "
    "erhoben. Neben den reinen Daten, die zur Steuerveranlagung benötigt werden, erhebt die "
    "Software Daten über die Art des Betriebssystems des Nutzers und übermittelt diese an die "
    "Finanzverwaltung. Diese Daten werden benötigt, um die ordnungsgemäße Verarbeitung der "
    "Daten sicherzustellen und Fehlern im Verarbeitungsprozess vorzubeugen. Die Nutzung der "
    "Daten erfolgt im Rahmen des Art. 6 Abs. 1 UAbs. 1 Buchst. e i.V.m. Abs. 3 UAbs. 1 "
    "Buchst. b DSGVO i.V.m. bundes- bzw. landesgesetzlicher Steuergesetze durch die "
    "Finanzverwaltung und nur für den genannten Zweck."
)
_LOG_NOTICE = (
    "Beim Prüfen und Übermitteln erstellt ERiC, die Software der Finanzverwaltung, "
    "Protokolldateien. ERiC läuft auf dem Server dieser OpenBuchhaltung-Instanz, nicht auf "
    "Ihrem Gerät; dort werden auch die Protokolldateien gespeichert. Hat der Betreiber kein "
    "Protokollverzeichnis eingerichtet, werden sie nach jedem Aufruf gelöscht.\n\n"
    "Die Protokolldateien können personenbezogene Daten enthalten. An den Softwarehersteller "
    "oder die Finanzverwaltung werden sie nur im Supportfall und nur mit Ihrer ausdrücklichen "
    "Erlaubnis weitergegeben."
)
_BACKUP_NOTICE = (
    "Sichern Sie Ihre Daten regelmäßig. Dazu gehören die Buchhaltung, die festgehaltenen "
    "Meldungen und die Übermittlungsprotokolle mit den Transfertickets. Zuständig ist der "
    "Betreiber dieser Instanz; fragen Sie ihn, wenn Sie nicht wissen, ob Sicherungen laufen."
)


class ElsterNoticeError(ValueError):
    """Die Bestätigung ist unvollständig oder gilt nicht der aktuellen Fassung."""


@lru_cache(maxsize=1)
def elster_notices() -> tuple[dict[str, str], ...]:
    """Alle Hinweise in Anzeigereihenfolge; Texte in einfachem Markdown."""
    return (
        {
            "id": "privacy",
            "title": "Datenschutzhinweis durch die Finanzverwaltung",
            "text": _PRIVACY_NOTICE,
        },
        {"id": "log_files", "title": "Protokolldateien", "text": _LOG_NOTICE},
        {"id": "backup", "title": "Datensicherung", "text": _BACKUP_NOTICE},
        {
            "id": "gdpr_letter",
            "title": "Datenschutzschreiben der Steuerverwaltung",
            "text": _GDPR_LETTER_PATH.read_text(encoding="utf-8").strip(),
        },
    )


@lru_cache(maxsize=1)
def notices_sha256() -> str:
    """Fingerabdruck der angezeigten Texte; steht als Nachweis an jeder Bestätigung."""
    content = json.dumps(elster_notices(), ensure_ascii=False, sort_keys=True)
    return hashlib.sha256(content.encode("utf-8")).hexdigest()


def notice_blocks(text: str) -> list[dict[str, object]]:
    """Zerlegt den Text für die Vorlage in Überschriften, Absätze und Listen."""
    blocks: list[dict[str, object]] = []
    for line in text.splitlines():
        if not line.strip():
            continue
        if heading := re.match(r"(#{1,3}) (.+)", line):
            blocks.append({"kind": f"h{len(heading[1])}", "text": heading[2]})
        elif item := re.match(r"( *)- (.+)", line):
            entry = {"text": item[2], "nested": bool(item[1])}
            if blocks and blocks[-1]["kind"] == "list":
                blocks[-1]["entries"].append(entry)  # type: ignore[attr-defined]
            else:
                blocks.append({"kind": "list", "entries": [entry]})
        else:
            blocks.append({"kind": "p", "text": line.strip()})
    return blocks


def get_acknowledgement(
    session: Session, username: str | None
) -> ElsterNoticeAcknowledgement | None:
    """Bestätigung der aktuellen Fassung durch diesen Benutzer."""
    if not username:
        return None
    return session.scalar(
        select(ElsterNoticeAcknowledgement)
        .join(User, User.id == ElsterNoticeAcknowledgement.user_id)
        .where(
            User.username == username,
            ElsterNoticeAcknowledgement.notice_version == NOTICE_VERSION,
        )
    )


def eric_notice_missing(
    session: Session, username: str | None, config: Mapping[str, object]
) -> bool:
    """Ob ERiC für diesen Benutzer gesperrt ist, weil seine Bestätigung fehlt.

    Ohne eingebundenes ERiC gibt es nichts zu bestätigen; dann meldet der Transport selbst,
    was in der Einrichtung fehlt.
    """
    if not str(config.get("ELSTER_ERIC_LIBRARY_PATH") or "").strip():
        return False
    return get_acknowledgement(session, username) is None


def serialize_notice_status(
    acknowledgement: ElsterNoticeAcknowledgement | None,
) -> dict[str, object]:
    acknowledged_at = acknowledgement.acknowledged_at if acknowledgement else None
    if acknowledged_at is not None and acknowledged_at.tzinfo is None:
        acknowledged_at = acknowledged_at.replace(tzinfo=timezone.utc)
    return {
        "version": NOTICE_VERSION,
        "acknowledged": acknowledgement is not None,
        "acknowledged_at": acknowledged_at.isoformat() if acknowledged_at else None,
    }


def acknowledge_notices(
    *, session: Session, user_id: int, version: str, confirmed: bool
) -> ElsterNoticeAcknowledgement:
    """Hält fest, dass der Benutzer die aktuelle Fassung zur Kenntnis genommen hat. Ohne Commit."""
    if confirmed is not True:
        raise ElsterNoticeError("Bitte bestätigen Sie, dass Sie die Hinweise gelesen haben.")
    if version != NOTICE_VERSION:
        raise ElsterNoticeError(
            "Die Hinweise wurden geändert. Bitte lesen Sie die aktuelle Fassung "
            f"({NOTICE_VERSION}) und bestätigen Sie erneut."
        )
    user = session.get(User, user_id)
    if user is None:
        raise ElsterNoticeError("Benutzer nicht gefunden.")
    existing = get_acknowledgement(session, user.username)
    if existing is not None:
        return existing
    acknowledgement = ElsterNoticeAcknowledgement(
        user_id=user.id,
        notice_version=NOTICE_VERSION,
        notice_sha256=notices_sha256(),
        acknowledged_at=datetime.now(timezone.utc),
    )
    try:
        with session.begin_nested():
            session.add(acknowledgement)
    except IntegrityError:
        # Zweiter Klick im selben Moment: Die erste Bestätigung gilt.
        existing = get_acknowledgement(session, user.username)
        if existing is None:
            raise
        return existing
    # Benutzer ohne Mandant haben keine Audit-Kette; Nachweis ist dann allein die Bestätigung.
    if user.tenant_id is not None:
        log_audit_event(
            session=session,
            tenant_id=user.tenant_id,
            company_id=None,
            entity_type="elster_notice_acknowledgement",
            entity_id=str(acknowledgement.id),
            action="acknowledged",
            changed_by=user.username,
            payload={
                "notice_version": acknowledgement.notice_version,
                "notice_sha256": acknowledgement.notice_sha256,
            },
        )
    return acknowledgement
