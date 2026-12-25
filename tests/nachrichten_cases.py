"""Erfundene Nachrichten ans Finanzamt, je Art eine vollständige (Tests und ERiC-Prüfung)."""

from __future__ import annotations

import io
from datetime import date, timedelta
from pathlib import Path

from sqlalchemy.orm import Session

from app.services.documents import document_file_metadata
from domain.models import Company, Document, Tenant

TODAY = date.today()
TEXT = (
    "Dies ist eine Testnachricht einer Buchhaltungssoftware mit erfundenen Angaben.\n"
    "Bitte nicht bearbeiten."
)

CASES: dict[str, dict] = {
    "sonstige_nachricht": {"subject": "Test einer Software, bitte ignorieren", "text": TEXT},
    "belegnachreichung": {
        "tax_types": ["0610", "1840"],
        "year": TODAY.year - 1,
        "text": TEXT,
    },
    "fristverlaengerung": {
        "tax_types": ["0610", "1840", "0200"],
        "year": TODAY.year - 1,
        "requested_until": (TODAY + timedelta(days=60)).isoformat(),
        "processing": "personell",
        "text": TEXT,
    },
    "anpassung_vz": {
        "items": [
            {"tax_type": "0610", "quarter": "Q2", "year": TODAY.year},
            {"tax_type": "1841", "year": TODAY.year},
        ],
        "text": TEXT,
    },
    "stundung": {
        "taxes": [
            {
                "tax_type": "2900000",
                "year": TODAY.year,
                "period": "05",
                "due_date": (TODAY + timedelta(days=10)).isoformat(),
                "amount": "1200.50",
            },
            {"tax_type": "2550000", "year": TODAY.year, "period": "42", "amount": "55"},
        ],
        "refunds": [
            {"tax_type": "2500000", "year": TODAY.year - 1, "period": "00", "amount": "2000"}
        ],
        "refund_reason": "1",
        "text": TEXT,
    },
    "einspruch": {
        "assessment_type": "44",
        "assessment_date": (TODAY - timedelta(days=10)).isoformat(),
        "year": TODAY.year - 2,
        "suspension": "partial",
        "subject": "Testfall einer Software",
        "text": TEXT,
    },
    "einspruch_ruecknahme": {
        "assessment_type": "44",
        "assessment_date": (TODAY - timedelta(days=10)).isoformat(),
        "year": TODAY.year - 2,
        "complete": True,
    },
}


def seed_company(session: Session) -> Company:
    tenant = Tenant(name="Nachrichten Mandant")
    company = Company(
        tenant=tenant,
        name="Muster GmbH",
        currency_code="EUR",
        street="Teststraße 1a",
        postal_code="12345",
        city="Teststadt",
        phone="030 / 1234-56",
        email="test@example.org",
        # Teststeuernummer aus dem ERiC-Entwicklerhandbuch, Kap. 6.5.1.
        tax_number="198/113/10010",
        tax_office_number="9198",
    )
    session.add_all([tenant, company])
    session.flush()
    return company


def pdf_bytes(pages: int = 1, *, password: str | None = None) -> bytes:
    from pypdf import PdfWriter

    writer = PdfWriter()
    for _ in range(pages):
        writer.add_blank_page(width=595, height=842)
    if password:
        writer.encrypt(password)
    buffer = io.BytesIO()
    writer.write(buffer)
    return buffer.getvalue()


def add_document(
    session: Session,
    company: Company,
    folder: Path,
    file_name: str = "Testbeleg.pdf",
    content: bytes | None = None,
    **values,
) -> Document:
    content = pdf_bytes() if content is None else content
    path = folder / f"{len(list(folder.iterdir()))}-{file_name}"
    path.write_bytes(content)
    metadata = document_file_metadata(content)
    document = Document(
        tenant_id=company.tenant_id,
        company_id=company.id,
        file_name=file_name,
        storage_key=str(path),
        file_sha256=metadata.file_sha256,
        file_size_bytes=metadata.file_size_bytes,
        **{"mime_type": "application/pdf", **values},
    )
    session.add(document)
    session.flush()
    return document
