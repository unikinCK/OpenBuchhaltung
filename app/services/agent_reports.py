"""Bericht eines Agenten: Das Modell urteilt, die Fakten setzt das Programm ein (ADR-017).

Der Agent gibt seinen Bericht mit dem Werkzeug ``submit_report`` ab. Worum es bei einem Fund
geht, nennt er nur als Verweis (Art und ID). Nummer, Datum, Partner, Betrag und Link stammen aus
der Datenbank; ein Verweis auf etwas, das es in der Gesellschaft nicht gibt, wird abgelehnt.
Gespeichert wird Markdown: UI, REST, MCP und KI-Chat zeigen denselben Text.
"""

from __future__ import annotations

import json
import re
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from decimal import Decimal
from typing import Any

from flask import current_app
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.services.booking_review import GROUP_LABELS, WITHOUT_DOCUMENT, booking_review
from app.services.liquidity import liquidity_forecast
from app.services.receipt_ocr import sanitize_text
from app.services.record_labels import record_label
from app.services.tax_deadlines import STATUS_LABELS, tax_deadlines
from app.services.tool_titles import TOOL_TITLES
from domain.formatting import format_amount
from domain.models import (
    Account,
    BankTransaction,
    BusinessPartner,
    Company,
    Document,
    FixedAsset,
    JournalEntry,
    OpenItem,
    PayrollEmployee,
    PayrollRun,
    SalesInvoice,
)

REPORT_TOOL = "submit_report"
PROPOSAL_REF = "vorschlag"

SEVERITIES = {"hoch": "dringend", "mittel": None, "niedrig": "Hinweis"}
MAX_FINDINGS = 40
MAX_REFS = 30
MAX_OVERVIEW_ROWS = 10


@dataclass(frozen=True, slots=True)
class RefType:
    model: type
    description: str
    # Spalte der sprechenden Nummer, die das Modell statt der ID nennen darf
    number: str | None = None
    link: Callable[[Any], tuple[str, dict[str, Any]]] | None = None


REF_TYPES: dict[str, RefType] = {
    "buchung": RefType(
        JournalEntry,
        "Buchung (ID oder Buchungsnummer)",
        "posting_number",
        lambda row: ("main.journal_entry_detail_page", {"journal_entry_id": row.id}),
    ),
    "bankumsatz": RefType(
        BankTransaction,
        "Bankumsatz (ID)",
        link=lambda row: ("main.bank_page", {"company_id": row.company_id}),
    ),
    "offener_posten": RefType(
        OpenItem,
        "offener Posten (ID)",
        link=lambda row: ("main.open_items_page", {"company_id": row.company_id}),
    ),
    "beleg": RefType(
        Document,
        "Beleg (ID)",
        link=lambda row: ("main.download_document", {"document_id": row.id}),
    ),
    "partner": RefType(
        BusinessPartner,
        "Geschäftspartner (ID)",
        link=lambda row: ("main.partner_detail_page", {"partner_id": row.id}),
    ),
    # IDs und Kontonummern sind beide Zahlen; gemeint ist immer die Kontonummer.
    "konto": RefType(
        Account,
        "Konto (Kontonummer, nicht die ID)",
        "code",
        lambda row: ("main.account_detail_page", {"account_id": row.id}),
    ),
    "lohnlauf": RefType(
        PayrollRun,
        "Lohnlauf (ID oder Monat JJJJ-MM)",
        "period_label",
        lambda row: ("main.payroll_page", {"company_id": row.company_id}),
    ),
    "mitarbeiter": RefType(
        PayrollEmployee,
        "Mitarbeiter (ID)",
        link=lambda row: ("main.payroll_employee_page", {"employee_id": row.id}),
    ),
    "anlagegut": RefType(
        FixedAsset,
        "Anlagegut (ID oder Anlagennummer)",
        "asset_number",
        lambda row: ("main.fixed_assets_page", {"company_id": row.company_id}),
    ),
    "ausgangsrechnung": RefType(
        SalesInvoice,
        "selbst geschriebene Rechnung (ID oder Rechnungsnummer)",
        "invoice_number",
        lambda row: ("main.sales_invoice_detail_page", {"invoice_id": row.id}),
    ),
}


def _day(value: str) -> str:
    year, month, day = value.split("-")
    return f"{day}.{month}.{year}"


def _liquidity_overview(session: Session, company: Company) -> str:
    forecast = liquidity_forecast(session, company)
    unit = "€" if company.currency_code == "EUR" else company.currency_code
    lines = [
        "### Liquidität je Woche",
        "",
        f"Kontostand heute: {format_amount(forecast['start_balance'])} {unit}. Beträge in {unit}.",
        "",
        "| Woche | Ein | Aus | Endstand |",
        "| --- | ---: | ---: | ---: |",
    ]
    lines += [
        f"| {_day(week['date_from'])} bis {_day(week['date_to'])} "
        f"| {format_amount(week['receipts'])} | {format_amount(week['payments'])} "
        f"| {format_amount(week['closing_balance'])} |"
        for week in forecast["weeks"]
    ]
    if Decimal(forecast["unscheduled_payables"]):
        lines += [
            "",
            f"Nicht eingerechnet, weil ohne Fälligkeit: "
            f"{format_amount(forecast['unscheduled_payables'])} {unit} auf den "
            "Lieferantenkonten ohne offenen Posten. Bis zum niedrigsten Stand bezahlt, läge er "
            f"bei {format_amount(forecast['lowest_with_unscheduled'])} {unit}.",
        ]
    path = _path("main.liquidity_page", {"company_id": company.id})
    if forecast["uncertain"]:
        lines += ["", "Nicht eingerechnet, weil unsicher:"]
        lines += [
            f"- {_escape(flow['text'])}: {format_amount(flow['amount'])} {unit}"
            for flow in forecast["uncertain"]
        ]
    return "\n".join([*lines, "", f"[Einzelne Zahlungen und Annahmen]({path})"])


def _deadline_overview(session: Session, company: Company) -> str:
    result = tax_deadlines(session, company)
    lines = [
        "### Steuerfristen",
        "",
        "| Frist | Meldung | Zeitraum | Zahllast | Stand |",
        "| --- | --- | --- | ---: | --- |",
    ]
    for item in result["deadlines"]:
        amount = f"{format_amount(item.amount)} €" if item.amount is not None else "–"
        late = f" ({-item.days_left} Tage überfällig)" if item.overdue else ""
        lines.append(
            f"| {item.due_date:%d.%m.%Y}{late} | {item.title} | {item.period} | {amount} "
            f"| {STATUS_LABELS[item.status]} |"
        )
    if not result["deadlines"]:
        return "### Steuerfristen\n\nEs steht keine laufende Anmeldung an."
    return "\n".join([*lines, "", *(f"- {note}" for note in result["notes"])])


def _booking_lines(rows: list[dict[str, Any]], show: Callable[[dict[str, Any]], str]) -> list[str]:
    lines = [f"- {show(row)}" for row in rows[:MAX_OVERVIEW_ROWS]]
    if len(rows) > MAX_OVERVIEW_ROWS:
        lines.append(f"- und {len(rows) - MAX_OVERVIEW_ROWS} weitere")
    return lines


def _booking_review_overview(session: Session, company: Company) -> str:
    """Was das Programm in allen Buchungen gefunden hat, gleich wie viel der Agent gelesen hat."""
    review = booking_review(session, company)
    groups, period = review["groups"], review["period"]
    unit = "€" if company.currency_code == "EUR" else company.currency_code
    fine = review["foreign_partners_fine"]

    def entry(row: dict[str, Any] | None) -> str:
        if row is None:
            return "unbekannt"
        path = _path("main.journal_entry_detail_page", {"journal_entry_id": row["id"]})
        return f"[{_escape(row['posting_number'])}]({path})"

    def detail(row: dict[str, Any]) -> str:
        parts = [_day(row["entry_date"]), f"{format_amount(row['amount'])} {unit}"]
        parts.append(_escape(row.get("partner") or row["description"]))
        return f"{entry(row)}, {', '.join(parts)}"

    def reversal(row: dict[str, Any]) -> str:
        text = f"{detail(row['reversal'])}: storniert {entry(row['original'])}"
        if "asset" in row:
            text += f", Anlagegut {_escape(row['asset']['number'])}"
            successor = row["successor_asset"]
            if successor:
                text += f", neu angelegt als {_escape(successor['number'])}"
            new = (successor or row)["rebooking"]
            text += (
                f", neu gebucht mit {entry(new)} über {format_amount(new['amount'])} {unit}"
                if new
                else ", noch nicht neu gebucht"
            )
        return text

    counted = [
        (GROUP_LABELS["duplicates"], str(len(groups["duplicates"]))),
        (GROUP_LABELS["missing_documents"], str(len(groups["missing_documents"]))),
        *(
            (GROUP_LABELS[name], f"{len(groups[name])} (kein Beleg nötig)")
            for name in WITHOUT_DOCUMENT
            if groups[name]
        ),
        (
            GROUP_LABELS["foreign_partners"],
            f"{len(groups['foreign_partners'])} (unauffällig: {fine['purchase']} Einkäufe, "
            f"{fine['sale']} Verkäufe)",
        ),
        (
            GROUP_LABELS["foreign_partners_caught_up"],
            str(len(groups["foreign_partners_caught_up"])),
        ),
        (GROUP_LABELS["reversals"], str(len(groups["reversals"]))),
    ]
    count = review["entries_checked"]
    checked = "die eine Buchung" if count == 1 else f"alle {count} Buchungen"
    lines = [
        "### Vom Programm geprüft",
        "",
        f"Grundlage: {checked} vom {_day(period['date_from'])} bis {_day(period['date_to'])}.",
        "",
        "| Prüfung | Anzahl |",
        "| --- | --- |",
        *(f"| {label} | {value} |" for label, value in counted),
    ]
    sections = (
        (
            "duplicates",
            lambda row: f"{'; '.join(detail(item) for item in row['entries'])} ({row['reason']})",
        ),
        ("foreign_partners", lambda row: f"{detail(row['entry'])}: {_escape(row['problem'])}"),
        (
            "foreign_partners_caught_up",
            lambda row: f"{detail(row['entry'])}: durch {entry(row['caught_up_by'])} nachgeholt",
        ),
        ("reversals", reversal),
    )
    for name, show in sections:
        if groups[name]:
            lines += ["", f"**{GROUP_LABELS[name]}**", "", *_booking_lines(groups[name], show)]
    path = _path("main.booking_review_page", {"company_id": company.id, **period})
    return "\n".join([*lines, "", f"[Alle Listen und Annahmen]({path})"])


# Übersichten, die das Programm rechnet und in den Bericht einsetzt
OVERVIEWS: dict[str, Callable[[Session, Company], str]] = {
    "buchungspruefung": _booking_review_overview,
    "liquiditaet": _liquidity_overview,
    "steuerfristen": _deadline_overview,
}


def report_tool_definition(*, with_proposals: bool) -> dict[str, Any]:
    """Werkzeugdefinition; Verweise auf Vorschläge nur, wenn der Agent welche machen darf."""
    kinds = [*REF_TYPES, *([PROPOSAL_REF] if with_proposals else [])]
    described = "; ".join(f"{key} = {kind.description}" for key, kind in REF_TYPES.items())
    if with_proposals:
        described += f"; {PROPOSAL_REF} = eigener Vorschlag dieses Laufs (Nummer)"
    return {
        "type": "function",
        "name": REPORT_TOOL,
        "description": (
            "Gibt den Bericht ab und beendet den Lauf. Einmal am Ende aufrufen, nach allen "
            "anderen Werkzeugen. Worum es bei einem Fund geht, steht in refs: Nummer, Datum, "
            "Partner, Betrag und Link setzt das Programm daraus ein, sie gehören deshalb nicht "
            "noch einmal in den Text. Texte sind Deutsch, für Menschen in der Buchhaltung, "
            "Markdown ohne HTML."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "summary": {
                    "type": "string",
                    "description": "Das Ergebnis in ein bis drei Sätzen.",
                },
                "findings": {
                    "type": "array",
                    "description": (
                        "Funde, wichtigste zuerst, jeder nur einmal. Gleichartiges in einem "
                        "Fund mit mehreren refs zusammenfassen. Leer, wenn es nichts gibt."
                    ),
                    "items": {
                        "type": "object",
                        "properties": {
                            "title": {"type": "string", "description": "Der Fund in Kürze."},
                            "text": {
                                "type": "string",
                                "description": "Was auffällt und warum, in ein bis drei Sätzen.",
                            },
                            "action": {
                                "type": "string",
                                "description": "Was ein Mensch tun soll. Leer, wenn nichts.",
                            },
                            "severity": {"type": "string", "enum": list(SEVERITIES)},
                            "refs": {
                                "type": "array",
                                "description": f"Betroffene Datensätze: {described}.",
                                "items": {
                                    "type": "object",
                                    "properties": {
                                        "type": {"type": "string", "enum": kinds},
                                        "id": {"type": ["integer", "string"]},
                                    },
                                    "required": ["type", "id"],
                                },
                            },
                        },
                        "required": ["title", "text"],
                    },
                },
                "overviews": {
                    "type": "array",
                    "items": {"type": "string", "enum": list(OVERVIEWS)},
                    "description": (
                        "Tabellen, die das Programm rechnet und einsetzt: liquiditaet = "
                        "Kontostand je Woche, steuerfristen = Fristen und Stand der "
                        "Anmeldungen, buchungspruefung = Doppelbuchungen, fehlende Belege, "
                        "Partner im Ausland und Stornos der letzten 60 Tage. Diese Zahlen nicht "
                        "selbst als Tabelle abschreiben."
                    ),
                },
                "details": {
                    "type": "string",
                    "description": (
                        "Nur falls nötig: eine Übersicht, etwa eine Tabelle je Zeitraum. "
                        "Nichts wiederholen."
                    ),
                },
                "open_questions": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "Was offen blieb oder nicht prüfbar war.",
                },
            },
            "required": ["summary", "findings"],
        },
    }


# Interne Angaben, die in einem Text für Menschen nichts verloren haben: „ID 12“, „is_finalized“
_INTERNAL = re.compile(r"\b(?:\w+-)?IDs?:? ?\d+|\b[a-z]+(?:_[a-z]+)+\b(?!\.\w)")
_TOOL_NAME = re.compile(r"`?\b(" + "|".join(sorted(TOOL_TITLES, key=len, reverse=True)) + r")\b`?")


def _texts(arguments: dict[str, Any]) -> list[str]:
    texts = [arguments.get("summary"), arguments.get("details")]
    texts += _list(arguments.get("open_questions"))
    for item in _list(arguments.get("findings")):
        texts += [item.get(key) for key in ("title", "text", "action")] if isinstance(
            item, dict
        ) else [item]
    return [_plain(text) for text in texts if text]


def internal_terms(arguments: dict[str, Any]) -> list[str]:
    """Interne Nummern und Feldnamen in den Texten; Werkzeugnamen übersetzt das Programm."""
    found = (term for text in _texts(arguments) for term in _INTERNAL.findall(text))
    return list(dict.fromkeys(found))


class ReportError(ValueError):
    """Der Bericht ist so nicht verwendbar; der Text geht an das Modell zurück."""


def _plain(value: Any) -> str:
    text = sanitize_text(str(value if value is not None else "")).strip()
    return _TOOL_NAME.sub(lambda match: f"„{TOOL_TITLES[match[1]]}“", text)


def _line(value: Any) -> str:
    return " ".join(_plain(value).split())


def _escape(text: str) -> str:
    """Text aus der Datenbank (auch Verwendungszwecke) darf kein Markdown auslösen."""
    return re.sub(r"([\\`*_{}\[\]()#|~<>!])", r"\\\1", _line(text))


def _list(value: Any) -> list[Any]:
    # Manche Modelle liefern verschachtelte Felder als JSON-Text.
    if isinstance(value, str) and value.strip().startswith("["):
        try:
            value = json.loads(value)
        except ValueError:
            pass
    if value in (None, ""):
        return []
    return value if isinstance(value, list) else [value]


def _reference(value: Any) -> tuple[str, str] | None:
    """``{"type": …, "id": …}`` oder ``"buchung:12"``."""
    if isinstance(value, dict):
        kind, ref = value.get("type"), value.get("id")
    elif isinstance(value, str) and ":" in value:
        kind, _, ref = value.partition(":")
    else:
        return None
    kind, ref = str(kind or "").strip().lower(), str(ref if ref is not None else "").strip()
    return (kind, ref) if kind and ref else None


def _find(session: Session, company_id: int, kind: RefType, ref: str) -> Any | None:
    if kind.number is not None:
        row = (
            session.execute(
                select(kind.model)
                .where(
                    kind.model.company_id == company_id,
                    getattr(kind.model, kind.number) == ref,
                )
                .limit(1)
            )
            .scalars()
            .first()
        )
        if row is not None:
            return row
    if not (ref.isascii() and ref.isdigit()):
        return None
    row = session.get(kind.model, int(ref))
    return row if row is not None and row.company_id == company_id else None


def _path(endpoint: str, values: dict[str, Any]) -> str:
    # Ohne Request (Hintergrund-Thread, Dienst ``agents``) gibt es kein ``url_for``.
    return current_app.url_map.bind("localhost").build(endpoint, values)


def _ref_text(
    session: Session, company_id: int, kind: str, ref: str, proposals: list[str]
) -> str | None:
    """Verweis als Markdown; ``None``, wenn es den Datensatz hier nicht gibt."""
    if kind == PROPOSAL_REF:
        number = int(ref) if ref.isascii() and ref.isdigit() else 0
        if not 1 <= number <= len(proposals):
            return None
        return f"Vorschlag {number} ({_escape(proposals[number - 1])})"
    ref_type = REF_TYPES.get(kind)
    row = _find(session, company_id, ref_type, ref) if ref_type else None
    if row is None:
        return None
    label = _escape(record_label(row))
    return f"[{label}]({_path(*ref_type.link(row))})" if ref_type.link else label


def render_report(
    session: Session,
    company_id: int,
    arguments: dict[str, Any],
    *,
    proposals: list[str],
    overviews: Iterable[str] = (),
    strict: bool = True,
) -> str:
    """Bericht als Markdown. ``proposals`` sind die Titel der eingereichten Vorschläge.

    ``overviews`` gehören zum Auftrag und stehen im Bericht, auch wenn das Modell sie vergisst.

    ``strict`` weist einen Bericht mit unbekannten Verweisen zurück (:class:`ReportError`).
    Ohne ``strict`` steht stattdessen im Bericht, dass sich ein Verweis nicht auflösen ließ.
    """
    summary = _plain(arguments.get("summary"))
    if not summary and strict:
        raise ReportError("summary fehlt: das Ergebnis in ein bis drei Sätzen.")
    parts = [summary or "Der Agent hat kein Ergebnis zusammengefasst."]
    unknown: list[str] = []
    findings = [
        item if isinstance(item, dict) else {"title": item}
        for item in _list(arguments.get("findings"))[:MAX_FINDINGS]
    ]
    blocks = []
    for finding in findings:
        title, text = _line(finding.get("title")), _plain(finding.get("text"))
        if not title and not text:
            continue
        severity = SEVERITIES.get(_line(finding.get("severity")).lower())
        head = f"**{len(blocks) + 1}. {title.strip('*') or 'Fund'}**"
        lines = [head + (f" ({severity})" if severity else "")]
        if text:
            lines += ["", text]
        records = []
        for value in _list(finding.get("refs"))[:MAX_REFS]:
            reference = _reference(value)
            shown = (
                _ref_text(session, company_id, *reference, proposals) if reference else None
            )
            if shown is None:
                unknown.append(":".join(reference) if reference else _line(value)[:60])
            elif shown not in records:
                records.append(shown)
        bullets = [f"- {record}" for record in records]
        if action := _line(finding.get("action")):
            bullets.append(f"- **Zu tun:** {action}")
        if bullets:
            lines += ["", *bullets]
        blocks.append("\n".join(lines))
    if unknown and strict:
        raise ReportError(
            f"Diese Verweise gibt es in der Gesellschaft nicht: {', '.join(unknown)}. Nimm Art "
            "und ID genau aus den Werkzeugergebnissen, oder lass Verweis und Behauptung weg."
        )
    if blocks:
        parts.append("### Funde\n\n" + "\n\n".join(blocks))
    company = session.get(Company, company_id)
    wanted = (_line(item).lower() for item in _list(arguments.get("overviews")))
    for name in dict.fromkeys([*overviews, *wanted]):
        if name in OVERVIEWS:
            parts.append(OVERVIEWS[name](session, company))
    if details := _plain(arguments.get("details")):
        parts.append(details if details.startswith("#") else "### Übersicht\n\n" + details)
    questions = [text for item in _list(arguments.get("open_questions")) if (text := _line(item))]
    if unknown:
        questions.append(
            "Der Agent verweist auf Datensätze, die es nicht gibt "
            f"({_escape(', '.join(unknown))}). Die zugehörigen Aussagen bitte besonders prüfen."
        )
    if questions:
        parts.append("### Offen\n\n" + "\n".join(f"- {text}" for text in questions))
    return "\n\n".join(parts)
