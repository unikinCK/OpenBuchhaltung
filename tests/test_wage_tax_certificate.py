"""Lohnsteuerbescheinigung als PDF (alle Personen und Beträge sind erfunden)."""

from __future__ import annotations

import base64
from datetime import date
from decimal import Decimal
from io import BytesIO
from pathlib import Path

import pytest
from pypdf import PdfReader
from sqlalchemy import create_engine
from sqlalchemy.orm import Session
from test_payslip import _app, _company, _employee, _run

from app.services.payroll import PayrollError, update_payroll_employee
from app.services.wage_tax_certificate import (
    WageTaxCertificateNotFoundError,
    build_wage_tax_certificate_pdf,
    certificate_years,
    load_wage_tax_certificate,
)
from domain.models import Base, PayrollRun


@pytest.fixture()
def session():
    engine = create_engine("sqlite+pysqlite:///:memory:")
    Base.metadata.create_all(engine)
    with Session(engine) as db:
        yield db


def _text(pdf_bytes: bytes) -> str:
    pages = PdfReader(BytesIO(pdf_bytes)).pages
    assert len(pages) == 1
    return " ".join(pages[0].extract_text().split())


def _load(session: Session, employee, period: str):
    return load_wage_tax_certificate(session=session, employee=employee, period=period, config={})


def test_year_counts_only_booked_months_of_that_year(session: Session) -> None:
    company = _company(session)
    company.tax_office_number = "2650"
    employee = _employee(session, company, employment_start=date(2025, 12, 1))
    for period in ("2025-12", "2026-01", "2026-02"):
        _run(session, company, period)
    _run(session, company, "2026-03", post=False)

    certificate = _load(session, employee, "2026")
    assert certificate.year_total("gross_pay") == Decimal("8000.00")
    assert certificate.year_total("wage_tax") == Decimal("1600.00")
    assert certificate.skipped_drafts == ["2026-03"]
    assert not certificate.is_draft
    assert certificate.file_name == "Lohnsteuerbescheinigung_2026_P-001.pdf"
    assert certificate_years(session=session, employee_id=employee.id) == [2026, 2025]

    pdf = build_wage_tax_certificate_pdf(certificate)
    assert pdf == build_wage_tax_certificate_pdf(certificate)
    text = _text(pdf)
    for expected in (
        "Lohnsteuerbescheinigung 2026 für Ada Muster & Söhne",
        "Nicht an das Finanzamt übermittelt",
        "Jahr 2026 (EUR)",
        "1 Bescheinigungszeitraum 01.01.2026 – 31.12.2026",
        "3 Bruttoarbeitslohn einschließlich Sachbezüge 8.000,00",
        "4 Einbehaltene Lohnsteuer 1.600,00",
        # Nicht einbehalten: Strich statt 0,00.
        "5 Einbehaltener Solidaritätszuschlag –",
        "6 Einbehaltene Kirchensteuer des Arbeitnehmers 80,00",
        "Arbeitnehmeranteil gesamt 1.640,00",
        "Steuerklasse I",
        "Kirchensteuermerkmal ev",
        "01234567890",
        "2650",
        "Steuernummer fehlt",
        "enthaltene Lohnmonate: Januar, Februar.",
        "Nicht enthalten, weil noch nicht gebucht: März.",
    ):
        assert expected in text, expected
    assert "ENTWURF" not in text


def test_month_shows_month_and_year_to_date(session: Session) -> None:
    company = _company(session)
    employee = _employee(
        session, company, employment_start=date(2026, 1, 15), employment_end=date(2026, 3, 20)
    )
    _run(session, company, "2026-01")
    draft = _run(session, company, "2026-02", post=False)
    certificate = _load(session, employee, "2026-02")
    assert certificate.is_draft
    assert certificate.month_total("gross_pay") == Decimal("4000.00")
    assert certificate.year_total("gross_pay") == Decimal("8000.00")
    assert (certificate.date_from, certificate.date_to) == (date(2026, 1, 15), date(2026, 2, 28))
    assert certificate.file_name.endswith("2026-02_P-001_Entwurf.pdf")
    text = _text(build_wage_tax_certificate_pdf(certificate))
    assert "ENTWURF" in text
    assert "Sachbezüge 4.000,00 8.000,00" in text

    session.delete(session.get(PayrollRun, draft.id))
    session.commit()
    assert _load(session, employee, "2026").date_to == date(2026, 3, 20)


def test_features_come_from_the_last_month(session: Session) -> None:
    company = _company(session)
    employee = _employee(session, company)
    _run(session, company, "2026-01")
    update_payroll_employee(
        session=session, employee_id=employee.id, changes={"tax_class": 3}, changed_by="pytest"
    )
    _run(session, company, "2026-02")
    update_payroll_employee(
        session=session, employee_id=employee.id, changes={"tax_class": 5}, changed_by="pytest"
    )
    text = _text(build_wage_tax_certificate_pdf(_load(session, employee, "2026")))
    assert "Steuerklasse III" in text
    assert "Steuerklasse I " in _text(
        build_wage_tax_certificate_pdf(_load(session, employee, "2026-01"))
    )


def test_missing_runs_and_invalid_periods_are_rejected(session: Session) -> None:
    company = _company(session)
    employee = _employee(session, company)
    _run(session, company, "2026-01", post=False)
    # Ein Jahr ohne gebuchten Lohn wird nicht bescheinigt.
    for period in ("2026", "2026-02", "2025"):
        with pytest.raises(WageTaxCertificateNotFoundError):
            _load(session, employee, period)
    for period in ("26", "2026-13", "2026-1", "2026-01-01", "x"):
        with pytest.raises(PayrollError, match="JJJJ"):
            _load(session, employee, period)
    assert certificate_years(session=session, employee_id=employee.id) == []


def test_api_download_content_and_link(tmp_path: Path) -> None:
    app, _, _, employee_id = _app(tmp_path)
    client = app.test_client()
    base = f"/api/v1/payroll/employees/{employee_id}/wage-tax-certificates"
    response = client.get(f"{base}/2026")
    assert response.status_code == 200 and response.mimetype == "application/pdf"

    content = client.get(f"{base}/2026/content").get_json()
    assert base64.b64decode(content["content_base64"]) == response.data
    assert content["months"] == ["2026-01"]
    assert content["transmitted"] is False and content["is_draft"] is False
    assert client.get(content["download_path"]).data == response.data
    link_only = client.get(f"{base}/2026-01/content", query_string={"download_link": "1"})
    assert "content_base64" not in link_only.get_json()
    assert client.get(link_only.get_json()["download_path"]).status_code == 200

    assert client.get(f"{base}/2025").status_code == 404
    assert client.get(f"{base}/2026-13/content").status_code == 422
    missing = "/api/v1/payroll/employees/999/wage-tax-certificates/2026"
    assert client.get(missing).status_code == 404


def test_ui_links_download_and_foreign_tenant(tmp_path: Path) -> None:
    app, company_id, _, employee_id = _app(tmp_path)
    client = app.test_client()
    client.post("/auth/login", data={"username": "admin", "password": "admin123"})
    path = f"/lohn/mitarbeiter/{employee_id}/lohnsteuerbescheinigung"
    assert f"{path}/2026-01" in client.get(
        "/lohn", query_string={"company_id": company_id}
    ).get_data(as_text=True)
    assert f'{path}/2026"' in client.get(f"/lohn/mitarbeiter/{employee_id}").get_data(as_text=True)
    assert client.get(f"{path}/2026").mimetype == "application/pdf"
    assert client.get(f"{path}/2025").status_code == 404

    foreign = app.test_client()
    foreign.post("/auth/login", data={"username": "fremd", "password": "fremd123"})
    assert foreign.get(f"{path}/2026").status_code == 404
