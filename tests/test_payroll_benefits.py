"""Sachbezüge in Lohnlauf, Buchung und Gehaltsabrechnung (alle Angaben sind erfunden)."""

from __future__ import annotations

from datetime import date
from decimal import Decimal
from io import BytesIO
from pathlib import Path

import pytest
from pypdf import PdfReader
from sqlalchemy import create_engine, select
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
from app.services.payroll_benefit_values import BenefitValueError, company_car_value
from app.services.payroll_benefits import (
    create_payroll_benefit,
    delete_payroll_benefit,
    list_payroll_benefits,
    update_payroll_benefit,
)
from app.services.payslip import build_payslip_pdf, load_payslip
from domain.models import (
    Account,
    AuditLog,
    Base,
    Company,
    JournalEntry,
    PayrollBenefit,
    PayrollEmployee,
    PayrollRun,
    TaxCode,
    Tenant,
    User,
)

ACCOUNTS = {
    "4120": ("Gehälter", "expense"),
    "4130": ("Sozialabgaben", "expense"),
    "4152": ("Sachzuwendungen und Dienstleistungen an Arbeitnehmer", "expense"),
    "1740": ("Lohn und Gehalt", "liability"),
    "1741": ("Lohnsteuer", "liability"),
    "1742": ("Soziale Sicherheit", "liability"),
    "1776": ("Umsatzsteuer 19 %", "liability"),
    "8611": ("Verrechnete sonstige Sachbezüge aus Fahrzeug-Gestellung 19 % USt", "revenue"),
    "8614": ("Verrechnete sonstige Sachbezüge ohne Umsatzsteuer", "revenue"),
}
# Listenpreis 45.680 €, angeschafft 2025-08: ein Viertel, abgerundet 11.400 €.
ELECTRIC_CAR = {
    "kind": "company_car",
    "description": "Muster E1",
    "valid_from": date(2026, 2, 15),
    "list_price": Decimal("45680"),
    "drive_type": "electric",
    "acquisition_date": date(2025, 8, 1),
    "commute_km": 10,
}


def _company(session: Session, tenant_name: str = "Muster Tenant") -> Company:
    tenant = Tenant(name=tenant_name)
    company = Company(tenant=tenant, name=f"{tenant_name} GmbH", currency_code="EUR")
    session.add_all([tenant, company])
    session.flush()
    scope = {"tenant_id": company.tenant_id, "company_id": company.id}
    session.add_all(
        Account(code=code, name=name, account_type=account_type, **scope)
        for code, (name, account_type) in ACCOUNTS.items()
    )
    session.flush()
    session.add(
        TaxCode(
            code="USt19",
            rate=Decimal("19.00"),
            kind="output",
            vat_account_id=_account(session, company, "1776").id,
            **scope,
        )
    )
    session.commit()
    return company


def _account(session: Session, company: Company, code: str) -> Account:
    return session.scalars(
        select(Account).where(Account.company_id == company.id, Account.code == code)
    ).one()


def _tax_code(session: Session, company: Company) -> TaxCode:
    return session.scalars(select(TaxCode).where(TaxCode.company_id == company.id)).one()


def _employee(session: Session, company: Company, **values: object) -> PayrollEmployee:
    defaults: dict[str, object] = {
        "employee_number": "P-001",
        "first_name": "Ada",
        "last_name": "Muster",
        "employment_start": date(2025, 1, 1),
        "birth_date": date(1990, 1, 1),
        "federal_state": "NW",
        "tax_class": 1,
        "gross_monthly_salary": Decimal("4000.00"),
        "wage_tax_rate": Decimal("0.20"),
        "employee_social_security_rate": Decimal("0.20"),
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


def _benefit(session: Session, employee: PayrollEmployee, **values: object) -> PayrollBenefit:
    defaults = {"kind": "other", "description": "Muster", "valid_from": date(2026, 1, 1)}
    return create_payroll_benefit(
        session=session,
        employee_id=employee.id,
        values={**defaults, **values},
        changed_by="pytest",
    )


def _run(session: Session, company: Company, period: str, *, post: bool = False) -> PayrollRun:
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


def _booked(session: Session, run: PayrollRun) -> dict[str, Decimal]:
    """Saldo je Konto der Lohnbuchung, Soll positiv."""
    entry = session.get(JournalEntry, run.journal_entry_id)
    totals: dict[str, Decimal] = {}
    for line in entry.lines:
        amount = line.debit_amount - line.credit_amount
        totals[line.account.code] = totals.get(line.account.code, Decimal("0")) + amount
    assert sum(totals.values()) == 0
    return totals


@pytest.fixture()
def session():
    engine = create_engine("sqlite+pysqlite:///:memory:")
    Base.metadata.create_all(engine)
    with Session(engine) as db:
        yield db


@pytest.mark.parametrize(
    ("list_price", "drive_type", "acquired", "km", "expected"),
    [
        # Verbrenner: 1 % und 0,03 % je km vom abgerundeten Listenpreis.
        ("30099.99", "combustion", None, 0, "300.00"),
        ("30000", "combustion", None, 10, "390.00"),
        # BMF-Beispiel: erst vierteln, dann abrunden (35.326 / 4 = 8.831,50 → 8.800).
        ("35326", "electric", date(2020, 1, 1), 0, "88.00"),
        # Obergrenze für das Viertel je nach Anschaffung, darüber die Hälfte.
        ("60000", "electric", date(2023, 12, 31), 0, "150.00"),
        ("60001", "electric", date(2023, 12, 31), 0, "300.00"),
        ("70000", "electric", date(2024, 1, 1), 0, "175.00"),
        ("70001", "electric", date(2025, 6, 30), 0, "350.00"),
        ("100000", "electric", date(2025, 7, 1), 0, "250.00"),
        ("100001", "electric", date(2025, 7, 1), 0, "500.00"),
        ("40000", "hybrid", date(2025, 7, 1), 0, "200.00"),
        # Nach 2030 angeschafft: keine Ermäßigung mehr.
        ("40000", "electric", date(2031, 1, 1), 0, "400.00"),
    ],
)
def test_company_car_value(
    list_price: str, drive_type: str, acquired: date | None, km: int, expected: str
) -> None:
    result = company_car_value(
        list_price=Decimal(list_price),
        drive_type=drive_type,
        acquisition_date=acquired,
        commute_km=km,
    )
    assert result.value == Decimal(expected)


@pytest.mark.parametrize("acquired", [None, date(2018, 12, 31)])
def test_reduced_car_needs_supported_acquisition_date(acquired: date | None) -> None:
    with pytest.raises(BenefitValueError, match="Anschaffung"):
        company_car_value(
            list_price=Decimal("40000"),
            drive_type="electric",
            acquisition_date=acquired,
            commute_km=0,
        )


def test_electric_car_with_vat_in_run_booking_and_payslip(session: Session) -> None:
    company = _company(session)
    employee = _employee(session, company)
    _benefit(
        session, employee, **ELECTRIC_CAR, tax_code_id=_tax_code(session, company).id
    )
    assert _run(session, company, "2026-01", post=True).lines[0].benefits_in_kind == 0

    # Ab dem 15. überlassen: Der Monatswert zählt trotzdem voll. 114,00 + 34,20.
    run = _run(session, company, "2026-02", post=True)
    line = run.lines[0]
    assert line.benefits_in_kind == Decimal("148.20")
    assert line.gross_pay == Decimal("4148.20")
    assert line.wage_tax == Decimal("829.64")
    assert line.employee_social_security == Decimal("829.64")
    assert line.net_pay == Decimal("2340.72")

    # Umsatzsteuer vom vollen Listenpreis: 592,80 brutto = 498,15 netto + 94,65 Steuer.
    assert _booked(session, run) == {
        "4120": Decimal("4000.00"),
        "4130": Decimal("871.12"),
        "4152": Decimal("148.20"),
        "1740": Decimal("-2340.72"),
        "1741": Decimal("-829.64"),
        "1742": Decimal("-1700.76"),
        "8611": Decimal("-498.15"),
        "1776": Decimal("-94.65"),
        "8614": Decimal("444.60"),
    }

    payslip = load_payslip(session=session, run=run, employee_id=employee.id, config={})
    pdf = build_payslip_pdf(payslip)
    assert len(PdfReader(BytesIO(pdf)).pages) == 1
    text = " ".join(PdfReader(BytesIO(pdf)).pages[0].extract_text().split())
    for expected in (
        "Gehalt 4.000,00 8.000,00",
        "Sachbezüge (geldwerter Vorteil) 148,20 148,20",
        "Gesamtbrutto 4.148,20 8.148,20",
        "Nettogehalt 2.488,92",
        "Auszahlungsbetrag 2.340,72",
        "1 % von 11.400 EUR (ein Viertel von 45.680,00 EUR Listenpreis) = 114,00 EUR",
        "0,03 % × 10 km = 34,20 EUR",
    ):
        assert expected in text, expected


def test_two_benefits_without_vat_and_later_changes(session: Session) -> None:
    company = _company(session)
    employee = _employee(session, company)
    benefit = _benefit(session, employee, monthly_value=Decimal("120.00"))
    _benefit(session, employee, description="Zweiter", monthly_value=Decimal("30.00"))
    run = _run(session, company, "2026-01")

    # Der Entwurf behält seine Werte, auch wenn der Sachbezug danach geändert oder gelöscht wird.
    update_payroll_benefit(
        session=session, benefit_id=benefit.id, changes={"monthly_value": Decimal("500")}
    )
    delete_payroll_benefit(session=session, benefit_id=benefit.id)
    run = post_payroll_run(session=session, payroll_run_id=run.id, changed_by="pytest")
    booked = _booked(session, run)
    assert booked["4152"] == Decimal("150.00")
    assert booked["8614"] == Decimal("-150.00")
    assert "8611" not in booked

    actions = session.scalars(
        select(AuditLog.action)
        .where(AuditLog.entity_type == "payroll_benefit", AuditLog.entity_id == str(benefit.id))
        .order_by(AuditLog.id)
    ).all()
    assert actions == ["created", "updated", "deleted"]


def test_goods_limit_counts_all_goods_of_the_month(session: Session) -> None:
    company = _company(session)
    employee = _employee(session, company)
    _benefit(session, employee, kind="goods", monthly_value=Decimal("30.00"))
    _benefit(session, employee, kind="goods", monthly_value=Decimal("20.00"))
    _benefit(
        session,
        employee,
        kind="goods",
        monthly_value=Decimal("0.01"),
        valid_from=date(2026, 2, 1),
        valid_to=date(2026, 2, 28),
    )
    exempt = _run(session, company, "2026-01", post=True)
    assert exempt.lines[0].benefits_in_kind == 0
    assert exempt.lines[0].net_pay == Decimal("2400.00")
    assert "4152" not in _booked(session, exempt)
    payslip = load_payslip(session=session, run=exempt, employee_id=employee.id, config={})
    assert "steuerfrei nach" in PdfReader(BytesIO(build_payslip_pdf(payslip))).pages[
        0
    ].extract_text().replace("\n", " ")

    # Ein Cent mehr: Dann ist alles steuerpflichtig, nicht nur der Mehrbetrag.
    assert _run(session, company, "2026-02").lines[0].benefits_in_kind == Decimal("50.01")
    assert _run(session, company, "2026-03").lines[0].benefits_in_kind == 0


def test_benefit_enters_official_wage_tax_calculation(session: Session) -> None:
    company = _company(session)
    with_benefit = _employee(session, company, tax_calculation="pap")
    _benefit(session, with_benefit, monthly_value=Decimal("500.00"))
    _employee(
        session,
        company,
        employee_number="P-002",
        tax_calculation="pap",
        gross_monthly_salary=Decimal("4500.00"),
    )
    run = _run(session, company, "2026-01")
    lines = {line.employee.employee_number: line for line in run.lines}
    assert lines["P-001"].gross_pay == lines["P-002"].gross_pay
    assert lines["P-001"].wage_tax == lines["P-002"].wage_tax > 0
    assert lines["P-001"].net_pay == lines["P-002"].net_pay - 500


def test_benefit_without_enough_salary_is_rejected(session: Session) -> None:
    company = _company(session)
    employee = _employee(session, company)
    update_payroll_employee(
        session=session,
        employee_id=employee.id,
        changes={"gross_monthly_salary": Decimal("0")},
    )
    with pytest.raises(PayrollError, match="Keine aktiven"):
        _run(session, company, "2026-01")
    _benefit(session, employee, monthly_value=Decimal("300.00"))
    with pytest.raises(PayrollError, match="reicht nicht"):
        _run(session, company, "2026-01")


def test_validation_of_benefits(session: Session) -> None:
    company = _company(session)
    employee = _employee(session, company)
    foreign = _company(session, "Fremd Tenant")
    for values, message in (
        ({"kind": "unbekannt"}, "Art muss"),
        ({"monthly_value": Decimal("0")}, "Monatswert"),
        ({"description": " ", "monthly_value": Decimal("10")}, "Bezeichnung"),
        ({"monthly_value": Decimal("10"), "valid_to": date(2025, 12, 31)}, "Gültig bis"),
        ({**ELECTRIC_CAR, "acquisition_date": None}, "Anschaffungsdatum"),
        ({**ELECTRIC_CAR, "drive_type": None}, "Antrieb"),
        ({**ELECTRIC_CAR, "list_price": None}, "Bruttolistenpreis"),
        (
            {
                "monthly_value": Decimal("10"),
                "offset_account_id": _account(session, foreign, "8614").id,
            },
            "nicht gefunden",
        ),
        (
            {"monthly_value": Decimal("10"), "tax_code_id": _tax_code(session, foreign).id},
            "Steuercode nicht gefunden",
        ),
        (
            {
                "monthly_value": Decimal("10"),
                "expense_account_id": _account(session, company, "1740").id,
            },
            "Aufwandskonto",
        ),
    ):
        with pytest.raises(PayrollError, match=message):
            _benefit(session, employee, **values)
        session.rollback()
    assert list_payroll_benefits(session=session, employee_id=employee.id) == []

    _account(session, company, "8614").is_active = False
    session.commit()
    with pytest.raises(PayrollError, match="8614"):
        _benefit(session, employee, monthly_value=Decimal("10"))


def test_changing_the_kind_drops_fields_of_the_old_kind(session: Session) -> None:
    company = _company(session)
    employee = _employee(session, company)
    benefit = _benefit(
        session, employee, **ELECTRIC_CAR, tax_code_id=_tax_code(session, company).id
    )
    assert benefit.taxed_offset_account.code == "8611"
    update_payroll_benefit(
        session=session,
        benefit_id=benefit.id,
        changes={"kind": "other", "monthly_value": Decimal("80"), "tax_code_id": None},
    )
    assert benefit.list_price is None and benefit.drive_type is None
    assert benefit.commute_km == 0 and benefit.taxed_offset_account_id is None


def _app(tmp_path: Path):
    app = create_app(
        {"TESTING": True, "DATABASE_URL": f"sqlite+pysqlite:///{tmp_path / 'benefits.db'}"}
    )
    with app.extensions["db_session_factory"]() as db:
        company = _company(db)
        employee = _employee(db, company)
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
                User(
                    username="pruefer",
                    password_hash=hash_password("pruefer123"),
                    role="Pruefer",
                    tenant_id=company.tenant_id,
                ),
            ]
        )
        db.commit()
        return app, company.id, employee.id


def test_api_lifecycle(tmp_path: Path) -> None:
    app, company_id, employee_id = _app(tmp_path)
    client = app.test_client()
    path = f"/api/v1/payroll/employees/{employee_id}/benefits"

    created = client.post(
        path,
        json={
            "employee_id": employee_id,
            "kind": "company_car",
            "description": "Muster V1",
            "valid_from": "2026-01-01",
            "list_price": "30000",
            "drive_type": "combustion",
            "commute_km": 10,
        },
    )
    assert created.status_code == 201, created.get_json()
    benefit = created.get_json()
    assert benefit["taxable_monthly_value"] == "390.00"
    assert benefit["expense_account_id"] and benefit["offset_account_id"]
    assert client.get(path).get_json()["benefits"] == [benefit]

    run = client.post(
        "/api/v1/payroll/runs",
        json={"company_id": company_id, "period_label": "2026-01", "payment_date": "2026-01-28"},
    ).get_json()
    assert run["lines"][0]["benefits_in_kind"] == "390.00"
    assert run["lines"][0]["gross_pay"] == "4390.00"

    item = f"/api/v1/payroll/benefits/{benefit['id']}"
    changed = client.patch(item, json={"valid_to": "2026-06-30"})
    assert changed.get_json()["valid_to"] == "2026-06-30"
    assert client.patch(item, json={"valid_to": ""}).get_json()["valid_to"] is None
    for payload in ({}, {"unbekannt": 1}, {"valid_to": "gestern"}, {"list_price": "viel"}):
        assert client.patch(item, json=payload).status_code == 422
    assert client.post(f"{item}/delete").get_json() == {"deleted": True, "id": benefit["id"]}
    assert client.delete(item).status_code == 404
    assert client.get("/api/v1/payroll/employees/999/benefits").status_code == 404


def _login(app, username: str):
    client = app.test_client()
    client.post("/auth/login", data={"username": username, "password": f"{username}123"})
    return client


def test_ui_lifecycle_and_access(tmp_path: Path) -> None:
    app, _, employee_id = _app(tmp_path)
    client = _login(app, "admin")
    new = f"/lohn/mitarbeiter/{employee_id}/sachbezuege/neu"
    page = client.get(new).get_data(as_text=True)
    assert "Bruttolistenpreis" in page and "USt19" in page

    form = {
        "kind": "company_car",
        "description": "Muster V1",
        "valid_from": "2026-01-01",
        "list_price": "30.000,00",
        "drive_type": "combustion",
        "commute_km": "10",
    }
    with app.extensions["db_session_factory"]() as db:
        company = db.scalars(select(Company).where(Company.name.like("Muster%"))).one()
        form["expense_account_id"] = str(_account(db, company, "4152").id)
        form["offset_account_id"] = str(_account(db, company, "8614").id)
    # Abgelehnte Eingaben bleiben stehen.
    rejected = client.post(new, data={**form, "list_price": "abc"})
    assert rejected.status_code == 422 and "Muster V1" in rejected.get_data(as_text=True)
    rejected = client.post(new, data={**form, "list_price": ""})
    assert rejected.status_code == 422 and "Bruttolistenpreis muss" in rejected.get_data(
        as_text=True
    )

    saved = client.post(new, data=form, follow_redirects=True).get_data(as_text=True)
    assert "Muster V1" in saved and "390,00" in saved
    with app.extensions["db_session_factory"]() as db:
        benefit_id = db.scalars(select(PayrollBenefit.id)).one()
    path = f"/lohn/sachbezuege/{benefit_id}"
    assert "30000.00" in client.get(path).get_data(as_text=True)

    foreign = _login(app, "fremd")
    for url in (new, path):
        assert foreign.get(url).status_code == 404
        assert foreign.post(url, data=form).status_code == 404
    assert foreign.post(f"{path}/loeschen").status_code == 404
    auditor = _login(app, "pruefer")
    auditor.post(path, data={**form, "description": "Geändert"})
    auditor.post(f"{path}/loeschen")
    with app.extensions["db_session_factory"]() as db:
        assert db.scalars(select(PayrollBenefit.description)).all() == ["Muster V1"]

    client.post(path, data={**form, "description": "Muster V2"})
    removed = client.post(f"{path}/loeschen", follow_redirects=True).get_data(as_text=True)
    assert "Sachbezug „Muster V2“ wurde gelöscht." in removed
