"""Amtlicher ElsterXML-Datensatz der Zusammenfassenden Meldung (Datenart ``ZMDO``).

Aufbau, Codes und Regeln stammen aus dem Schema ``zm_000005.xsd`` und der Jahresdokumentation
``ZMDO`` der ERiC-Dokumentation; das Schema selbst liegt nicht im Repo (ERiC-Lizenz, ADR-011):

* Meldezeitraum ``quart``: 1–4 = Quartal, 5 = Kalenderjahr, 21–32 = Januar bis Dezember.
* ``meldeart``: 10 = Erstmeldung, 11 = berichtigte Meldung. Ob eine berichtigte Meldung alle oder
  nur die geänderten Zeilen enthält, sagen die Unterlagen nicht; sie wird deshalb nicht angeboten.
* ``umsatzart``: L = innergemeinschaftliche Lieferung, S = sonstige Leistung, D = Dreiecksgeschäft.
* ``zulassNr``: Paginierbuchstabe ``N`` für ERiC; ohne eigene (nicht mehr vergebene)
  Teilnehmernummer der feste Wert ``1111111``.
* ``anzeige``/``widerruf`` binden den Unternehmer nach § 18a Abs. 1 UStG mindestens zwölf Monate an
  die monatliche Abgabe bzw. heben das auf; OpenBuchhaltung meldet immer ``false``.
* Empfänger ist das Bundeszentralamt für Steuern (``<Empfaenger id="L">BF``).
"""

from __future__ import annotations

import re
from decimal import Decimal
from xml.etree import ElementTree as ET

from app.services.elster_xml import (
    _PERIOD_MONTH_RE,
    _PERIOD_QUARTER_RE,
    _PLZ_RE,
    ELSTER_NS,
    ELSTER_TESTMERKER,
    ElsterXmlError,
    ElsterXmlOptions,
    _clip,
    _split_street,
    _sub,
    _transfer_datenlieferant,
    build_elster_envelope,
    check_hersteller_id,
)
from domain.models import Company, ZmReturn

# Die ZM ist nicht nach Jahren versioniert.
ZM_DATENART_VERSION = "ZMDO"
ZM_SCHEMA_VERSION = "000005"

_OWN_VAT_ID_RE = re.compile(r"^DE[0-9]{9}$")
_PHONE_RE = re.compile(r"^[0-9 +\-/()]{1,20}$")


def zm_period(period_label: str) -> tuple[str, str]:
    """``(quart, jahr)`` zum Zeitraum ``JJJJ-MM``, ``JJJJ-Qn`` oder ``JJJJ``."""
    label = period_label.strip()
    if match := _PERIOD_MONTH_RE.match(label):
        return str(20 + int(match["month"])), match["year"]
    if match := _PERIOD_QUARTER_RE.match(label):
        return match["quarter"], match["year"]
    if re.fullmatch(r"\d{4}", label):
        return "5", label
    raise ElsterXmlError(
        f"Zeitraum {period_label} ist für die Zusammenfassende Meldung nicht zulässig "
        "(nur Monat, Quartal oder Jahr)."
    )


def zm_reportable_rows(rows: list[dict]) -> list[dict]:
    """Zeilen mit einem Betrag in vollen Euro; Nullmeldungen nimmt ELSTER nicht an."""
    return [row for row in rows if Decimal(str(row["amount_euro"])) != 0]


def build_zm_elster_xml(
    *, zm_return: ZmReturn, company: Company, options: ElsterXmlOptions
) -> str:
    """Erzeugt den ElsterXML-Datensatz einer Zusammenfassenden Meldung (Erstmeldung)."""
    check_hersteller_id(options)
    quart, year = zm_period(zm_return.period_label)
    vat_id = "".join((company.vat_id or "").split()).upper()
    if not _OWN_VAT_ID_RE.match(vat_id):
        raise ElsterXmlError(
            "Für die Zusammenfassende Meldung fehlt die deutsche USt-IdNr. der Gesellschaft "
            "(DE und neun Ziffern, Firmendaten)."
        )
    country = (company.country_code or "DE").strip().upper()
    postal_code = (company.postal_code or "").strip()
    if not (company.street and company.city and (country != "DE" or _PLZ_RE.match(postal_code))):
        raise ElsterXmlError(
            "Für die Zusammenfassende Meldung braucht ELSTER Straße, Postleitzahl und Ort "
            "(Firmendaten)."
        )
    rows = zm_reportable_rows(zm_return.rows)
    if not rows:
        raise ElsterXmlError(
            "Die Zusammenfassende Meldung enthält keine Umsätze; "
            "Nullmeldungen sind nicht abzugeben."
        )

    n = f"{{{ELSTER_NS}}}"
    root = ET.Element(f"{n}zm", {"version": ZM_SCHEMA_VERSION})
    business = ET.SubElement(root, f"{n}unternehmer")
    _sub(business, f"{n}knri", vat_id)
    participant = ET.SubElement(business, f"{n}zulassNr")
    _sub(participant, f"{n}zulnr1", "N")
    _sub(participant, f"{n}zulnr2", "1111111")

    address = ET.SubElement(business, f"{n}anschrift")
    street, house_number, house_suffix = _split_street(company.street)
    phone = " ".join((company.phone or "").split())
    for tag, value in (
        ("name", _clip(company.name, 100)),
        ("strasse", _clip(street, 30)),
        ("hausnr", house_number),
        ("hausnrzusatz", _clip(house_suffix, 10)),
        ("plz", postal_code or None),
        ("ort", _clip(company.city, 30)),
        ("staat", country),
        ("telefon", phone if _PHONE_RE.match(phone) else None),
    ):
        _sub(address, f"{n}{tag}", value)

    report = ET.SubElement(business, f"{n}zm-zeilen", {"waehrung": "1", "meldeart": "10"})
    _sub(report, f"{n}anzeige", "false")
    _sub(report, f"{n}widerruf", "false")
    period = ET.SubElement(report, f"{n}mzr")
    _sub(period, f"{n}quart", quart)
    _sub(period, f"{n}jahr", year)
    for row in rows:
        line = ET.SubElement(report, f"{n}zeile", {"umsatzart": str(row["kind"])})
        _sub(line, f"{n}knre", str(row["vat_id"]))
        _sub(line, f"{n}betrag", str(int(Decimal(str(row["amount_euro"])))))

    return build_elster_envelope(
        verfahren="ElsterExtern",
        datenart="ZMDO",
        testmerker=ELSTER_TESTMERKER if options.test else None,
        empfaenger=("L", "BF"),
        ticket=str(zm_return.id),
        datenlieferant=_transfer_datenlieferant(company),
        options=options,
        payload=root,
        payload_namespace=ELSTER_NS,
    )
