"""Amtlicher ElsterXML-Datensatz der Gewerbesteuererklärung (Datenart ``GewSt``, Vordruck ``E20``).

Übersetzt die festgehaltenen Angaben (``app.services.trade_tax``) in die Felder des Vordrucks
GewSt 1 A. Aufbau, Feldreihenfolge und Regeln folgen dem Schema ``E20-<Jahr>.xsd`` und der
Jahresdokumentation aus der ERiC-Dokumentation; beides liegt nicht im Repo (ERiC-Lizenz, ADR-011).

Regeln aus der Jahresdokumentation:
* Hinzurechnungen und Kürzungen stehen in voller Höhe in vollen Euro. Freibetrag, Verlustabzug und
  Messbetrag ermittelt das Finanzamt.
* Vergütungen nach § 50a EStG stehen nur zusammen mit den Aufwendungen für Rechte.
* Spenden stehen ab 2025 einzeln mit Empfänger, vorher nur als Summe; die Summe wird aufgerundet.
* Eine Erklärung vor Ablauf des Erhebungszeitraums lehnt ERiC ab.

Ein weiteres Jahr braucht ein ERiC-Prüfmodul, den Vergleich mit dessen Schema und danach
``GEWST_MAX_YEAR``.
"""

from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal
from xml.etree import ElementTree as ET

from app.services.annual_declaration import LEGAL_FORMS
from app.services.elster_declaration_xml import (
    add_form_fields,
    build_declaration_envelope,
    require_company_address,
)
from app.services.elster_xml import (
    ElsterXmlError,
    ElsterXmlOptions,
    _clip,
    _sub,
    check_hersteller_id,
    elster_tax_number,
)
from app.services.income_taxes import IncomeTaxError
from app.services.tax_profit import euro_ceil, euro_floor
from app.services.trade_tax import (
    PROPERTY_TAX_FROM_YEAR,
    TradeTaxInputs,
    trade_tax_inputs_json,
)
from domain.models import Company, IncomeTaxReturn

GEWST_NS_TEMPLATE = "http://finkonsens.de/elster/elstererklaerung/gewst/e20/v{year}"
# Jahre, deren Datensatz gegen ERiC 44 geprüft ist; 2026 kommt mit ERiC 45.
GEWST_MIN_YEAR = 2022
GEWST_MAX_YEAR = 2025
# Ab hier verlangt der Vordruck Spenden einzeln.
ITEMISED_DONATIONS_FROM_YEAR = 2025

# Verzeichnis der Rechtsformen, Gruppe Körperschaften.
_LEGAL_FORM_CODES = {"gmbh": "350", "ug": "370", "ag": "310", "se": "360"}
_NO = "2"

_FINANCING_FIELDS = (
    ("interest", "E4003202", "Entgelte für Schulden"),
    ("annuities", "E4003302", "Renten und dauernde Lasten"),
    ("silent_partner_shares", "E4003407", "Gewinnanteile stiller Gesellschafter"),
    ("movable_rents", "E4003502", "Mieten und Leasing, bewegliche Wirtschaftsgüter"),
    ("electric_vehicle_rents", "E4004402", "Mieten und Leasing, Elektrofahrzeuge und Fahrräder"),
    ("immovable_rents", "E4003602", "Mieten und Pachten, unbewegliche Wirtschaftsgüter"),
    ("licence_fees", "E4003703", "Aufwendungen für Rechte und Lizenzen"),
)

# Schachtelung der Felder in der Reihenfolge des Schemas.
_LAYOUT = (
    ("Allgemein", ("E4000101", "E4000201")),
    ("Rechtsform", ("E4000501",)),
    (
        "Ang_Gew_Betr",
        "Betr_St",
        ("E4001506", "E4001507", "E4001102", "E4001110", "E4001111"),
    ),
    ("Gewinn", ("E4001703",)),
    (
        "Hinz",
        "P_8_Nr_1_Wj1",
        (*(code for _, code, _ in _FINANCING_FIELDS), "E4004103"),
    ),
    ("Kuerz", "Ehw", ("E4008701",)),
)
_DONATIONS_UNTIL_2024 = (
    ("Kuerz", "Zuw", ("E4003403",)),
    ("Kuerz", "Zuw", "Sp_HB", ("E4004001",)),
)
_DONATIONS_FROM_2025 = (
    ("Kuerz", "Zuw", "Stb_Zweck", "Sum", ("E4003403",)),
    ("Kuerz", "Zuw", "HB", ("E4004001",)),
)
_PREVIOUS_YEAR = (("VJ1_EZ", ("E4014801", "E4015001")),)


@dataclass(frozen=True, slots=True)
class GewStRow:
    """Ein Feld des Vordrucks mit Bezeichnung, wie es ELSTER erhält."""

    code: str
    label: str
    value: str
    is_amount: bool = False


def gewst_datenart_version(year: int) -> str:
    """Datenartversion für ``EricBearbeiteVorgang``, z. B. ``GewSt_2025``."""
    return f"GewSt_{year}"


def _declared_inputs(item: IncomeTaxReturn) -> TradeTaxInputs:
    values = trade_tax_inputs_json(item)
    if values is None:
        raise ElsterXmlError(
            "Dieser Stand ist nur eine Berechnung. Für ELSTER bitte unter „Ertragsteuern“ die "
            "Gewerbesteuererklärung ausfüllen und festhalten."
        )
    try:
        return TradeTaxInputs.parse(values, year=item.date_to.year)
    except IncomeTaxError as exc:
        raise ElsterXmlError(str(exc)) from exc


def gewst_rows(item: IncomeTaxReturn, company: Company) -> list[GewStRow]:
    """Felder des Vordrucks ohne die Einzelaufstellung der Spenden; Nullbeträge entfallen."""
    inputs = _declared_inputs(item)
    year = item.date_to.year
    rows = [
        GewStRow("E4000101", "Unternehmen", _clip(company.name, 103) or ""),
        GewStRow("E4000201", "Gegenstand des Unternehmens", inputs.business_purpose),
        GewStRow("E4000501", "Rechtsform", _LEGAL_FORM_CODES[inputs.legal_form]),
        GewStRow("E4001506", "Betriebsstätten in mehreren Gemeinden", _NO),
        GewStRow("E4001507", "Betriebsstätte über mehrere Gemeinden", _NO),
        GewStRow("E4001102", "Betriebsstätte in andere Gemeinde verlegt", _NO),
        GewStRow("E4001110", "Betriebsstätte: Postleitzahl", inputs.municipality_postal_code),
        GewStRow("E4001111", "Betriebsstätte: Ort", _clip(inputs.municipality_city, 999) or ""),
        _amount(
            "E4001703", "Gewinn aus Gewerbebetrieb", euro_floor(inputs.profit_before_donations)
        ),
    ]

    def add(code: str, label: str, amount: Decimal) -> None:
        if amount != 0:
            rows.append(_amount(code, label, amount))

    for key, code, label in _FINANCING_FIELDS:
        add(code, label, euro_floor(inputs.financing[key]))
    if rows[-1].code == "E4003703":
        rows.append(
            _amount(
                "E4004103",
                "Darin Vergütungen mit Steuerabzug nach § 50a EStG",
                euro_floor(inputs.licence_fees_50a),
            )
        )
    if year >= PROPERTY_TAX_FROM_YEAR:
        add("E4008701", "Als Betriebsausgabe erfasste Grundsteuer", euro_ceil(inputs.property_tax))
    if inputs.donations or inputs.donation_carryforward:
        add("E4003403", "Spenden für steuerbegünstigte Zwecke", euro_ceil(inputs.donations_total))
        add("E4004001", "Umsätze, Löhne und Gehälter", euro_floor(inputs.revenue_and_wages))
    add(
        "E4014801",
        "Festgestellter Gewerbeverlust des Vorjahres",
        euro_floor(inputs.loss_carryforward),
    )
    add(
        "E4015001",
        "Festgestellter Spendenvortrag des Vorjahres",
        euro_floor(inputs.donation_carryforward),
    )
    return rows


def _amount(code: str, label: str, amount: Decimal) -> GewStRow:
    return GewStRow(code, label, str(int(amount)), is_amount=True)


def gewst_display_value(row: GewStRow) -> str:
    """Wert für die Anzeige: Codes im Klartext, Beträge mit Tausenderpunkt."""
    if row.is_amount:
        return f"{int(row.value):,}".replace(",", ".") + " €"
    if row.code == "E4000501":
        key = next(key for key, code in _LEGAL_FORM_CODES.items() if code == row.value)
        return LEGAL_FORMS[key]
    if row.code in ("E4001506", "E4001507", "E4001102"):
        return "nein"
    return row.value


def build_gewst_elster_xml(
    *, income_tax_return: IncomeTaxReturn, company: Company, options: ElsterXmlOptions
) -> str:
    """Erzeugt den ElsterXML-Datensatz einer Gewerbesteuererklärung."""
    check_hersteller_id(options)
    inputs = _declared_inputs(income_tax_return)
    year = income_tax_return.date_to.year
    if not GEWST_MIN_YEAR <= year <= GEWST_MAX_YEAR:
        later = " Es kommt mit einer neueren ERiC-Version." if year > GEWST_MAX_YEAR else ""
        raise ElsterXmlError(
            f"Für die Gewerbesteuererklärung {year} ist kein ERiC-Prüfmodul eingebunden "
            f"({GEWST_MIN_YEAR}–{GEWST_MAX_YEAR}).{later}"
        )
    tax_number = elster_tax_number(company.tax_number, company.tax_office_number)
    postal_code = require_company_address(company, "Gewerbesteuererklärung")

    namespace = GEWST_NS_TEMPLATE.format(year=year)
    n = f"{{{namespace}}}"
    root = ET.Element(f"{n}E20", {"version": str(year)})
    form = ET.SubElement(root, f"{n}GewSt1A")
    fields = {row.code: row.value for row in gewst_rows(income_tax_return, company)}

    def add(layout: tuple) -> None:
        add_form_fields(form, namespace, layout, fields, lambda _, value: value)

    add(_LAYOUT)
    if year >= ITEMISED_DONATIONS_FROM_YEAR:
        _add_donation_items(form, n, inputs)
        add(_DONATIONS_FROM_2025)
    else:
        add(_DONATIONS_UNTIL_2024)
    add(_PREVIOUS_YEAR)

    return build_declaration_envelope(
        root=root,
        namespace=namespace,
        datenart="GewSt",
        unterfallart="20",
        year=year,
        tax_number=tax_number,
        postal_code=postal_code,
        ticket=str(income_tax_return.id),
        company=company,
        options=options,
    )


def _add_donation_items(form: ET.Element, n: str, inputs: TradeTaxInputs) -> None:
    if not inputs.donations:
        return
    parent = form
    for tag in ("Kuerz", "Zuw", "Stb_Zweck"):
        child = parent.find(f"{n}{tag}")
        parent = child if child is not None else ET.SubElement(parent, f"{n}{tag}")
    for donation in inputs.donations:
        entry = ET.SubElement(parent, f"{n}Einz")
        _sub(entry, f"{n}E4009220", donation.recipient)
        _sub(entry, f"{n}E4009221", f"{donation.amount:.2f}".replace(".", ","))
        _sub(entry, f"{n}E4009222", "2" if donation.abroad else "1")
