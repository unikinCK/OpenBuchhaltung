"""Überleitungsrechnung und Steuerbilanz als CSV und PDF (ADR-016)."""

from __future__ import annotations

import csv
from collections.abc import Iterable, Mapping
from datetime import date
from decimal import Decimal
from io import BytesIO, StringIO
from typing import Any
from xml.sax.saxutils import escape

from reportlab.lib import colors
from reportlab.lib.enums import TA_RIGHT
from reportlab.lib.pagesizes import A4, landscape
from reportlab.lib.styles import ParagraphStyle
from reportlab.lib.units import mm
from reportlab.platypus import Paragraph, SimpleDocTemplate, Spacer, Table, TableStyle

from app.services.sales_invoice_pdf import pdf_text
from app.services.tax_ledger import changed_accounts
from domain.formatting import format_amount

RECONCILIATION = "reconciliation"
BALANCE_SHEET = "balance_sheet"
ASSET_REGISTER = "asset_register"
REPORTS = {
    RECONCILIATION: "Überleitungsrechnung",
    BALANCE_SHEET: "Steuerbilanz",
    ASSET_REGISTER: "Verzeichnis steuerlicher Werte der Anlagegüter",
}
FILE_NAMES = {
    RECONCILIATION: "ueberleitungsrechnung",
    BALANCE_SHEET: "steuerbilanz",
    ASSET_REGISTER: "verzeichnis-anlagegueter",
}

DRAFT_NOTE = "Stand der Erfassung; das Steuerbuch ist nicht festgeschrieben."


def _state_note(report: Mapping[str, Any]) -> str:
    closing = report["closing"]
    if closing is None:
        return DRAFT_NOTE
    return (
        f"Steuerbuch festgeschrieben am {closing['closed_at']:%d.%m.%Y} von "
        f"{closing['closed_by']} (Fassung {closing['version']})."
    )


# Überschrift, Spaltennamen, Zeilen. Eine Zeile mit ``True`` am Ende ist eine Summe.
Section = tuple[str, tuple[str, ...], list[tuple[list[object], bool]]]

_VALUE_COLUMNS = (
    "Konto",
    "Bezeichnung",
    "Handelsbilanz",
    "Unterschied Vorjahre",
    "Unterschied laufendes Jahr",
    "Steuerbilanz",
)
_VALUE_KEYS = ("commercial", "previous_difference", "current_difference", "tax")


def _value_rows(
    rows: Iterable[Mapping[str, Any]], total_label: str | None = None
) -> list[tuple[list[object], bool]]:
    rows = list(rows)
    result: list[tuple[list[object], bool]] = [
        ([row["code"], row["name"], *(row[key] for key in _VALUE_KEYS)], False) for row in rows
    ]
    if total_label:
        totals = [sum((row[key] for row in rows), Decimal("0.00")) for key in _VALUE_KEYS]
        result.append((["", total_label, *totals], True))
    return result


def _reconciliation_sections(report: Mapping[str, Any]) -> list[Section]:
    result, balancing = report["result"], report["balancing_item"]
    result_rows: list[tuple[list[object], bool]] = [
        (["Jahresergebnis laut Handelsbilanz", "", result["commercial_net_income"]], True)
    ]
    result_rows += [
        (
            [f"{item['kind_label']}: {item['description']}", item["legal_basis"], item["amount"]],
            False,
        )
        for item in result["items"]
    ]
    result_rows.append((["Jahresergebnis laut Steuerbilanz", "", result["tax_net_income"]], True))
    sections: list[Section] = [
        ("Ergebnis", ("Position", "Rechtsgrundlage", "Betrag"), result_rows),
        (
            "Steuerlicher Ausgleichsposten",
            ("Position", "Betrag"),
            [
                (["Eröffnungsunterschied", balancing["opening"]], False),
                (["Ergebnisunterschiede früherer Jahre", balancing["previous_years"]], False),
                (["Stand am letzten Stichtag", balancing["previous"]], True),
                (["Laufendes Jahr", balancing["current"]], False),
                (["Stand am Jahresende", balancing["closing"]], True),
            ],
        ),
        (
            "Bilanzkonten mit Unterschieden",
            _VALUE_COLUMNS,
            _value_rows(changed_accounts(report)),
        ),
    ]
    entries: list[tuple[list[object], bool]] = []
    for item in report["adjustments"]:
        text = f"{item['kind_label']}: {item['description']}"
        for line in item["lines"]:
            entries.append(
                (
                    [
                        f"Satz {item['id']}",
                        text,
                        f"{line['account_code']} {line['account_name']}",
                        line["debit_amount"] or None,
                        line["credit_amount"] or None,
                        item["legal_basis"],
                        item["reason"],
                    ],
                    False,
                )
            )
        if effect := item["opening_balancing_item"]:
            entries.append(
                (
                    [
                        f"Satz {item['id']}",
                        text,
                        "Steuerlicher Ausgleichsposten (gerechnet)",
                        -effect if effect < 0 else None,
                        effect if effect > 0 else None,
                        item["legal_basis"],
                        item["reason"],
                    ],
                    False,
                )
            )
    sections.append(
        (
            "Sätze des Jahres im Steuerbuch",
            ("Satz", "Sachverhalt", "Konto", "Soll", "Haben", "Rechtsgrundlage", "Begründung"),
            entries,
        )
    )
    return sections


def _balance_sections(report: Mapping[str, Any]) -> list[Section]:
    sheet, result = report["balance_sheet"], report["result"]
    balancing, totals = report["balancing_item"], sheet["totals"]
    zero = Decimal("0.00")
    liabilities = _value_rows(sheet["liabilities"], "Summe Fremdkapital")
    liabilities += _value_rows(sheet["equity"])
    if carried := sheet["not_carried_forward"]:
        label = "Noch nicht vorgetragenes Ergebnis früherer Jahre"
        liabilities.append((["", label, carried, zero, zero, carried], False))
    net_income = result["commercial_net_income"]
    previous, current = balancing["previous"], balancing["current"]
    liabilities += [
        (["", "Jahresergebnis laut Handelsbilanz", net_income, zero, zero, net_income], False),
        (
            ["", "Ausgleichsposten, letzter Stichtag", zero, previous, zero, previous],
            False,
        ),
        (["", "Ausgleichsposten, laufendes Jahr", zero, zero, current, current], False),
        (
            [
                "",
                "Summe Eigenkapital",
                totals["commercial"]["equity"],
                previous,
                current,
                totals["tax"]["equity"],
            ],
            True,
        ),
        (
            [
                "",
                "Summe Passiva",
                totals["commercial"]["liabilities_and_equity"],
                *(
                    sum((row[key] for row in sheet["liabilities"]), extra)
                    for key, extra in (
                        ("previous_difference", previous),
                        ("current_difference", current),
                    )
                ),
                totals["tax"]["liabilities_and_equity"],
            ],
            True,
        ),
    ]
    statement = report["income_statement"]
    columns = ("Konto", "Bezeichnung", "Handelsbilanz", "Unterschied", "Steuerbilanz")

    def result_rows(rows: list[Mapping[str, Any]], label: str, summary: Mapping[str, Any]):
        keys = ("commercial", "difference", "tax")
        return [
            *(([row["code"], row["name"], *(row[key] for key in keys)], False) for row in rows),
            (["", label, *(summary[key] for key in keys)], True),
        ]

    income = result_rows(
        statement["revenues"], "Summe Erträge", statement["totals"]["revenues"]
    ) + result_rows(statement["expenses"], "Summe Aufwendungen", statement["totals"]["expenses"])
    income.append(
        (["", "Jahresergebnis", net_income, result["difference"], result["tax_net_income"]], True)
    )
    return [
        ("Aktiva", _VALUE_COLUMNS, _value_rows(sheet["assets"], "Summe Aktiva")),
        ("Passiva", _VALUE_COLUMNS, liabilities),
        ("Gewinn- und Verlustrechnung", columns, income),
    ]


def _method_text(row: Mapping[str, Any]) -> str:
    parts = [row["method_label"]]
    if row["useful_life_months"]:
        parts.append(f"{row['useful_life_months']} Monate")
    if row["degressive_rate"]:
        rate = format(row["degressive_rate"].normalize(), "f").replace(".", ",")
        parts.append(f"{rate} %")
    return ", ".join(parts)


def _register_sections(report: Mapping[str, Any]) -> list[Section]:
    sections: list[Section] = []
    for section in report["sections"]:
        assets: list[tuple[list[object], bool]] = []
        years: list[tuple[list[object], bool]] = []
        for row in section["assets"]:
            name = f"{row['asset_number']} {row['name']}"
            reason = "\n".join(text for text in (row["reason"], row["asset_notes"]) if text)
            assets.append(
                (
                    [
                        name,
                        f"{row['acquisition_date']:%d.%m.%Y}",
                        _method_text(row),
                        row["legal_basis"],
                        reason,
                        row["acquisition_cost"],
                        row["tax_book_value"],
                        row["commercial_book_value"],
                        row["difference"],
                    ],
                    False,
                )
            )
            years += [
                (
                    [
                        name,
                        str(year["year"]),
                        year["planned"],
                        year["special"],
                        year["cost_reduction"],
                        year["other"],
                        year["book_value"],
                    ],
                    False,
                )
                for year in row["years"]
            ]
        totals = section["totals"]
        assets.append(
            (
                [
                    "Summe",
                    "",
                    "",
                    "",
                    "",
                    totals["acquisition_cost"],
                    totals["tax_book_value"],
                    totals["commercial_book_value"],
                    totals["difference"],
                ],
                True,
            )
        )
        sections.append(
            (
                section["title"],
                (
                    "Anlagegut",
                    "Anschaffung",
                    "Verfahren",
                    "Vorschrift",
                    "Begründung",
                    "Kosten",
                    "Steuerbilanz",
                    "Handelsbilanz",
                    "Unterschied",
                ),
                assets if section["assets"] else [],
            )
        )
        if years:
            sections.append(
                (
                    f"{section['title']}: Abschreibungen je Jahr",
                    (
                        "Anlagegut",
                        "Jahr",
                        "Abschreibung",
                        "Sonderabschreibung",
                        "Kürzung § 7g Abs. 2",
                        "Außerplanmäßig, Abgang",
                        "Wert am Jahresende",
                    ),
                    years,
                )
            )
    sections.append(
        (
            "Abstimmung mit der Steuerbilanz",
            ("Konto", "Bezeichnung", "Laut Verzeichnis", "Laut Steuerbilanz", "Abweichung"),
            [
                (
                    [
                        row["code"],
                        row["name"],
                        row["register_tax"],
                        row["ledger_tax"],
                        row["deviation"],
                    ],
                    False,
                )
                for row in report["accounts"]
            ],
        )
    )
    return sections


_SECTIONS = {
    RECONCILIATION: _reconciliation_sections,
    BALANCE_SHEET: _balance_sections,
    ASSET_REGISTER: _register_sections,
}


def report_sections(report: Mapping[str, Any], kind: str) -> list[Section]:
    return _SECTIONS[kind](report)


def _csv_cell(value: object) -> str:
    if value is None:
        return ""
    if isinstance(value, Decimal):
        return f"{value:.2f}"
    text = str(value)
    # Tabellenprogramme führen Text mit diesen Anfängen sonst als Formel aus.
    return f"'{text}" if text.startswith(("=", "+", "-", "@", "\t", "\r")) else text


def tax_ledger_csv(report: Mapping[str, Any], kind: str) -> str:
    buffer = StringIO()
    writer = csv.writer(buffer)
    writer.writerow([REPORTS[kind], _csv_cell(report["company_name"]), report["period_label"]])
    writer.writerow(["Hinweis", _state_note(report)])
    for problem in report["problems"]:
        writer.writerow(["Achtung", problem])
    for title, columns, rows in report_sections(report, kind):
        writer.writerow([])
        writer.writerow([title])
        writer.writerow(columns)
        for cells, _ in rows:
            writer.writerow([_csv_cell(cell) for cell in cells])
    return buffer.getvalue()


_TEXT = ParagraphStyle("text", fontName="Helvetica", fontSize=8, leading=10)
_BOLD = ParagraphStyle("bold", parent=_TEXT, fontName="Helvetica-Bold")
_NUMBER = ParagraphStyle("number", parent=_TEXT, alignment=TA_RIGHT)
_NUMBER_BOLD = ParagraphStyle("number_bold", parent=_BOLD, alignment=TA_RIGHT)
_TITLE = ParagraphStyle("title", parent=_BOLD, fontSize=14, leading=18)
_HEADING = ParagraphStyle(
    "heading", parent=_BOLD, fontSize=10.5, leading=14, spaceBefore=10, spaceAfter=4, keepWithNext=1
)

# Breitenanteile je Spaltenname; Beträge brauchen Platz für zwölf Stellen.
_WIDTHS = {
    "Konto": 1.0,
    "Bezeichnung": 3.4,
    "Position": 4.5,
    "Rechtsgrundlage": 2.2,
    "Begründung": 3.2,
    "Sachverhalt": 2.6,
    "Satz": 0.8,
    "Anlagegut": 2.0,
    "Anschaffung": 1.4,
    "Verfahren": 1.8,
    "Vorschrift": 2.0,
    "Jahr": 0.8,
}
_AMOUNT_WIDTH = 1.4
# Mehr Text je Zelle passt nicht auf eine Seite; vollständig stehen Begründungen in CSV und App.
_MAX_CELL_TEXT = 1500


def _paragraph(value: object, style: ParagraphStyle) -> Paragraph:
    text = str(value if value is not None else "")
    if len(text) > _MAX_CELL_TEXT:
        text = f"{text[:_MAX_CELL_TEXT]} … (gekürzt)"
    return Paragraph(escape(pdf_text(text)).replace("\n", "<br/>"), style)


def _is_amount_column(name: str) -> bool:
    return name not in _WIDTHS


def _pdf_table(columns: tuple[str, ...], rows: list, width: float) -> Table:
    data = [
        [_paragraph(name, _NUMBER_BOLD if _is_amount_column(name) else _BOLD) for name in columns]
    ]
    style = [
        ("VALIGN", (0, 0), (-1, -1), "TOP"),
        ("LINEBELOW", (0, 0), (-1, 0), 0.7, colors.black),
        ("LINEBELOW", (0, 1), (-1, -1), 0.25, colors.lightgrey),
        ("TOPPADDING", (0, 0), (-1, -1), 2),
        ("BOTTOMPADDING", (0, 0), (-1, -1), 2),
    ]
    for number, (cells, is_total) in enumerate(rows, start=1):
        data.append(
            [
                _paragraph(format_amount(cell), _NUMBER_BOLD if is_total else _NUMBER)
                if _is_amount_column(name)
                else _paragraph(cell, _BOLD if is_total else _TEXT)
                for name, cell in zip(columns, cells, strict=True)
            ]
        )
        if is_total:
            style.append(("LINEABOVE", (0, number), (-1, number), 0.7, colors.black))
    # „Konto“ enthält bei den Sätzen auch die Bezeichnung.
    shares = [
        2.6 if name == "Konto" and "Satz" in columns else _WIDTHS.get(name, _AMOUNT_WIDTH)
        for name in columns
    ]
    return Table(
        data,
        colWidths=[width * share / sum(shares) for share in shares],
        repeatRows=1,
        style=TableStyle(style),
        splitInRow=1,
    )


def tax_ledger_pdf(report: Mapping[str, Any], kind: str, *, created_on: date) -> bytes:
    buffer = BytesIO()
    page = landscape(A4)
    margin = 15 * mm
    title = f"{REPORTS[kind]} {report['period_label']}"
    footer = pdf_text(f"{report['company_name']} · {title} · erstellt am {created_on:%d.%m.%Y}")

    def draw_footer(canvas, doc) -> None:
        canvas.saveState()
        canvas.setFont("Helvetica", 7)
        canvas.setFillColor(colors.grey)
        canvas.drawString(margin, 8 * mm, footer[:180])
        canvas.drawRightString(page[0] - margin, 8 * mm, f"Seite {doc.page}")
        canvas.restoreState()

    document = SimpleDocTemplate(
        buffer,
        pagesize=page,
        leftMargin=margin,
        rightMargin=margin,
        topMargin=margin,
        bottomMargin=margin,
        title=pdf_text(title),
        author=pdf_text(report["company_name"]),
    )
    period = f"{report['date_from']:%d.%m.%Y} bis {report['date_to']:%d.%m.%Y}"
    story: list[object] = [
        _paragraph(title, _TITLE),
        _paragraph(f"{report['company_name']} · Wirtschaftsjahr {period} · Beträge in Euro", _TEXT),
        _paragraph(_state_note(report), _TEXT),
        *(_paragraph(f"Achtung: {problem}", _BOLD) for problem in report["problems"]),
    ]
    for heading, columns, rows in report_sections(report, kind):
        story.append(_paragraph(heading, _HEADING))
        if rows:
            story.append(_pdf_table(columns, rows, document.width))
        else:
            story.append(_paragraph("Keine.", _TEXT))
    story.append(Spacer(1, 4 * mm))
    document.build(story, onFirstPage=draw_footer, onLaterPages=draw_footer)
    return buffer.getvalue()
