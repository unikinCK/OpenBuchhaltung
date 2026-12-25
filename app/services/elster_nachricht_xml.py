"""Datensätze der Nachrichten ans Finanzamt (Verfahren ``ElsterNachricht``, ADR-011).

Versionen, Schlüssel und Grenzen stammen aus der ERiC-Dokumentation 44.3 (Jahresdokumentation je
Datenart, Entwicklerhandbuch Kap. 9.11, Release Notes). Neuere Versionen mit Testmerkerpflicht
(``SonstigeNachrichten_23``, ``Belegnachreichung_25``) nimmt ELSTER nur als Test an.
"""

from __future__ import annotations

import base64
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import date
from typing import Any
from xml.etree import ElementTree as ET

from app.services.elster_declaration_xml import require_company_address
from app.services.elster_xml import (
    ELSTER_TESTMERKER,
    ElsterXmlError,
    ElsterXmlOptions,
    _clip,
    _split_street,
    _sub,
    _tostring_default_namespace,
    _transfer_datenlieferant,
    build_elster_envelope,
    check_hersteller_id,
    elster_tax_number,
)
from domain.models import Company

VERFAHREN = "ElsterNachricht"
NACHRICHT_NS = "http://finkonsens.de/elster/elsternachricht/{name}/v{version}"
ANHAENGE_NS = "http://finkonsens.de/elster/anhaenge/simple/v3"
ANHAENGE_VERSION = "3"

KIND_MESSAGE = "sonstige_nachricht"
KIND_DOCUMENTS = "belegnachreichung"
KIND_EXTENSION = "fristverlaengerung"
KIND_PREPAYMENT = "anpassung_vz"
KIND_DEFERRAL = "stundung"
KIND_OBJECTION = "einspruch"
KIND_WITHDRAWAL = "einspruch_ruecknahme"


@dataclass(frozen=True, slots=True)
class MessageKind:
    """Eine Datenart; ``key`` ist zugleich das Verfahren an ``ElsterSubmission``."""

    key: str
    label: str
    description: str
    datenart: str
    version: int
    root: str
    attachments: bool = True

    @property
    def namespace(self) -> str:
        return NACHRICHT_NS.format(name=self.datenart.lower(), version=self.version)

    @property
    def datenart_version(self) -> str:
        return f"{self.datenart}_{self.version}"


MESSAGE_KINDS: dict[str, MessageKind] = {
    kind.key: kind
    for kind in (
        MessageKind(
            KIND_MESSAGE,
            "Sonstige Nachricht",
            "Freie Mitteilung oder Antwort auf eine Rückfrage, wenn keine andere Art passt.",
            "SonstigeNachrichten",
            22,
            "Nachricht",
        ),
        MessageKind(
            KIND_DOCUMENTS,
            "Belegnachreichung",
            "Unterlagen zu einer Steuererklärung oder Anmeldung nachreichen.",
            "Belegnachreichung",
            24,
            "Belegnachreichung",
        ),
        MessageKind(
            KIND_EXTENSION,
            "Antrag auf Fristverlängerung",
            "Mehr Zeit für die Abgabe einer Steuererklärung oder Voranmeldung beantragen.",
            "Fristverlaengerung",
            22,
            "Fristverlaengerung",
        ),
        MessageKind(
            KIND_PREPAYMENT,
            "Antrag auf Anpassung der Vorauszahlungen",
            "Körperschaft- oder Gewerbesteuer-Vorauszahlungen herabsetzen oder erhöhen lassen.",
            "AnpassungVorauszahlung",
            22,
            "Vorauszahlung",
        ),
        MessageKind(
            KIND_DEFERRAL,
            "Antrag auf Verrechnungsstundung",
            "Fällige Steuer stunden lassen, bis eine erwartete Erstattung verrechnet ist.",
            "StundungAntrag",
            1,
            "StundungAntrag",
        ),
        MessageKind(
            KIND_OBJECTION,
            "Einspruch",
            "Gegen einen Steuerbescheid vorgehen, auf Wunsch mit Aussetzung der Vollziehung.",
            "Einspruch",
            23,
            "Einspruch",
        ),
        MessageKind(
            KIND_WITHDRAWAL,
            "Rücknahme eines Einspruchs",
            "Einen eingelegten Einspruch vollständig zurücknehmen.",
            "EinspruchRuecknahme",
            2,
            "EinspruchRuecknahme",
            attachments=False,
        ),
    )
}

MONTHS = {
    f"{number:02d}": name
    for number, name in enumerate(
        (
            "Januar",
            "Februar",
            "März",
            "April",
            "Mai",
            "Juni",
            "Juli",
            "August",
            "September",
            "Oktober",
            "November",
            "Dezember",
        ),
        start=1,
    )
}
QUARTERS = {str(40 + number): f"{number}. Quartal" for number in range(1, 5)}
WHOLE_YEAR = "00"
SPECIAL_PREPAYMENT = "13"
LATE_PREPAYMENT = "45"
WAGE_TAX_YEAR = "19"
PERIOD_LABELS = {
    **MONTHS,
    **QUARTERS,
    WHOLE_YEAR: "Jahr",
    SPECIAL_PREPAYMENT: "Sondervorauszahlung",
    LATE_PREPAYMENT: "Nachträgliche Vorauszahlung",
    WAGE_TAX_YEAR: "Kalenderjahr",
}
ADVANCE_PERIODS = frozenset({*MONTHS, *QUARTERS})

VAT_ADVANCE = "200"
WAGE_TAX = "0010"
# Steuerarten, die für Kapitalgesellschaften infrage kommen. Anmeldungen brauchen einen Zeitraum
# und stehen nie neben Jahreserklärungen.
DOCUMENT_TAX_TYPES = {
    "0610": "Körperschaftsteuererklärung",
    "1840": "Gewerbesteuererklärung",
    "0200": "Umsatzsteuer-Jahreserklärung",
    "2160": "E-Bilanz",
    VAT_ADVANCE: "Umsatzsteuer-Voranmeldung",
    WAGE_TAX: "Lohnsteuer-Anmeldung",
    "1280": "Kapitalertragsteuer-Anmeldung",
    "1380": "OSS/IOSS",
}
DOCUMENT_PERIOD_TYPES = frozenset({VAT_ADVANCE, WAGE_TAX})
EXTENSION_TAX_TYPES = {
    "0610": "Körperschaftsteuererklärung",
    "1840": "Gewerbesteuererklärung",
    "0200": "Umsatzsteuer-Jahreserklärung",
    "2160": "Bilanz",
    "0611": "Erklärung zur Zerlegung der Körperschaftsteuer",
    VAT_ADVANCE: "Umsatzsteuer-Voranmeldung",
}
EXTENSION_PERIOD_TYPES = frozenset({VAT_ADVANCE})
PROCESSING = {
    "maschinell": "Maschinelle Prüfung genügt",
    "personell": "Ein Mensch soll den Antrag bearbeiten",
}

TRADE_TAX = "1840"
TRADE_TAX_BASE = "1841"
PREPAYMENT_TAX_TYPES = {
    "0610": "Körperschaftsteuer",
    TRADE_TAX_BASE: "Gewerbesteuermessbetrag",
    TRADE_TAX: "Gewerbesteuer (nur Berlin, Bremen, Hamburg)",
}
PREPAYMENT_QUARTERS = {
    "Q1": "ab 1. Quartal",
    "Q2": "ab 2. Quartal",
    "Q3": "ab 3. Quartal",
    "Q4": "ab 4. Quartal",
    "nVz": "nachträgliche Vorauszahlung",
}
# Länder, in denen das Finanzamt auch die Gewerbesteuer festsetzt und erhebt.
CITY_STATE_PREFIXES = ("11", "22", "24")

VAT_CLAIMS = {
    "2900000": "Umsatzsteuer",
    "2900009": "Säumniszuschlag zur Umsatzsteuer",
    "2900001": "Verspätungszuschlag zur Umsatzsteuer",
    "2900002": "Zinsen zur Umsatzsteuer",
}
CORPORATE_CLAIMS = {
    "2500000": "Körperschaftsteuer",
    "2550000": "Solidaritätszuschlag zur Körperschaftsteuer",
    "2500009": "Säumniszuschlag zur Körperschaftsteuer",
    "2550009": "Säumniszuschlag zum Solidaritätszuschlag",
    "2500001": "Verspätungszuschlag zur Körperschaftsteuer",
    "2500002": "Zinsen zur Körperschaftsteuer",
    "2550007": "Zinsen zum Solidaritätszuschlag",
}
CLAIM_TYPES = {**VAT_CLAIMS, **CORPORATE_CLAIMS}
_CORPORATE_PERIODS = frozenset({WHOLE_YEAR, *QUARTERS, LATE_PREPAYMENT})
_VAT_PERIODS = frozenset({WHOLE_YEAR, *MONTHS, *QUARTERS, SPECIAL_PREPAYMENT})
CLAIM_PERIODS: dict[str, frozenset[str]] = {
    **dict.fromkeys(VAT_CLAIMS, _VAT_PERIODS),
    **dict.fromkeys(CORPORATE_CLAIMS, _CORPORATE_PERIODS),
    "2900001": _VAT_PERIODS - {SPECIAL_PREPAYMENT},
    "2500001": frozenset({WHOLE_YEAR}),
}
REFUND_REASONS = {"1": "Steuererklärung ist eingereicht", "2": "Anderer Antrag ist gestellt"}


@dataclass(frozen=True, slots=True)
class AssessmentType:
    """Verwaltungsakt, gegen den sich ein Einspruch richtet (``VaId``)."""

    label: str
    year: bool | None = True
    period: bool | None = False
    reference_date: bool | None = False


OTHER_ASSESSMENT = "57"
# ``True`` Pflicht, ``False`` unzulässig, ``None`` freiwillig.
ASSESSMENT_TYPES = {
    "44": AssessmentType("Körperschaftsteuer – Festsetzung"),
    "49": AssessmentType("Körperschaftsteuer – Vorauszahlungen"),
    "185": AssessmentType(
        "Körperschaftsteuer – gesonderte Feststellungen nach § 27 Abs. 2 und § 28 Abs. 1 KStG",
        year=False,
        reference_date=True,
    ),
    "34": AssessmentType("Gewerbesteuer – Messbetragsfestsetzung"),
    "69": AssessmentType("Umsatzsteuer – Anmeldung/Festsetzung Jahr"),
    "72": AssessmentType("Umsatzsteuer – Voranmeldung/Vorauszahlung", period=True),
    "124": AssessmentType("Lohnsteuer – Anmeldung/Festsetzung Jahr"),
    "52": AssessmentType("Lohnsteuer – Anmeldung/Festsetzung Monat/Quartal", period=True),
    OTHER_ASSESSMENT: AssessmentType(
        "Sonstiger Verwaltungsakt", year=None, period=None, reference_date=None
    ),
}
SUSPENSION = {
    "none": "Nicht beantragen",
    "full": "In voller Höhe beantragen",
    "partial": "Teilweise beantragen",
}
_SUSPENSION_CODES = {"none": "k", "full": "v", "partial": "t"}

MAX_ATTACHMENTS = 20
MAX_ATTACHMENT_BYTES = 10_485_760
MAX_ATTACHMENTS_BYTES = 38_700_000
MAX_ATTACHMENT_PAGES = 200
MAX_ATTACHMENT_NAME = 50

# Zeichensatz ``Standard_E_V2``, den ELSTER in Texten annimmt.
_FORBIDDEN_RE = re.compile("[^\n -~¡-£¥§ª-¬®-³µ¹-»¿-ÿŒœŠšŸŽž€]")
# Typografische Zeichen aus Textverarbeitungen, die der Zeichensatz nicht kennt.
_REPLACEMENTS = str.maketrans(
    {
        "„": '"',
        "“": '"',
        "”": '"',
        "‚": "'",
        "‘": "'",
        "’": "'",
        "–": "-",
        "—": "-",
        "‑": "-",
        "−": "-",
        "…": "...",
        "•": "-",
        "\u00a0": " ",
        "\u202f": " ",
        "\u2009": " ",
        "\t": " ",
        "\u00ad": "",
        "\u200b": "",
        "\r": "\n",
    }
)


def elster_text(value: str) -> str:
    """Text im Zeichensatz von ELSTER, soweit er sich ohne Sinnänderung umschreiben lässt."""
    return value.replace("\r\n", "\n").translate(_REPLACEMENTS).strip()


def forbidden_characters(value: str) -> list[str]:
    return sorted(set(_FORBIDDEN_RE.findall(value)))


@dataclass(frozen=True, slots=True)
class MessageFile:
    """Anhang, wie ihn das Finanzamt erhält."""

    name: str
    sha256: str
    content: bytes


def _german(value: str | None) -> str | None:
    return date.fromisoformat(value).strftime("%d.%m.%Y") if value else None


def _phone(company: Company) -> str | None:
    return re.sub(r"[^0-9+,./-]", "", company.phone or "")[:20] or None


def _email(company: Company) -> str | None:
    email = (company.email or "").strip()
    return email if "@" in email and len(email) <= 128 else None


class _Builder:
    """Hängt Elemente eines Namensraums in Schemareihenfolge an; leere Angaben entfallen."""

    def __init__(self, namespace: str) -> None:
        self.namespace = namespace

    def root(self, tag: str, version: str) -> ET.Element:
        return ET.Element(f"{{{self.namespace}}}{tag}", {"version": version})

    def group(self, parent: ET.Element, *path: str) -> ET.Element:
        for tag in path:
            parent = ET.SubElement(parent, f"{{{self.namespace}}}{tag}")
        return parent

    def add(self, parent: ET.Element, **values: str | None) -> None:
        for tag, value in values.items():
            _sub(parent, f"{{{self.namespace}}}{tag}", value or None)


def _add_address(b: _Builder, parent: ET.Element, company: Company) -> None:
    street, number, suffix = _split_street(company.street)
    b.add(
        b.group(parent, "Adresse", "StrAdrInl"),
        Strasse=_clip(street, 72),
        Hausnummer=(number or "").lstrip("0")[:5],
        Hausnummernzusatz=_clip(suffix, 20),
        Postleitzahl=(company.postal_code or "").strip(),
        Ort=_clip(company.city, 72),
    )


def _add_taxpayer(b: _Builder, parent: ET.Element, company: Company) -> None:
    person = b.group(parent, "Steuerpflichtiger")
    b.add(
        person,
        SteuerpflichtigerTyp="NichtNatPerson",
        Name=_clip(company.name, 72),
        Telefon=_phone(company),
        Email=_email(company),
    )
    _add_address(b, person, company)


def _message(b: _Builder, root: ET.Element, company: Company, number: str, c: Mapping) -> None:
    b.add(root, Steuernummer=number)
    _add_taxpayer(b, root, company)
    b.add(b.group(root, "Inhalt"), Betreff=c["subject"], Text=c["text"])


def _documents(b: _Builder, root: ET.Element, company: Company, number: str, c: Mapping) -> None:
    b.add(b.group(root, "Ordnungsbegriff"), Steuernummer=number)
    b.add(
        b.group(root, "Persoenliche_Daten", "Person_A"),
        SteuerpflichtigerTyp="NichtNatPerson",
        Name=_clip(company.name, 72),
    )
    records = b.group(root, "Belege")
    b.add(records, Jahr=str(c["year"]), Zeitraum=c.get("period"), Text=c.get("text"))
    for code in c["tax_types"]:
        b.add(b.group(records, "Steuerarten"), Steuerart=code)


def _extension(b: _Builder, root: ET.Element, company: Company, number: str, c: Mapping) -> None:
    b.add(root, Steuernummer=number, Begruendung=c["text"], Bearbeitungsart=c["processing"])
    _add_taxpayer(b, root, company)
    request = b.group(root, "AntragFuerVZ")
    b.add(
        request,
        Jahr=str(c["year"]),
        Zeitraum=c.get("period"),
        Fristbis=_german(c["requested_until"]),
    )
    for code in c["tax_types"]:
        b.add(b.group(request, "Steuerarten"), Steuerart=code)


def _prepayment(b: _Builder, root: ET.Element, company: Company, number: str, c: Mapping) -> None:
    b.add(root, Steuernummer=number, Begruendung=c["text"])
    _add_taxpayer(b, root, company)
    for item in c["items"]:
        b.add(
            b.group(root, "AntragFuerSteuerartZeitraum"),
            Steuerart=item["tax_type"],
            Quartal=item.get("quarter"),
            Jahr=str(item["year"]),
        )


def _add_claims(
    b: _Builder, parent: ET.Element, rows: Sequence[Mapping[str, Any]], amount_tag: str
) -> None:
    for tag, codes in (("UmsatzSt", VAT_CLAIMS), ("KoerperschaftSt", CORPORATE_CLAIMS)):
        for row in rows:
            if row["tax_type"] not in codes:
                continue
            claim = b.group(parent, tag)
            b.add(
                claim,
                AbgabeArt=row["tax_type"],
                Jahr=str(row["year"]),
                Zeitraum=row["period"],
                Faelligkeit=_german(row.get("due_date")),
            )
            b.add(claim, **{amount_tag: row["amount"]})


def _deferral(b: _Builder, root: ET.Element, company: Company, number: str, c: Mapping) -> None:
    request = b.group(root, "Stundung")
    b.add(b.group(request, "StundArt"), StgArt="1")
    b.add(b.group(request, "Ordnungsbegriff"), Steuernummer=number)
    person = b.group(request, "Steuerpflichtiger")
    b.add(
        person,
        SteuerpflichtigerTyp="NichtNatPerson",
        Name=_clip(company.name, 72),
        Telefon=_phone(company),
        Email=_email(company),
    )
    street, house_number, suffix = _split_street(company.street)
    b.add(
        b.group(person, "Adr", "StrAdr"),
        Str=_clip(street, 72),
        HausNr=(house_number or "")[:4],
        HausNrZu=_clip(suffix, 20),
        Plz=(company.postal_code or "").strip(),
        Ort=_clip(company.city, 72),
    )
    _add_claims(b, b.group(request, "ZuStdAbg", "BetriebSt"), c["taxes"], "ZuStundenderBetrag")
    refund = b.group(request, "ErstattungsAnsp")
    b.add(
        refund,
        Steuernummer=number,
        Begruendung=c["refund_reason"],
        ArtAntrag=c.get("refund_request"),
    )
    _add_claims(b, b.group(refund, "AbgabeArtErst"), c["refunds"], "ErwErstattung")
    if c.get("text"):
        b.add(b.group(request, "SonstAng"), Erlaeuterungen=c["text"])


def _add_objector(b: _Builder, parent: ET.Element, company: Company, number: str) -> None:
    b.add(b.group(parent, "Ordnungsbegriff"), Steuernummer=number)
    person = b.group(parent, "Einspruchsfuehrer")
    b.add(person, Name=_clip(company.name, 72))
    _add_address(b, person, company)
    if _email(company) or _phone(company):
        b.add(b.group(person, "Kontakt"), Email=_email(company), Telefon=_phone(company))


def _add_assessment(b: _Builder, parent: ET.Element, c: Mapping, suspension: str | None) -> None:
    b.add(
        b.group(parent, "Verwaltungsakt"),
        VaId=c["assessment_type"],
        VerwaltungsaktSonstiger=c.get("assessment_name"),
        Jahr=str(c["year"]) if c.get("year") else None,
        Zeitraum=c.get("period"),
        Stichtag=_german(c.get("reference_date")),
        Verwaltungsakt_Datum=_german(c["assessment_date"]),
        AdV=suspension,
    )


def _objection(b: _Builder, root: ET.Element, company: Company, number: str, c: Mapping) -> None:
    _add_objector(b, root, company, number)
    _add_assessment(b, root, c, _SUSPENSION_CODES[c["suspension"]])
    b.add(
        b.group(root, "Begruendungen", "Begruendung"),
        Schlagwort=c["subject"],
        Text=c["text"],
        AdV_aktiv="X" if c["suspension"] != "none" else None,
    )


def _withdrawal(b: _Builder, root: ET.Element, company: Company, number: str, c: Mapping) -> None:
    objection = b.group(root, "Einspruch")
    b.add(
        objection,
        RuecknahmeVollstaendig="X" if c["complete"] else None,
        ETidUrspruenglicherEinspruch=c.get("original_ticket"),
    )
    _add_objector(b, objection, company, number)
    _add_assessment(b, objection, c, None)


_WRITERS = {
    KIND_MESSAGE: _message,
    KIND_DOCUMENTS: _documents,
    KIND_EXTENSION: _extension,
    KIND_PREPAYMENT: _prepayment,
    KIND_DEFERRAL: _deferral,
    KIND_OBJECTION: _objection,
    KIND_WITHDRAWAL: _withdrawal,
}


def _attachments_xml(company: Company, files: Sequence[MessageFile]) -> str:
    b = _Builder(ANHAENGE_NS)
    root = b.root("Anhaenge", ANHAENGE_VERSION)
    # Pflicht: ELSTER meldet zurück, wenn es einen Anhang wegen Schadinhalten löscht.
    b.add(
        b.group(root, "Rueckmeldung"),
        RueckmeldungGewuenscht="true",
        EmailRueckmeldung=_email(company),
    )
    for file in files:
        b.add(
            b.group(root, "Anhang"),
            Dateibezeichnung=file.name,
            Dateityp="application/pdf",
            Dateiinhalt=base64.b64encode(file.content).decode("ascii"),
        )
    return _tostring_default_namespace(root, ANHAENGE_NS)


def build_message_elster_xml(
    *,
    kind: MessageKind,
    message_id: int,
    content: Mapping[str, Any],
    files: Sequence[MessageFile],
    company: Company,
    options: ElsterXmlOptions,
) -> str:
    """Baut den Datensatz zu geprüften Angaben (``tax_office_messages.message_problems``)."""
    check_hersteller_id(options)
    tax_number = elster_tax_number(company.tax_number, company.tax_office_number)
    require_company_address(company, "Nachricht ans Finanzamt")
    b = _Builder(kind.namespace)
    root = b.root(kind.root, str(kind.version))
    _WRITERS[kind.key](b, root, company, tax_number, content)
    payload = _tostring_default_namespace(root, kind.namespace)
    if bad := forbidden_characters(re.sub(r"&#?\w+;", "", payload)):
        raise ElsterXmlError(
            f"Diese Zeichen nimmt ELSTER nicht an: {' '.join(bad)}. Bitte Text und Firmendaten "
            "prüfen."
        )
    if files:
        payload += "\n" + _attachments_xml(company, files)
    return build_elster_envelope(
        verfahren=VERFAHREN,
        datenart=kind.datenart,
        testmerker=ELSTER_TESTMERKER if options.test else None,
        empfaenger=("F", tax_number[:4]),
        ticket=str(message_id),
        datenlieferant=_transfer_datenlieferant(company),
        options=options,
        payload=payload,
    )


_FILE_CONTENT_RE = re.compile(r"<Dateiinhalt>[^<]*</Dateiinhalt>")


def archived_message_xml(
    payload_xml: str, payload_hash: str, files: Sequence[tuple[str, int]]
) -> str:
    """Datensatz fürs Protokoll: Verweise auf die Belege statt der Dateien selbst.

    ``files``: SHA-256 und Beleg-ID in Reihenfolge der Anhänge. Setzt man die Dateien als Base64
    wieder ein und entfernt den Kommentar, entsteht der gesendete Datensatz.
    """
    if not files:
        return payload_xml
    references = iter(files)

    def reference(_match: re.Match[str]) -> str:
        sha256, document_id = next(references)
        return f"<Dateiinhalt>Beleg {document_id}, SHA-256 {sha256}</Dateiinhalt>"

    return (
        _FILE_CONTENT_RE.sub(reference, payload_xml)
        + "<!-- Dateiinhalte durch Verweise ersetzt. SHA-256 des vollständigen Datensatzes: "
        + f"{payload_hash} -->\n"
    )
