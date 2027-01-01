"""Gehaltsabrechnung als PDF: eine Zeile eines Lohnlaufs mit Jahressummen (§ 108 GewO).

Die Beträge stammen aus der festgehaltenen Lohnlaufzeile und werden nicht neu gerechnet; auch
die Lohnsteuermerkmale kommen von dort, nicht aus den heutigen Stammdaten. Name, Steuer-ID und
Anschrift des Arbeitgebers stehen nur in den Stammdaten und erscheinen mit ihrem heutigen Stand.

Das Dokument ist keine Entgeltbescheinigung nach der Entgeltbescheinigungsverordnung: Die
Sozialversicherung ist im Lohnlauf ein einziger Satz ohne Aufteilung nach Zweigen.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from datetime import date
from decimal import Decimal
from io import BytesIO
from xml.sax.saxutils import escape

from reportlab.lib import colors
from reportlab.lib.enums import TA_RIGHT
from reportlab.lib.pagesizes import A4
from reportlab.lib.styles import ParagraphStyle
from reportlab.lib.units import mm
from reportlab.platypus import Paragraph, SimpleDocTemplate, Spacer, Table, TableStyle
from sqlalchemy import func, or_, select
from sqlalchemy.orm import Session
from werkzeug.utils import secure_filename

from app.services.company_master_data import SellerData, resolve_seller
from app.services.payroll import PayrollError
from app.services.payroll_pap import CHURCH_DENOMINATIONS, pap_transition_notices
from app.services.sales_invoice_pdf import pdf_text
from domain.formatting import format_amount, format_rate
from domain.models import PayrollRun, PayrollRunLine

PDF_MIME_TYPE = "application/pdf"
MARGIN = 20 * mm
FRAME_PADDING = 6  # Innenabstand des Rahmens von SimpleDocTemplate
MONTHS = (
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
)
AMOUNT_FIELDS = (
    "gross_pay",
    "benefits_in_kind",
    "wage_tax",
    "solidarity_surcharge",
    "church_tax",
    "employee_social_security",
    "net_pay",
    "employer_social_security",
)

_TEXT = ParagraphStyle("text", fontName="Helvetica", fontSize=9.5, leading=12.5)
_SMALL = ParagraphStyle("small", parent=_TEXT, fontSize=8, leading=10.5, textColor=colors.grey)
_TITLE = ParagraphStyle(
    "title", parent=_TEXT, fontName="Helvetica-Bold", fontSize=14, leading=18, spaceAfter=4
)
_DRAFT = ParagraphStyle("draft", parent=_TEXT, fontName="Helvetica-Bold", textColor=colors.red)
_LABEL = ParagraphStyle("label", parent=_TEXT, fontSize=8.5, leading=11, textColor=colors.grey)
_CELL = ParagraphStyle("cell", parent=_TEXT, fontSize=9, leading=12)
_BOLD = ParagraphStyle("bold", parent=_CELL, fontName="Helvetica-Bold")
_RIGHT = ParagraphStyle("right", parent=_CELL, alignment=TA_RIGHT)
_BOLD_RIGHT = ParagraphStyle("bold_right", parent=_BOLD, alignment=TA_RIGHT)


@dataclass(frozen=True, slots=True)
class Payslip:
    """Inhalt einer Gehaltsabrechnung, unabhängig von der Darstellung."""

    line: PayrollRunLine
    run: PayrollRun
    employer: SellerData
    # Summen der gebuchten Lohnmonate des Jahres bis einschließlich dieses Monats.
    year_totals: dict[str, Decimal]
    year_months: int
    notices: list[str]

    @property
    def is_draft(self) -> bool:
        return self.run.status != "posted"

    @property
    def period_text(self) -> str:
        year, month = self.run.period_label.split("-", 1)
        return f"{MONTHS[int(month) - 1]} {year}"

    @property
    def file_name(self) -> str:
        number = secure_filename(self.line.employee.employee_number) or str(self.line.employee_id)
        suffix = "_Entwurf" if self.is_draft else ""
        return f"Gehaltsabrechnung_{self.run.period_label}_{number}{suffix}.pdf"


def load_payslip(
    *, session: Session, run: PayrollRun, employee_id: int, config: Mapping[str, object]
) -> Payslip:
    """Abrechnung eines Mitarbeiters aus einem Lohnlauf samt Jahressummen."""
    line = session.execute(
        select(PayrollRunLine).where(
            PayrollRunLine.payroll_run_id == run.id, PayrollRunLine.employee_id == employee_id
        )
    ).scalar_one_or_none()
    if line is None:
        raise PayrollError("Der Mitarbeiter gehört nicht zu diesem Lohnlauf.")

    # Andere Entwürfe zählen nicht mit: Sie können sich noch ändern oder entfallen.
    row = session.execute(
        select(
            func.count(PayrollRunLine.id),
            *(func.sum(getattr(PayrollRunLine, field)) for field in AMOUNT_FIELDS),
        )
        .join(PayrollRun, PayrollRunLine.payroll_run_id == PayrollRun.id)
        .where(
            PayrollRun.company_id == run.company_id,
            PayrollRunLine.employee_id == employee_id,
            PayrollRun.period_label >= f"{run.period_label[:4]}-01",
            PayrollRun.period_label <= run.period_label,
            or_(PayrollRun.status == "posted", PayrollRun.id == run.id),
        )
    ).one()
    totals = {
        field: Decimal(str(value or 0)).quantize(Decimal("0.01"))
        for field, value in zip(AMOUNT_FIELDS, row[1:], strict=True)
    }
    return Payslip(
        line=line,
        run=run,
        employer=resolve_seller(run.company, config),
        year_totals=totals,
        year_months=row[0],
        notices=pap_transition_notices([line.calculation]),
    )


def tax_features(line: PayrollRunLine) -> dict[str, str]:
    """Lohnsteuermerkmale des Lohnlaufs; was er nicht festgehalten hat, fehlt."""
    calculation = line.calculation or {}
    stored = calculation.get("tax_features")
    if not stored:
        # Lohnläufe vor Einführung der Gehaltsabrechnung: nur die Eingaben des PAP bekannt.
        inputs = ((calculation.get("tax") or {}).get("pap") or {}).get("inputs") or {}
        stored = {"tax_class": inputs.get("STKL"), "child_allowances": inputs.get("ZKF")}
        for key, name in (
            ("monthly_tax_allowance", "LZZFREIB"),
            ("monthly_tax_addition", "LZZHINZU"),
        ):
            if inputs.get(name):
                stored[key] = Decimal(str(inputs[name])) / 100
        if inputs.get("af"):
            stored["tax_factor"] = inputs.get("f")

    features: dict[str, str] = {}
    if stored.get("tax_class"):
        text = ("I", "II", "III", "IV", "V", "VI")[int(stored["tax_class"]) - 1]
        if stored.get("tax_factor"):
            text += f", Faktor {format_rate(stored['tax_factor'])}"
        features["Steuerklasse"] = text
        # In den Klassen V und VI gibt es keine Kinderfreibeträge.
        if int(stored["tax_class"]) <= 4 and stored.get("child_allowances") is not None:
            features["Kinderfreibeträge"] = format_amount(stored["child_allowances"], 1)
    features["Kirchensteuermerkmal"] = line.church_denomination or "keins"
    for key, label in (
        ("monthly_tax_allowance", "Steuerfreibetrag (Monat)"),
        ("monthly_tax_addition", "Hinzurechnung (Monat)"),
    ):
        if Decimal(str(stored.get(key) or 0)) > 0:
            features[label] = f"{format_amount(stored[key])} EUR"
    return features


def benefit_notes(line: PayrollRunLine) -> list[str]:
    """Erläuterung der Sachbezüge eines Lohnlaufs, auch der steuerfreien."""
    notes = []
    for item in (line.calculation or {}).get("benefits") or []:
        text = f"{item['description']}: {format_amount(item['value'])} EUR"
        if item["tax_free"]:
            text += ", steuerfrei nach § 8 Abs. 2 Satz 11 EStG"
        elif item["explanation"]:
            text += f". {item['explanation']}"
        notes.append(f"Sachbezug {text}.")
    return notes


def _paragraph(value: object, style: ParagraphStyle) -> Paragraph:
    return Paragraph(escape(pdf_text(value)), style)


def _date_text(value: date) -> str:
    return value.strftime("%d.%m.%Y")


def _percent(rate: object) -> str:
    return f"{format_rate(Decimal(str(rate)) * 100)} %"


def _facts_table(payslip: Payslip, width: float) -> Table:
    employee = payslip.line.employee
    left = {
        "Personalnummer": employee.employee_number,
        "Geburtsdatum": _date_text(employee.birth_date) if employee.birth_date else "",
        "Eintritt": _date_text(employee.employment_start),
        "Austritt": _date_text(employee.employment_end) if employee.employment_end else "",
        "Steuer-ID": employee.tax_id or "",
        "SV-Nummer": employee.social_security_number or "",
    }
    right = {
        "Abrechnungszeitraum": payslip.period_text,
        "Zahlungsdatum": _date_text(payslip.run.payment_date),
        **tax_features(payslip.line),
    }
    columns = [[(k, v) for k, v in side.items() if v] for side in (left, right)]
    rows = []
    for index in range(max(len(column) for column in columns)):
        row = []
        for column in columns:
            label, value = column[index] if index < len(column) else ("", "")
            row += [_paragraph(label, _LABEL), _paragraph(value, _CELL)]
        rows.append(row)
    table = Table(rows, colWidths=[30 * mm, width / 2 - 30 * mm, 42 * mm, width / 2 - 42 * mm])
    table.setStyle(
        TableStyle(
            [
                ("VALIGN", (0, 0), (-1, -1), "TOP"),
                ("LEFTPADDING", (0, 0), (-1, -1), 0),
                ("TOPPADDING", (0, 0), (-1, -1), 1),
                ("BOTTOMPADDING", (0, 0), (-1, -1), 1),
            ]
        )
    )
    return table


def _amounts_table(payslip: Payslip, width: float) -> Table:
    line = payslip.line
    month = {field: Decimal(getattr(line, field)) for field in AMOUNT_FIELDS}
    year = payslip.year_totals
    calculation = line.calculation or {}

    church_label = "Kirchensteuer"
    if line.church_denomination in CHURCH_DENOMINATIONS:
        church_label += f" ({line.church_denomination})"
    social_label = "Sozialversicherung, Arbeitnehmeranteil"
    social_rate = calculation.get("employee_social_security_rate")
    if month["employee_social_security"] and social_rate:
        social_label += f" ({_percent(social_rate)})"

    rows = [
        [
            _paragraph("Bezeichnung", _BOLD),
            _paragraph(f"{payslip.period_text} (EUR)", _BOLD_RIGHT),
            _paragraph(f"Jahr {payslip.run.period_label[:4]} (EUR)", _BOLD_RIGHT),
        ]
    ]

    def add(label: str, month_value: Decimal, year_value: Decimal, *, bold: bool = False) -> None:
        rows.append(
            [
                _paragraph(label, _BOLD if bold else _CELL),
                _paragraph(format_amount(month_value), _BOLD_RIGHT if bold else _RIGHT),
                _paragraph(format_amount(year_value), _BOLD_RIGHT if bold else _RIGHT),
            ]
        )

    with_benefits = bool(year["benefits_in_kind"])
    if with_benefits:
        add(
            "Gehalt",
            month["gross_pay"] - month["benefits_in_kind"],
            year["gross_pay"] - year["benefits_in_kind"],
        )
        add("Sachbezüge (geldwerter Vorteil)", month["benefits_in_kind"], year["benefits_in_kind"])
    gross_row = len(rows)
    add(
        "Gesamtbrutto" if with_benefits else "Bruttogehalt",
        month["gross_pay"],
        year["gross_pay"],
        bold=True,
    )
    for label, field in (
        ("Lohnsteuer", "wage_tax"),
        ("Solidaritätszuschlag", "solidarity_surcharge"),
        (church_label, "church_tax"),
        (social_label, "employee_social_security"),
    ):
        add(label, -month[field], -year[field])
    month_net, year_net = (
        amounts["net_pay"] + amounts["benefits_in_kind"] for amounts in (month, year)
    )
    sum_row = len(rows)
    add("Summe der Abzüge", month_net - month["gross_pay"], year_net - year["gross_pay"])
    if with_benefits:
        add("Nettogehalt", month_net, year_net, bold=True)
        add(
            "Sachbezüge, bereits als Leistung erhalten",
            -month["benefits_in_kind"],
            -year["benefits_in_kind"],
        )
    add(
        "Auszahlungsbetrag" if with_benefits else "Nettogehalt = Auszahlungsbetrag",
        month["net_pay"],
        year["net_pay"],
        bold=True,
    )
    last = len(rows) - 1
    add(
        "Nachrichtlich: Sozialversicherung, Arbeitgeberanteil",
        month["employer_social_security"],
        year["employer_social_security"],
    )

    table = Table(rows, colWidths=[width - 76 * mm, 42 * mm, 34 * mm])
    table.setStyle(
        TableStyle(
            [
                ("LINEBELOW", (0, 0), (-1, 0), 0.7, colors.black),
                ("LINEBELOW", (0, 1), (-1, sum_row - 1), 0.25, colors.lightgrey),
                ("LINEABOVE", (0, gross_row), (-1, gross_row), 0.5, colors.black),
                ("LINEABOVE", (0, sum_row), (-1, sum_row), 0.5, colors.black),
                ("LINEABOVE", (0, last), (-1, last), 0.7, colors.black),
                ("LINEBELOW", (0, last), (-1, last), 0.7, colors.black),
                ("BACKGROUND", (0, last), (-1, last), colors.whitesmoke),
                ("LEFTPADDING", (0, 0), (-1, -1), 3),
                ("RIGHTPADDING", (0, 0), (-1, -1), 3),
                ("TOPPADDING", (0, 0), (-1, -1), 3),
                ("BOTTOMPADDING", (0, 0), (-1, -1), 3),
            ]
        )
    )
    return table


def build_payslip_pdf(payslip: Payslip) -> bytes:
    """Gehaltsabrechnung als PDF; gleiche Daten ergeben dieselbe Datei."""
    buffer = BytesIO()
    width = A4[0] - 2 * (MARGIN + FRAME_PADDING)
    employee = payslip.line.employee
    document = SimpleDocTemplate(
        buffer,
        pagesize=A4,
        leftMargin=MARGIN,
        rightMargin=MARGIN,
        topMargin=MARGIN,
        bottomMargin=MARGIN,
        title=pdf_text(f"Gehaltsabrechnung {payslip.period_text}"),
        author=pdf_text(payslip.employer.name),
        creator="OpenBuchhaltung",
        invariant=1,
    )
    story: list = [
        _paragraph(payslip.employer.sender_line, _SMALL),
        Spacer(1, 10 * mm),
        _paragraph(f"Gehaltsabrechnung {payslip.period_text}", _TITLE),
        _paragraph(f"für {employee.first_name} {employee.last_name}", _TEXT),
        Spacer(1, 4 * mm),
    ]
    if payslip.is_draft:
        story += [
            _paragraph("ENTWURF – der Lohnlauf ist noch nicht gebucht.", _DRAFT),
            Spacer(1, 4 * mm),
        ]
    story += [
        _facts_table(payslip, width),
        Spacer(1, 8 * mm),
        _amounts_table(payslip, width),
        Spacer(1, 6 * mm),
    ]
    months = "1 Lohnmonat" if payslip.year_months == 1 else f"{payslip.year_months} Lohnmonate"
    notes = [
        f"Jahreswerte: {months} bis einschließlich {payslip.period_text}, nur gebuchte Lohnläufe"
        + (" und dieser Entwurf." if payslip.is_draft else "."),
        *benefit_notes(payslip.line),
        *payslip.notices,
        "Abrechnung des Arbeitsentgelts nach § 108 der Gewerbeordnung. Sie ersetzt nicht die "
        "Lohnsteuerbescheinigung.",
    ]
    for note in notes:
        story += [_paragraph(note, _SMALL), Spacer(1, 1.5 * mm)]
    document.build(story)
    return buffer.getvalue()
