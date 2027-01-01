"""Gehaltsabrechnung als PDF (alle Personen und Beträge sind erfunden)."""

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

from app import create_app
from app.auth import hash_password
from app.services.payroll import (
    PayrollEmployeeInput,
    PayrollError,
    PayrollRunInput,
    create_payroll_employee,
    create_payroll_run,
    post_payroll_run,
    update_payroll_employee,
)
from app.services.payslip import build_payslip_pdf, load_payslip, tax_features
from domain.models import Account, Base, Company, PayrollEmployee, PayrollRun, Tenant, User

ACCOUNTS = {
    "4120": "expense",
    "4130": "expense",
    "1740": "liability",
    "1741": "liability",
    "1742": "liability",
}


def _company(session: Session, tenant_name: str = "Muster Tenant") -> Company:
    tenant = Tenant(name=tenant_name)
    company = Company(
        tenant=tenant,
        name=f"{tenant_name} GmbH",
        currency_code="EUR",
        street="Musterweg 1",
        postal_code="12345",
        city="Musterstadt",
    )
    session.add_all([tenant, company])
    session.flush()
    session.add_all(
        Account(
            tenant_id=company.tenant_id,
            company_id=company.id,
            code=code,
            name=f"Konto {code}",
            account_type=account_type,
        )
        for code, account_type in ACCOUNTS.items()
    )
    session.commit()
    return company


def _employee(
    session: Session, company: Company, number: str = "P-001", **values: object
) -> PayrollEmployee:
    defaults: dict[str, object] = {
        "employee_number": number,
        "first_name": "Ada",
        "last_name": "Muster & Söhne",
        "employment_start": date(2025, 1, 1),
        "birth_date": date(1990, 1, 1),
        "tax_id": "01234567890",
        "tax_class": 1,
        "child_allowances": Decimal("0.5"),
        "federal_state": "NW",
        "church_denomination": "ev",
        "gross_monthly_salary": Decimal("4000.00"),
        "wage_tax_rate": Decimal("0.20"),
        "church_tax_rate": Decimal("0.01"),
        "employee_social_security_rate": Decimal("0.205"),
        "employer_social_security_rate": Decimal("0.21"),
    }
    return create_payroll_employee(
        session=session,
        payload=PayrollEmployeeInput(
            company_id=company.id,
            wage_expense_account_code="4120",
            employer_social_security_expense_account_code="4130",
            payroll_liability_account_code="1740",
            wage_tax_liability_account_code="1741",
            social_security_liability_account_code="1742",
            changed_by="pytest",
            **{**defaults, **values},
        ),
    )


def _run(session: Session, company: Company, period: str, *, post: bool = True) -> PayrollRun:
    run = create_payroll_run(
        session=session,
        payload=PayrollRunInput(
            company_id=company.id,
            period_label=period,
            payment_date=date.fromisoformat(f"{period}-28"),
            changed_by="pytest",
        ),
    )
    if post:
        run = post_payroll_run(session=session, payroll_run_id=run.id, changed_by="pytest")
    return run


def _text(pdf_bytes: bytes) -> str:
    return "\n".join(page.extract_text() for page in PdfReader(BytesIO(pdf_bytes)).pages)


@pytest.fixture()
def session():
    engine = create_engine("sqlite+pysqlite:///:memory:")
    Base.metadata.create_all(engine)
    with Session(engine) as db:
        yield db


def test_payslip_pdf_shows_month_deductions_and_year_totals(session: Session) -> None:
    company = _company(session)
    employee = _employee(session, company)
    _run(session, company, "2025-12")
    _run(session, company, "2026-01")
    run = _run(session, company, "2026-02")
    _run(session, company, "2026-03")

    payslip = load_payslip(session=session, run=run, employee_id=employee.id, config={})
    # Weder das Vorjahr noch der spätere Monat zählen mit.
    assert payslip.year_months == 2
    assert payslip.year_totals["gross_pay"] == Decimal("8000.00")
    assert payslip.year_totals["net_pay"] == Decimal("4680.00")
    assert payslip.file_name == "Gehaltsabrechnung_2026-02_P-001.pdf"

    pdf_bytes = build_payslip_pdf(payslip)
    assert pdf_bytes == build_payslip_pdf(payslip)
    assert len(PdfReader(BytesIO(pdf_bytes)).pages) == 1
    text = _text(pdf_bytes)
    for expected in (
        "Gehaltsabrechnung Februar 2026",
        "Muster Tenant GmbH",
        "Musterweg 1",
        "Ada Muster & Söhne",
        "01234567890",
        "28.02.2026",
        "4.000,00",
        "-800,00",
        "-40,00",
        "Arbeitnehmeranteil (20,5 %)",
        "-820,00",
        "-1.660,00",
        "Auszahlungsbetrag",
        "2.340,00",
        "4.680,00",
        "840,00",
        "2 Lohnmonate bis einschließlich Februar 2026",
    ):
        assert expected in text, expected
    assert "ENTWURF" not in text


def test_draft_is_marked_and_other_drafts_do_not_count(session: Session) -> None:
    company = _company(session)
    employee = _employee(session, company)
    _run(session, company, "2026-01", post=False)
    run = _run(session, company, "2026-02", post=False)

    payslip = load_payslip(session=session, run=run, employee_id=employee.id, config={})
    assert payslip.is_draft and payslip.year_months == 1
    assert payslip.year_totals["gross_pay"] == Decimal("4000.00")
    assert payslip.file_name.endswith("_Entwurf.pdf")
    text = _text(build_payslip_pdf(payslip))
    assert "ENTWURF" in text and "und dieser Entwurf" in text


def test_later_master_data_changes_do_not_alter_tax_features(session: Session) -> None:
    company = _company(session)
    employee = _employee(session, company, monthly_tax_allowance=Decimal("150.00"))
    run = _run(session, company, "2026-01")
    before = tax_features(run.lines[0])
    assert before == {
        "Steuerklasse": "I",
        "Kinderfreibeträge": "0,5",
        "Kirchensteuermerkmal": "ev",
        "Steuerfreibetrag (Monat)": "150,00 EUR",
    }

    update_payroll_employee(
        session=session,
        employee_id=employee.id,
        changes={
            "tax_class": 3,
            "child_allowances": Decimal("2.0"),
            "church_denomination": None,
            "monthly_tax_allowance": Decimal("0.00"),
            "gross_monthly_salary": Decimal("6000.00"),
        },
        changed_by="pytest",
    )
    payslip = load_payslip(session=session, run=run, employee_id=employee.id, config={})
    assert tax_features(payslip.line) == before
    assert "4.000,00" in _text(build_payslip_pdf(payslip))


def test_tax_features_of_older_runs_come_from_pap_inputs(session: Session) -> None:
    company = _company(session)
    _employee(
        session,
        company,
        tax_class=4,
        tax_calculation="pap",
        tax_factor=Decimal("0.912"),
        monthly_tax_addition=Decimal("80.50"),
    )
    line = _run(session, company, "2026-01").lines[0]
    stored = tax_features(line)
    line.calculation = {k: v for k, v in line.calculation.items() if k != "tax_features"}
    session.commit()
    session.refresh(line)
    assert tax_features(line) == stored
    assert stored["Steuerklasse"] == "IV, Faktor 0,912"
    assert stored["Hinzurechnung (Monat)"] == "80,50 EUR"

    # Nach Raten gerechnet und nichts festgehalten: weglassen statt heutige Werte zeigen.
    line.calculation = {"tax": {"mode": "manual_rates"}}
    assert tax_features(line) == {"Kirchensteuermerkmal": "ev"}


def test_transition_notice_is_printed(session: Session) -> None:
    company = _company(session)
    employee = _employee(session, company, tax_calculation="pap", church_denomination=None)
    run = _run(session, company, "2027-01")
    payslip = load_payslip(session=session, run=run, employee_id=employee.id, config={})
    assert payslip.notices
    assert "Übergangsregelung 2027" in _text(build_payslip_pdf(payslip)).replace("\n", " ")


def test_employee_without_line_is_rejected(session: Session) -> None:
    company = _company(session)
    _employee(session, company)
    run = _run(session, company, "2026-01")
    later = _employee(session, company, "P-002", employment_start=date(2026, 2, 1))
    with pytest.raises(PayrollError, match="gehört nicht"):
        load_payslip(session=session, run=run, employee_id=later.id, config={})


def _app(tmp_path: Path):
    app = create_app(
        {
            "TESTING": True,
            "DATABASE_URL": f"sqlite+pysqlite:///{tmp_path / 'payslip.db'}",
        }
    )
    with app.extensions["db_session_factory"]() as db:
        company = _company(db)
        employee = _employee(db, company)
        run = _run(db, company, "2026-01")
        other = _company(db, "Fremd Tenant")
        db.add_all(
            [
                User(username="admin", password_hash=hash_password("admin123"), role="Admin"),
                User(
                    username="fremd",
                    password_hash=hash_password("fremd123"),
                    role="Buchhalter",
                    tenant_id=other.tenant_id,
                ),
            ]
        )
        db.commit()
        return app, company.id, run.id, employee.id


def test_api_download_content_and_link(tmp_path: Path) -> None:
    app, _, run_id, employee_id = _app(tmp_path)
    client = app.test_client()
    path = f"/api/v1/payroll/runs/{run_id}/employees/{employee_id}/payslip"

    response = client.get(path)
    assert response.status_code == 200
    assert response.mimetype == "application/pdf"
    assert "Gehaltsabrechnung_2026-01_P-001.pdf" in response.headers["Content-Disposition"]
    assert "2.340,00" in _text(response.data)

    content = client.get(f"{path}/content").get_json()
    assert base64.b64decode(content["content_base64"]) == response.data
    assert content["run_status"] == "posted"
    assert client.get(content["download_path"]).data == response.data

    link_only = client.get(f"{path}/content", query_string={"download_link": "1"}).get_json()
    assert "content_base64" not in link_only and link_only["download_url"]

    assert client.get("/api/v1/payroll/runs/999/employees/1/payslip").status_code == 404
    missing = f"/api/v1/payroll/runs/{run_id}/employees/999/payslip"
    assert client.get(missing).status_code == 404
    assert client.get(f"{missing}/content").status_code == 404


def test_ui_link_download_and_foreign_tenant(tmp_path: Path) -> None:
    app, company_id, run_id, employee_id = _app(tmp_path)
    path = f"/lohn/laeufe/{run_id}/mitarbeiter/{employee_id}/abrechnung"

    client = app.test_client()
    client.post("/auth/login", data={"username": "admin", "password": "admin123"})
    page = client.get("/lohn", query_string={"company_id": company_id}).get_data(as_text=True)
    assert path in page
    response = client.get(path)
    assert response.status_code == 200 and response.mimetype == "application/pdf"
    assert client.get(f"/lohn/laeufe/{run_id}/mitarbeiter/999/abrechnung").status_code == 404
    assert client.get("/lohn/laeufe/999/mitarbeiter/1/abrechnung").status_code == 404

    foreign = app.test_client()
    foreign.post("/auth/login", data={"username": "fremd", "password": "fremd123"})
    assert foreign.get("/lohn").status_code == 200
    denied = foreign.get(path)
    assert denied.status_code in {302, 403, 404}
    assert denied.mimetype != "application/pdf"
