"""Amtlicher ElsterXML-Datensatz der USt-Jahreserklärung (Datenart ``USt``, Vordruck ``E50``).

Übersetzt den festgehaltenen Jahres-Snapshot (UStVA-Kennziffern) in die Felder der
Jahreserklärung. Aufbau und Feldreihenfolge folgen dem Schema ``E50-<Jahr>.xsd`` aus der
ERiC-Dokumentation; das Schema selbst liegt nicht im Repo (ERiC-Lizenz, ADR-011).

Unterschiede zur UStVA:
* Jede Bemessungsgrundlage steht mit ihrer Steuer. ELSTER verlangt Satz × Bemessungsgrundlage auf
  1 € genau, deshalb wird die Steuer aus der gemeldeten Bemessungsgrundlage gerechnet und gegen
  die gebuchte Umsatzsteuer geprüft.
* Beträge haben ein Dezimalkomma, Summenfelder müssen centgenau aufgehen.
* Das Vorauszahlungssoll steht nicht in der Buchhaltung und muss angegeben werden.

Was sich aus den Kennziffern nicht eindeutig zuordnen lässt, wird abgelehnt statt geraten.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from datetime import date
from decimal import ROUND_DOWN, ROUND_HALF_UP, Decimal, InvalidOperation
from typing import Any
from xml.etree import ElementTree as ET

from app.services.elster_xml import (
    _PLZ_RE,
    ELSTER_TESTMERKER,
    ElsterXmlError,
    ElsterXmlOptions,
    _clip,
    _decimal,
    _split_street,
    _sub,
    _transfer_datenlieferant,
    build_elster_envelope,
    check_hersteller_id,
    elster_tax_number,
)
from domain.models import Company, VatReturn

ANNUAL_NS_TEMPLATE = "http://finkonsens.de/elster/elstererklaerung/ust/e50/v{year}"
# Jahre, deren Datensatz gegen ERiC 44 geprüft ist (2021/2022 haben einen anderen Aufbau).
ANNUAL_MIN_YEAR = 2023
ANNUAL_MAX_YEAR = 2026

ZERO = Decimal("0.00")
_CENT = Decimal("0.01")
_RATE_IN_LABEL_RE = re.compile(r"\((\d+(?:[.,]\d+)?) %")
MANUAL_HINT = "Bitte diese Jahreserklärung in Mein ELSTER abgeben."


@dataclass(frozen=True, slots=True)
class AnnualInputs:
    """Angaben, die nicht in der Buchhaltung stehen."""

    # Vorauszahlungssoll: Summe der angemeldeten Vorauszahlungen des Jahres.
    advance_payments: Decimal | None = None
    # Anteil der Kennziffer 43, der auf Ausfuhrlieferungen (§ 4 Nr. 1a UStG) entfällt.
    export_sales: Decimal | None = None
    # Befreiungsvorschrift der Kennziffer 48, z. B. ``§ 4 Nr. 12``.
    tax_free_rule: str | None = None

    def as_json(self) -> dict[str, str]:
        values = {
            "advance_payments": self.advance_payments,
            "export_sales": self.export_sales,
            "tax_free_rule": self.tax_free_rule,
        }
        return {key: str(value) for key, value in values.items() if value is not None}

    @classmethod
    def parse(cls, values: dict[str, object] | None) -> AnnualInputs:
        """Liest Eingaben aus REST, MCP oder Protokoll; leere Werte gelten als nicht angegeben."""
        parsed: dict[str, Any] = {}
        if rule := str((values or {}).get("tax_free_rule") or "").strip():
            parsed["tax_free_rule"] = tax_free_rule(rule).text
        for key, label in (
            ("advance_payments", "Vorauszahlungssoll"),
            ("export_sales", "Ausfuhrlieferungen"),
        ):
            raw = (values or {}).get(key)
            if raw is None or str(raw).strip() == "":
                continue
            try:
                amount = Decimal(str(raw).strip())
                valid = not isinstance(raw, bool) and amount == amount.quantize(_CENT)
            except InvalidOperation:
                valid = False
            if not valid or abs(amount) >= Decimal("1e12"):
                raise ElsterXmlError(f"{label}: Bitte einen Betrag in Euro und Cent angeben.")
            parsed[key] = amount.quantize(_CENT)
        return cls(**parsed)


@dataclass(frozen=True, slots=True)
class TaxFreeRule:
    text: str
    # Feld für den Betrag und, außer bei Vermietung, für die Vorschrift.
    amount_field: str
    text_field: str | None = None


_TAX_FREE_RULE_RE = re.compile(
    r"^(?:§\s*4\s*)?(?:Nr\.?\s*)?(?P<number>\d{1,2})\s*(?:Buchst\.?\s*)?(?P<letter>[a-z])?"
    r"(?:\s*UStG)?$",
    re.IGNORECASE,
)


def tax_free_rule(value: str) -> TaxFreeRule:
    """Zeile des Vordrucks zu einer Befreiung nach § 4 Nr. 8 bis 29 UStG.

    Nr. 8 Buchst. i, Nr. 9 Buchst. b und Nr. 11 bis 29 gehören nicht zum Gesamtumsatz
    (§ 19 UStG) und haben eigene Zeilen, Vermietung (Nr. 12) noch einmal eine eigene.
    """
    match = _TAX_FREE_RULE_RE.match(" ".join(value.split()))
    number = int(match["number"]) if match else 0
    letter = (match["letter"] or "").lower() if match else ""
    if not 8 <= number <= 29:
        raise ElsterXmlError(
            "Befreiungsvorschrift: Bitte wie „§ 4 Nr. 12“ oder „§ 4 Nr. 8a“ angeben (Nr. 8 bis 29)."
        )
    if number in (8, 9) and not letter:
        raise ElsterXmlError(
            f"Befreiungsvorschrift: Zu § 4 Nr. {number} bitte auch den Buchstaben angeben."
        )
    text = f"§ 4 Nr. {number}{f' Buchst. {letter}' if letter else ''} UStG"
    if number == 12:
        return TaxFreeRule(text, "E3104401")
    if number > 10 or (number, letter) in {(8, "i"), (9, "b")}:
        return TaxFreeRule(text, "E3104502", "E3104501")
    return TaxFreeRule(text, "E3104902", "E3104901")


@dataclass(slots=True)
class AnnualFigures:
    """Felder der Jahreserklärung mit Bezeichnung, wie sie ELSTER erhält."""

    fields: dict[str, Decimal | str] = field(default_factory=dict)
    rows: list[dict[str, str]] = field(default_factory=list)
    booked_tax: Decimal = ZERO
    declared_tax: Decimal = ZERO

    @property
    def tax_deviation(self) -> Decimal:
        return self.declared_tax - self.booked_tax

    def add(self, label: str, amount: Decimal, *codes: str) -> None:
        for code in codes:
            self.fields[code] = amount
        self.rows.append({"label": label, "amount": str(amount)})


def annual_year(vat_return: VatReturn) -> int:
    label = vat_return.period_label.strip()
    if not re.fullmatch(r"\d{4}", label):
        raise ElsterXmlError(f"Zeitraum {label} ist keine USt-Jahreserklärung (JJJJ).")
    year = int(label)
    if not ANNUAL_MIN_YEAR <= year <= ANNUAL_MAX_YEAR:
        raise ElsterXmlError(
            f"Die USt-Jahreserklärung {year} wird über ERiC nicht unterstützt "
            f"({ANNUAL_MIN_YEAR}–{ANNUAL_MAX_YEAR}). {MANUAL_HINT}"
        )
    return year


def annual_datenart_version(year: int) -> str:
    return f"USt_{year}"


def annual_taxation_method(company: Company, year: int) -> str:
    """``1`` = vereinbarte Entgelte (Soll), ``2`` = vereinnahmte Entgelte (Ist)."""
    first, last = date(year, 1, 1), date(year, 12, 31)
    start, until = company.vat_cash_basis_from, company.vat_cash_basis_until
    if start is None or start > last or (until is not None and until < first):
        return "1"
    if start <= first and (until is None or until >= last):
        return "2"
    raise ElsterXmlError(
        f"Die Besteuerungsart hat {year} zwischen Soll und Ist gewechselt; das bildet "
        f"OpenBuchhaltung in der Jahreserklärung nicht ab. {MANUAL_HINT}"
    )


def annual_figures(vat_return: VatReturn, inputs: AnnualInputs) -> AnnualFigures:
    """Rechnet den Snapshot in die Felder der Jahreserklärung um."""
    year = annual_year(vat_return)
    amounts: dict[str, Decimal] = {}
    other_base = other_tax = ZERO
    for row in vat_return.kennzahlen:
        code = str(row["kennziffer"]).strip()
        amount = _decimal(row["amount"], code)
        if code == "35":
            match = _RATE_IN_LABEL_RE.search(str(row.get("label") or ""))
            if match is None:
                raise ElsterXmlError(
                    f"Bei den Umsätzen zu anderen Steuersätzen fehlt der Satz. {MANUAL_HINT}"
                )
            base = _whole(amount)
            other_base += base
            other_tax += _tax(base, Decimal(match.group(1).replace(",", ".")))
            continue
        amounts[code] = amounts.get(code, ZERO) + amount

    unknown = sorted(set(amounts) - _KNOWN_CODES)
    if unknown:
        raise ElsterXmlError(
            f"Kennziffer {', '.join(unknown)} lässt sich nicht in die Jahreserklärung "
            f"übernehmen. {MANUAL_HINT}"
        )
    for code, reason in _UNSUPPORTED.items():
        if _whole(amounts.get(code, ZERO)) != 0:
            raise ElsterXmlError(f"Kennziffer {code}: {reason} {MANUAL_HINT}")

    figures = AnnualFigures()

    def taxed(entries: list[tuple[str, str, str, str, Decimal]]) -> Decimal:
        total = ZERO
        for code, base_field, tax_field, label, rate in entries:
            base = _whole(amounts.get(code, ZERO))
            if base == 0:
                continue
            tax = _tax(base, rate)
            figures.add(label, base, base_field)
            figures.add(f"Steuer auf {label}", tax, tax_field)
            total += tax
        return total

    def plain(code: str, target: str, label: str) -> None:
        base = _whole(amounts.get(code, ZERO))
        if base != 0:
            figures.add(label, base, target)

    sales_tax = taxed(
        [
            ("81", "E3003303", "E3003304", "Umsätze zu 19 %", Decimal(19)),
            ("86", "E3004401", "E3004402", "Umsätze zu 7 %", Decimal(7)),
        ]
    )
    plain("87", "E3002801", "Umsätze zu 0 %")
    if other_base != 0:
        figures.add("Umsätze zu anderen Steuersätzen", other_base, "E3005001")
        figures.add("Steuer auf Umsätze zu anderen Steuersätzen", other_tax, "E3005002")
        sales_tax += other_tax
    has_sales = any(code in figures.fields for code in _SALES_FIELDS)
    if has_sales:
        figures.add("Summe Steuer auf Umsätze", sales_tax, "E3006001", "E3009201")

    plain("41", "E3103301", "Innergemeinschaftliche Lieferungen an Abnehmer mit USt-IdNr.")
    plain("44", "E3103401", "Innergemeinschaftliche Lieferungen neuer Fahrzeuge")
    _tax_free_with_input_tax(figures, _whole(amounts.get("43", ZERO)), inputs, year)

    tax_free = _whole(amounts.get("48", ZERO))
    if tax_free != 0:
        if inputs.tax_free_rule is None:
            raise ElsterXmlError(
                "Kennziffer 48: Bitte die Befreiungsvorschrift angeben, z. B. § 4 Nr. 12."
            )
        rule = tax_free_rule(inputs.tax_free_rule)
        if rule.text_field:
            figures.fields[rule.text_field] = rule.text
        figures.add(f"Steuerfreie Umsätze nach {rule.text}", tax_free, rule.amount_field)
        if year < 2025 and rule.amount_field != "E3104902":
            # Die Vordrucke bis 2024 haben dafür noch eine Summenzeile.
            figures.fields["E3104601"] = tax_free

    acquisition_tax = taxed(
        [
            ("89", "E3100902", "E3100903", "Innergemeinschaftliche Erwerbe zu 19 %", Decimal(19)),
            ("93", "E3101301", "E3101302", "Innergemeinschaftliche Erwerbe zu 7 %", Decimal(7)),
        ]
    )
    if "E3100902" in figures.fields or "E3101301" in figures.fields:
        figures.add(
            "Summe Steuer auf innergemeinschaftliche Erwerbe",
            acquisition_tax,
            "E3101501",
            "E3009401",
        )

    reverse_tax = ZERO
    for base_code, tax_code, base_field, tax_field, label in (
        ("46", "47", "E3102205", "E3102206", "Leistungen eines EU-Unternehmers (§ 13b Abs. 1)"),
        ("84", "85", "E3102503", "E3102504", "Andere Leistungen (§ 13b Abs. 2)"),
    ):
        base = _whole(amounts.get(base_code, ZERO))
        tax = amounts.get(tax_code, ZERO).quantize(_CENT)
        if base == 0 and tax == 0:
            continue
        figures.add(label, base, base_field)
        figures.add(f"Steuer auf {label}", tax, tax_field)
        reverse_tax += tax
    if "E3102205" in figures.fields or "E3102503" in figures.fields:
        figures.add(
            "Summe Steuer als Leistungsempfänger (§ 13b)", reverse_tax, "E3102601", "E3009502"
        )

    plain("60", "E3105301", "Umsätze, für die der Leistungsempfänger die Steuer schuldet")
    plain("21", "E3105702", "Sonstige Leistungen an EU-Unternehmer (nicht steuerbar)")
    plain("45", "E3105801", "Übrige nicht steuerbare Umsätze")

    input_tax = ZERO
    for code, target, label in (
        ("66", "E3006201", "Vorsteuer aus Rechnungen"),
        ("61", "E3006301", "Vorsteuer aus innergemeinschaftlichen Erwerben"),
        ("67", "E3006502", "Vorsteuer aus Leistungen nach § 13b"),
    ):
        amount = amounts.get(code, ZERO).quantize(_CENT)
        if amount == 0:
            continue
        figures.add(label, amount, target)
        input_tax += amount
    if any(target in figures.fields for target in ("E3006201", "E3006301", "E3006502")):
        figures.add("Summe abziehbare Vorsteuer", input_tax, "E3006901", "E3009901")

    figures.booked_tax = amounts.get("USt", ZERO).quantize(_CENT)
    figures.declared_tax = sales_tax + acquisition_tax + reverse_tax
    allowed = max(Decimal("5.00"), (abs(figures.booked_tax) / 1000).quantize(_CENT))
    if abs(figures.tax_deviation) > allowed:
        raise ElsterXmlError(
            f"Die gebuchte Umsatzsteuer ({_german(figures.booked_tax)} €) passt nicht zu den "
            f"Bemessungsgrundlagen ({_german(figures.declared_tax)} €). Bitte die "
            "Buchungen prüfen, z. B. Steuer ohne Umsatz oder einen falschen Steuersatz."
        )

    advance = inputs.advance_payments
    if advance is None:
        raise ElsterXmlError(
            "Das Vorauszahlungssoll fehlt: Summe der angemeldeten Vorauszahlungen des Jahres, "
            "0,00 wenn es keine gab."
        )
    remaining = figures.declared_tax - input_tax
    # Zwischensummen sind nur mit einem der Beträge zulässig, die sie zusammenfassen.
    has_tax = bool({"E3009201", "E3009401", "E3009502"} & figures.fields.keys())
    has_amounts = has_tax or "E3009901" in figures.fields
    figures.add("Umsatzsteuer", figures.declared_tax, *(["E3009801"] if has_tax else []))
    figures.add(
        "Verbleibende Umsatzsteuer",
        remaining,
        *(["E3010201", "E3010601"] if has_amounts else []),
        "E3011101",
    )
    figures.add("Vorauszahlungssoll", advance, "E3011301")
    figures.add("Abschlusszahlung (+) oder Erstattung (−)", remaining - advance, "E3011401")
    return figures


_SALES_FIELDS = ("E3003303", "E3004401", "E3002801", "E3005001")
_UNSUPPORTED = {
    "42": "Dreiecksgeschäfte brauchen weitere Angaben.",
}
_KNOWN_CODES = frozenset(
    "81 86 87 41 44 42 43 48 21 45 60 89 93 46 47 84 85 USt 66 61 67 83".split()
)


def _tax_free_with_input_tax(
    figures: AnnualFigures, total: Decimal, inputs: AnnualInputs, year: int
) -> None:
    export_sales = inputs.export_sales
    if total == 0:
        if export_sales:
            raise ElsterXmlError("Ausfuhrlieferungen angegeben, aber Kennziffer 43 ist leer.")
        return
    if export_sales is None:
        raise ElsterXmlError(
            "Kennziffer 43: Bitte angeben, welcher Teil auf Ausfuhrlieferungen "
            "(§ 4 Nr. 1a UStG) entfällt."
        )
    exports = _whole(export_sales)
    other = total - exports
    if exports * total < 0 or other * total < 0:
        raise ElsterXmlError("Ausfuhrlieferungen dürfen nicht über Kennziffer 43 liegen.")
    if exports != 0:
        figures.add("Ausfuhrlieferungen (§ 4 Nr. 1a UStG)", exports, "E3103801")
    if other != 0:
        figures.fields["E3103901"] = "§ 4 Nr. 2 bis 7 UStG"
        figures.add("Umsätze nach § 4 Nr. 2 bis 7 UStG", other, "E3103902")
    # Bis 2024 schließt die Summe die Ausfuhrlieferungen ein, ab 2025 nur die übrigen Umsätze.
    summed = total if year < 2025 else other
    if summed != 0:
        figures.fields["E3104201"] = summed


def _whole(amount: Decimal) -> Decimal:
    return amount.quantize(Decimal(1), rounding=ROUND_DOWN) + 0


def _tax(base: Decimal, rate: Decimal) -> Decimal:
    return (base * rate / 100).quantize(_CENT, rounding=ROUND_HALF_UP)


def _german(amount: Decimal) -> str:
    return f"{amount:,.2f}".translate(str.maketrans(",.", ".,"))


# Schachtelung der Felder in der Reihenfolge des Schemas.
_LAYOUT = (
    ("Umsaetze", "Tabelle", "Ums_allg", ("E3003303", "E3003304")),
    ("Umsaetze", "Tabelle", "Ums_erm", ("E3004401", "E3004402")),
    ("Umsaetze", "Tabelle", "Ums_erm0", ("E3002801",)),
    ("Umsaetze", "Tabelle", "Ums_and", ("E3005001", "E3005002")),
    ("Umsaetze", "Tabelle", "Ums_Sum", ("E3006001",)),
    ("Ums_stfrei", "Tabelle", "Mit_VoSt_Abz", "Ig_Lfg", ("E3103301", "E3103401")),
    (
        "Ums_stfrei",
        "Tabelle",
        "Mit_VoSt_Abz",
        "Ums_stfrei_weit",
        ("E3103801", "E3103901", "E3103902", "E3104201"),
    ),
    (
        "Ums_stfrei",
        "Tabelle",
        "Ohne_VoSt_Abz",
        "Nicht_Ges_Ums",
        ("E3104401", "E3104501", "E3104502", "E3104601"),
    ),
    ("Ums_stfrei", "Tabelle", "Ohne_VoSt_Abz", "Ges_Ums", ("E3104901", "E3104902")),
    ("Ig_Erw", "Tabelle", "Stpfl", ("E3100902", "E3100903", "E3101301", "E3101302")),
    ("Ig_Erw", "Tabelle", "Ig_Erw_Sum", ("E3101501",)),
    ("Ums_13b", "Tabelle", ("E3102205", "E3102206", "E3102503", "E3102504")),
    ("Ums_13b", "Tabelle", "Ums_13b_Sum", ("E3102601",)),
    ("Erg_Ang_Ums", "Tabelle", ("E3105301", "E3105702", "E3105801")),
    ("Abz_VoSt", "Tabelle", ("E3006201", "E3006301", "E3006502")),
    ("Abz_VoSt", "Tabelle", "Abz_VoSt_Sum", ("E3006901",)),
    (
        "Berech_USt",
        "Tabelle",
        ("E3009201", "E3009401", "E3009502", "E3009801", "E3009901", "E3010201", "E3010601"),
    ),
    ("Berech_USt", "Tabelle", "Verbl_USt", ("E3011101", "E3011301")),
    ("Berech_USt", "Tabelle", "Zahl_Erstatt", ("E3011401",)),
)
_WHOLE_EURO_FIELDS = frozenset(
    "E3003303 E3004401 E3002801 E3005001 E3103301 E3103401 E3103801 E3103902 E3104201 "
    "E3104401 E3104502 E3104601 E3104902 E3100902 "
    "E3101301 E3102205 E3102503 E3105301 E3105702 E3105801".split()
)


def _format_field(code: str, value: Decimal | str) -> str:
    if isinstance(value, str):
        return value
    if code in _WHOLE_EURO_FIELDS:
        return str(int(value))
    return f"{value + 0:.2f}".replace(".", ",")


def build_annual_elster_xml(
    *,
    vat_return: VatReturn,
    company: Company,
    options: ElsterXmlOptions,
    inputs: AnnualInputs,
) -> str:
    """Erzeugt den ElsterXML-Datensatz einer USt-Jahreserklärung."""
    check_hersteller_id(options)
    year = annual_year(vat_return)
    if company.is_small_business:
        raise ElsterXmlError(
            "Kleinunternehmer (§ 19 UStG) geben ihre Umsätze gesondert an; das bildet "
            f"OpenBuchhaltung in der Jahreserklärung nicht ab. {MANUAL_HINT}"
        )
    tax_number = elster_tax_number(company.tax_number, company.tax_office_number)
    postal_code = (company.postal_code or "").strip()
    if not (company.street and company.city and _PLZ_RE.match(postal_code)):
        raise ElsterXmlError(
            "Für die Jahreserklärung braucht ELSTER Straße, Postleitzahl und Ort (Firmendaten)."
        )
    method = annual_taxation_method(company, year)
    figures = annual_figures(vat_return, inputs)

    namespace = ANNUAL_NS_TEMPLATE.format(year=year)
    n = f"{{{namespace}}}"
    root = ET.Element(f"{n}E50", {"version": str(year)})
    form = ET.SubElement(root, f"{n}USt2A")

    general = ET.SubElement(form, f"{n}Allg")
    business = ET.SubElement(general, f"{n}Unternehmen")
    _sub(business, f"{n}E3000901", _clip(company.name, 999))
    address = ET.SubElement(business, f"{n}Adr")
    street, house_number, house_suffix = _split_street(company.street)
    if house_number and len(house_number) > 4:
        street, house_number, house_suffix = company.street, None, None
    _sub(address, f"{n}E3001101", _clip(street, 999))
    _sub(address, f"{n}E3001203", house_number)
    _sub(address, f"{n}E3001204", _clip(house_suffix, 6))
    _sub(address, f"{n}E3001206", postal_code)
    _sub(address, f"{n}E3001207", _clip(company.city, 72))
    if company.phone or company.email:
        contact = ET.SubElement(business, f"{n}Kontakt")
        _sub(contact, f"{n}E3001202", _clip(company.phone, 999))
        _sub(contact, f"{n}E3001301", _clip(company.email, 999))
    _sub(ET.SubElement(general, f"{n}Best_Art"), f"{n}E3002203", method)

    for *path, codes in _LAYOUT:
        present = [code for code in codes if code in figures.fields]
        if not present:
            continue
        parent = form
        for tag in path:
            child = parent.find(f"{n}{tag}")
            parent = child if child is not None else ET.SubElement(parent, f"{n}{tag}")
        for code in present:
            _sub(parent, f"{n}{code}", _format_field(code, figures.fields[code]))

    header = ET.SubElement(root, f"{n}Vorsatz")
    for tag, value in (
        ("Unterfallart", "50"),
        ("Vorgang", "01"),
        ("StNr", tax_number),
        ("Zeitraum", str(year)),
        ("AbsName", _clip(company.name, 45)),
        ("AbsStr", _clip(company.street, 30)),
        ("AbsPlz", postal_code),
        ("AbsOrt", _clip(company.city, 29)),
        ("Copyright", _clip(options.product_name, 50)),
        ("OrdNrArt", "S"),
    ):
        _sub(header, f"{n}{tag}", value)
    # Bescheiddaten nicht anfordern; der Bescheid selbst kommt über das ELSTER-Postfach.
    _sub(ET.SubElement(header, f"{n}Rueckuebermittlung"), f"{n}Bescheid", "2")

    return build_elster_envelope(
        verfahren="ElsterErklaerung",
        datenart="USt",
        testmerker=ELSTER_TESTMERKER if options.test else None,
        empfaenger=("F", tax_number[:4]),
        ticket=str(vat_return.id),
        datenlieferant=_transfer_datenlieferant(company),
        options=options,
        payload=root,
        payload_namespace=namespace,
    )
