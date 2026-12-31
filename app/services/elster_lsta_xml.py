"""Amtlicher ElsterXML-Datensatz der Lohnsteuer-Anmeldung (Datenart ``LStA``).

Aufbau, Codes und Regeln stammen aus dem Schema ``LStA-<Jahr>.xsd`` und der Jahresdokumentation
``LStA`` der ERiC-Dokumentation; das Schema selbst liegt nicht im Repo (ERiC-Lizenz, ADR-011):

* Zeitraum 01–12, 41–44 oder 19 (Kalenderjahr); alle Beträge mit zwei Nachkommastellen.
* Pflicht sind Kz 42 (oder 41/44), 48, 49, 83 und 86, auch mit 0 (Nullmeldung).
* Lohnsteuer, Solidaritätszuschlag und Kirchensteuer nennen neben der Summe die Beträge für
  Vorjahr, laufendes Jahr und Folgejahr. Vorjahr gibt es nur im Januar, Februar, I. Quartal und
  Kalenderjahr, Folgejahr nur im Dezember, IV. Quartal und Kalenderjahr.
* Kz 10 = 1 kennzeichnet die berichtigte Anmeldung. Sie enthält alle Werte neu; eine weggefallene
  Kirchensteuer steht mit 0 (die Regeln halten Nullwerte nur ohne Kz 10 für unnötig).
* Welche Kirchensteuer-Kennzahlen zulässig sind, hängt am Land der Steuernummer.
* Ab 2027 ist der Datensatz anders gegliedert: Der ``Steuerfall`` entfällt, Steuernummer und
  Zeitraum stehen vorn, die Beträge in ``LStSoliKi``. Kennzahlen und Regeln, die OpenBuchhaltung
  nutzt, sind dieselben.

Was OpenBuchhaltung nicht berechnet, bricht den Bau mit einer verständlichen Meldung ab.
"""

from __future__ import annotations

from datetime import date
from decimal import Decimal
from xml.etree import ElementTree as ET

from app.services.elster_xml import (
    ELSTER_TESTMERKER,
    ElsterXmlError,
    ElsterXmlOptions,
    _decimal,
    _format_cent,
    _sub,
    _transfer_datenlieferant,
    add_company_blocks,
    add_data_supplier,
    add_entrepreneur,
    build_elster_envelope,
    check_hersteller_id,
    elster_tax_number,
)
from app.services.wage_tax_returns import elster_period_code
from domain.models import Company, WageTaxReturn

LSTA_NS_TEMPLATE = "http://finkonsens.de/elster/elsteranmeldung/lsta/v{year}"
# Jahre, für die ERiC 45 ein Prüfmodul mitbringt und deren Aufbau unten umgesetzt ist. 2027 braucht
# ERiC 45.
LSTA_MIN_YEAR = 2021
LSTA_MAX_YEAR = 2027
# Ab diesem Jahr gilt die Gliederung ohne ``Steuerfall``.
LSTA_FLAT_LAYOUT_YEAR = 2027

_SPLIT = tuple(
    f"{code}{suffix}"
    for code in ("42", "49", "61", "62", "63", "64")
    for suffix in ("_Vorjahr", "_lfdJahr", "_Folgejahr", "")
)
# Feldreihenfolge laut Schema (xs:sequence): Kz 48 folgt auf Kz 42.
LSTA_KENNZAHL_ORDER = (*_SPLIT[:4], "48", *_SPLIT[4:], "83", "86")
LSTA_REQUIRED = ("42", "48", "49", "83", "86")

_PREVIOUS_YEAR_PERIODS = {"01", "02", "41", "19"}
_NEXT_YEAR_PERIODS = {"12", "44", "19"}

# Kirchensteuer-Kennzahlen (von 61–64), die ERiC je Land ablehnt; Schlüssel sind die ersten zwei
# Stellen der ELSTER-Steuernummer (Regeln ``LStA_LoKi_…``).
_CHURCH_TAX_NOT_ALLOWED = {
    "11": ("Berlin", {"64"}),
    "23": ("Niedersachsen", {"64"}),
    "24": ("Bremen", {"63", "64"}),
    "28": ("Baden-Württemberg", {"64"}),
    "31": ("Sachsen-Anhalt", {"63", "64"}),
    "32": ("Sachsen", {"63", "64"}),
    "40": ("Mecklenburg-Vorpommern", {"63", "64"}),
    "41": ("Thüringen", {"63", "64"}),
}
_HESSE = "26"
# Länder, in denen der Arbeitgeber Kammerbeiträge der Arbeitnehmer mit anmeldet.
_CHAMBER_STATES = {
    "10": "Beiträge zur Arbeitskammer im Saarland (Kz 70)",
    "24": "Beiträge zur Arbeitnehmerkammer Bremen (Kz 68)",
}
_USE_MEIN_ELSTER = "Bitte geben Sie diese Anmeldung in Mein ELSTER ab."


def lsta_datenart_version(year: int) -> str:
    """Datenartversion für ``EricBearbeiteVorgang``, z. B. ``LStA_2026``."""
    return f"LStA_{year}"


def lsta_kennzahl_values(
    kennzahlen: list[dict], *, period_code: str, tax_number: str
) -> dict[str, str]:
    """Kennzahlen des Snapshots im ELSTER-Format, geprüft gegen Zeitraum und Land."""
    amounts: dict[str, Decimal] = {}
    for row in kennzahlen:
        code = str(row["kennzahl"]).strip()
        if code not in LSTA_KENNZAHL_ORDER:
            raise ElsterXmlError(
                f"Kennzahl {code} ist in der Lohnsteuer-Anmeldung nicht vorgesehen."
            )
        amounts[code] = _decimal(row["amount"], code)
    missing = [code for code in LSTA_REQUIRED if code not in amounts]
    if missing:
        raise ElsterXmlError(
            f"Der Lohnsteuer-Anmeldung fehlen die Kennzahlen {', '.join(missing)}."
        )
    if any(amount < 0 for amount in amounts.values()):
        raise ElsterXmlError(
            "Die Lohnsteuer-Anmeldung enthält negative Beträge (z. B. aus einem "
            f"Lohnsteuer-Jahresausgleich). {_USE_MEIN_ELSTER}"
        )
    _check_years(amounts, period_code)
    _check_state(amounts, tax_number[:2])
    return {
        code: str(int(amount)) if code == "86" else _format_cent(amount)
        for code, amount in amounts.items()
    }


def _check_years(amounts: dict[str, Decimal], period_code: str) -> None:
    for suffix, allowed, message in (
        (
            "_Vorjahr",
            _PREVIOUS_YEAR_PERIODS,
            "Lohn für das Vorjahr lässt sich nur mit der Anmeldung für Januar, Februar, das "
            "I. Quartal oder das Kalenderjahr melden. Eine spätere Nachzahlung ist ein sonstiger "
            "Bezug, den OpenBuchhaltung nicht berechnet.",
        ),
        (
            "_Folgejahr",
            _NEXT_YEAR_PERIODS,
            "Lohn für das Folgejahr lässt sich nur mit der Anmeldung für Dezember, das "
            "IV. Quartal oder das Kalenderjahr melden.",
        ),
    ):
        if period_code not in allowed and any(code.endswith(suffix) for code in amounts):
            raise ElsterXmlError(f"{message} {_USE_MEIN_ELSTER}")


def _check_state(amounts: dict[str, Decimal], state: str) -> None:
    name, not_allowed = _CHURCH_TAX_NOT_ALLOWED.get(state, ("", set()))
    refused = sorted(not_allowed & set(amounts))
    if refused:
        raise ElsterXmlError(
            f"In {name} gibt es die Kirchensteuer-Kennzahl {', '.join(refused)} nicht. Bitte "
            "prüfen Sie das Kirchensteuermerkmal der Mitarbeiter; stimmt es, geben Sie die "
            "Anmeldung in Mein ELSTER ab."
        )
    if state == _HESSE and "64" in amounts:
        raise ElsterXmlError(
            "In Hessen gehört die jüdische Kultussteuer je nach Gemeinde zu Kennzahl 64 "
            "(Frankfurt) oder 74; OpenBuchhaltung kennt die Gemeinde nicht. "
            f"{_USE_MEIN_ELSTER}"
        )
    if state in _CHAMBER_STATES and amounts["86"] > 0:
        raise ElsterXmlError(
            f"Die {_CHAMBER_STATES[state]} gehören in die Lohnsteuer-Anmeldung, OpenBuchhaltung "
            f"berechnet sie aber nicht. {_USE_MEIN_ELSTER}"
        )


def _add_declaration_until_2026(
    root: ET.Element,
    namespace: str,
    *,
    company: Company,
    created_on: date,
    year: int,
    period_code: str,
    tax_number: str,
    hersteller_id: str,
    is_correction: bool,
    values: dict[str, str],
) -> None:
    """Gliederung bis 2026: alles unter ``Steuerfall/Lohnsteueranmeldung``."""
    n = f"{{{namespace}}}"
    case = add_company_blocks(root, namespace, company, created_on)
    declaration = ET.SubElement(case, f"{n}Lohnsteueranmeldung")
    _sub(declaration, f"{n}Jahr", str(year))
    _sub(declaration, f"{n}Zeitraum", period_code)
    _sub(declaration, f"{n}Steuernummer", tax_number)
    _sub(declaration, f"{n}Kz09", hersteller_id)
    _sub(declaration, f"{n}Kz10", "1" if is_correction else None)
    for code in LSTA_KENNZAHL_ORDER:
        _sub(declaration, f"{n}Kz{code}", values.get(code))


def _add_declaration(
    root: ET.Element,
    namespace: str,
    *,
    company: Company,
    created_on: date,
    year: int,
    period_code: str,
    tax_number: str,
    hersteller_id: str,
    is_correction: bool,
    values: dict[str, str],
) -> None:
    """Gliederung ab 2027: Blöcke direkt unter ``Anmeldungssteuern``, Beträge in ``LStSoliKi``."""
    n = f"{{{namespace}}}"
    _sub(root, f"{n}Erstellungsdatum", created_on.strftime("%Y%m%d"))
    _sub(root, f"{n}Steuernummer", tax_number)
    general = ET.SubElement(root, f"{n}Allgemein")
    _sub(general, f"{n}Jahr", str(year))
    _sub(general, f"{n}Zeitraum", period_code)
    add_data_supplier(root, namespace, company)
    add_entrepreneur(root, namespace, company)
    declaration = ET.SubElement(root, f"{n}Lohnsteueranmeldung")
    _sub(declaration, f"{n}Kz09", hersteller_id)
    _sub(declaration, f"{n}Kz10", "1" if is_correction else None)
    _sub(declaration, f"{n}Kz86", values["86"])
    amounts = ET.SubElement(root, f"{n}LStSoliKi")
    for code in LSTA_KENNZAHL_ORDER:
        if code != "86":
            _sub(amounts, f"{n}Kz{code}", values.get(code))


def build_lsta_elster_xml(
    *,
    wage_tax_return: WageTaxReturn,
    company: Company,
    options: ElsterXmlOptions,
    created_on: date | None = None,
) -> str:
    """Erzeugt den ElsterXML-Datensatz einer Lohnsteuer-Anmeldung (Vorgang ``send-Auth``)."""
    check_hersteller_id(options)
    year = wage_tax_return.date_to.year
    if not LSTA_MIN_YEAR <= year <= LSTA_MAX_YEAR:
        raise ElsterXmlError(
            f"Für die Lohnsteuer-Anmeldung {year} ist kein ERiC-Prüfmodul eingebunden "
            f"({LSTA_MIN_YEAR}–{LSTA_MAX_YEAR})."
        )
    period_code = elster_period_code(wage_tax_return.period_label)
    tax_number = elster_tax_number(company.tax_number, company.tax_office_number)
    if not (company.street and company.postal_code and company.city):
        raise ElsterXmlError(
            "Für die Lohnsteuer-Anmeldung braucht ELSTER Straße, Postleitzahl und Ort "
            "(Firmendaten)."
        )
    values = lsta_kennzahl_values(
        list(wage_tax_return.kennzahlen), period_code=period_code, tax_number=tax_number
    )

    namespace = LSTA_NS_TEMPLATE.format(year=year)
    root = ET.Element(f"{{{namespace}}}Anmeldungssteuern", {"version": str(year)})
    add_declaration = (
        _add_declaration if year >= LSTA_FLAT_LAYOUT_YEAR else _add_declaration_until_2026
    )
    add_declaration(
        root,
        namespace,
        company=company,
        created_on=created_on or date.today(),
        year=year,
        period_code=period_code,
        tax_number=tax_number,
        hersteller_id=options.hersteller_id,
        is_correction=wage_tax_return.is_correction,
        values=values,
    )

    return build_elster_envelope(
        verfahren="ElsterAnmeldung",
        datenart="LStA",
        testmerker=ELSTER_TESTMERKER if options.test else None,
        empfaenger=("F", tax_number[:4]),
        ticket=str(wage_tax_return.id),
        datenlieferant=_transfer_datenlieferant(company),
        options=options,
        payload=root,
        payload_namespace=namespace,
    )
