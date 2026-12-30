"""ElsterXML-Datensatz der E-Bilanz (Verfahren ``ElsterBilanz``, Datenart ``Bilanz``).

Der Nutzdatenteil ist ein XBRL-Dokument aus zwei Modulen der HGB-Taxonomie: Stammdaten (GCD) und
Jahresabschluss (GAAP, Kerntaxonomie). Aufbau und Prüfregeln stehen im Technischen Leitfaden der
Finanzverwaltung; Taxonomie und Schema liegen nicht im Repo.

Regeln:
* Mussfelder ohne Wert werden mit ``xsi:nil`` gemeldet, Beträge mit zwei Nachkommastellen.
* Stimmen Handels- und Steuerbilanz überein, gilt der Bilanzierungsstandard ``HAOE``, sonst ``AO``
  mit steuerlichen Werten und Ausgleichsposten (ADR-016). Eine Überleitung wird nie gesendet.
* Der Testmerker steht allein im TransferHeader; das XBRL-Dokument kennt keine Testkennzeichnung.
"""

from __future__ import annotations

import unicodedata
from collections.abc import Mapping
from datetime import date
from xml.sax.saxutils import escape

from app.services.ebilanz_books import AssetRow
from app.services.ebilanz_tax import accounting_standard, consistency_problems
from app.services.ebilanz_taxonomy import (
    FIXED_ASSETS,
    Taxonomy,
    ancestors,
    is_part_of,
    positions,
    taxonomy_by_version,
)
from app.services.elster_declaration_xml import require_company_address
from app.services.elster_xml import (
    ELSTER_TESTMERKER,
    ElsterXmlError,
    ElsterXmlOptions,
    _clip,
    _split_street,
    _transfer_datenlieferant,
    build_elster_envelope,
    check_hersteller_id,
    elster_tax_number,
)
from app.services.tax_profit import ZERO, euro_amount
from domain.models import Company, EBalanceSheet

EBILANZ_NS = "http://rzf.fin-nrw.de/RMS/EBilanz/2016/XMLSchema"
_IDENTIFIER_SCHEME = "http://www.rzf-nrw.de/Steuernummer"
_DURATION = "D-AKTJAHR"
_INSTANT = "I-AKTJAHR"
_LEGAL_FORM_CODES = {"gmbh": "GMBH", "ug": "UG", "ag": "AG", "se": "SE"}
_INDENT = " " * 10

# Typografische Zeichen, die der eingeschränkte Zeichensatz der Finanzverwaltung nicht enthält.
_REPLACEMENTS = str.maketrans(
    {"–": "-", "—": "-", "‑": "-", "„": '"', "“": '"', "”": '"', "‚": "'", "‘": "'", "’": "'",
     "…": "...", "€": "EUR", "\u00a0": " ", "•": "-"}
)


def ebilanz_datenart_version(sheet: EBalanceSheet) -> str:
    return _taxonomy(sheet).datenart_version


def _taxonomy(sheet: EBalanceSheet) -> Taxonomy:
    taxonomy = taxonomy_by_version(str(sheet.calculation.get("taxonomy")))
    if taxonomy is None:
        raise ElsterXmlError("Die Taxonomie dieser E-Bilanz ist nicht mehr eingebunden.")
    return taxonomy


def allowed_text(value: str) -> str:
    """Ersetzt Zeichen außerhalb von Latin-1; reine Steuerzeichen entfallen."""
    text = unicodedata.normalize("NFC", value).translate(_REPLACEMENTS)
    result = []
    for char in text:
        if ord(char) > 0xFF:
            char = unicodedata.normalize("NFKD", char).encode("ascii", "ignore").decode() or "?"
        if char.isprintable():
            result.append(char)
    return " ".join("".join(result).split())


class _Writer:
    """Schreibt XBRL-Werte zeilenweise; jeder Text wird maskiert."""

    def __init__(self) -> None:
        self.lines: list[str] = []
        self.depth = 0

    def line(self, text: str) -> None:
        self.lines.append(_INDENT + "  " * self.depth + text)

    def open(self, tag: str) -> None:
        """Öffnet ein Element; ``tag`` darf Attribute enthalten."""
        self.line(f"<{tag}>")
        self.depth += 1

    def close(self, tag: str) -> None:
        self.depth -= 1
        self.line(f"</{tag}>")

    def fact(
        self, tag: str, value: str | None = None, *, nil: bool = False, context: str = _DURATION,
        unit: str | None = None,
    ) -> None:
        attributes = f' contextRef="{context}"'
        if unit:
            attributes += f' unitRef="{unit}"'
        if nil:
            self.line(f'<{tag} xsi:nil="true"{attributes}/>')
        elif value is None:
            self.line(f"<{tag}{attributes}/>")
        else:
            decimals = ' decimals="2"' if unit else ""
            self.line(f"<{tag}{decimals}{attributes}>{escape(value)}</{tag}>")

    def amount(self, name: str, value: str | None, context: str) -> None:
        self.fact(f"de-gaap-ci:{name}", value, nil=value is None, context=context, unit="EUR")


def _write_context(
    writer: _Writer,
    context_id: str,
    tax_number: str,
    period: tuple[date, date] | date,
    asset_position: str | None = None,
) -> None:
    writer.open(f'xbrli:context id="{context_id}"')
    writer.open("xbrli:entity")
    writer.line(
        f'<xbrli:identifier scheme="{_IDENTIFIER_SCHEME}">{tax_number}</xbrli:identifier>'
    )
    writer.close("xbrli:entity")
    writer.open("xbrli:period")
    if isinstance(period, tuple):
        writer.line(f"<xbrli:startDate>{period[0].isoformat()}</xbrli:startDate>")
        writer.line(f"<xbrli:endDate>{period[1].isoformat()}</xbrli:endDate>")
    else:
        writer.line(f"<xbrli:instant>{period.isoformat()}</xbrli:instant>")
    writer.close("xbrli:period")
    if asset_position is not None:
        writer.open("xbrli:scenario")
        for dimension, member in (
            ("dim_changes.nt.ass.gross", asset_position),
            ("dim_taxTrans", "dim_taxBal"),
        ):
            writer.line(
                f'<xbrldi:explicitMember dimension="de-gaap-ci:{dimension}">'
                f"de-gaap-ci:{member}</xbrldi:explicitMember>"
            )
        writer.close("xbrli:scenario")
    writer.close("xbrli:context")


def _write_choice(
    writer: _Writer, name: str, chosen: tuple[str, ...], omitted: tuple[str, ...] = ()
) -> None:
    """Auswahlfeld: Gewählte Ausprägungen stehen leer, nicht gewählte als NIL."""
    tag = f"de-gcd:{name}"
    writer.open(tag)
    for code in chosen:
        writer.fact(f"{tag}.{code}")
    for code in omitted:
        writer.fact(f"{tag}.{code}", nil=True)
    writer.close(tag)


def _needs_foreign_fields(version: str) -> bool:
    """Bis Taxonomie 6.8 verlangt ERiC auch leere Mussfelder fremder Rechtsformen und Verfahren."""
    return version == "6.8"


def _write_document_data(
    writer: _Writer, sheet: EBalanceSheet, company: Company, tax_number: str, created_on: date
) -> None:
    calculation = sheet.calculation
    older = _needs_foreign_fields(calculation["taxonomy"])
    writer.fact("de-gcd:genInfo.doc.id.generationDate", created_on.isoformat())
    report = "genInfo.report.id"
    if older:
        _write_choice(writer, f"{report}.reportType", ("reportType.JA",))
    _write_choice(writer, f"{report}.reportStatus", ("reportStatus.E",))
    _write_choice(writer, f"{report}.revisionStatus", ("revisionStatus.E",))
    # B Bilanz, GuV, BVV Betriebsvermögensvergleich, KS Kontensalden, EV Ergebnisverwendung,
    # BAL Anlagenspiegel, EB Eröffnungsbilanz, STU Überleitungsrechnung.
    elements = {
        "B": True,
        "GuV": True,
        "BVV": True,
        "KS": True,
        "BAL": True,
        "EV": calculation["with_appropriation"],
        "EB": False,
        "STU": False,
    }
    if older:
        elements |= {"SGE": False, "SGEP": False, "KKE": False}
    _write_choice(
        writer,
        f"{report}.reportElement",
        tuple(f"reportElements.{code}" for code, given in elements.items() if given),
        tuple(f"reportElements.{code}" for code, given in elements.items() if not given),
    )
    if not older:
        # Begründung für fehlende Kontennachweise, hier immer leer.
        writer.fact(
            f"de-gcd:{report}.reportElement.reportElements.transmissionNotYetPossible", nil=True
        )
    _write_choice(writer, f"{report}.statementType", ("statementType.E",))
    if older:
        _write_choice(writer, f"{report}.statementType.tax", (), ("statementTypeTax.GHB",))
    writer.fact(
        f"de-gcd:{report}.incomeStatementendswithBalProfit",
        "true" if calculation["with_appropriation"] else "false",
    )
    standard = f"accountingStandard.{accounting_standard(calculation)}"
    _write_choice(writer, f"{report}.accountingStandard", (standard,))
    _write_choice(writer, f"{report}.specialAccountingStandard", ("K",))
    _write_choice(writer, f"{report}.incomeStatementFormat", ("incomeStatementFormat.GKV",))
    _write_choice(writer, f"{report}.consolidationRange", ("consolidationRange.EA",))

    period = "de-gcd:genInfo.report.period"
    writer.fact(f"{period}.fiscalYearBegin", sheet.date_from.isoformat())
    writer.fact(f"{period}.fiscalYearEnd", sheet.date_to.isoformat())
    writer.fact(f"{period}.balSheetClosingDate", sheet.date_to.isoformat())
    previous = calculation["previous_period"] or {}
    for name, value in (
        ("fiscalPreviousYearBegin", previous.get("start")),
        ("fiscalPreviousYearEnd", previous.get("end")),
        ("balSheetClosingDatePreviousYear", previous.get("end")),
    ):
        writer.fact(f"{period}.{name}", value, nil=value is None)
    _write_company(writer, sheet, company, tax_number)


def _write_company(
    writer: _Writer, sheet: EBalanceSheet, company: Company, tax_number: str
) -> None:
    postal_code = require_company_address(company, "E-Bilanz")
    street, house_number, house_suffix = _split_street(company.street)
    house = " ".join(part for part in (house_number, house_suffix) if part) or None
    older = _needs_foreign_fields(sheet.calculation["taxonomy"])
    base = "genInfo.company.id"
    writer.fact(f"de-gcd:{base}.business", nil=True)
    if older:
        writer.fact(f"de-gcd:{base}.optionKStGs1a", nil=True)
    _write_choice(writer, f"{base}.domesticBranchOfForeignCompany", (), ("other",))
    _write_choice(
        writer,
        f"{base}.entityWithTaxablePurposeBusiness",
        (),
        ("merchantVesselsInInternationalTraffic",),
    )
    _write_choice(writer, f"{base}.incomeClassification", ("trade",))
    legal_form = _LEGAL_FORM_CODES[calculation_inputs(sheet)["legal_form"]]
    _write_choice(writer, f"{base}.legalStatus", (f"legalStatus.{legal_form}",))
    writer.fact(f"de-gcd:{base}.name", allowed_text(company.name))
    writer.fact(f"de-gcd:{base}.location", "Firmensitz")
    for name, value in (
        ("street", street),
        ("houseNo", house),
        ("zipCode", postal_code),
        ("city", company.city),
        ("country", "Deutschland"),
    ):
        text = allowed_text(value) if value else None
        writer.fact(f"de-gcd:{base}.location.{name}", text, nil=text is None)
    id_type = f"de-gcd:{base}.idNo.type.companyId"
    writer.open(f"de-gcd:{base}.idNo")
    writer.fact(f"{id_type}.ST13", tax_number)
    writer.fact(f"{id_type}.STID", nil=True)
    writer.fact(f"{id_type}.STWID", nil=True)
    writer.fact(f"{id_type}.BF4", tax_number[:4])
    writer.close(f"de-gcd:{base}.idNo")

    according = "de-gcd:genInfo.report.id.accordingTo"
    writer.open(according)
    writer.fact(f"{according}.name", nil=True)
    writer.open(f"{according}.idNo")
    writer.fact(f"{id_type}.ST13", nil=True)
    writer.fact(f"{id_type}.BF4", nil=True)
    writer.close(f"{according}.idNo")
    writer.fact(f"{according}.yearEnd", nil=True)
    writer.close(according)

    holder = f"de-gcd:{base}.shareholder"
    writer.open(holder)
    writer.fact(f"{holder}.name", nil=True)
    writer.fact(f"{holder}.id", nil=True)
    if older:
        _write_choice(writer, f"{base}.shareholder.group", (), ("limPartner",))
        writer.fact(f"{holder}.currentnumber", nil=True, unit="PURE")
    for name in ("taxnumber", "taxid", "WID"):
        writer.fact(f"{holder}.{name}", nil=True)
    _write_choice(writer, f"{base}.shareholder.legalStatus", (), ("legalStatus.KOER",))
    writer.open(f"{holder}.ShareDivideKey")
    writer.fact(f"{holder}.ShareDivideKey.numerator", nil=True)
    writer.fact(f"{holder}.ShareDivideKey.denominator", nil=True)
    writer.close(f"{holder}.ShareDivideKey")
    if older:
        writer.fact(f"{holder}.SpecialBalanceRequired", nil=True)
        writer.fact(f"{holder}.extensionRequired", nil=True)
    writer.close(holder)


def calculation_inputs(sheet: EBalanceSheet) -> Mapping[str, object]:
    return sheet.calculation["inputs"]


def _write_values(writer: _Writer, sheet: EBalanceSheet, version: str) -> None:
    calculation = sheet.calculation
    values = calculation["values"]
    # Seit 6.9 fehlt ein nicht angekündigter Bestandteil ganz, vorher bleibt er leer stehen.
    with_appropriation = calculation["with_appropriation"] or _needs_foreign_fields(version)
    for item in positions(version).values():
        if item.name.startswith("incomeUse.") and not with_appropriation:
            continue
        value = values.get(item.name)
        if value is None and item.requirement not in {"M", "S"}:
            continue
        if item.name == "kke":  # Kapitalkontenentwicklung: das einzige Textfeld
            writer.fact("de-gaap-ci:kke", nil=True, context=_INSTANT)
            continue
        writer.amount(item.name, value, _INSTANT if item.name.startswith("bs.") else _DURATION)


def _write_accounts(writer: _Writer, sheet: EBalanceSheet) -> None:
    prefix = "de-gaap-ci:detailedInformation.accountbalances"
    for row in sheet.calculation["accounts"]:
        writer.open("de-gaap-ci:detailedInformation.accountBalances")
        writer.fact(f"{prefix}.positionName", row["position"])
        writer.fact(f"{prefix}.accountNumber", row["code"])
        writer.fact(f"{prefix}.accountDescription", allowed_text(row["name"]) or row["code"])
        writer.fact(f"{prefix}.amount", row["amount"], unit="EUR")
        writer.close("de-gaap-ci:detailedInformation.accountBalances")


def asset_schedule_totals(sheet: EBalanceSheet, version: str) -> dict[str, AssetRow]:
    """Anlagenspiegel je Position einschließlich aller Oberpositionen bis zum Anlagevermögen.

    Er ist auch ohne Anlagevermögen Pflicht, dann mit Nullwerten.
    """
    totals = {FIXED_ASSETS: AssetRow()}
    for item in calculation_inputs(sheet)["asset_schedule"]:
        row = AssetRow(
            **{key: euro_amount(item, key, key, signed=True) for key in item if key != "position"}
        )
        for name in ancestors(version, item["position"]):
            if is_part_of(name, FIXED_ASSETS):
                totals.setdefault(name, AssetRow()).add(row)
    return {name: totals[name] for name in positions(version) if name in totals}


def _asset_context(name: str) -> str:
    return f"D-BAL-{name}"


def _write_asset_row(writer: _Writer, name: str, row: AssetRow) -> None:
    for key, amount in (
        ("all", row.book_value_end),
        ("gross", row.cost_end),
        ("grossCost.beginning", row.cost_start),
        ("gross.addition", row.cost_additions),
        ("gross.release", row.cost_disposals),
        ("gross.movements", row.cost_transfers),
        ("accDepr", row.depreciation_end),
        ("accDepr.beginning", row.depreciation_start),
        ("accDepr.DeprPeriod", row.depreciation_year),
        ("accDepr.DeprPeriod.regular", row.depreciation_regular),
        ("accDepr.DeprPeriod.extraordinary", row.depreciation_extraordinary),
        ("accDepr.DeprPeriod.impairment", row.depreciation_special),
        ("accDepr.DeprPeriod.EStG7g_2", row.deduction_7g),
        ("accDepr.DeprPeriod.EStG6b_3", row.deduction_6b),
        ("accDepr.addition", ZERO),
        ("accDepr.release", row.depreciation_disposals),
        ("accDepr.movements", row.depreciation_transfers),
        ("revaluation", row.write_ups),
        ("all_Prev_period", row.book_value_start),
    ):
        writer.amount(key, f"{amount:.2f}", _asset_context(name))


def build_ebilanz_elster_xml(
    *,
    sheet: EBalanceSheet,
    company: Company,
    options: ElsterXmlOptions,
    created_on: date | None = None,
) -> str:
    """Erzeugt den ElsterXML-Datensatz einer festgehaltenen E-Bilanz."""
    check_hersteller_id(options)
    taxonomy = _taxonomy(sheet)
    if problems := consistency_problems(sheet.calculation):
        raise ElsterXmlError(" ".join(problems))
    tax_number = elster_tax_number(company.tax_number, company.tax_office_number)
    schedule = asset_schedule_totals(sheet, taxonomy.version)
    year = (sheet.date_from, sheet.date_to)

    writer = _Writer()
    writer.line(f'<ebilanz:EBilanz version="000002" xmlns:ebilanz="{EBILANZ_NS}">')
    writer.depth += 1
    writer.line(f"<ebilanz:stichtag>{sheet.date_to:%Y%m%d}</ebilanz:stichtag>")
    base = "http://www.xbrl.de/taxonomies"
    gcd, gaap = f"de-gcd-{taxonomy.release}", f"de-gaap-ci-{taxonomy.release}"
    namespaces = {
        "xbrli": "http://www.xbrl.org/2003/instance",
        "link": "http://www.xbrl.org/2003/linkbase",
        "xlink": "http://www.w3.org/1999/xlink",
        "xsi": "http://www.w3.org/2001/XMLSchema-instance",
        "iso4217": "http://www.xbrl.org/2003/iso4217",
        "xbrldi": "http://xbrl.org/2006/xbrldi",
        "de-gcd": f"{base}/{gcd}",
        "de-gaap-ci": f"{base}/{gaap}",
    }
    declarations = " ".join(f'xmlns:{key}="{value}"' for key, value in namespaces.items())
    writer.line(f"<xbrli:xbrl {declarations}>")
    writer.depth += 1
    for path in (f"{gcd}/{gcd}-shell.xsd", f"{gaap}/{gaap}-shell-fiscal.xsd"):
        writer.line(f'<link:schemaRef xlink:type="simple" xlink:href="{base}/{path}"/>')
    _write_context(writer, _DURATION, tax_number, year)
    _write_context(writer, _INSTANT, tax_number, sheet.date_to)
    for name in schedule:
        _write_context(writer, _asset_context(name), tax_number, year, name)
    units = {"EUR": "iso4217:EUR"}
    if _needs_foreign_fields(taxonomy.version):
        units["PURE"] = "xbrli:pure"
    for unit, measure in units.items():
        writer.line(
            f'<xbrli:unit id="{unit}"><xbrli:measure>{measure}</xbrli:measure></xbrli:unit>'
        )
    _write_document_data(writer, sheet, company, tax_number, created_on or date.today())
    _write_values(writer, sheet, taxonomy.version)
    for name, row in schedule.items():
        _write_asset_row(writer, name, row)
    _write_accounts(writer, sheet)
    writer.close("xbrli:xbrl")
    writer.close("ebilanz:EBilanz")

    return build_elster_envelope(
        verfahren="ElsterBilanz",
        datenart="Bilanz",
        testmerker=ELSTER_TESTMERKER if options.test else None,
        empfaenger=("F", tax_number[:4]),
        ticket=str(sheet.id),
        datenlieferant=_clip(_transfer_datenlieferant(company), 256) or "",
        options=options,
        payload="\n".join(writer.lines).strip(),
    )
