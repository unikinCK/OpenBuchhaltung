"""Datensätze der Steuerkontoabfrage: Anfrage bauen, Antwort lesen (ADR-011).

Verfahren ``ElsterKontoabfrage``, Datenart ``Kontoabfrage``, Version 6. Eine Anfrage bündelt bis
zu 75 Teile dreier Arten (Schema ``eko_*_abfrage_000006.xsd``):

* ``O``  offene Beträge, ohne weitere Angaben
* ``ZS`` Sollstellungen je Steuerart und Jahr
* ``I``  Istbuchungen ab einem Wertstellungsdatum. Die Option ``V`` liefert laut amtlichem Beispiel
  alles ab diesem Tag bis zur Abfrage. ``J`` ist in den Unterlagen nicht erklärt und bleibt außen
  vor.

Vorzeichen laut amtlichem Beispiel: Forderungen des Finanzamts sind positiv, Erstattungen negativ.
"""

from __future__ import annotations

import re
from collections.abc import Sequence
from dataclasses import asdict, dataclass, field
from datetime import date, datetime
from decimal import Decimal
from xml.etree import ElementTree as ET

from app.services.elster_xml import (
    ElsterXmlError,
    ElsterXmlOptions,
    build_elster_envelope,
    check_hersteller_id,
)

TAX_ACCOUNT_PROCEDURE = "ElsterKontoabfrage"
TAX_ACCOUNT_DATENART = "Kontoabfrage"
TAX_ACCOUNT_DATENART_VERSION = "ElsterKontoabfrage_6"
TAX_ACCOUNT_NS = "http://finkonsens.de/elster/elsterkontoabfrage/kontoabfrage/v6"
TAX_ACCOUNT_TESTMERKER = "230000001"
MAX_PARTS = 75
RC_OK = "0"

KIND_OPEN = "O"
KIND_ASSESSED = "ZS"
KIND_PAID = "I"
# Steuerarten einer Kapitalgesellschaft. Gewerbesteuer führt das Finanzamt nur, wo keine Gemeinde
# sie erhebt (Stadtstaaten); fehlt eine Steuerart im Konto, sagt die Antwort das.
TAX_TYPES: dict[str, str] = {
    "KSt": "Körperschaftsteuer",
    "USt": "Umsatzsteuer",
    "LSt": "Lohnsteuer",
    "KapESt": "Kapitalertragsteuer",
    "GewSt": "Gewerbesteuer",
}


class ElsterTaxAccountError(ElsterXmlError):
    """Die Antwort auf die Steuerkontoabfrage ist nicht verwertbar."""


@dataclass(frozen=True, slots=True)
class TaxAccountPart:
    """Ein Teil der Anfrage."""

    kind: str
    tax_type: str | None = None
    year: int | None = None
    date_from: date | None = None


@dataclass(frozen=True, slots=True)
class TaxAccountEntry:
    """Eine Zeile des Steuerkontos. ``amount`` fehlt bei reinen Hinweisen („Anmeldung fehlt“)."""

    tax: str
    period: str
    due: str | None
    amount: str | None
    note: str


@dataclass(slots=True)
class TaxAccountAnswer:
    kind: str
    tax_type: str | None = None
    year: int | None = None
    error_code: str | None = None
    error: str | None = None
    total: str | None = None
    note: str = ""
    # Antwort im zweiten Aufbau des Schemas, dessen Vorzeichen die Unterlagen nicht erklären.
    unclassified: bool = False
    entries: list[TaxAccountEntry] = field(default_factory=list)

    def as_dict(self) -> dict[str, object]:
        return asdict(self)


def tax_account_parts(*, year_from: int, today: date) -> list[TaxAccountPart]:
    parts = [
        TaxAccountPart(KIND_OPEN),
        TaxAccountPart(KIND_PAID, tax_type="alle", date_from=date(year_from, 1, 1)),
    ]
    parts += [
        TaxAccountPart(KIND_ASSESSED, tax_type=tax_type, year=year)
        for year in range(year_from, today.year + 1)
        for tax_type in TAX_TYPES
    ]
    return parts


def _part_element(root: ET.Element, part: TaxAccountPart, tax_number: str) -> None:
    ns = f"{{http://www.elster.de/KontoAbfrage/{part.kind}-Abfrage/06}}"
    wrapper = ET.SubElement(root, f"{{{TAX_ACCOUNT_NS}}}kontoabfrage-teil")
    query = ET.SubElement(wrapper, f"{ns}kontoabfrage-input")
    ET.SubElement(query, f"{ns}kontoabfrage-art").text = part.kind
    ET.SubElement(query, f"{ns}steuernummer").text = tax_number
    if part.tax_type:
        ET.SubElement(query, f"{ns}steuerart").text = part.tax_type
    if part.kind == KIND_ASSESSED:
        ET.SubElement(query, f"{ns}zeitraum").text = str(part.year)
    if part.kind == KIND_PAID and part.date_from:
        value = ET.SubElement(query, f"{ns}wertstellungsdatum", {"option": "V"})
        value.text = part.date_from.strftime("%d%m%Y")


def build_tax_account_query_xml(
    *,
    sender: str,
    tax_number: str,
    parts: Sequence[TaxAccountPart],
    options: ElsterXmlOptions,
) -> str:
    check_hersteller_id(options)
    if not 1 <= len(parts) <= MAX_PARTS:
        raise ElsterTaxAccountError(f"Eine Abfrage hat 1 bis {MAX_PARTS} Teile.")
    root = ET.Element(f"{{{TAX_ACCOUNT_NS}}}kontoabfrage", {"version": "6"})
    for part in parts:
        _part_element(root, part, tax_number)
    return build_elster_envelope(
        verfahren=TAX_ACCOUNT_PROCEDURE,
        datenart=TAX_ACCOUNT_DATENART,
        testmerker=TAX_ACCOUNT_TESTMERKER if options.test else None,
        empfaenger=("F", tax_number[:4]),
        ticket="1",
        datenlieferant=sender,
        options=options,
        # Die drei Arten haben eigene Namensräume und brauchen deshalb Präfixe.
        payload=ET.tostring(root, encoding="unicode"),
    )


# ---------------------------------------------------------------------------
# Antwort
# ---------------------------------------------------------------------------


def _local(element: ET.Element) -> str:
    return element.tag.rsplit("}", 1)[-1]


def _all(element: ET.Element, name: str) -> list[ET.Element]:
    return [item for item in element.iter() if _local(item) == name]


def _text(element: ET.Element | None, name: str) -> str:
    if element is None:
        return ""
    return next((" ".join((c.text or "").split()) for c in element if _local(c) == name), "")


def _amount(value: str) -> str | None:
    """``-2.061,00`` → ``-2061.00``."""
    if not value:
        return None
    if not re.fullmatch(r"-?(\d+|\d{1,3}(\.\d{3})+)(,\d{1,2})?", value):
        raise ElsterTaxAccountError("ELSTER hat einen nicht lesbaren Betrag geliefert.")
    return f"{Decimal(value.replace('.', '').replace(',', '.')):.2f}"


def _date(value: str) -> str | None:
    try:
        return datetime.strptime(value, "%d.%m.%Y").date().isoformat()
    except ValueError:
        return None


def _entry(tax: str, item: ET.Element) -> TaxAccountEntry:
    due_text = _text(item, "teilbetrag-faelligkeit")
    due = _date(due_text)
    note = _text(item, "teilbetrag-erlaeuterung")
    if due_text and not due:
        note = f"{note} (Fälligkeit: {due_text})".strip()
    return TaxAccountEntry(
        tax=tax,
        period=_text(item, "teilbetrag-zeitraum"),
        due=due,
        amount=_amount(_text(item, "teilbetrag-wert")),
        note=note,
    )


_COLUMN_LABELS = {
    "betrag": "Betrag",
    "zufluss": "Zufluss",
    "abfluss": "Abfluss",
    "offenForderung": "Offen (Forderung)",
    "offenVerbindlichkeit": "Offen (Verbindlichkeit)",
}


def _plain_entry(row: ET.Element) -> TaxAccountEntry:
    """Zeile des zweiten Aufbaus: Spalten wörtlich, ohne Deutung von Vorzeichen und Seite."""
    columns = [
        f"{label}: {value} €"
        for name, label in _COLUMN_LABELS.items()
        if (value := _text(row, name))
    ]
    if remark := _text(row, "erlaeuterungen"):
        columns.append(remark)
    return TaxAccountEntry(
        tax=_text(row, "text"),
        period="",
        due=_date(_text(row, "faelligkeitWertstellung")),
        amount=None,
        note="; ".join(columns),
    )


def _answer(part: ET.Element, tax_number: str) -> TaxAccountAnswer:
    query = next((c for c in part if _local(c) == "kontoabfrage-input"), None)
    if _text(query, "steuernummer") != tax_number:
        raise ElsterTaxAccountError("ELSTER hat zu einer anderen Steuernummer geantwortet.")
    year = _text(query, "zeitraum")
    answer = TaxAccountAnswer(
        kind=_text(query, "kontoabfrage-art"),
        tax_type=_text(query, "steuerart") or None,
        year=int(year) if year.isdigit() else None,
    )
    hint = next((c for c in part if _local(c) == "bearbeitungshinweis"), None)
    code = _text(hint, "return-code")
    if code and code != RC_OK:
        answer.error_code = code
        answer.error = _text(hint, "return-text") or "Fehler ohne Angabe"
        return answer
    if output := _all(part, "kontoabfrage-output"):
        answer.total = _amount(_text(output[0], "abfrage-gesamtsumme"))
        notes = [_text(output[0], "abfrage-erlaeuterung")]
        for tax in _all(output[0], "abfrage-steuerart"):
            label = _text(tax, "steuerart-klartext")
            if remark := _text(tax, "steuerart-erlaeuterung"):
                notes.append(f"{label}: {remark}")
            answer.entries += [_entry(label, item) for item in _all(tax, "steuerart-teilbetrag")]
        answer.note = "; ".join(filter(None, notes))
    elif plain := _all(part, "kontoabfrage_antwort"):
        answer.unclassified = True
        answer.entries = [_plain_entry(row) for row in _all(plain[0], "zeile")]
        answer.note = next(
            (_text(item, "keinLeistungsgebot") for item in _all(plain[0], "stpfl")), ""
        )
    else:
        answer.error_code = "ohne Daten"
        answer.error = "ELSTER hat zu diesem Teil keine Daten geliefert."
    return answer


def parse_tax_account_answers(xml: str, tax_number: str) -> list[TaxAccountAnswer]:
    try:
        root = ET.fromstring(xml)
    except ET.ParseError as exc:
        raise ElsterTaxAccountError("ELSTER hat keine lesbare Antwort geliefert.") from exc
    answers = [_answer(part, tax_number) for part in _all(root, "kontoabfrage-teil")]
    if answers:
        return answers
    failed = [
        (_text(result, "Code"), _text(result, "Text"))
        for rc in _all(root, "RC")
        for result in rc
        if _local(result) == "Rueckgabe" and _text(result, "Code") not in ("", RC_OK)
    ]
    # Im Nutzdatenheader steht der fachliche Grund, er kommt zuletzt.
    code, text = failed[-1] if failed else ("ohne Daten", "")
    return [
        TaxAccountAnswer(
            kind="", error_code=code, error=text or "ELSTER hat keine Kontodaten geliefert."
        )
    ]


def transfer_ticket(xml: str) -> str | None:
    match = re.search(r"<(?:\w+:)?TransferTicket>\s*(\w{1,64})\s*<", xml)
    return match[1] if match else None
