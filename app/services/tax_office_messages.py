"""Nachrichten ans Finanzamt: Entwürfe, Anhänge, Prüfung der Angaben und Einspruchsfrist.

Versand und Protokoll laufen wie bei allen ELSTER-Meldungen über ``app.services.elster``; den
Datensatz baut ``app.services.elster_nachricht_xml`` (ADR-011).
"""

from __future__ import annotations

import calendar
import io
import re
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.services.audit_log import log_audit_event
from app.services.documents import document_file_metadata
from app.services.elster_nachricht_xml import (
    ADVANCE_PERIODS,
    ASSESSMENT_TYPES,
    CITY_STATE_PREFIXES,
    CLAIM_PERIODS,
    CLAIM_TYPES,
    DOCUMENT_PERIOD_TYPES,
    DOCUMENT_TAX_TYPES,
    EXTENSION_PERIOD_TYPES,
    EXTENSION_TAX_TYPES,
    KIND_DEFERRAL,
    KIND_DOCUMENTS,
    KIND_EXTENSION,
    KIND_MESSAGE,
    KIND_OBJECTION,
    KIND_PREPAYMENT,
    KIND_WITHDRAWAL,
    MAX_ATTACHMENT_BYTES,
    MAX_ATTACHMENT_NAME,
    MAX_ATTACHMENT_PAGES,
    MAX_ATTACHMENTS,
    MAX_ATTACHMENTS_BYTES,
    MESSAGE_KINDS,
    OTHER_ASSESSMENT,
    PERIOD_LABELS,
    PREPAYMENT_QUARTERS,
    PREPAYMENT_TAX_TYPES,
    PROCESSING,
    REFUND_REASONS,
    SUSPENSION,
    TRADE_TAX,
    TRADE_TAX_BASE,
    WAGE_TAX,
    WAGE_TAX_YEAR,
    MessageFile,
    MessageKind,
    elster_text,
    forbidden_characters,
)
from app.services.elster_xml import ElsterXmlError, elster_tax_number
from domain.models import (
    Company,
    Document,
    ElsterPostboxItem,
    ElsterSubmission,
    TaxOfficeMessage,
    TaxOfficeMessageAttachment,
)

ENTITY_TYPE = "tax_office_message"
STATUS_DRAFT = "entwurf"
STATUS_SENT = "uebermittelt"
MAX_TEXT = 15_000
MAX_DEFERRAL_TEXT = 5_000
MAX_SUBJECT = 99
MAX_ROWS = 10

DELIVERY = {
    "mail": "Per Post oder zum Abruf in ELSTER",
    "fixed": "An einem festen Tag, z. B. förmlich zugestellt oder eigene Steueranmeldung",
}
DEADLINE_NOTE = (
    "Orientierung ohne Gewähr, keine Rechtsberatung. Gerechnet nach §§ 108, 122, 122a und 355 AO "
    "mit bundesweiten Feiertagen; Landesfeiertage können die Frist verlängern. Fehlt im Bescheid "
    "die Rechtsbehelfsbelehrung oder ist sie falsch, gilt ein Jahr (§ 356 AO)."
)
DEFERRAL_NOTE = (
    "Echte Stundungsanträge nimmt ELSTER vorerst nur für Niedersachsen an; weitere Länder folgen. "
    "Für andere Stundungsgründe als eine erwartete Erstattung nutzen Sie Mein ELSTER."
)


class TaxOfficeMessageError(ValueError):
    """Die Nachricht lässt sich so nicht speichern oder ändern."""


# --- Angaben lesen -------------------------------------------------------------------------


def _line(value: object) -> str | None:
    """Einzeiliger Text im Zeichensatz von ELSTER."""
    return re.sub(r"\s+", " ", elster_text(str(value or ""))) or None


def _text(value: object) -> str | None:
    return elster_text(str(value or "")) or None


def _year(value: object) -> int | None:
    text = str(value if value is not None else "").strip()
    if not text:
        return None
    if not re.fullmatch(r"\d{4}", text):
        raise TaxOfficeMessageError(f"„{text[:20]}“ ist kein vierstelliges Jahr.")
    return int(text)


def _date(value: object) -> str | None:
    if isinstance(value, date):
        return value.isoformat()
    text = str(value or "").strip()
    if not text:
        return None
    try:
        return date.fromisoformat(text).isoformat()
    except ValueError as exc:
        raise TaxOfficeMessageError(
            f"„{text[:20]}“ ist kein gültiges Datum (JJJJ-MM-TT)."
        ) from exc


def _amount(value: object) -> str | None:
    """Betrag als Text mit zwei Nachkommastellen, Dezimalpunkt oder deutsche Schreibweise."""
    text = str(value if value is not None else "").strip().replace(" ", "")
    if not text:
        return None
    if "," in text:
        text = text.replace(".", "").replace(",", ".")
    try:
        amount = Decimal(text)
        if not amount.is_finite() or amount != amount.quantize(Decimal("0.01")):
            raise InvalidOperation
    except InvalidOperation as exc:
        raise TaxOfficeMessageError(f"„{str(value)[:20]}“ ist kein gültiger Betrag.") from exc
    return str(amount.quantize(Decimal("0.01")))


def _codes(value: object) -> list[str]:
    if isinstance(value, str) or not isinstance(value, Iterable):
        value = [value] if value else []
    return list(dict.fromkeys(str(item).strip() for item in value if str(item).strip()))


_ROW_FIELDS = {
    "tax_type": _line,
    "quarter": _line,
    "year": _year,
    "period": _line,
    "due_date": _date,
    "amount": _amount,
}


def _rows(*fields: str):
    """Leser für eine Liste von Zeilen; leere Zeilen entfallen."""

    def read(value: object) -> list[dict[str, Any]]:
        if value is None:
            return []
        if not isinstance(value, Sequence) or isinstance(value, str):
            raise TaxOfficeMessageError("Zeilen müssen als Liste angegeben werden.")
        rows = []
        for item in value:
            if not isinstance(item, Mapping):
                raise TaxOfficeMessageError("Jede Zeile muss ein Objekt sein.")
            if unknown := set(item) - set(fields):
                raise TaxOfficeMessageError(f"Unbekannte Angabe: {', '.join(sorted(unknown))}.")
            row = {name: _ROW_FIELDS[name](item.get(name)) for name in fields}
            if any(row.values()):
                rows.append(row)
        return rows

    return read


_ASSESSMENT_FIELDS = {
    "assessment_type": _line,
    "assessment_name": _line,
    "assessment_date": _date,
    "year": _year,
    "period": _line,
    "reference_date": _date,
}
# Angaben je Art; mehr steht nicht im Entwurf, und Unbekanntes wird abgelehnt.
CONTENT_FIELDS: dict[str, dict[str, Any]] = {
    KIND_MESSAGE: {"subject": _line, "text": _text},
    KIND_DOCUMENTS: {"tax_types": _codes, "year": _year, "period": _line, "text": _text},
    KIND_EXTENSION: {
        "tax_types": _codes,
        "year": _year,
        "period": _line,
        "requested_until": _date,
        "processing": _line,
        "text": _text,
    },
    KIND_PREPAYMENT: {"items": _rows("tax_type", "quarter", "year"), "text": _text},
    KIND_DEFERRAL: {
        "taxes": _rows("tax_type", "year", "period", "due_date", "amount"),
        "refunds": _rows("tax_type", "year", "period", "amount"),
        "refund_reason": _line,
        "refund_request": _line,
        "text": _text,
    },
    KIND_OBJECTION: {
        **_ASSESSMENT_FIELDS,
        "delivery": _line,
        "received_on": _date,
        "suspension": _line,
        "subject": _line,
        "text": _text,
    },
    KIND_WITHDRAWAL: {**_ASSESSMENT_FIELDS, "original_ticket": _line, "complete": bool},
}
_DEFAULTS = {
    KIND_EXTENSION: {"processing": "maschinell"},
    KIND_OBJECTION: {"delivery": "mail", "suspension": "none"},
}


def message_kind(key: object) -> MessageKind:
    kind = MESSAGE_KINDS.get(str(key or "").strip())
    if kind is None:
        raise TaxOfficeMessageError(f"kind muss eines von {', '.join(MESSAGE_KINDS)} sein.")
    return kind


def normalize_content(kind: MessageKind, values: Mapping[str, Any] | None) -> dict[str, Any]:
    """Angaben in Speicherform; fehlende bleiben leer (``message_problems`` meldet sie)."""
    if values is not None and not isinstance(values, Mapping):
        raise TaxOfficeMessageError("content muss ein Objekt sein.")
    values = values or {}
    fields = CONTENT_FIELDS[kind.key]
    if unknown := set(values) - set(fields):
        raise TaxOfficeMessageError(f"Unbekannte Angabe: {', '.join(sorted(unknown))}.")
    content = {name: read(values.get(name)) for name, read in fields.items()}
    for name, value in _DEFAULTS.get(kind.key, {}).items():
        content[name] = content[name] or value
    return content


# --- Einspruchsfrist -----------------------------------------------------------------------


def _easter(year: int) -> date:
    """Ostersonntag (gregorianisch, Algorithmus von Meeus/Jones/Butcher)."""
    a, b, c = year % 19, year // 100, year % 100
    d, e = divmod(b, 4)
    g = (8 * b + 13) // 25
    h = (19 * a + b - d - g + 15) % 30
    i, k = divmod(c, 4)
    m = (a + 11 * h) // 319
    r = (2 * e + 2 * i - k - h + m + 32) % 7
    month = (h - m + r + 90) // 25
    return date(year, month, (h - m + r + month + 19) % 32)


def national_holidays(year: int) -> frozenset[date]:
    """Gesetzliche Feiertage, die in allen Ländern gelten."""
    easter = _easter(year)
    return frozenset(
        {
            date(year, 1, 1),
            date(year, 5, 1),
            date(year, 10, 3),
            date(year, 12, 25),
            date(year, 12, 26),
            *(easter + timedelta(days=days) for days in (-2, 1, 39, 50)),
        }
    )


def _next_workday(day: date) -> date:
    while day.weekday() >= 5 or day in national_holidays(day.year):
        day += timedelta(days=1)
    return day


@dataclass(frozen=True, slots=True)
class ObjectionDeadline:
    notified_on: date
    ends_on: date


def objection_deadline(content: Mapping[str, Any]) -> ObjectionDeadline | None:
    """Voraussichtliches Ende der Einspruchsfrist; ``None``, solange Angaben fehlen.

    Post und ELSTER-Abruf gelten am vierten Tag nach dem Bescheiddatum als bekannt gegeben, ein
    nachweislich späterer Zugang zählt stattdessen. Sonst entscheidet der angegebene Tag.
    """
    received_on = content.get("received_on")
    received = date.fromisoformat(received_on) if received_on else None
    if content.get("delivery") == "fixed":
        notified = received
    else:
        issued = content.get("assessment_date")
        notified = (
            _next_workday(date.fromisoformat(issued) + timedelta(days=4)) if issued else None
        )
        if notified and received:
            notified = max(notified, received)
    if notified is None:
        return None
    year, month = notified.year + notified.month // 12, notified.month % 12 + 1
    last_day = calendar.monthrange(year, month)[1]
    return ObjectionDeadline(
        notified, _next_workday(date(year, month, min(notified.day, last_day)))
    )


# --- Vollständigkeit und Zulässigkeit ------------------------------------------------------


def _check_text(
    problems: list[str], label: str, value: str | None, limit: int, *, required: bool = True
) -> None:
    if not value:
        if required:
            problems.append(f"{label} fehlt.")
        return
    if len(value) > limit:
        problems.append(f"{label} ist mit {len(value)} Zeichen zu lang, erlaubt sind {limit}.")
    if bad := forbidden_characters(value):
        problems.append(f"{label}: Diese Zeichen nimmt ELSTER nicht an: {' '.join(bad)}")


def _check_year(problems: list[str], year: int | None, first: int, last: int) -> None:
    if year is None:
        problems.append("Das Jahr fehlt.")
    elif not first <= year <= last:
        problems.append(f"Das Jahr muss zwischen {first} und {last} liegen.")


def _check_tax_types(
    problems: list[str],
    content: Mapping[str, Any],
    known: Mapping[str, str],
    with_period: frozenset[str],
    limit: int,
) -> None:
    """Steuerarten samt Zeitraum: Anmeldungen brauchen ihn, Jahreserklärungen haben keinen."""
    codes, period = content["tax_types"], content["period"]
    if not codes:
        problems.append("Die Steuerart fehlt.")
        return
    if unknown := [code for code in codes if code not in known]:
        problems.append(f"Unbekannte Steuerart: {', '.join(unknown)}.")
        return
    if len(codes) > limit:
        problems.append(f"Es sind höchstens {limit} Steuerarten je Nachricht möglich.")
    periodic = with_period.intersection(codes)
    if not periodic:
        if period:
            problems.append("Ein Zeitraum ist nur bei Voranmeldungen und Anmeldungen möglich.")
    elif len(periodic) != len(codes):
        names = " und ".join(known[code] for code in codes if code in periodic)
        problems.append(
            f"{names}: nicht zusammen mit Jahreserklärungen möglich. Bitte getrennt senden."
        )
    elif not period:
        problems.append("Der Zeitraum fehlt.")
    elif period not in ADVANCE_PERIODS and not (
        period == WAGE_TAX_YEAR and set(codes) == {WAGE_TAX}
    ):
        problems.append("Der Zeitraum passt nicht zur Steuerart.")


def _message_checks(content: Mapping, message: TaxOfficeMessage, today: date) -> list[str]:
    problems: list[str] = []
    _check_text(problems, "Der Betreff", content["subject"], MAX_SUBJECT)
    _check_text(problems, "Der Text", content["text"], MAX_TEXT)
    return problems


def _documents_checks(content: Mapping, message: TaxOfficeMessage, today: date) -> list[str]:
    problems: list[str] = []
    _check_tax_types(problems, content, DOCUMENT_TAX_TYPES, DOCUMENT_PERIOD_TYPES, 8)
    _check_year(problems, content["year"], today.year - 13, today.year)
    _check_text(problems, "Der Text", content["text"], MAX_TEXT, required=False)
    if not content["text"] and not message.attachments:
        problems.append("Bitte mindestens einen Beleg anhängen oder einen Text schreiben.")
    return problems


def _extension_checks(content: Mapping, message: TaxOfficeMessage, today: date) -> list[str]:
    problems: list[str] = []
    _check_tax_types(problems, content, EXTENSION_TAX_TYPES, EXTENSION_PERIOD_TYPES, 10)
    _check_year(problems, content["year"], today.year - 3, today.year)
    until = content["requested_until"]
    if not until:
        problems.append("Das gewünschte Fristende fehlt.")
    elif date.fromisoformat(until) <= today:
        problems.append("Das gewünschte Fristende muss in der Zukunft liegen.")
    if content["processing"] not in PROCESSING:
        problems.append("Die Bearbeitungsart ist unbekannt.")
    _check_text(problems, "Die Begründung", content["text"], MAX_TEXT)
    return problems


def _prepayment_checks(content: Mapping, message: TaxOfficeMessage, today: date) -> list[str]:
    problems: list[str] = []
    items = content["items"]
    if not items:
        problems.append("Bitte mindestens eine Steuerart angeben.")
    if len({item["tax_type"] for item in items}) != len(items):
        problems.append("Jede Steuerart ist nur einmal je Antrag möglich.")
    for item in items:
        label = PREPAYMENT_TAX_TYPES.get(item["tax_type"] or "")
        if label is None:
            problems.append("Die Steuerart fehlt oder ist unbekannt.")
            continue
        if item["tax_type"] == TRADE_TAX_BASE:
            if item["quarter"]:
                problems.append(f"{label}: Der Antrag gilt fürs ganze Jahr, ohne Quartal.")
        elif item["quarter"] not in PREPAYMENT_QUARTERS:
            problems.append(f"{label}: Bitte angeben, ab welchem Quartal der Antrag gilt.")
        if item["tax_type"] == TRADE_TAX and not _in_city_state(message.company):
            problems.append(
                "Gewerbesteuer-Vorauszahlungen setzt hier die Gemeinde fest. Beim Finanzamt "
                "beantragen Sie den Gewerbesteuermessbetrag."
            )
        _check_year(problems, item["year"], today.year - 3, today.year + 1)
    _check_text(problems, "Die Begründung", content["text"], MAX_TEXT)
    return problems


def _in_city_state(company: Company) -> bool:
    try:
        number = elster_tax_number(company.tax_number, company.tax_office_number)
    except ElsterXmlError:
        return True  # Die fehlende Steuernummer meldet der Datensatz selbst.
    return number.startswith(CITY_STATE_PREFIXES)


def _claim_checks(rows: Sequence[Mapping], label: str, today: date) -> list[str]:
    problems: list[str] = []
    for number, row in enumerate(rows, start=1):
        name = f"{label} {number}"
        if row["tax_type"] not in CLAIM_TYPES:
            problems.append(f"{name}: Die Abgabe fehlt oder ist unbekannt.")
        elif row["period"] not in CLAIM_PERIODS[row["tax_type"]]:
            problems.append(f"{name}: Der Zeitraum fehlt oder passt nicht zur Abgabe.")
        if row["year"] is None or not 1990 <= row["year"] <= today.year + 2:
            problems.append(f"{name}: Das Jahr fehlt oder liegt außerhalb des Möglichen.")
        if row["amount"] is None or Decimal(row["amount"]) <= 0:
            problems.append(f"{name}: Der Betrag muss größer als null sein.")
    return problems


def _claim_key(row: Mapping) -> tuple:
    return row["tax_type"], row["year"], row["period"]


def _total(rows: Iterable[Mapping]) -> Decimal:
    return sum((Decimal(row["amount"] or "0") for row in rows), Decimal("0"))


def _deferral_checks(content: Mapping, message: TaxOfficeMessage, today: date) -> list[str]:
    taxes, refunds = content["taxes"], content["refunds"]
    problems = [
        *_claim_checks(taxes, "Zu stundende Abgabe", today),
        *_claim_checks(refunds, "Erwartete Erstattung", today),
    ]
    if not taxes:
        problems.append("Bitte angeben, welche Abgabe gestundet werden soll.")
    if not refunds:
        problems.append("Bitte angeben, welche Erstattung Sie erwarten.")
    if len({(*_claim_key(row), row["due_date"]) for row in taxes}) != len(taxes):
        problems.append("Eine zu stundende Abgabe ist doppelt angegeben.")
    if len({_claim_key(row) for row in refunds}) != len(refunds):
        problems.append("Eine erwartete Erstattung ist doppelt angegeben.")
    if {_claim_key(row) for row in taxes} & {_claim_key(row) for row in refunds}:
        problems.append("Dieselbe Abgabe kann nicht gestundet und zugleich erstattet werden.")
    if taxes and refunds and _total(refunds) < _total(taxes):
        problems.append("Die erwartete Erstattung muss den zu stundenden Betrag decken.")
    if content["refund_reason"] not in REFUND_REASONS:
        problems.append("Bitte angeben, worauf die Erstattung beruht.")
    elif content["refund_reason"] == "2":
        _check_text(problems, "Die Art des Antrags", content["refund_request"], 200)
    elif content["refund_request"]:
        problems.append("Die Art des Antrags gehört nur zu „Anderer Antrag ist gestellt“.")
    _check_text(problems, "Die Erläuterung", content["text"], MAX_DEFERRAL_TEXT, required=False)
    return problems


def _assessment_checks(content: Mapping, today: date) -> list[str]:
    """Angaben zum Bescheid; was bei der Bescheidart nicht vorgesehen ist, lehnt ELSTER ab."""
    problems: list[str] = []
    kind = ASSESSMENT_TYPES.get(content["assessment_type"] or "")
    if kind is None:
        return ["Bitte den angefochtenen Bescheid auswählen."]
    if content["assessment_type"] == OTHER_ASSESSMENT:
        _check_text(
            problems, "Die Bezeichnung des Bescheids", content["assessment_name"], 100
        )
    elif content["assessment_name"]:
        problems.append("Eine eigene Bezeichnung ist nur beim sonstigen Verwaltungsakt möglich.")
    for label, value, wanted in (
        ("Das Jahr", content["year"], kind.year),
        ("Der Zeitraum", content["period"], kind.period),
        ("Der Stichtag", content["reference_date"], kind.reference_date),
    ):
        if wanted and not value:
            problems.append(f"{label} fehlt.")
        elif wanted is False and value:
            problems.append(f"{label} ist bei diesem Bescheid nicht vorgesehen.")
    if content["year"]:
        _check_year(problems, content["year"], today.year - 20, today.year + 5)
    if content["period"]:
        if content["period"] not in ADVANCE_PERIODS:
            problems.append("Der Zeitraum muss ein Monat oder Quartal sein.")
        if not content["year"]:
            problems.append("Zum Zeitraum fehlt das Jahr.")
    if content["reference_date"]:
        if date.fromisoformat(content["reference_date"]) > today:
            problems.append("Der Stichtag darf nicht in der Zukunft liegen.")
        if content["year"] and kind.year is None:
            problems.append("Bitte entweder Jahr oder Stichtag angeben, nicht beides.")
    if not content["assessment_date"]:
        problems.append("Das Datum des Bescheids fehlt.")
    elif date.fromisoformat(content["assessment_date"]) > today:
        problems.append("Das Datum des Bescheids darf nicht in der Zukunft liegen.")
    return problems


def _objection_checks(content: Mapping, message: TaxOfficeMessage, today: date) -> list[str]:
    problems = _assessment_checks(content, today)
    received = content["received_on"]
    if content["delivery"] not in DELIVERY:
        problems.append("Die Art der Bekanntgabe ist unbekannt.")
    elif content["delivery"] == "fixed" and not received:
        problems.append("Der Tag der Zustellung oder Abgabe fehlt.")
    if received and date.fromisoformat(received) > today:
        problems.append("Der Tag des Zugangs darf nicht in der Zukunft liegen.")
    if received and content["assessment_date"] and received < content["assessment_date"]:
        problems.append("Der Zugang kann nicht vor dem Datum des Bescheids liegen.")
    if content["suspension"] not in SUSPENSION:
        problems.append("Die Angabe zur Aussetzung der Vollziehung ist unbekannt.")
    _check_text(problems, "Das Stichwort zur Begründung", content["subject"], MAX_SUBJECT)
    _check_text(problems, "Die Begründung", content["text"], MAX_TEXT)
    return problems


def _withdrawal_checks(content: Mapping, message: TaxOfficeMessage, today: date) -> list[str]:
    problems = _assessment_checks(content, today)
    _check_text(
        problems, "Das Transferticket", content["original_ticket"], 32, required=False
    )
    if not content["complete"]:
        problems.append(
            "Bitte bestätigen, dass Sie den Einspruch vollständig zurücknehmen. Eine teilweise "
            "Rücknahme sieht ELSTER nicht vor."
        )
    return problems


_CHECKS = {
    KIND_MESSAGE: _message_checks,
    KIND_DOCUMENTS: _documents_checks,
    KIND_EXTENSION: _extension_checks,
    KIND_PREPAYMENT: _prepayment_checks,
    KIND_DEFERRAL: _deferral_checks,
    KIND_OBJECTION: _objection_checks,
    KIND_WITHDRAWAL: _withdrawal_checks,
}


def message_problems(message: TaxOfficeMessage, *, today: date | None = None) -> list[str]:
    """Was dem Versand entgegensteht: fehlende oder unzulässige Angaben und Anhänge."""
    problems = _CHECKS[message.kind](message.content, message, today or date.today())
    attachments = message.attachments
    if len(attachments) > MAX_ATTACHMENTS:
        problems.append(f"Es sind höchstens {MAX_ATTACHMENTS} Anhänge möglich.")
    if sum(item.file_size_bytes for item in attachments) > MAX_ATTACHMENTS_BYTES:
        problems.append("Die Anhänge sind zusammen größer als 38,7 MB.")
    return list(dict.fromkeys(problems))


def message_notices(
    session: Session, message: TaxOfficeMessage, *, today: date | None = None
) -> list[str]:
    """Worauf der Benutzer vor dem Senden achten sollte; verhindert das Senden nicht."""
    today = today or date.today()
    notices: list[str] = []
    if message.status == STATUS_DRAFT and any(
        item.environment == "production"
        and item.status == "failed"
        and "timed out" in (item.response_protocol or "")
        for item in message.elster_submissions
    ):
        notices.append(
            "Ein verbindlicher Versand blieb ohne Antwort. Prüfen Sie zuerst in Mein ELSTER, ob "
            "die Nachricht angekommen ist, sonst geht sie doppelt ein."
        )
    twin = next(
        (
            item.id
            for item in session.scalars(
                select(TaxOfficeMessage).where(
                    TaxOfficeMessage.company_id == message.company_id,
                    TaxOfficeMessage.kind == message.kind,
                    TaxOfficeMessage.status == STATUS_SENT,
                    TaxOfficeMessage.id != message.id,
                )
            )
            if item.content == message.content
        ),
        None,
    )
    if twin and message.status == STATUS_DRAFT:
        notices.append(f"Nachricht Nr. {twin} mit denselben Angaben ist bereits gesendet.")
    outdated = [item.name for item in message.attachments if not item.document.is_current]
    if outdated:
        notices.append(
            f"Zu {', '.join(outdated)} gibt es inzwischen eine neuere Fassung des Belegs."
        )
    if message.kind == KIND_OBJECTION:
        deadline = objection_deadline(message.content)
        if deadline and deadline.ends_on < today:
            notices.append(
                f"Die Einspruchsfrist endete voraussichtlich am {deadline.ends_on:%d.%m.%Y}. Nach "
                "Fristablauf ist ein Einspruch in der Regel unzulässig."
            )
        notices.append(
            "Der Einspruch schiebt die Zahlung nicht auf. Die Steuer bleibt fällig, bis das "
            "Finanzamt die Vollziehung aussetzt (§ 361 AO)."
        )
    if message.kind == KIND_WITHDRAWAL:
        notices.append(
            "Mit der Rücknahme endet das Einspruchsverfahren. Ein neuer Einspruch ist nur "
            "innerhalb der Einspruchsfrist möglich (§ 362 AO)."
        )
    if message.kind == KIND_DEFERRAL:
        notices.append(DEFERRAL_NOTE)
    return notices


# --- Anhänge -------------------------------------------------------------------------------


def _attachment_name(file_name: str, taken: set[str]) -> str:
    """Bezeichnung aus dem Dateinamen, zulässig und eindeutig."""
    stem = re.sub(r"\.pdf$", "", file_name, flags=re.IGNORECASE)
    stem = _line("".join(" " if forbidden_characters(char) else char for char in stem)) or "Beleg"
    name, number = stem[:MAX_ATTACHMENT_NAME].strip(), 1
    while name.casefold() in taken:
        number += 1
        suffix = f" ({number})"
        name = stem[: MAX_ATTACHMENT_NAME - len(suffix)].strip() + suffix
    return name


def _read_document(document: Document) -> bytes:
    try:
        content = Path(document.storage_key).read_bytes()
    except OSError as exc:
        raise TaxOfficeMessageError(
            f"Die Datei zu „{document.file_name}“ ist nicht lesbar."
        ) from exc
    return content


def _check_pdf(document: Document, content: bytes) -> None:
    from pypdf import PdfReader

    label = f"„{document.file_name}“"
    if len(content) > MAX_ATTACHMENT_BYTES:
        raise TaxOfficeMessageError(f"{label} ist größer als 10 MB. So viel nimmt ELSTER je Datei.")
    try:
        reader = PdfReader(io.BytesIO(content))
        encrypted = reader.is_encrypted
        pages = 0 if encrypted else len(reader.pages)
    except Exception as exc:  # pypdf wirft je nach Defekt sehr unterschiedliche Fehler.
        raise TaxOfficeMessageError(f"{label} ist kein lesbares PDF.") from exc
    if encrypted:
        raise TaxOfficeMessageError(f"{label} ist mit einem Passwort geschützt.")
    if pages > MAX_ATTACHMENT_PAGES:
        raise TaxOfficeMessageError(
            f"{label} hat {pages} Seiten, ELSTER nimmt höchstens {MAX_ATTACHMENT_PAGES}."
        )


def _set_attachments(
    session: Session, message: TaxOfficeMessage, wanted: Sequence[Any], kind: MessageKind
) -> None:
    """Übernimmt die Belege in der angegebenen Reihenfolge; bereits angehängte bleiben stehen."""
    if isinstance(wanted, (str, Mapping)) or not isinstance(wanted, Sequence):
        raise TaxOfficeMessageError("attachments muss eine Liste sein.")
    if wanted and not kind.attachments:
        raise TaxOfficeMessageError(f"{kind.label}: Anhänge sind hier nicht vorgesehen.")
    if len(wanted) > MAX_ATTACHMENTS:
        raise TaxOfficeMessageError(f"Es sind höchstens {MAX_ATTACHMENTS} Anhänge möglich.")
    existing = {item.document_id: item for item in message.attachments}
    result: list[TaxOfficeMessageAttachment] = []
    taken: set[str] = set()
    for position, entry in enumerate(wanted, start=1):
        entry = entry if isinstance(entry, Mapping) else {"document_id": entry}
        try:
            document_id = int(entry.get("document_id"))
        except (TypeError, ValueError) as exc:
            raise TaxOfficeMessageError("Jeder Anhang braucht eine document_id.") from exc
        if any(item.document_id == document_id for item in result):
            continue
        attachment = existing.get(document_id)
        if attachment is None:
            document = session.get(Document, document_id)
            if document is None or document.company_id != message.company_id:
                raise TaxOfficeMessageError(f"Beleg {document_id} wurde nicht gefunden.")
            if document.mime_type != "application/pdf":
                raise TaxOfficeMessageError(
                    f"„{document.file_name}“ ist kein PDF. ELSTER nimmt nur PDF-Dateien an."
                )
            file_content = _read_document(document)
            metadata = document_file_metadata(file_content)
            if document.file_sha256 and document.file_sha256 != metadata.file_sha256:
                raise TaxOfficeMessageError(
                    f"Die Datei zu „{document.file_name}“ stimmt nicht mit dem Beleg überein."
                )
            _check_pdf(document, file_content)
            attachment = TaxOfficeMessageAttachment(
                document_id=document_id,
                document=document,
                file_sha256=metadata.file_sha256,
                file_size_bytes=metadata.file_size_bytes,
            )
        name = _line(entry.get("name"))
        if name is None:
            name = attachment.name or _attachment_name(attachment.document.file_name, taken)
        if len(name) > MAX_ATTACHMENT_NAME or forbidden_characters(name):
            raise TaxOfficeMessageError(
                f"Die Bezeichnung „{name[:80]}“ ist länger als {MAX_ATTACHMENT_NAME} Zeichen oder "
                "enthält Zeichen, die ELSTER nicht annimmt."
            )
        if name.casefold() in taken:
            raise TaxOfficeMessageError(f"Die Bezeichnung „{name}“ kommt doppelt vor.")
        taken.add(name.casefold())
        attachment.name, attachment.position = name, position
        result.append(attachment)
    message.attachments = result


def load_message_files(message: TaxOfficeMessage) -> list[MessageFile]:
    """Dateien der Anhänge, geprüft gegen den Stand beim Anhängen."""
    files = []
    for item in message.attachments:
        content = _read_document(item.document)
        if document_file_metadata(content).file_sha256 != item.file_sha256:
            raise TaxOfficeMessageError(
                f"Der Anhang „{item.name}“ hat sich seit dem Anhängen geändert."
            )
        files.append(MessageFile(item.name, item.file_sha256, content))
    return files


# --- Entwürfe ------------------------------------------------------------------------------


def _set_notice_document(
    session: Session, message: TaxOfficeMessage, document_id: object
) -> None:
    if not document_id:
        message.notice_document_id = None
        return
    document = session.get(Document, _identifier(document_id, "notice_document_id"))
    if document is None or document.company_id != message.company_id:
        raise TaxOfficeMessageError("Der verknüpfte Bescheid wurde nicht gefunden.")
    message.notice_document_id = document.id


def _identifier(value: object, name: str) -> int:
    try:
        return int(value)
    except (TypeError, ValueError) as exc:
        raise TaxOfficeMessageError(f"{name} muss eine Zahl sein.") from exc


def _set_objection(session: Session, message: TaxOfficeMessage, objection_id: object) -> None:
    """Verknüpft die Rücknahme mit dem hier gesendeten Einspruch und übernimmt dessen Angaben."""
    if not objection_id:
        message.objection_id = None
        return
    if message.kind != KIND_WITHDRAWAL:
        raise TaxOfficeMessageError("objection_id gibt es nur bei der Rücknahme.")
    objection = session.get(TaxOfficeMessage, _identifier(objection_id, "objection_id"))
    if (
        objection is None
        or objection.company_id != message.company_id
        or objection.kind != KIND_OBJECTION
        or objection.status != STATUS_SENT
    ):
        raise TaxOfficeMessageError("Der gesendete Einspruch wurde nicht gefunden.")
    message.objection_id = objection.id
    submission = message_submission(objection)
    message.content = {
        **message.content,
        **{name: objection.content[name] for name in _ASSESSMENT_FIELDS},
        "original_ticket": submission.transfer_ticket if submission else None,
    }


def message_submission(message: TaxOfficeMessage) -> ElsterSubmission | None:
    """Der angenommene verbindliche Versand."""
    return next(
        (
            item
            for item in message.elster_submissions
            if item.environment == "production"
            and item.transport == "eric"
            and item.status == "transmitted"
        ),
        None,
    )


def _log(session: Session, message: TaxOfficeMessage, action: str, changed_by: str) -> None:
    log_audit_event(
        session=session,
        tenant_id=message.tenant_id,
        company_id=message.company_id,
        entity_type=ENTITY_TYPE,
        entity_id=str(message.id),
        action=action,
        changed_by=changed_by,
        payload={
            "kind": message.kind,
            "content": message.content,
            "notice_document_id": message.notice_document_id,
            "objection_id": message.objection_id,
            "attachments": [
                {
                    "document_id": item.document_id,
                    "name": item.name,
                    "file_sha256": item.file_sha256,
                }
                for item in message.attachments
            ],
        },
    )


def create_message(
    *,
    session: Session,
    company_id: int,
    kind: str,
    content: Mapping[str, Any] | None,
    changed_by: str,
    attachments: Sequence[Any] = (),
    notice_document_id: object = None,
    objection_id: object = None,
) -> TaxOfficeMessage:
    """Legt einen Entwurf an; er darf unvollständig sein."""
    company = session.get(Company, company_id)
    if company is None:
        raise TaxOfficeMessageError("Company not found.")
    selected = message_kind(kind)
    message = TaxOfficeMessage(
        tenant_id=company.tenant_id,
        company_id=company.id,
        company=company,
        kind=selected.key,
        content=normalize_content(selected, content),
        status=STATUS_DRAFT,
        created_by=changed_by,
        updated_by=changed_by,
    )
    _set_notice_document(session, message, notice_document_id)
    _set_objection(session, message, objection_id)
    _set_attachments(session, message, attachments or (), selected)
    session.add(message)
    session.flush()
    _log(session, message, "created", changed_by)
    session.commit()
    return message


def _draft_for_change(session: Session, message_id: int) -> TaxOfficeMessage:
    """Sperrt den Entwurf: Ein gleichzeitiger Versand ist danach fertig oder wartet."""
    message = session.get(
        TaxOfficeMessage, message_id, with_for_update=True, populate_existing=True
    )
    if message is None:
        raise TaxOfficeMessageError("Nachricht nicht gefunden.")
    if message.status != STATUS_DRAFT:
        raise TaxOfficeMessageError(
            "Diese Nachricht ist gesendet und lässt sich nicht mehr ändern oder löschen."
        )
    return message


UPDATE_FIELDS = ("content", "attachments", "notice_document_id", "objection_id")


def update_message(
    *, session: Session, message_id: int, changes: Mapping[str, Any], changed_by: str
) -> TaxOfficeMessage:
    """Ändert einen Entwurf; ``content`` ersetzt nur die genannten Angaben."""
    if unknown := set(changes) - set(UPDATE_FIELDS):
        raise TaxOfficeMessageError(f"Nicht änderbar: {', '.join(sorted(unknown))}.")
    message = _draft_for_change(session, message_id)
    kind = message_kind(message.kind)
    if "content" in changes:
        values = changes["content"]
        if not isinstance(values, Mapping):
            raise TaxOfficeMessageError("content muss ein Objekt sein.")
        message.content = normalize_content(kind, {**message.content, **values})
    if "notice_document_id" in changes:
        _set_notice_document(session, message, changes["notice_document_id"])
    # Die Angaben eines verknüpften Einspruchs gelten immer unverändert.
    _set_objection(session, message, changes.get("objection_id", message.objection_id))
    if "attachments" in changes:
        _set_attachments(session, message, changes["attachments"] or (), kind)
    message.updated_at = datetime.now(timezone.utc)
    message.updated_by = changed_by
    _log(session, message, "updated", changed_by)
    session.commit()
    return message


def delete_message(*, session: Session, message_id: int, changed_by: str) -> None:
    message = _draft_for_change(session, message_id)
    if any(item.environment == "production" for item in message.elster_submissions):
        raise TaxOfficeMessageError(
            "Zu diesem Entwurf gibt es einen verbindlichen Sendeversuch. Das Protokoll bleibt "
            "erhalten, deshalb lässt er sich nicht löschen."
        )
    _log(session, message, "deleted", changed_by)
    session.delete(message)
    session.commit()


def list_messages(
    session: Session, company_id: int, *, kind: str | None = None, status: str | None = None
) -> list[TaxOfficeMessage]:
    stmt = (
        select(TaxOfficeMessage)
        .where(TaxOfficeMessage.company_id == company_id)
        .order_by(TaxOfficeMessage.id.desc())
    )
    if kind:
        stmt = stmt.where(TaxOfficeMessage.kind == message_kind(kind).key)
    if status:
        if status not in (STATUS_DRAFT, STATUS_SENT):
            raise TaxOfficeMessageError(f"status muss {STATUS_DRAFT} oder {STATUS_SENT} sein.")
        stmt = stmt.where(TaxOfficeMessage.status == status)
    return list(session.scalars(stmt))


# Postfach-Dokumente, gegen die beim Finanzamt ein Einspruch möglich ist. Gegen Bescheide der
# Gemeinde richtet sich dagegen ein Widerspruch an die Gemeinde.
OBJECTABLE_NOTICES = frozenset(
    {
        "DivaBescheidUSt",
        "DivaBescheidKSt",
        "DivaBescheidGewSt",
        "DivaBescheidFEIN",
        "DivaSonstigerVA",
        "DivaAdvZinsVA",
        "DivaStundungVA",
        "DivaStundungZinsVA",
        "EPBescheid",
    }
)
_NOTICE_ASSESSMENTS = {"DivaBescheidKSt": "44", "DivaBescheidUSt": "69"}


def objection_proposal(session: Session, company_id: int, document_id: int) -> dict[str, Any]:
    """Vorschlag für einen Einspruch gegen einen Bescheid aus den Belegen; bitte prüfen."""
    document = session.get(Document, document_id)
    if document is None or document.company_id != company_id:
        raise TaxOfficeMessageError("Der Bescheid wurde nicht gefunden.")
    content: dict[str, Any] = {
        "assessment_date": document.document_date.isoformat() if document.document_date else None
    }
    item = next(
        (
            item
            for item in session.scalars(
                select(ElsterPostboxItem).where(ElsterPostboxItem.company_id == company_id)
            )
            if document.id in item.document_ids
        ),
        None,
    )
    if item is not None:
        content["assessment_type"] = _NOTICE_ASSESSMENTS.get(item.document_type)
        if item.document_date:
            content["assessment_date"] = item.document_date.isoformat()
        year = re.search(r"\b(?:19|20)\d{2}\b", item.title)
        if content["assessment_type"] and year:
            content["year"] = int(year.group())
    return {
        "kind": KIND_OBJECTION,
        "content": normalize_content(message_kind(KIND_OBJECTION), content),
        "notice_document_id": document.id,
    }


# --- Darstellung ---------------------------------------------------------------------------


def message_subject(message: TaxOfficeMessage) -> str:
    """Kurzbeschreibung für Listen, Vorschau und Export."""
    content = message.content
    period = " ".join(
        str(part)
        for part in (PERIOD_LABELS.get(content.get("period") or ""), content.get("year"))
        if part
    )
    if message.kind in (KIND_DOCUMENTS, KIND_EXTENSION):
        known = DOCUMENT_TAX_TYPES if message.kind == KIND_DOCUMENTS else EXTENSION_TAX_TYPES
        names = ", ".join(known.get(code, code) for code in content["tax_types"])
        return " ".join(filter(None, (names, period)))
    if message.kind == KIND_PREPAYMENT:
        return ", ".join(
            f"{PREPAYMENT_TAX_TYPES.get(item['tax_type'], item['tax_type'])} {item['year'] or ''}"
            for item in content["items"]
        ).strip()
    if message.kind == KIND_DEFERRAL:
        return ", ".join(
            dict.fromkeys(
                f"{CLAIM_TYPES.get(row['tax_type'], row['tax_type'])} {row['year'] or ''}".strip()
                for row in content["taxes"]
            )
        )
    if message.kind in (KIND_OBJECTION, KIND_WITHDRAWAL):
        known_type = ASSESSMENT_TYPES.get(content["assessment_type"] or "")
        name = content["assessment_name"] or (known_type.label if known_type else "")
        return " ".join(filter(None, (name, period)))
    return content["subject"] or ""


def message_details(message: TaxOfficeMessage) -> list[tuple[str, str]]:
    """Alle Angaben in Worten, wie sie in der Vorschau stehen (ohne den freien Text)."""
    content = message.content

    def german(value: str | None) -> str:
        return date.fromisoformat(value).strftime("%d.%m.%Y") if value else ""

    def euro(value: str | None) -> str:
        text = f"{Decimal(value or 0):,.2f}"
        return text.translate(str.maketrans(",.", ".,")) + " €"

    period = PERIOD_LABELS.get(content.get("period") or "", content.get("period") or "")
    year = str(content.get("year") or "")
    rows: list[tuple[str, str]] = []
    if message.kind == KIND_MESSAGE:
        rows = [("Betreff", content["subject"] or "")]
    elif message.kind in (KIND_DOCUMENTS, KIND_EXTENSION):
        known = DOCUMENT_TAX_TYPES if message.kind == KIND_DOCUMENTS else EXTENSION_TAX_TYPES
        rows = [
            ("Steuerart", ", ".join(known.get(code, code) for code in content["tax_types"])),
            ("Zeitraum", " ".join(filter(None, (period, year)))),
        ]
        if message.kind == KIND_EXTENSION:
            rows += [
                ("Frist verlängern bis", german(content["requested_until"])),
                ("Bearbeitung", PROCESSING.get(content["processing"], "")),
            ]
    elif message.kind == KIND_PREPAYMENT:
        rows = [
            (
                PREPAYMENT_TAX_TYPES.get(item["tax_type"], item["tax_type"] or "Steuerart fehlt"),
                " ".join(
                    filter(
                        None,
                        (
                            str(item["year"] or ""),
                            PREPAYMENT_QUARTERS.get(item["quarter"] or "", "ganzes Jahr"),
                        ),
                    )
                ),
            )
            for item in content["items"]
        ]
    elif message.kind == KIND_DEFERRAL:
        for label, claims in (
            ("Stunden", content["taxes"]),
            ("Erwartete Erstattung", content["refunds"]),
        ):
            for row in claims:
                due = f", fällig am {german(row['due_date'])}" if row.get("due_date") else ""
                claim_period = PERIOD_LABELS.get(row["period"] or "", "")
                rows.append(
                    (
                        label,
                        f"{CLAIM_TYPES.get(row['tax_type'], '')}, {claim_period} "
                        f"{row['year'] or ''}: {euro(row['amount'])}{due}",
                    )
                )
        rows.append(("Grund der Erstattung", REFUND_REASONS.get(content["refund_reason"], "")))
        rows.append(("Art des Antrags", content["refund_request"] or ""))
    else:
        known_type = ASSESSMENT_TYPES.get(content["assessment_type"] or "")
        rows = [
            ("Bescheid", known_type.label if known_type else ""),
            ("Bezeichnung", content["assessment_name"] or ""),
            ("Zeitraum", " ".join(filter(None, (period, year)))),
            ("Stichtag", german(content["reference_date"])),
            ("Datum des Bescheids", german(content["assessment_date"])),
        ]
        if message.kind == KIND_OBJECTION:
            rows += [
                ("Aussetzung der Vollziehung", SUSPENSION.get(content["suspension"], "")),
                ("Stichwort", content["subject"] or ""),
            ]
        else:
            rows += [
                ("Transferticket des Einspruchs", content["original_ticket"] or ""),
                ("Umfang", "vollständige Rücknahme" if content["complete"] else ""),
            ]
    return [(label, value) for label, value in rows if value]


def message_options() -> dict[str, Any]:
    """Arten, Schlüssel und Grenzen für Formulare und Schnittstellen."""
    return {
        "kinds": [
            {
                "kind": kind.key,
                "label": kind.label,
                "description": kind.description,
                "fields": list(CONTENT_FIELDS[kind.key]),
                "attachments": kind.attachments,
            }
            for kind in MESSAGE_KINDS.values()
        ],
        "periods": PERIOD_LABELS,
        "document_tax_types": DOCUMENT_TAX_TYPES,
        "extension_tax_types": EXTENSION_TAX_TYPES,
        "processing": PROCESSING,
        "prepayment_tax_types": PREPAYMENT_TAX_TYPES,
        "prepayment_quarters": PREPAYMENT_QUARTERS,
        "claim_types": CLAIM_TYPES,
        "refund_reasons": REFUND_REASONS,
        "assessment_types": {
            key: {
                "label": item.label,
                "year": item.year,
                "period": item.period,
                "reference_date": item.reference_date,
            }
            for key, item in ASSESSMENT_TYPES.items()
        },
        "suspension": SUSPENSION,
        "delivery": DELIVERY,
        "attachment_limits": {
            "count": MAX_ATTACHMENTS,
            "bytes_each": MAX_ATTACHMENT_BYTES,
            "bytes_total": MAX_ATTACHMENTS_BYTES,
            "pages_each": MAX_ATTACHMENT_PAGES,
        },
    }


def serialize_deadline(message: TaxOfficeMessage) -> dict[str, str] | None:
    if message.kind != KIND_OBJECTION:
        return None
    deadline = objection_deadline(message.content)
    if deadline is None:
        return None
    return {
        "notified_on": deadline.notified_on.isoformat(),
        "ends_on": deadline.ends_on.isoformat(),
        "note": DEADLINE_NOTE,
    }


def serialize_message(
    session: Session, message: TaxOfficeMessage, *, details: bool = True
) -> dict[str, Any]:
    submission = message_submission(message)
    result: dict[str, Any] = {
        "id": message.id,
        "company_id": message.company_id,
        "kind": message.kind,
        "kind_label": MESSAGE_KINDS[message.kind].label,
        "subject": message_subject(message),
        "status": message.status,
        "created_at": message.created_at.isoformat(),
        "created_by": message.created_by,
        "updated_at": message.updated_at.isoformat(),
        "updated_by": message.updated_by,
        "submitted_at": submission.submitted_at.isoformat() if submission else None,
        "transfer_ticket": submission.transfer_ticket if submission else None,
        "attachments": [
            {
                "document_id": item.document_id,
                "name": item.name,
                "file_name": item.document.file_name,
                "file_size_bytes": item.file_size_bytes,
                "file_sha256": item.file_sha256,
            }
            for item in message.attachments
        ],
    }
    if details:
        sent = message.status == STATUS_SENT
        result.update(
            content=message.content,
            notice_document_id=message.notice_document_id,
            objection_id=message.objection_id,
            objection_deadline=serialize_deadline(message),
            problems=[] if sent else message_problems(message),
            notices=[] if sent else message_notices(session, message),
        )
    return result
