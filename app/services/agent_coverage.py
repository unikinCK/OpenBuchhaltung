"""Was ein Agent von den abgefragten Daten wirklich gesehen hat (ADR-017).

Ein Modell bemerkt ein gekürztes Ergebnis nicht zuverlässig und schreibt trotzdem „im ganzen
Zeitraum keine Auffälligkeit“. Das Programm zählt deshalb mit: je Abfrage, wie viele Datensätze es
gibt und wie viele ungekürzt beim Modell ankamen, über alle Seiten und Teilabfragen hinweg. Bleibt
eine Lücke, geht der Bericht einmal zurück, danach steht der Hinweis im Bericht.
"""

from __future__ import annotations

import json
from collections import Counter
from collections.abc import Iterable
from dataclasses import dataclass, field
from datetime import date
from typing import Any

from app.services.result_pages import ResultView
from app.services.tool_titles import tool_title

# Nachschlagewerke: Hier sucht ein Agent einzelne Angaben, statt etwas vollständig zu prüfen.
LOOKUP_TOOLS = frozenset(
    {
        "list_accounts",
        "list_companies",
        "list_document_categories",
        "list_partners",
        "list_tax_codes",
        "search_knowledge",
    }
)
# Angaben, die nur bestimmen, wie eine Liste geblättert und dargestellt wird.
_PAGING = frozenset({"company_id", "limit", "offset", "compact"})
_NOUNS = {
    "list_journal_entries": "Buchungen",
    "list_bank_transactions": "Bankumsätzen",
    "list_documents": "Belegen",
    "list_open_items": "offenen Posten",
}
MAX_NOTES = 5


def _item_keys(items: Iterable[Any]) -> list[str]:
    """Ein Schlüssel je Eintrag: die ID, sonst der Inhalt (gleiche Einträge durchgezählt)."""
    keys, used = [], Counter()
    for item in items:
        if isinstance(item, dict) and item.get("id") is not None:
            key = str(item["id"])
        else:
            key = json.dumps(item, sort_keys=True, ensure_ascii=False)
        used[key] += 1
        keys.append(key if used[key] == 1 else f"{key}#{used[key]}")
    return keys


def _day(value: Any) -> str | None:
    try:
        return f"{date.fromisoformat(str(value)):%d.%m.%Y}"
    except ValueError:
        return None


@dataclass(slots=True)
class _Query:
    name: str
    filters: dict[str, Any]
    total: int = 0
    known: set[str] = field(default_factory=set)
    # Gekürzt, aber ohne Liste, in der sich Einträge zählen ließen
    cut: bool = False


@dataclass(frozen=True, slots=True)
class Gap:
    """Eine Abfrage, deren Ergebnis der Agent nur zum Teil gesehen hat."""

    name: str
    filters: dict[str, Any]
    seen: int | None
    total: int | None

    def text(self) -> str:
        start, end = _day(self.filters.get("date_from")), _day(self.filters.get("date_to"))
        scope = [f"{start} bis {end}"] if start and end else []
        scope += [f"ab {start}"] if start and not end else []
        scope += [f"bis {end}"] if end and not start else []
        if set(self.filters) - {"date_from", "date_to"}:
            scope.append("gefiltert")
        where = f" ({', '.join(scope)})" if scope else ""
        if self.total is None:
            return f"„{tool_title(self.name)}“{where} nur gekürzt"
        noun = _NOUNS.get(self.name)
        if noun:
            return f"{self.seen} von {self.total} {noun}{where}"
        return f"{self.seen} von {self.total} Einträgen aus „{tool_title(self.name)}“{where}"


class ReadCoverage:
    """Zählt mit, welche Datensätze je Werkzeug vollständig beim Modell angekommen sind."""

    def __init__(self) -> None:
        self._queries: dict[str, _Query] = {}
        self._seen: dict[str, set[str]] = {}
        self._cut_calls: dict[str, ResultView] = {}
        # Abfragen, die wegen der Grenzen des Laufs nicht mehr stattfanden
        self.refused = 0

    @staticmethod
    def _call_key(name: str, arguments: dict[str, Any]) -> str:
        return f"{name}:{json.dumps(arguments, sort_keys=True, ensure_ascii=False, default=str)}"

    def record(self, name: str, arguments: dict[str, Any], view: ResultView) -> None:
        if name in LOOKUP_TOOLS:
            return
        if view.truncated:
            self._cut_calls[self._call_key(name, arguments)] = view
        filters = {
            key: value
            for key, value in arguments.items()
            if key not in _PAGING and value not in (None, "")
        }
        query = self._queries.setdefault(self._call_key(name, filters), _Query(name, filters))
        if not view.items:
            query.cut = view.truncated
            return
        keys = _item_keys(view.items)
        query.total = max(query.total, view.total)
        query.known.update(keys)
        self._seen.setdefault(name, set()).update(keys[: view.shown])

    def repeated_cut(self, name: str, arguments: dict[str, Any]) -> ResultView | None:
        """Das gekürzte Ergebnis, das genau dieser Aufruf schon einmal geliefert hat."""
        return self._cut_calls.get(self._call_key(name, arguments))

    def gaps(self) -> list[Gap]:
        result = []
        for query in self._queries.values():
            if query.cut:
                result.append(Gap(query.name, query.filters, None, None))
                continue
            # Was eine spätere, engere Abfrage vollständig gezeigt hat, zählt mit.
            unseen = len(query.known - self._seen.get(query.name, set()))
            unseen += max(0, query.total - len(query.known))
            if unseen:
                result.append(
                    Gap(query.name, query.filters, query.total - unseen, query.total)
                )
        return result

    def report_note(self) -> str | None:
        """Hinweis für den Anfang des Berichts; ``None``, wenn nichts fehlt."""
        gaps = list(dict.fromkeys(gap.text() for gap in self.gaps()))
        sentences = []
        if gaps:
            more = f" und {len(gaps) - MAX_NOTES} weitere Abfragen" * (len(gaps) > MAX_NOTES)
            sentences.append(f"Der Agent hat nur gelesen: {'; '.join(gaps[:MAX_NOTES])}{more}.")
        if self.refused:
            sentences.append(
                "Die Grenze des Laufs war erreicht; ausgefallene Abfragen: "
                f"{self.refused}."
            )
        if not sentences:
            return None
        return (
            f"**Unvollständige Datenbasis:** {' '.join(sentences)} Aussagen wie „nichts gefunden“ "
            "gelten nur für das, was gelesen wurde."
        )
