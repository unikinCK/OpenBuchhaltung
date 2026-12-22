"""Datensätze der ELSTER-Datenabholung: Postfach anfragen, Antwort lesen, Abholung bestätigen.

Verfahren ``ElsterDatenabholung`` Version 32 (ADR-011): ``PostfachAnfrage`` liefert die
Metadaten der bereitliegenden Dokumente mit Objekt-IDs, die Dateien selbst holt ``libotto``
(``app.services.otto``), ``PostfachBestaetigung`` meldet ELSTER die Abholung.
"""

from __future__ import annotations

import base64
import binascii
import html
import re
from collections.abc import Iterable
from dataclasses import dataclass, field
from datetime import date, datetime
from xml.etree import ElementTree as ET

from app.services.elster_xml import (
    ElsterXmlError,
    ElsterXmlOptions,
    build_elster_envelope,
    check_hersteller_id,
)

POSTBOX_VERSION = "32"
POSTBOX_NS = "http://finkonsens.de/elster/elsterdatenabholung/v3"
POSTBOX_PROCEDURE = "ElsterDatenabholung"
QUERY_DATENART = "PostfachAnfrage"
CONFIRM_DATENART = "PostfachBestaetigung"
POSTBOX_TESTMERKER = "700000001"
QUERY_PAGE_SIZE = 1000
# ELSTER nimmt je Nutzdatenblock höchstens 100 Bestätigungen an.
CONFIRM_MAX_ITEMS = 100
RC_OK = "0"
# „Es liegen keine Daten vor“ ist kein Fehler.
RC_NO_DATA = "190015302"

# Dokumentarten mit Schriftstücken. Reine Datensätze (z. B. ESB, USB) fehlen bewusst: Was wir
# nicht ablegen können, darf nicht abgeholt und als abgeholt bestätigt werden.
DOCUMENT_TYPES: dict[str, str] = {
    "DivaBescheidUSt": "Umsatzsteuerbescheid",
    "DivaBescheidKSt": "Körperschaftsteuerbescheid",
    "DivaBescheidGewSt": "Bescheid zur Gewerbesteuer (Finanzamt)",
    "DivaBescheidFEIN": "Feststellungsbescheid",
    "DivaBescheidGrundsteuer": "Bescheid zur Grundsteuer",
    "Gewerbesteuerbescheid": "Gewerbesteuerbescheid (Gemeinde)",
    "DivaSonstigerVA": "Sonstiger Bescheid",
    "DivaSonstigeMitteilung": "Schreiben des Finanzamts",
    "DivaAdvVA": "Bescheid zur Aussetzung der Vollziehung",
    "DivaAdvMitteilung": "Mitteilung zur Aussetzung der Vollziehung",
    "DivaAdvZinsVA": "Bescheid über Aussetzungszinsen",
    "DivaStundungVA": "Stundungsbescheid",
    "DivaStundungMitteilung": "Mitteilung zur Stundung",
    "DivaStundungZinsVA": "Bescheid über Stundungszinsen",
    "DivaErlassVA": "Erlassbescheid",
    "DivaErlassMitteilung": "Mitteilung zum Erlass",
    "EPBescheid": "Bescheid (Postfach)",
    "EPMitteilung": "Mitteilung (Postfach)",
    "EPKurzmitteilung": "Kurzmitteilung (Postfach)",
    "VerbindlicheAuskunft": "Verbindliche Auskunft",
    "VerbindlicheZusage": "Verbindliche Zusage",
    "WIdNrVA": "Wirtschafts-Identifikationsnummer",
    "EBilanzRueckmeldung": "Rückmeldung zur E-Bilanz",
}


class ElsterPostboxError(ElsterXmlError):
    """Die Antwort des Postfachs ist nicht verwertbar oder meldet einen Fehler."""


@dataclass(frozen=True, slots=True)
class PostboxFile:
    object_id: str
    size: int
    name: str
    mime_type: str


@dataclass(frozen=True, slots=True)
class PostboxEntry:
    external_id: str
    document_type: str
    meta: dict[str, str]
    message: str | None = None
    files: tuple[PostboxFile, ...] = ()

    @property
    def tax_number(self) -> str | None:
        return re.sub(r"\D", "", self.meta.get("steuernummer", "")) or None

    @property
    def document_date(self) -> date | None:
        for key in ("bescheiddatum", "erstelldatum"):
            if parsed := _parse_date(self.meta.get(key)):
                return parsed
        return None

    @property
    def available_until(self) -> date | None:
        return _parse_date(self.meta.get("verfuegbarbis"))

    @property
    def title(self) -> str:
        """Beste verfügbare Bezeichnung: Hauptdatei mit Veranlagungsjahr, sonst Betreff."""
        label = DOCUMENT_TYPES.get(self.document_type, self.document_type)
        name = self.files[0].name if self.files else ""
        # Dateinamen der Absender („scan_0815.pdf“) sagen weniger als die Dokumentart.
        if not name or re.search(r"\.\w{2,4}$", name):
            name = " ".join(self.meta.get("bezeichnungnachricht", "").split()) or label
        year = self.meta.get("veranlagungsjahr", "").strip()
        if re.fullmatch(r"\d{4}", year) and year not in name:
            name = f"{name} {year}"
        return name[:200]


@dataclass(slots=True)
class PostboxPage:
    entries: list[PostboxEntry] = field(default_factory=list)
    next_page_id: str | None = None


def _parse_date(value: str | None) -> date | None:
    try:
        return datetime.strptime((value or "").strip()[:8], "%Y%m%d").date()
    except ValueError:
        return None


def _q(name: str) -> str:
    return f"{{{POSTBOX_NS}}}{name}"


def _envelope(datenart: str, payload: ET.Element, sender: str, options: ElsterXmlOptions) -> str:
    check_hersteller_id(options)
    return build_elster_envelope(
        verfahren=POSTBOX_PROCEDURE,
        datenart=datenart,
        testmerker=POSTBOX_TESTMERKER if options.test else None,
        empfaenger=("L", "CS"),
        ticket="1",
        datenlieferant=sender,
        options=options,
        payload=payload,
        payload_namespace=POSTBOX_NS,
    )


def build_postbox_query_xml(
    *,
    sender: str,
    options: ElsterXmlOptions,
    include_fetched: bool = False,
    after_id: str | None = None,
) -> str:
    root = ET.Element(_q("Datenabholung"), {"version": POSTBOX_VERSION})
    attributes = {
        "einschraenkung": "alle" if include_fetched else "neue",
        "max": str(QUERY_PAGE_SIZE),
    }
    if after_id:
        attributes["paginierungLetzteBestId"] = after_id
    query = ET.SubElement(root, _q("PostfachAnfrage"), attributes)
    for name in DOCUMENT_TYPES:
        ET.SubElement(query, _q("DatenartBereitstellung"), {"name": name})
    return _envelope(QUERY_DATENART, root, sender, options)


def build_postbox_confirm_xml(
    *, sender: str, options: ElsterXmlOptions, external_ids: Iterable[str]
) -> str:
    ids = list(external_ids)
    if not 1 <= len(ids) <= CONFIRM_MAX_ITEMS:
        raise ElsterPostboxError(f"Je Bestätigung sind 1 bis {CONFIRM_MAX_ITEMS} Einträge möglich.")
    root = ET.Element(_q("Datenabholung"), {"version": POSTBOX_VERSION})
    confirm = ET.SubElement(root, _q("PostfachBestaetigung"))
    items = ET.SubElement(confirm, _q("Bereitstellungen"))
    for external_id in ids:
        ET.SubElement(items, _q("Bereitstellung"), {"id": external_id})
    return _envelope(CONFIRM_DATENART, root, sender, options)


# ---------------------------------------------------------------------------
# Antworten
# ---------------------------------------------------------------------------


def _local(element: ET.Element) -> str:
    return element.tag.rsplit("}", 1)[-1]


def _all(element: ET.Element, name: str) -> list[ET.Element]:
    return [item for item in element.iter() if _local(item) == name]


def _child_text(element: ET.Element, name: str) -> str:
    return next(((c.text or "").strip() for c in element if _local(c) == name), "")


def _parse(xml: str) -> ET.Element:
    try:
        return ET.fromstring(xml)
    except ET.ParseError as exc:
        raise ElsterPostboxError("ELSTER hat keine lesbare Postfach-Antwort geliefert.") from exc


def _return_codes(root: ET.Element) -> list[tuple[str, str]]:
    """Codes aus Transfer- und Nutzdatenheader (``RC/Rueckgabe``)."""
    return [
        (_child_text(result, "Code"), _child_text(result, "Text"))
        for rc in _all(root, "RC")
        for result in rc
        if _local(result) == "Rueckgabe"
    ]


def _plain_text(value: str) -> str:
    """Nachrichtentext ohne HTML; ELSTER liefert ihn in der Regel Base64-kodiert."""
    try:
        value = base64.b64decode(value, validate=True).decode("utf-8")
    except (binascii.Error, ValueError):
        pass
    value = re.sub(r"(?i)<br\s*/?>|</(p|div|li|h\d)>", "\n", value)
    value = html.unescape(re.sub(r"<[^>]+>", "", value))
    return re.sub(r"\n\s*\n+", "\n\n", value).strip()


def _entry(document_type: str, element: ET.Element) -> PostboxEntry | None:
    external_id = element.get("id") or ""
    if not re.fullmatch(r"[A-Za-z0-9_-]{1,64}", external_id):
        return None
    meta: dict[str, str] = {}
    message = None
    for item in _all(element, "Meta"):
        name, text = item.get("name") or "", (item.text or "").strip()
        if name == "textnachricht":
            message = _plain_text(text) or message
        elif name and text:
            meta.setdefault(name, text)
    files = [
        PostboxFile(
            object_id=_child_text(item, "DateiReferenzId"),
            size=int(_child_text(item, "DateiGroesse") or 0),
            name=" ".join(
                (
                    _child_text(item, "Dateibezeichnung")
                    or _child_text(item, "DateinameMitErweiterung")
                ).split()
            ),
            mime_type=_child_text(item, "Dateityp").lower(),
        )
        for item in _all(element, "Anhang")
    ]
    if not files:
        # Manche Dokumentarten (z. B. WIdNrVA) liefern das PDF als Datenpaket ohne Dateiangaben.
        files = [
            PostboxFile(
                object_id=_child_text(item, "ReferenzId"),
                size=int(_child_text(item, "Groesse") or 0),
                name="",
                mime_type="",
            )
            for item in _all(element, "Datenpaket")
        ]
    return PostboxEntry(
        external_id=external_id,
        document_type=document_type,
        meta=meta,
        message=message,
        files=tuple(item for item in files if item.object_id),
    )


def parse_postbox_page(xml: str) -> PostboxPage:
    root = _parse(xml)
    answers = _all(root, "PostfachAnfrageAntwort")
    codes = _return_codes(root)
    for code, text in codes:
        if code == RC_NO_DATA:
            return PostboxPage()
        if code != RC_OK:
            raise ElsterPostboxError(f"ELSTER meldet: {text or 'Fehler'} ({code}).")
    if not answers:
        raise ElsterPostboxError("Die Antwort von ELSTER enthält keine Postfachdaten.")
    page = PostboxPage(next_page_id=answers[0].get("paginierungLetzteBestId") or None)
    for group in _all(answers[0], "DatenartBereitstellung"):
        for element in _all(group, "Bereitstellung"):
            if entry := _entry(group.get("name") or "", element):
                page.entries.append(entry)
    return page


def parse_postbox_confirmation(xml: str) -> dict[str, str | None]:
    """Je Bereitstellungs-ID ``None`` (bestätigt) oder der Fehlertext von ELSTER."""
    root = _parse(xml)
    results: dict[str, str | None] = {}
    for answer in _all(root, "PostfachBestaetigungAntwort"):
        for element in _all(answer, "Bereitstellung"):
            external_id = element.get("id")
            if not external_id:
                continue
            outcome = _all(element, "Rueckgabe")
            code = _child_text(outcome[0], "Code") if outcome else RC_OK
            text = _child_text(outcome[0], "Text") if outcome else ""
            results[external_id] = None if code == RC_OK else f"{text or 'Fehler'} ({code})"
    if not results:
        failed = [f"{text} ({code})" for code, text in _return_codes(root) if code != RC_OK]
        raise ElsterPostboxError(
            "ELSTER hat die Abholung nicht bestätigt: " + ("; ".join(failed) or "ohne Angabe")
        )
    return results
