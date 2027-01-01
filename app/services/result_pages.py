"""Ergebnisse so zuschneiden, dass ein Sprachmodell sie vollständig bekommt.

Chat und Agenten kürzen ein Werkzeugergebnis nach einer festen Zahl von Zeichen
(``TOOL_RESULT_LLM_LIMIT``). Eine Seite fester Länge reicht deshalb nicht: Hundert Buchungen passen
mal hinein und mal nicht. Listen für Modelle enden hier, bevor die Grenze erreicht ist, und nennen
die Stelle, an der es weitergeht (``next_offset``).
"""

from __future__ import annotations

import json
from collections.abc import Iterable
from dataclasses import dataclass
from typing import Any

# Platz für die Einträge einer Seite; der Rest bis zur Grenze gehört den übrigen Feldern.
RESULT_PAGE_CHARS = 17_000


def json_chars(value: Any) -> int:
    """Länge als kompaktes JSON, wie Chat und Agenten es dem Modell geben."""
    return len(json.dumps(value, ensure_ascii=False, separators=(",", ":")))


def fitting(items: Iterable[Any], max_chars: int = RESULT_PAGE_CHARS) -> list[Any]:
    """Die ersten Einträge, die zusammen in ``max_chars`` passen, mindestens einer."""
    page: list[Any] = []
    used = 0
    for item in items:
        used += json_chars(item) + 1
        if page and used > max_chars:
            break
        page.append(item)
    return page


def next_offset(offset: int, shown: int, total: int) -> int | None:
    """Wo die nächste Seite beginnt; ``None`` nach der letzten."""
    return offset + shown if shown and offset + shown < total else None


@dataclass(frozen=True, slots=True)
class ResultView:
    """Was von einem Werkzeugergebnis beim Modell ankommt."""

    truncated: bool
    # Alle gelieferten Einträge der Liste im Ergebnis; ``shown`` davon passen ungekürzt hinein.
    items: tuple[Any, ...] = ()
    shown: int = 0
    # Trefferzahl über alle Seiten, soweit das Werkzeug sie nennt, sonst die gelieferten Einträge
    total: int = 0

    def note(self) -> str:
        """Satz für das Modell, wenn eine Liste abgeschnitten ist."""
        if not self.truncated or not self.items:
            return ""
        return f"Vollständig zu sehen sind {self.shown} von {self.total} Einträgen. "


def _records(value: Any) -> bool:
    return isinstance(value, list) and bool(value) and all(isinstance(row, dict) for row in value)


def view_result(text: str, limit: int) -> ResultView:
    """Findet im kompakten JSON die Liste der Datensätze und zählt, was vor ``limit`` endet."""
    truncated = len(text) > limit
    try:
        payload = json.loads(text)
    except ValueError:
        return ResultView(truncated)
    start, rows, total = 1, payload, None
    if isinstance(payload, dict):
        best = 0
        rows, position = None, 1
        for key, value in payload.items():
            value_start = position + json_chars(key) + 1
            size = json_chars(value)
            if _records(value) and size > best:
                best, rows, start = size, value, value_start + 1
            position = value_start + size + 1
        total = payload.get("total")
    if not _records(rows):
        return ResultView(truncated)
    shown, end = 0, start
    for row in rows:
        end += json_chars(row)
        if end > limit:
            break
        shown += 1
        end += 1  # Komma
    if isinstance(total, bool) or not isinstance(total, int) or total < len(rows):
        total = len(rows)
    return ResultView(truncated, tuple(rows), shown, total)
