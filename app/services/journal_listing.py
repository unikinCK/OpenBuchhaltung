"""Kompakte Buchungsliste: das Nötige zum Prüfen vieler Buchungen, seitenweise.

Die ausführliche Liste (``GET /journal-entries``) braucht je Buchung rund 1.800 Zeichen. Zum
Durchsehen genügen Nummer, Datum, Text, Konten mit Betrag, Steuercode, Partner, Zahl der Belege und
der Storno-Bezug. Kontonamen stehen einmal je Seite statt in jeder Zeile.
"""

from __future__ import annotations

from collections.abc import Iterable
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.services.documents import documents_by_journal_entry
from app.services.result_pages import RESULT_PAGE_CHARS, json_chars
from domain.models import JournalEntry

MAX_TEXT = 160
# Eröffnungsbilanz oder Abschluss berühren hunderte Konten; eine Buchung füllt sonst die Seite.
MAX_LINES = 40


def short_text(text: str | None, limit: int = MAX_TEXT) -> str:
    text = " ".join((text or "").split())
    return text if len(text) <= limit else text[: limit - 1] + "…"


def _compact_line(line) -> dict[str, str]:
    values = {"account": line.account.code}
    if line.debit_amount:
        values["debit"] = str(line.debit_amount)
    if line.credit_amount:
        values["credit"] = str(line.credit_amount)
    if line.tax_code is not None:
        values["tax_code"] = line.tax_code.code
    return values


def compact_entry(
    entry: JournalEntry, *, documents: int, reversal_of: str | None, reversed_by: str | None
) -> dict[str, Any]:
    """Eine Buchung in Kurzform; leere Angaben fehlen, ``documents`` steht immer da."""
    lines = sorted(entry.lines, key=lambda line: line.line_number)
    partners = dict.fromkeys(line.partner.name for line in lines if line.partner is not None)
    optional = {
        "service_date": (
            entry.service_date.isoformat()
            if entry.service_date and entry.service_date != entry.entry_date
            else None
        ),
        "partners": list(partners),
        "reversal_of": reversal_of,
        "reversed_by": reversed_by,
        "more_lines": max(0, len(lines) - MAX_LINES),
    }
    return {
        "id": entry.id,
        "posting_number": entry.posting_number,
        "entry_date": entry.entry_date.isoformat(),
        "description": short_text(entry.description),
        "documents": documents,
        **{key: value for key, value in optional.items() if value},
        "lines": [_compact_line(line) for line in lines[:MAX_LINES]],
    }


def compact_page(
    session: Session, entries: Iterable[JournalEntry], *, max_chars: int = RESULT_PAGE_CHARS
) -> tuple[list[dict[str, Any]], dict[str, str]]:
    """So viele Buchungen, wie in eine Seite passen, und die Namen ihrer Konten."""
    entries = list(entries)
    ids = [entry.id for entry in entries]
    documents = documents_by_journal_entry(session, ids)
    original_ids = {entry.reversal_of_id for entry in entries if entry.reversal_of_id}
    numbers = dict(
        session.execute(
            select(JournalEntry.id, JournalEntry.posting_number).where(
                JournalEntry.id.in_(original_ids)
            )
        ).all()
    )
    reversed_by = dict(
        session.execute(
            select(JournalEntry.reversal_of_id, JournalEntry.posting_number).where(
                JournalEntry.reversal_of_id.in_(ids)
            )
        ).all()
    )
    page: list[dict[str, Any]] = []
    accounts: dict[str, str] = {}
    used = 0
    for entry in entries:
        item = compact_entry(
            entry,
            documents=len(documents.get(entry.id, [])),
            reversal_of=numbers.get(entry.reversal_of_id),
            reversed_by=reversed_by.get(entry.id),
        )
        shown = {line["account"] for line in item["lines"]}
        names = {
            line.account.code: short_text(line.account.name, 60)
            for line in entry.lines
            if line.account.code in shown and line.account.code not in accounts
        }
        used += json_chars(item) + json_chars(names)
        if page and used > max_chars:
            break
        page.append(item)
        accounts.update(names)
    return page, accounts
