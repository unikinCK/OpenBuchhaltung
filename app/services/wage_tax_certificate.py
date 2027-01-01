"""Lohnsteuerbescheinigung eines Mitarbeiters als PDF, für ein Jahr oder einen Lohnmonat.

Die Zeilennummern folgen dem amtlichen Muster für den Ausdruck der elektronischen
Lohnsteuerbescheinigung (§ 41b EStG, Muster 2027: BMF-Schreiben vom 13.08.2026; Ausfüllhinweise:
BMF-Schreiben vom 05.09.2024). Übermittelt wird nichts: Die Bescheinigung ist die Vorlage für
Mein ELSTER und gibt dem Mitarbeiter einen Überblick.

Gerechnet wird aus den festgehaltenen Lohnlaufzeilen. Angaben, die OpenBuchhaltung nicht führt,
nennt das Dokument, statt sie mit null auszuweisen.
"""

from __future__ import annotations

import re
from calendar import monthrange
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from datetime import date
from decimal import Decimal

from reportlab.lib import colors
from reportlab.lib.units import mm
from reportlab.platypus import Spacer, Table, TableStyle
from sqlalchemy import select
from sqlalchemy.orm import Session, contains_eager
from werkzeug.utils import secure_filename

from app.services.company_master_data import SellerData, resolve_seller
from app.services.payroll import PayrollError
from app.services.payroll_pap import pap_transition_notices
from app.services.payroll_pdf import (
    ALERT,
    BOLD,
    BOLD_RIGHT,
    CELL,
    CONTENT_WIDTH,
    MONTHS,
    RIGHT,
    SMALL,
    TEXT,
    TITLE,
    date_text,
    facts_table,
    month_text,
    paragraph,
    render_pdf,
)
from app.services.payslip import tax_features
from domain.formatting import format_amount
from domain.models import PayrollEmployee, PayrollRun, PayrollRunLine

_PERIOD = re.compile(r"\d{4}(-(0[1-9]|1[0-2]))?")
# Zeile des Musters, Bezeichnung, Feld der Lohnlaufzeile.
_TAX_ROWS = (
    ("3", "Bruttoarbeitslohn einschließlich Sachbezüge", "gross_pay"),
    ("4", "Einbehaltene Lohnsteuer", "wage_tax"),
    ("5", "Einbehaltener Solidaritätszuschlag", "solidarity_surcharge"),
    ("6", "Einbehaltene Kirchensteuer des Arbeitnehmers", "church_tax"),
)
_SOCIAL_ROWS = (
    ("22, 24", "Sozialversicherung, Arbeitgeberanteil gesamt", "employer_social_security"),
    ("23, 25–27", "Sozialversicherung, Arbeitnehmeranteil gesamt", "employee_social_security"),
)


class WageTaxCertificateNotFoundError(PayrollError):
    """Für Mitarbeiter und Zeitraum gibt es keinen passenden Lohnlauf."""


@dataclass(frozen=True, slots=True)
class WageTaxCertificate:
    """Inhalt der Bescheinigung, unabhängig von der Darstellung."""

    employee: PayrollEmployee
    employer: SellerData
    tax_office_number: str
    period: str  # JJJJ oder JJJJ-MM
    # Lohnlaufzeilen des Jahres (bis zum Monat), nach Lohnmonat sortiert.
    lines: list[PayrollRunLine]
    skipped_drafts: list[str]
    notices: list[str]

    @property
    def year(self) -> int:
        return int(self.period[:4])

    @property
    def is_monthly(self) -> bool:
        return len(self.period) > 4

    @property
    def is_draft(self) -> bool:
        return any(line.payroll_run.status != "posted" for line in self.lines)

    @property
    def date_from(self) -> date:
        return max(date(self.year, 1, 1), self.employee.employment_start)

    @property
    def date_to(self) -> date:
        month = int(self.period[5:]) if self.is_monthly else 12
        last = date(self.year, month, monthrange(self.year, month)[1])
        return min(last, self.employee.employment_end or last)

    @property
    def period_text(self) -> str:
        return month_text(self.period) if self.is_monthly else self.period

    @property
    def file_name(self) -> str:
        number = secure_filename(self.employee.employee_number) or str(self.employee.id)
        suffix = "_Entwurf" if self.is_draft else ""
        return f"Lohnsteuerbescheinigung_{self.period}_{number}{suffix}.pdf"

    def year_total(self, field: str) -> Decimal:
        return _total(self.lines, field)

    def month_total(self, field: str) -> Decimal:
        return _total(self.lines[-1:], field)


def certificate_years(*, session: Session, employee_id: int) -> list[int]:
    """Jahre mit gebuchten Lohnläufen, neuestes zuerst."""
    labels = session.scalars(
        select(PayrollRun.period_label)
        .join(PayrollRunLine, PayrollRunLine.payroll_run_id == PayrollRun.id)
        .where(PayrollRunLine.employee_id == employee_id, PayrollRun.status == "posted")
    )
    return sorted({int(label[:4]) for label in labels}, reverse=True)


def load_wage_tax_certificate(
    *, session: Session, employee: PayrollEmployee, period: str, config: Mapping[str, object]
) -> WageTaxCertificate:
    """Bescheinigung für ein Jahr (``2026``) oder einen Lohnmonat (``2026-02``).

    Das Jahr zählt nur gebuchte Lohnläufe. Ein Lohnmonat kann auch ein Entwurf sein und bringt
    die Jahreswerte der gebuchten Monate davor mit.
    """
    if not _PERIOD.fullmatch(period):
        raise PayrollError("Zeitraum muss JJJJ oder JJJJ-MM sein.")
    year = period[:4]
    monthly = len(period) > 4
    rows = session.scalars(
        select(PayrollRunLine)
        .join(PayrollRunLine.payroll_run)
        .options(contains_eager(PayrollRunLine.payroll_run))
        .where(
            PayrollRunLine.employee_id == employee.id,
            PayrollRun.period_label >= f"{year}-01",
            PayrollRun.period_label <= (period if monthly else f"{year}-12"),
        )
        .order_by(PayrollRun.period_label)
    ).all()
    lines = [
        line
        for line in rows
        if line.payroll_run.status == "posted" or line.payroll_run.period_label == period
    ]
    if monthly and (not lines or lines[-1].payroll_run.period_label != period):
        raise WageTaxCertificateNotFoundError(
            f"Für {month_text(period)} gibt es keinen Lohnlauf mit diesem Mitarbeiter."
        )
    if not lines:
        raise WageTaxCertificateNotFoundError(
            f"Für {year} gibt es keinen gebuchten Lohnlauf mit diesem Mitarbeiter."
        )
    return WageTaxCertificate(
        employee=employee,
        employer=resolve_seller(employee.company, config),
        tax_office_number=employee.company.tax_office_number or "",
        period=period,
        lines=lines,
        skipped_drafts=[line.payroll_run.period_label for line in rows if line not in lines],
        notices=pap_transition_notices([line.calculation for line in lines]),
    )


def build_wage_tax_certificate_pdf(certificate: WageTaxCertificate) -> bytes:
    """Bescheinigung als PDF; gleiche Daten ergeben dieselbe Datei."""
    employee = certificate.employee
    name = f"{employee.first_name} {employee.last_name}"
    title = f"Lohnsteuerbescheinigung {certificate.period_text}"
    story: list = [
        paragraph(certificate.employer.sender_line, SMALL),
        Spacer(1, 10 * mm),
        paragraph(title, TITLE),
        paragraph(f"für {name}", TEXT),
        Spacer(1, 3 * mm),
        paragraph("Nicht an das Finanzamt übermittelt – Vorlage für Mein ELSTER", ALERT),
    ]
    if certificate.is_draft:
        story.append(paragraph("ENTWURF – der Lohnlauf ist noch nicht gebucht.", ALERT))
    story += [
        Spacer(1, 4 * mm),
        _facts(certificate),
        Spacer(1, 6 * mm),
        _amounts(certificate),
        Spacer(1, 5 * mm),
    ]
    for note in _notes(certificate):
        story += [paragraph(note, SMALL), Spacer(1, 1.5 * mm)]
    return render_pdf(story, title=title, author=certificate.employer.name)


def _facts(certificate: WageTaxCertificate) -> Table:
    employee = certificate.employee
    left = {
        "Personalnummer": employee.employee_number,
        "Steuer-ID": employee.tax_id or "fehlt",
        "Geburtsdatum": date_text(employee.birth_date) if employee.birth_date else "fehlt",
        "Arbeitgeber": certificate.employer.name,
        "Steuernummer": certificate.employer.tax_number or "fehlt",
        "Finanzamt-Nr.": certificate.tax_office_number or "fehlt",
    }
    # Maßgeblich sind die Merkmale des letzten Lohnzahlungszeitraums.
    return facts_table(left, tax_features(certificate.lines[-1]))


def _amounts(certificate: WageTaxCertificate) -> Table:
    monthly = certificate.is_monthly
    header = ["Zeile", "Bezeichnung", f"Jahr {certificate.year} (EUR)"]
    if monthly:
        header.insert(2, f"{certificate.period_text} (EUR)")
    rows = [
        [
            paragraph(text, BOLD if index < 2 else BOLD_RIGHT)
            for index, text in enumerate(header)
        ]
    ]
    period = f"{date_text(certificate.date_from)} – {date_text(certificate.date_to)}"
    rows.append(
        [
            paragraph("1", CELL),
            paragraph(f"Bescheinigungszeitraum {period}", CELL),
            *(paragraph("", RIGHT) for _ in header[2:]),
        ]
    )
    for number, label, field in _TAX_ROWS + _SOCIAL_ROWS:
        values = [certificate.year_total(field)]
        if monthly:
            values.insert(0, certificate.month_total(field))
        rows.append(
            [
                paragraph(number, CELL),
                paragraph(label, CELL),
                # Nicht einbehaltene Beträge kennzeichnet das Muster mit einem Strich.
                *(paragraph(format_amount(value) if value else "–", RIGHT) for value in values),
            ]
        )
    amounts = [40 * mm, 31 * mm] if monthly else [31 * mm]
    table = Table(rows, colWidths=[18 * mm, CONTENT_WIDTH - 18 * mm - sum(amounts), *amounts])
    social = len(rows) - len(_SOCIAL_ROWS)
    table.setStyle(
        TableStyle(
            [
                ("LINEBELOW", (0, 0), (-1, 0), 0.7, colors.black),
                ("LINEBELOW", (0, 1), (-1, -2), 0.25, colors.lightgrey),
                ("LINEABOVE", (0, social), (-1, social), 0.5, colors.black),
                ("LINEBELOW", (0, -1), (-1, -1), 0.7, colors.black),
                ("VALIGN", (0, 0), (-1, -1), "TOP"),
                ("LEFTPADDING", (0, 0), (-1, -1), 3),
                ("RIGHTPADDING", (0, 0), (-1, -1), 3),
                ("TOPPADDING", (0, 0), (-1, -1), 3),
                ("BOTTOMPADDING", (0, 0), (-1, -1), 3),
            ]
        )
    )
    return table


def _notes(certificate: WageTaxCertificate) -> list[str]:
    months = _month_names(line.payroll_run.period_label for line in certificate.lines)
    benefits = certificate.year_total("benefits_in_kind")
    notes = [f"Im Jahreswert enthaltene Lohnmonate: {months}."]
    if certificate.skipped_drafts:
        notes.append(
            f"Nicht enthalten, weil noch nicht gebucht: {_month_names(certificate.skipped_drafts)}."
        )
    if benefits:
        notes.append(f"In Zeile 3 enthaltene Sachbezüge: {format_amount(benefits)} EUR im Jahr.")
    if certificate.year_total("employee_social_security") or certificate.year_total(
        "employer_social_security"
    ):
        notes.append(
            "Zeilen 22 bis 27: Der Lohnlauf führt die Sozialversicherung nur in einer Summe. Die "
            "Aufteilung auf Renten-, Kranken-, Pflege- und Arbeitslosenversicherung bitte den "
            "Beitragsnachweisen entnehmen."
        )
    if certificate.employee.private_health_insurance:
        notes.append(
            "Private Krankenversicherung: steuerfreie Zuschüsse (Zeile 24) und die Beiträge des "
            "Arbeitnehmers bitte selbst ergänzen."
        )
    return [
        *notes,
        *certificate.notices,
        "OpenBuchhaltung führt nicht: Großbuchstaben und Zahl der „U“ (Zeile 2), Kirchensteuer "
        "des Ehegatten (7), Versorgungsbezüge (8, 9, 29–32), Arbeitslohn für mehrere Jahre (10), "
        "Lohnersatzleistungen (15), steuerfreien Arbeitslohn (16), Fahrtkosten und "
        "Reisekosten (17, 18, 20, 21) und Freibetrag DBA Türkei (34). Trifft etwas davon zu, "
        "bitte in Mein ELSTER ergänzen.",
        "Der Arbeitgeber übermittelt die Lohnsteuerbescheinigung bis Ende Februar des Folgejahres "
        "elektronisch (§ 41b EStG). Der Arbeitnehmer erhält danach den amtlichen Ausdruck mit "
        "Transferticket; dieses Dokument ersetzt ihn nicht.",
    ]


def _month_names(labels: Iterable[str]) -> str:
    return ", ".join(MONTHS[int(label[5:]) - 1] for label in labels)


def _total(lines: Iterable[PayrollRunLine], field: str) -> Decimal:
    return sum((Decimal(getattr(line, field)) for line in lines), Decimal("0.00"))
