"""Amtlicher ElsterXML-Datensatz der Körperschaftsteuererklärung (Datenart ``KSt``, ``E30``).

Übersetzt die festgehaltenen Angaben und Ergebnisse (``app.services.corporate_tax``) in die Felder
der Vordrucke KSt 1, GK, ZVE, Z, Verluste, WA und KSt 1 F. Aufbau, Feldreihenfolge und Regeln
folgen dem Schema ``E30-<Jahr>.xsd`` und der Jahresdokumentation aus der ERiC-Dokumentation;
beides liegt nicht im Repo (ERiC-Lizenz, ADR-011).

Regeln aus der Jahresdokumentation:
* Kapitalgesellschaften brauchen immer alle Anteilseigner, die Anlagen GK, ZVE und WA und KSt 1 F.
* Summen und Folgewerte stehen ausgerechnet im Datensatz; ERiC rechnet sie nach.
* Anlage Verluste nur mit Vortrag oder Verlust, Anlage Z nur mit Spenden oder Spendenvortrag.
* Der Verlustrücktrag steht im Verlustjahr immer da, 0 ist der Verzicht.
* Der ausschüttbare Gewinn und die Verwendungsrechnung stehen nur bei Ausschüttungen.

Ein weiteres Jahr braucht ein ERiC-Prüfmodul, den Vergleich mit dessen Schema und danach
``KST_MAX_YEAR``.
"""

from __future__ import annotations

from collections.abc import Iterator
from dataclasses import dataclass
from datetime import date
from decimal import Decimal
from xml.etree import ElementTree as ET

from app.services.annual_declaration import LEGAL_FORMS
from app.services.corporate_tax import (
    CORONA_AID_YEAR,
    CorporateTaxInputs,
    CorporateTaxResult,
    calculate_corporate_tax,
    corporate_tax_inputs_json,
    period_of,
)
from app.services.elster_declaration_xml import (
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
from app.services.tax_profit import ZERO, euro_floor
from domain.models import Company, IncomeTaxReturn

KST_NS_TEMPLATE = "http://finkonsens.de/elster/elstererklaerung/kst/e30/v{year}"
# Jahre, deren Datensatz gegen ERiC 44 geprüft ist; 2026 kommt mit ERiC 45.
KST_MIN_YEAR = 2022
KST_MAX_YEAR = 2025
# Ab hier verlangt der Vordruck zu jeder Einlage den Anteilseigner.
ITEMISED_CONTRIBUTIONS_FROM_YEAR = 2024

FORM_TITLES = {
    "KSt1": "Hauptvordruck KSt 1",
    "GK": "Anlage GK: steuerlicher Gewinn",
    "ZVE": "Anlage ZVE: zu versteuerndes Einkommen",
    "Z": "Anlage Z: Spenden",
    "Verluste": "Anlage Verluste",
    "WA": "Anlage WA: Anrechnung und weitere Angaben",
    "KSt1F": "KSt 1 F: Ausschüttungen und steuerliches Einlagekonto",
}
_LEGAL_FORM_CODES = {"gmbh": "350", "ug": "370", "ag": "310", "se": "360"}
_YES, _NO = "1", "2"
_YES_NO = {_YES: "ja", _NO: "nein"}
_EXPENSE_CODES = (
    ("corporate_tax_expense", "E8100301", "Dazu: Körperschaftsteuer"),
    ("solidarity_surcharge_expense", "E8100501", "Dazu: Solidaritätszuschlag"),
    ("capital_yields_tax_expense", "E8100601", "Dazu: Kapitalertragsteuer auf Kapitalerträge"),
    ("trade_tax_expense", "E8100702", "Dazu: Gewerbesteuer"),
    ("tax_ancillary_expense", "E8101101", "Dazu: Nebenleistungen zu diesen Steuern"),
    ("other_non_deductible", "E8101301", "Dazu: sonstige nicht abziehbare Aufwendungen"),
)
# Abstand zum Jahr des Investitionsabzugsbetrags, Reihenfolge des Schemas.
_REVERSAL_CODES = (
    (6, "E8002612"),
    (5, "E8002611"),
    (4, "E8002610"),
    (3, "E8002603"),
    (2, "E8002604"),
    (1, "E8002605"),
)


@dataclass(frozen=True, slots=True)
class KStRow:
    """Ein Feld des Datensatzes: Vordruck, Pfad im Schema, Wert und Bezeichnung.

    Wiederholte Gruppen tragen im Pfad ihren Index, z. B. ``AE/Einzel#1``.
    """

    path: str
    code: str
    value: str
    label: str | None = None
    display: str | None = None

    @property
    def form(self) -> str:
        return self.path.split("/", 1)[0]


def kst_datenart_version(year: int) -> str:
    """Datenartversion für ``EricBearbeiteVorgang``, z. B. ``KSt_30_2025`` (Unterfallart 30)."""
    return f"KSt_30_{year}"


def _declared(item: IncomeTaxReturn) -> tuple[CorporateTaxInputs, CorporateTaxResult]:
    values = corporate_tax_inputs_json(item)
    if values is None:
        raise ElsterXmlError(
            "Dieser Stand ist nur eine Berechnung. Für ELSTER bitte unter „Ertragsteuern“ die "
            "Körperschaftsteuererklärung ausfüllen und festhalten."
        )
    try:
        inputs = CorporateTaxInputs.parse(values, period=period_of(item))
        return inputs, calculate_corporate_tax(inputs, item.date_to.year)
    except IncomeTaxError as exc:
        raise ElsterXmlError(str(exc)) from exc


def _euro(path: str, code: str, label: str, amount: Decimal) -> KStRow:
    whole = int(amount)
    return KStRow(path, code, str(whole), label, f"{whole:,}".replace(",", ".") + " €")


def _cents(path: str, code: str, label: str, amount: Decimal) -> KStRow:
    text = f"{amount:.2f}".replace(".", ",")
    grouped = f"{amount:,.2f}".translate(str.maketrans(",.", ".,"))
    return KStRow(path, code, text, label, f"{grouped} €")


def _date(path: str, code: str, label: str, value: date) -> KStRow:
    return KStRow(path, code, value.strftime("%d.%m.%Y"), label)


def _yes_no(path: str, code: str, label: str, value: bool) -> KStRow:
    raw = _YES if value else _NO
    return KStRow(path, code, raw, label, _YES_NO[raw])


def kst_rows(item: IncomeTaxReturn, company: Company) -> list[KStRow]:
    """Alle Felder des Datensatzes in der Reihenfolge des Schemas."""
    inputs, result = _declared(item)
    return [
        *_main_form(item, company, inputs),
        *_profit_form(item.date_to.year, inputs, result),
        *_income_form(result),
        *_donations_form(inputs, result),
        *_losses_form(result),
        *_other_form(item.date_to.year, inputs),
        *_contribution_form(item, inputs, result),
    ]


def _main_form(
    item: IncomeTaxReturn, company: Company, inputs: CorporateTaxInputs
) -> Iterator[KStRow]:
    yield KStRow("KSt1", "E8000016", "X", "Feststellung des steuerlichen Einlagekontos", "ja")
    yield KStRow("KSt1/Allgemein", "E8000101", _clip(company.name, 103) or "", "Bezeichnung")
    duty = "KSt1/Steuerpflicht"
    yield KStRow(duty, "E8000501", inputs.management_place, "Ort der Geschäftsleitung")
    yield KStRow(duty, "E8000601", inputs.registered_office, "Ort des Sitzes")
    yield KStRow(
        f"{duty}/Rechtsform",
        "E8001105",
        _LEGAL_FORM_CODES[inputs.legal_form],
        "Rechtsform",
        LEGAL_FORMS[inputs.legal_form],
    )
    fiscal_year = "KSt1/Wirtschaftsjahr"
    yield _date(fiscal_year, "E8002606", "Wirtschaftsjahr vom", item.date_from)
    yield _date(fiscal_year, "E8002607", "Wirtschaftsjahr bis", item.date_to)
    if inputs.newly_founded:
        yield KStRow(fiscal_year, "E8000703", _YES, "Im Jahr neu gegründet", "ja")
    yield _yes_no("KSt1/Weiteres", "E8001007", "Dauerverlustgeschäfte (§ 8 Abs. 9 KStG)", False)
    for index, holder in enumerate(inputs.shareholders):
        path = f"KSt1/AE/Einzel#{index}"
        yield _yes_no(
            path, "E8122111", f"Anteilseigner {index + 1}: Angaben geändert", holder.changed
        )
        if holder.tax_number:
            yield KStRow(path, "E8122109", holder.tax_number, "Steuernummer")
        if holder.tax_id:
            yield KStRow(path, "E8122110", holder.tax_id, "Identifikationsnummer")
        yield KStRow(path, "E8122101", holder.name, "Name")
        yield KStRow(path, "E8122102", holder.street, "Straße und Hausnummer")
        yield KStRow(path, "E8122103", holder.postal_city, "Postleitzahl und Ort")
        period = f"{path}/Besitzdauer"
        yield _cents(period, "E8122104", "Beteiligung", holder.share_amount)
        percent = f"{holder.share_percent.normalize():f}".replace(".", ",")
        yield KStRow(period, "E8122105", percent, "Beteiligung in Prozent", f"{percent} %")
        yield _date(period, "E8122106", "Beteiligt seit", holder.held_from)
        if holder.held_until:
            yield _date(period, "E8122107", "Beteiligt bis", holder.held_until)
    yield _yes_no(
        "KSt1/AE/Gesamt",
        "E8122601",
        "Angaben zu den Anteilseignern gegenüber dem Vorjahr geändert",
        inputs.shareholders_changed,
    )


def _profit_form(
    year: int, inputs: CorporateTaxInputs, result: CorporateTaxResult
) -> Iterator[KStRow]:
    yield KStRow("GK", "WJ", "WJ1")
    yield _euro("GK/Bilanz", "E8002001", "Jahresüberschuss oder -fehlbetrag", result.net_income)
    path = "GK/ABil/SiebenG"
    if result.investment_deduction:
        yield _euro(
            path,
            "E8002602",
            "Davon ab: Investitionsabzugsbetrag (§ 7g EStG)",
            result.investment_deduction,
        )
    for offset, code in _REVERSAL_CODES:
        origin = str(year - offset)
        if amount := result.investment_deduction_reversals.get(origin):
            yield _euro(path, code, f"Dazu: Investitionsabzugsbetrag aus {origin}", amount)
    path = "GK/ABil/Weiteres2"
    for key, code, label in _EXPENSE_CODES:
        if amount := result.expenses[key]:
            yield _euro(path, code, label, amount)
    if result.donations_expense:
        yield _euro(path, "E8101401", "Dazu: sämtliche Spenden", result.donations_expense)
    for index, entry in enumerate(inputs.tax_free_income):
        single = f"{path}/Sonstige/Einzel#{index}"
        yield KStRow(single, "E8003604", entry.legal_basis, "Steuerbefreiung nach")
        yield KStRow(single, "E8003605", entry.description, "Art der steuerfreien Einnahmen")
        yield _cents(single, "E8003606", "Einnahmen", entry.income)
        yield _cents(single, "E8003607", "Ausgaben dazu", entry.expenses)
    if inputs.tax_free_income:
        yield _euro(
            f"{path}/Sonstige/Gesamt",
            "E8003701",
            "Davon ab: steuerfreie Einnahmen",
            result.tax_free_income,
        )
    yield _euro("GK/Einkunfte", "E8109901", "Einkünfte aus Gewerbebetrieb", result.profit)


def _income_form(result: CorporateTaxResult) -> Iterator[KStRow]:
    yield _euro(
        "ZVE/SdE/Gewerbe/Laufend", "E8004904", "Einkünfte aus Gewerbebetrieb", result.profit
    )
    yield _euro("ZVE/SdE/SdE", "E8005401", "Summe der Einkünfte", result.profit)
    if result.donations_available:
        yield _euro(
            "ZVE/GdE/Zuwendung",
            "E8005601",
            "Davon ab: abziehbare Spenden",
            result.donations_deducted,
        )
    yield _euro(
        "ZVE/GdE/GdE", "E8006901", "Gesamtbetrag der Einkünfte", result.income_before_loss
    )
    if _uses_loss(result):
        yield _euro(
            "ZVE/ZVE/Verlustabzug", "E8007001", "Davon ab: Verlustabzug", result.loss_used
        )
    yield _euro("ZVE/ZVE/ZVE", "E8007501", "Zu versteuerndes Einkommen", result.taxable_income)
    path = "ZVE/Steuerberechnung/Regel"
    yield _euro(path, "E8007504", "Mit 15 % zu versteuern", result.taxable_income)
    yield _euro(path, "E8007502", "Körperschaftsteuer", result.corporate_tax)


def _uses_loss(result: CorporateTaxResult) -> bool:
    return bool(result.loss_carryforward) and result.income_before_loss >= 0


def _donations_form(inputs: CorporateTaxInputs, result: CorporateTaxResult) -> Iterator[KStRow]:
    if not result.donations_available:
        return
    if result.donation_carryforward:
        yield _euro(
            "Z/Ermittlung", "E8009401", "Spendenvortrag des Vorjahres", result.donation_carryforward
        )
    for index, donation in enumerate(inputs.donations):
        path = f"Z/Ermittlung/Zuwendung/Einzel_2#{index}"
        yield KStRow(path, "E8005603", donation.recipient, "Empfänger der Spende")
        yield _cents(path, "E8005604", "Betrag laut Bestätigung", donation.amount)
        yield KStRow(
            path,
            "E8005605",
            "2" if donation.abroad else "1",
            "Sitz des Empfängers",
            "EU-/EWR-Ausland" if donation.abroad else "Inland",
        )
    if inputs.donations:
        yield _euro(
            "Z/Ermittlung/Zuwendung/Gesamt_2", "E8005602", "Spenden des Jahres", result.donations
        )
    path = "Z/Ermittlung/Fortfuhrung"
    yield _euro(path, "E8009701", "Zwischensumme", result.donations_available)
    yield _euro(path, "E8006101", "Abziehbare Spenden", result.donations_deducted)
    yield _euro(
        path, "E8010101", "Verbleibender Spendenvortrag", result.donations_carried_forward
    )
    if any(donation.abroad for donation in inputs.donations):
        abroad = sum((item.amount for item in inputs.donations if item.abroad), ZERO)
        yield _euro(path, "E8009601", "Davon ins EU-/EWR-Ausland", euro_floor(abroad))
    yield _euro(
        "Z/Ermittlung/Hochstbetrag",
        "E8006001",
        "Umsätze, Löhne und Gehälter",
        euro_floor(inputs.revenue_and_wages),
    )


def _losses_form(result: CorporateTaxResult) -> Iterator[KStRow]:
    loss = max(-result.income_before_loss, ZERO)
    if not loss and not result.loss_carryforward:
        return
    if result.loss_carryforward:
        yield _euro(
            "Verluste/Anfang", "E8007801", "Verlustvortrag des Vorjahres", result.loss_carryforward
        )
    if loss:
        path = "Verluste/Negativ"
        yield _euro(path, "E8008001", "Verlust des Jahres", loss)
        yield _euro(path, "E8008102", "Davon ab: Verlustrücktrag", result.loss_carryback)
    else:
        remaining_income = result.income_before_loss - result.loss_used_base
        remaining_loss = result.loss_carryforward - result.loss_used_base
        yield _euro("Verluste/Negativ", "E8008401", "Zwischensumme", result.loss_carryforward)
        path = "Verluste/Positiv/Vorspalte"
        yield _euro(
            path, "E8008501", "Positiver Gesamtbetrag der Einkünfte", result.income_before_loss
        )
        yield _euro(path, "E8008601", "Abzug bis 1 Mio. €", result.loss_used_base)
        above = remaining_income > 0 and remaining_loss > 0
        if above:
            yield _euro(path, "E8008701", "Verbleibende Einkünfte", remaining_income)
        path = "Verluste/Positiv/Hauptspalte"
        yield _euro(path, "E8008602", "Verlustabzug bis 1 Mio. €", result.loss_used_base)
        if above:
            yield _euro(path, "E8008702", "Verbleibender Verlustvortrag", remaining_loss)
            yield _euro(path, "E8008801", "Verlustabzug über 1 Mio. €", result.loss_used_above)
    yield _euro(
        "Verluste/Ende",
        "E8009201",
        "Verlustvortrag zum Ende des Jahres",
        result.loss_carried_forward,
    )


def _other_form(year: int, inputs: CorporateTaxInputs) -> Iterator[KStRow]:
    if inputs.capital_yields_tax_withheld:
        yield _cents(
            "WA/KapESt",
            "E8120401",
            "Kapitalertragsteuer laut Steuerbescheinigung",
            inputs.capital_yields_tax_withheld,
        )
        yield _cents(
            "WA/KapESt",
            "E8120601",
            "Solidaritätszuschlag dazu",
            inputs.solidarity_surcharge_withheld,
        )
    if inputs.shareholders_changed:
        yield _yes_no(
            "WA/Erwerb_P8c", "E8122710", "Schädlicher Beteiligungserwerb (§ 8c KStG)", False
        )
    yield _yes_no(
        "WA/AE",
        "E8122801",
        "Verträge mit Anteilseignern geschlossen oder geändert",
        bool(inputs.shareholder_contracts),
    )
    for index, contract in enumerate(inputs.shareholder_contracts):
        path = f"WA/AE/Einzel#{index}"
        yield KStRow(path, "E8123003", contract.kind, "Vertragsart")
        yield _date(path, "E8123004", "Abschluss oder letzte Änderung", contract.agreed_on)
        yield KStRow(path, "E8123005", contract.partner, "Vertragspartner")
        yield _euro(path, "E8123006", "Vergütung", euro_floor(contract.amount))
    if year == CORONA_AID_YEAR:
        yield _euro(
            "WA/Corona", "E8124001", "Erhaltene Corona-Hilfen", euro_floor(inputs.corona_aid)
        )


def _contribution_form(
    item: IncomeTaxReturn, inputs: CorporateTaxInputs, result: CorporateTaxResult
) -> Iterator[KStRow]:
    yield KStRow("KSt1F", "WJ", "WJ1")
    if inputs.newly_founded:
        yield _date(
            "KSt1F/Allgemein", "E8200905", "Eintritt in die Steuerpflicht", item.date_from
        )
    account = euro_floor(inputs.contribution_account)
    excess = result.distributions - result.distributable_profit
    if inputs.distributions:
        for index, entry in enumerate(inputs.distributions):
            path = f"KSt1F/Leistungen/Einzel#{index}"
            yield KStRow(path, "E8122020", "1", "Art der Leistung", "offene Gewinnausschüttung")
            yield _date(path, "E8122021", "Ausschüttungsbeschluss", entry.resolved_on)
            yield _date(path, "E8122022", "Auszahlung", entry.paid_on)
            yield _euro(path, "E8122023", "Bruttobetrag", euro_floor(entry.amount))
            yield _euro(
                path,
                "E8122024",
                "Bescheinigte Einlagenrückgewähr",
                euro_floor(entry.certified_contribution),
            )
        path = "KSt1F/Leistungen/Gesamt"
        yield _euro(path, "E8121406", "Summe der Ausschüttungen", result.distributions)
        yield _euro(path, "E8200502", "Leistungen des Wirtschaftsjahres", result.distributions)
        yield _euro(
            path, "E8122003", "Summe bescheinigte Einlagenrückgewähr", result.contribution_used
        )
        path = "KSt1F/Gewinn"
        yield _euro(
            path,
            "E8201001",
            "Eigenkapital laut Steuerbilanz zum Vorjahresende",
            euro_floor(inputs.equity_previous_year),
        )
        yield _euro(
            path,
            "E8201101",
            "Nennkapital zum Vorjahresende",
            euro_floor(inputs.nominal_capital_previous_year),
        )
        yield _euro(path, "E8201201", "Einlagekonto zum Vorjahresende", account)
        yield _euro(path, "E8201301", "Ausschüttbarer Gewinn", result.distributable_profit)
    table = "KSt1F/ELK/Tabelle"
    if inputs.newly_founded:
        yield _euro(f"{table}/Anfang", "E8240102", "Einlagekonto bei Gründung", ZERO)
        yield _euro(f"{table}/Anfang", "E8240104", "Sonderausweis bei Gründung", ZERO)
    else:
        yield _euro(f"{table}/Anfang", "E8240103", "Einlagekonto, Anfangsbestand", account)
        yield _euro(
            f"{table}/Anfang",
            "E8240201",
            "Sonderausweis, Anfangsbestand",
            euro_floor(inputs.special_statement),
        )
    if inputs.distributions:
        path = f"{table}/Verrechnung"
        if account > 0 and excess > 0:
            yield _euro(path, "E8241717", "Einlagekonto vor Verwendung", account)
        path = f"{path}/Kein_EeA"
        yield _euro(path, "E8240302", "Leistungen des Wirtschaftsjahres", result.distributions)
        yield _euro(path, "E8240401", "Ausschüttbarer Gewinn", result.distributable_profit)
        yield _euro(path, "E8240501", "Differenz", excess)
        if excess > 0:
            yield _euro(
                path, "E8242201", "Verwendung des Einlagekontos", result.contribution_used
            )
    if result.contributions:
        yield _euro(f"{table}/Einlagen", "E8241601", "Einlagen", result.contributions)
    if result.contribution_account_offset:
        path = f"{table}/AusgleichSoAu"
        yield _euro(
            path,
            "E8245410",
            "Einlagekonto vor Verrechnung",
            result.contribution_account_before_offset,
        )
        yield _euro(
            path,
            "E8245411",
            "Sonderausweis vor Verrechnung",
            result.special_statement_before_offset,
        )
        for code in ("E8245501", "E8245502"):
            yield _euro(
                path,
                code,
                "Verrechnung nach § 28 Abs. 3 KStG",
                result.contribution_account_offset,
            )
    yield _euro(
        f"{table}/Ende",
        "E8245601",
        "Einlagekonto, Endbestand",
        result.contribution_account_closing,
    )
    yield _euro(
        f"{table}/Ende", "E8245602", "Sonderausweis, Endbestand", result.special_statement_closing
    )
    if item.date_to.year >= ITEMISED_CONTRIBUTIONS_FROM_YEAR:
        yield from _contribution_entries(inputs)


def _contribution_entries(inputs: CorporateTaxInputs) -> Iterator[KStRow]:
    holders = {holder.name: holder for holder in inputs.shareholders}
    for index, entry in enumerate(inputs.contributions):
        path = f"KSt1F/Einlagen/Einlage#{index}"
        holder = holders[entry.shareholder]
        yield KStRow(path, "E8241510", entry.shareholder, "Einlage geleistet von")
        if holder.tax_number:
            yield KStRow(path, "E8241511", holder.tax_number, "Steuernummer")
        if holder.tax_id:
            yield KStRow(path, "E8241512", holder.tax_id, "Identifikationsnummer")
        yield _date(path, "E8241514", "Zeitpunkt der Einlage", entry.paid_on)
        in_kind = entry.kind == "in_kind"
        yield KStRow(
            path,
            "E8241515",
            "2" if in_kind else "1",
            "Art der Einlage",
            "Sacheinlage" if in_kind else "Bareinlage",
        )
        if in_kind:
            yield KStRow(path, "E8241516", entry.description, "Bezeichnung der Sacheinlage")


def build_kst_elster_xml(
    *, income_tax_return: IncomeTaxReturn, company: Company, options: ElsterXmlOptions
) -> str:
    """Erzeugt den ElsterXML-Datensatz einer Körperschaftsteuererklärung."""
    check_hersteller_id(options)
    rows = kst_rows(income_tax_return, company)
    year = income_tax_return.date_to.year
    if not KST_MIN_YEAR <= year <= KST_MAX_YEAR:
        later = " Es kommt mit einer neueren ERiC-Version." if year > KST_MAX_YEAR else ""
        raise ElsterXmlError(
            f"Für die Körperschaftsteuererklärung {year} ist kein ERiC-Prüfmodul eingebunden "
            f"({KST_MIN_YEAR}–{KST_MAX_YEAR}).{later}"
        )
    tax_number = elster_tax_number(company.tax_number, company.tax_office_number)
    postal_code = require_company_address(company, "Körperschaftsteuererklärung")

    namespace = KST_NS_TEMPLATE.format(year=year)
    n = f"{{{namespace}}}"
    root = ET.Element(f"{n}E30", {"version": str(year)})
    groups: dict[str, ET.Element] = {"": root}

    def group(path: str) -> ET.Element:
        if path not in groups:
            parent, _, name = path.rpartition("/")
            groups[path] = ET.SubElement(group(parent), f"{n}{name.partition('#')[0]}")
        return groups[path]

    for row in rows:
        _sub(group(row.path), f"{n}{row.code}", row.value)

    return build_declaration_envelope(
        root=root,
        namespace=namespace,
        datenart="KSt",
        unterfallart="30",
        year=year,
        tax_number=tax_number,
        postal_code=postal_code,
        ticket=str(income_tax_return.id),
        company=company,
        options=options,
    )


def kst_form_tables(item: IncomeTaxReturn, company: Company) -> list[dict[str, object]]:
    """Felder je Vordruck für die Anzeige vor dem Senden."""
    tables: dict[str, list[tuple[str, str]]] = {key: [] for key in FORM_TITLES}
    for row in kst_rows(item, company):
        if row.label:
            tables[row.form].append((row.label, row.display or row.value))
    return [
        {"title": FORM_TITLES[key], "rows": rows} for key, rows in tables.items() if rows
    ]
