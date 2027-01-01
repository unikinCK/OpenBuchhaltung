"""Gemeinsame PDF-Bausteine für Gehaltsabrechnung und Lohnsteuerbescheinigung."""

from __future__ import annotations

from collections.abc import Mapping
from datetime import date
from io import BytesIO
from xml.sax.saxutils import escape

from reportlab.lib import colors
from reportlab.lib.enums import TA_RIGHT
from reportlab.lib.pagesizes import A4
from reportlab.lib.styles import ParagraphStyle
from reportlab.lib.units import mm
from reportlab.platypus import Paragraph, SimpleDocTemplate, Table, TableStyle

from app.services.sales_invoice_pdf import pdf_text

PDF_MIME_TYPE = "application/pdf"
MARGIN = 20 * mm
FRAME_PADDING = 6  # Innenabstand des Rahmens von SimpleDocTemplate
CONTENT_WIDTH = A4[0] - 2 * (MARGIN + FRAME_PADDING)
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

TEXT = ParagraphStyle("text", fontName="Helvetica", fontSize=9.5, leading=12.5)
SMALL = ParagraphStyle("small", parent=TEXT, fontSize=8, leading=10.5, textColor=colors.grey)
TITLE = ParagraphStyle(
    "title", parent=TEXT, fontName="Helvetica-Bold", fontSize=14, leading=18, spaceAfter=4
)
ALERT = ParagraphStyle("alert", parent=TEXT, fontName="Helvetica-Bold", textColor=colors.red)
LABEL = ParagraphStyle("label", parent=TEXT, fontSize=8.5, leading=11, textColor=colors.grey)
CELL = ParagraphStyle("cell", parent=TEXT, fontSize=9, leading=12)
BOLD = ParagraphStyle("bold", parent=CELL, fontName="Helvetica-Bold")
RIGHT = ParagraphStyle("right", parent=CELL, alignment=TA_RIGHT)
BOLD_RIGHT = ParagraphStyle("bold_right", parent=BOLD, alignment=TA_RIGHT)


def paragraph(value: object, style: ParagraphStyle) -> Paragraph:
    return Paragraph(escape(pdf_text(value)), style)


def date_text(value: date) -> str:
    return value.strftime("%d.%m.%Y")


def month_text(period_label: str) -> str:
    """Lohnmonat ``2026-02`` als „Februar 2026“."""
    year, month = period_label.split("-", 1)
    return f"{MONTHS[int(month) - 1]} {year}"


def facts_table(left: Mapping[str, str], right: Mapping[str, str]) -> Table:
    """Angaben in zwei Spalten; leere Werte entfallen."""
    columns = [[(k, v) for k, v in side.items() if v] for side in (left, right)]
    rows = []
    for index in range(max(len(column) for column in columns)):
        row = []
        for column in columns:
            label, value = column[index] if index < len(column) else ("", "")
            row += [paragraph(label, LABEL), paragraph(value, CELL)]
        rows.append(row)
    half = CONTENT_WIDTH / 2
    table = Table(rows, colWidths=[30 * mm, half - 30 * mm, 42 * mm, half - 42 * mm])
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


def render_pdf(story: list, *, title: str, author: str) -> bytes:
    """Dokument im Format A4; gleiche Daten ergeben dieselbe Datei."""
    buffer = BytesIO()
    SimpleDocTemplate(
        buffer,
        pagesize=A4,
        leftMargin=MARGIN,
        rightMargin=MARGIN,
        topMargin=MARGIN,
        bottomMargin=MARGIN,
        title=pdf_text(title),
        author=pdf_text(author),
        creator="OpenBuchhaltung",
        invariant=1,
    ).build(story)
    return buffer.getvalue()
