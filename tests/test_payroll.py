from __future__ import annotations

import json
import zipfile
from dataclasses import replace
from datetime import date, datetime, timezone
from decimal import Decimal
from io import BytesIO
from pathlib import Path

import pytest
from sqlalchemy import create_engine, select
from sqlalchemy.orm import Session

from app import create_app
from app.auth import hash_password
from app.services.audit_export import build_audit_export_package
from app.services.payroll import (
    PayrollEmployeeInput,
    PayrollError,
    PayrollRunInput,
    create_payroll_employee,
    create_payroll_run,
    delete_payroll_run,
    post_payroll_run,
    update_payroll_run,
)
from app.services.payroll_pap import payroll_scope
from domain.models import (
    Account,
    AuditLog,
    Base,
    Company,
    ControllingUnit,
    JournalEntry,
    JournalEntryLine,
    PayrollRun,
    PayrollRunLine,
    Tenant,
    User,
)


def _accounts(session: Session, company: Company) -> dict[str, Account]:
    specs = {
        "4120": ("Loehne und Gehaelter", "expense"),
        "4130": ("Gesetzliche soziale Aufwendungen", "expense"),
        "1740": ("Verbindlichkeiten Lohn und Gehalt", "liability"),
        "1741": ("Verbindlichkeiten Lohnsteuer", "liability"),
        "1742": ("Verbindlichkeiten Sozialversicherung", "liability"),
    }
    accounts = {
        code: Account(
            tenant_id=company.tenant_id,
            company_id=company.id,
            code=code,
            name=name,
            account_type=account_type,
        )
        for code, (name, account_type) in specs.items()
    }
    session.add_all(accounts.values())
    session.flush()
    return accounts


def _seed(session: Session) -> tuple[Company, dict[str, Account]]:
    tenant = Tenant(name="Lohn Tenant")
    company = Company(tenant=tenant, name="Lohn GmbH", currency_code="EUR")
    session.add_all([tenant, company])
    session.flush()
    accounts = _accounts(session, company)
    session.commit()
    return company, accounts


def _employee_input(company: Company) -> PayrollEmployeeInput:
    return PayrollEmployeeInput(
        company_id=company.id,
        employee_number="P-001",
        first_name="Ada",
        last_name="Lovelace",
        employment_start=date(2026, 1, 1),
        birth_date=date(1990, 1, 1),
        tax_id="01234567890",
        tax_class=1,
        child_allowances=Decimal("0.0"),
        federal_state="NW",
        gross_monthly_salary=Decimal("4000.00"),
        wage_tax_rate=Decimal("0.20"),
        church_tax_rate=Decimal("0.01"),
        employee_social_security_rate=Decimal("0.20"),
        employer_social_security_rate=Decimal("0.20"),
        wage_expense_account_code="4120",
        employer_social_security_expense_account_code="4130",
        payroll_liability_account_code="1740",
        wage_tax_liability_account_code="1741",
        social_security_liability_account_code="1742",
        changed_by="pytest",
    )


def test_payroll_run_posts_balanced_journal_entry() -> None:
    engine = create_engine("sqlite+pysqlite:///:memory:")
    Base.metadata.create_all(engine)
    with Session(engine) as session:
        company, accounts = _seed(session)
        create_payroll_employee(session=session, payload=_employee_input(company))
        run = create_payroll_run(
            session=session,
            payload=PayrollRunInput(
                company_id=company.id,
                period_label="2026-05",
                payment_date=date(2026, 5, 31),
                changed_by="pytest",
            ),
        )

        assert run.gross_total == Decimal("4000.00")
        assert run.wage_tax_total == Decimal("800.00")
        assert run.church_tax_total == Decimal("40.00")
        assert run.employee_social_security_total == Decimal("800.00")
        assert run.employer_social_security_total == Decimal("800.00")
        assert run.net_total == Decimal("2360.00")
        assert run.lines[0].calculation["tax"]["mode"] == "manual_rates"

        posted = post_payroll_run(
            session=session, payroll_run_id=run.id, changed_by="pytest"
        )
        assert posted.status == "posted"
        assert posted.journal_entry_id is not None

        journal = session.get(JournalEntry, posted.journal_entry_id)
        assert journal is not None
        assert journal.source == "payroll"
        lines = session.execute(
            select(JournalEntryLine).where(
                JournalEntryLine.journal_entry_id == posted.journal_entry_id
            )
        ).scalars().all()
        debit = {line.account_id: line.debit_amount for line in lines if line.debit_amount}
        credit = {
            line.account_id: line.credit_amount for line in lines if line.credit_amount
        }
        assert debit == {
            accounts["4120"].id: Decimal("4000.00"),
            accounts["4130"].id: Decimal("800.00"),
        }
        assert credit == {
            accounts["1740"].id: Decimal("2360.00"),
            accounts["1741"].id: Decimal("840.00"),
            accounts["1742"].id: Decimal("1600.00"),
        }

        actions = session.execute(
            select(AuditLog.action).where(AuditLog.entity_type == "payroll_run")
        ).scalars().all()
        assert actions == ["created", "posted"]


def test_payroll_expenses_keep_employee_controlling_dimensions() -> None:
    engine = create_engine("sqlite+pysqlite:///:memory:")
    Base.metadata.create_all(engine)
    with Session(engine) as session:
        company, accounts = _seed(session)
        cost_center = ControllingUnit(
            tenant_id=company.tenant_id,
            company_id=company.id,
            unit_type="cost_center",
            code="K300",
            name="Entwicklung",
        )
        profit_center = ControllingUnit(
            tenant_id=company.tenant_id,
            company_id=company.id,
            unit_type="profit_center",
            code="P300",
            name="Software",
        )
        session.add_all([cost_center, profit_center])
        session.commit()
        employee_input = _employee_input(company)
        employee_input.cost_center_id = cost_center.id
        employee_input.profit_center_id = profit_center.id
        create_payroll_employee(session=session, payload=employee_input)
        run = create_payroll_run(
            session=session,
            payload=PayrollRunInput(
                company_id=company.id,
                period_label="2026-06",
                payment_date=date(2026, 6, 30),
                changed_by="pytest",
            ),
        )
        posted = post_payroll_run(
            session=session, payroll_run_id=run.id, changed_by="pytest"
        )
        lines = session.execute(
            select(JournalEntryLine).where(
                JournalEntryLine.journal_entry_id == posted.journal_entry_id
            )
        ).scalars().all()
        expense_ids = {accounts["4120"].id, accounts["4130"].id}
        expense_lines = [line for line in lines if line.account_id in expense_ids]
        liability_lines = [line for line in lines if line.account_id not in expense_ids]
        assert all(line.cost_center_id == cost_center.id for line in expense_lines)
        assert all(line.profit_center_id == profit_center.id for line in expense_lines)
        assert all(line.cost_center_id is None for line in liability_lines)
        assert all(line.profit_center_id is None for line in liability_lines)


def _create_test_app(tmp_path: Path):
    app = create_app(
        {
            "TESTING": True,
            "DATABASE_URL": f"sqlite+pysqlite:///{tmp_path / 'payroll.db'}",
        }
    )
    with app.extensions["db_session_factory"]() as session:
        company, accounts = _seed(session)
        session.add(
            User(
                username="admin",
                password_hash=hash_password("admin123"),
                role="Admin",
                tenant_id=None,
            )
        )
        session.commit()
        return app, company.id, {code: account.id for code, account in accounts.items()}


def test_payroll_api_create_employee_and_auto_post_run(tmp_path: Path) -> None:
    app, company_id, _ = _create_test_app(tmp_path)
    client = app.test_client()

    employee = client.post(
        "/api/v1/payroll/employees",
        json={
            "company_id": company_id,
            "employee_number": "P-001",
            "first_name": "Ada",
            "last_name": "Lovelace",
            "employment_start": "2026-01-01",
            "birth_date": "1990-01-01",
            "tax_id": "01234567890",
            "tax_class": 1,
            "child_allowances": "0.0",
            "federal_state": "NW",
            "gross_monthly_salary": "4000.00",
            "wage_tax_rate": "0.20",
            "church_tax_rate": "0.01",
            "employee_social_security_rate": "0.20",
            "employer_social_security_rate": "0.20",
            "wage_expense_account_code": "4120",
            "employer_social_security_expense_account_code": "4130",
            "payroll_liability_account_code": "1740",
            "wage_tax_liability_account_code": "1741",
            "social_security_liability_account_code": "1742",
        },
    )
    assert employee.status_code == 201
    assert employee.get_json()["tax_class"] == 1

    run_response = client.post(
        "/api/v1/payroll/runs",
        json={
            "company_id": company_id,
            "period_label": "2026-05",
            "payment_date": "2026-05-31",
            "auto_post": True,
        },
    )
    assert run_response.status_code == 201
    run = run_response.get_json()
    assert run["status"] == "posted"
    assert run["gross_total"] == "4000.00"
    assert run["net_total"] == "2360.00"
    assert run["journal_entry_id"] is not None

    listing = client.get("/api/v1/payroll/runs", query_string={"company_id": company_id})
    assert listing.status_code == 200
    assert listing.get_json()["runs"][0]["period_label"] == "2026-05"


def test_payroll_ui_and_audit_export_include_runs(tmp_path: Path) -> None:
    app, company_id, account_ids = _create_test_app(tmp_path)
    client = app.test_client()
    client.post("/auth/login", data={"username": "admin", "password": "admin123"})

    page = client.get("/lohn", query_string={"company_id": company_id})
    assert page.status_code == 200
    assert "Lohnbuchhaltung" in page.get_data(as_text=True)

    response = client.post(
        "/lohn/mitarbeiter",
        data={
            "company_id": str(company_id),
            "employee_number": "P-001",
            "first_name": "Ada",
            "last_name": "Lovelace",
            "employment_start": "2026-01-01",
            "birth_date": "1990-01-01",
            "tax_id": "01234567890",
            "tax_class": "1",
            "child_allowances": "0.0",
            "federal_state": "NW",
            "gross_monthly_salary": "4000.00",
            "wage_tax_rate": "0.20",
            "church_tax_rate": "0.01",
            "employee_social_security_rate": "0.20",
            "employer_social_security_rate": "0.20",
            "wage_expense_account_id": str(account_ids["4120"]),
            "employer_social_security_expense_account_id": str(account_ids["4130"]),
            "payroll_liability_account_id": str(account_ids["1740"]),
            "wage_tax_liability_account_id": str(account_ids["1741"]),
            "social_security_liability_account_id": str(account_ids["1742"]),
        },
    )
    assert response.status_code == 302

    run_response = client.post(
        "/lohn/laeufe",
        data={
            "company_id": str(company_id),
            "period_label": "2026-05",
            "payment_date": "2026-05-31",
        },
    )
    assert run_response.status_code == 302
    with app.extensions["db_session_factory"]() as session:
        payroll_run = session.execute(select(PayrollRun)).scalar_one()
        run_id = payroll_run.id

    post_response = client.post(f"/lohn/laeufe/{run_id}/buchen")
    assert post_response.status_code == 302

    with app.extensions["db_session_factory"]() as session:
        package = build_audit_export_package(
            session=session,
            company_id=company_id,
            generated_at=datetime(2026, 6, 1, tzinfo=timezone.utc),
            include_documents=False,
        )
    with zipfile.ZipFile(BytesIO(package.payload)) as archive:
        manifest = json.loads(archive.read("manifest.json"))
        assert manifest["table_counts"]["payroll_employees"] == 1
        assert manifest["table_counts"]["payroll_runs"] == 1
        assert manifest["table_counts"]["payroll_run_lines"] == 1


def test_payroll_run_uses_configured_pap_command(tmp_path: Path) -> None:
    command = tmp_path / "pap_runner.py"
    command.write_text(
        "#!/usr/bin/env python3\n"
        "import json, sys\n"
        "payload = json.loads(sys.stdin.read())\n"
        "assert payload['employee']['tax_class'] == 1\n"
        "print(json.dumps({\n"
        "  'wage_tax': '700.00',\n"
        "  'church_tax': '63.00',\n"
        "  'solidarity_surcharge': '0.00',\n"
        "  'version': 'PAP-2026-test',\n"
        "  'protocol': 'fake pap ok'\n"
        "}))\n",
        encoding="utf-8",
    )
    command.chmod(0o755)

    engine = create_engine("sqlite+pysqlite:///:memory:")
    Base.metadata.create_all(engine)
    with Session(engine) as session:
        company, _ = _seed(session)
        create_payroll_employee(session=session, payload=_employee_input(company))
        scope = payroll_scope({"PAYROLL_PAP_COMMAND": str(command)}, eric_available=False)
        assert scope["pap_available"] is True
        assert scope["covered"][0]["status"] == [
            {"level": "ok", "text": "Externer PAP eingerichtet, hat Vorrang"}
        ]

        run = create_payroll_run(
            session=session,
            payload=PayrollRunInput(
                company_id=company.id,
                period_label="2026-05",
                payment_date=date(2026, 5, 31),
                changed_by="pytest",
                config={"PAYROLL_PAP_COMMAND": str(command)},
            ),
        )

        assert run.wage_tax_total == Decimal("700.00")
        assert run.church_tax_total == Decimal("63.00")
        assert run.net_total == Decimal("2437.00")
        assert run.lines[0].calculation["tax"]["mode"] == "pap_command"
        assert run.lines[0].calculation["tax"]["version"] == "PAP-2026-test"


def test_payroll_expense_is_posted_at_month_end_of_period() -> None:
    engine = create_engine("sqlite+pysqlite:///:memory:")
    Base.metadata.create_all(engine)
    with Session(engine) as session:
        company, _ = _seed(session)
        create_payroll_employee(session=session, payload=_employee_input(company))
        run = create_payroll_run(
            session=session,
            payload=PayrollRunInput(
                company_id=company.id,
                period_label="2026-02",
                payment_date=date(2026, 3, 10),
                changed_by="pytest",
            ),
        )
        posted = post_payroll_run(session=session, payroll_run_id=run.id, changed_by="pytest")
        journal = session.get(JournalEntry, posted.journal_entry_id)
        # Lohnaufwand periodengerecht im Lohnmonat, nicht am Zahlungsdatum.
        assert journal.entry_date == date(2026, 2, 28)


def test_post_payroll_run_is_atomic(monkeypatch) -> None:
    from app.services import payroll as payroll_module

    engine = create_engine("sqlite+pysqlite:///:memory:")
    Base.metadata.create_all(engine)
    with Session(engine) as session:
        company, _ = _seed(session)
        create_payroll_employee(session=session, payload=_employee_input(company))
        run = create_payroll_run(
            session=session,
            payload=PayrollRunInput(
                company_id=company.id,
                period_label="2026-05",
                payment_date=date(2026, 5, 31),
                changed_by="pytest",
            ),
        )
        original_audit = payroll_module.log_audit_event

        def failing_audit(**kwargs):
            if kwargs.get("action") == "posted":
                raise RuntimeError("Audit-Log nicht erreichbar")
            return original_audit(**kwargs)

        monkeypatch.setattr(payroll_module, "log_audit_event", failing_audit)
        with pytest.raises(RuntimeError):
            post_payroll_run(session=session, payroll_run_id=run.id, changed_by="pytest")
        session.rollback()

        # Keine Waisenbuchung, Lauf weiterhin Entwurf.
        assert session.execute(select(JournalEntry.id)).first() is None
        assert session.get(PayrollRun, run.id).status == "draft"

        monkeypatch.undo()
        posted = post_payroll_run(session=session, payroll_run_id=run.id, changed_by="pytest")
        assert posted.status == "posted"
        assert len(session.execute(select(JournalEntry.id)).all()) == 1


def test_employee_without_salary_is_skipped_in_payroll_runs() -> None:
    engine = create_engine("sqlite+pysqlite:///:memory:")
    Base.metadata.create_all(engine)
    with Session(engine) as session:
        company, _ = _seed(session)
        unpaid_input = _employee_input(company)
        unpaid_input.employee_number = "GF-001"
        unpaid_input.gross_monthly_salary = Decimal("0")
        unpaid = create_payroll_employee(session=session, payload=unpaid_input)
        assert unpaid.gross_monthly_salary == Decimal("0.00")

        run_input = PayrollRunInput(
            company_id=company.id, period_label="2026-05", payment_date=date(2026, 5, 31)
        )
        with pytest.raises(PayrollError, match="mit Gehalt"):
            create_payroll_run(session=session, payload=run_input)
        run_input.employee_ids = [unpaid.id]
        with pytest.raises(PayrollError, match="mit Gehalt"):
            create_payroll_run(session=session, payload=run_input)

        paid = create_payroll_employee(session=session, payload=_employee_input(company))
        run_input.employee_ids = None
        run = create_payroll_run(session=session, payload=run_input)
        assert [line.employee_id for line in run.lines] == [paid.id]


@pytest.mark.parametrize("salary", [None, Decimal("-1")])
def test_employee_salary_missing_or_negative_is_rejected(salary: Decimal | None) -> None:
    engine = create_engine("sqlite+pysqlite:///:memory:")
    Base.metadata.create_all(engine)
    with Session(engine) as session:
        company, _ = _seed(session)
        payload = _employee_input(company)
        payload.gross_monthly_salary = salary
        with pytest.raises(PayrollError, match="Bruttogehalt"):
            create_payroll_employee(session=session, payload=payload)


def test_payroll_api_and_ui_distinguish_zero_from_missing_salary(tmp_path: Path) -> None:
    app, company_id, account_ids = _create_test_app(tmp_path)
    client = app.test_client()
    body = {
        "company_id": company_id,
        "employee_number": "GF-001",
        "first_name": "Ada",
        "last_name": "Lovelace",
        "employment_start": "2021-01-01",
        "wage_expense_account_code": "4120",
        "employer_social_security_expense_account_code": "4130",
        "payroll_liability_account_code": "1740",
        "wage_tax_liability_account_code": "1741",
        "social_security_liability_account_code": "1742",
    }
    for salary in ({}, {"gross_monthly_salary": ""}, {"gross_monthly_salary": None}):
        response = client.post("/api/v1/payroll/employees", json=body | salary)
        assert response.status_code == 422
        assert "Bruttogehalt ist Pflicht" in response.get_data(as_text=True)

    created = client.post("/api/v1/payroll/employees", json=body | {"gross_monthly_salary": 0})
    assert created.status_code == 201
    assert created.get_json()["gross_monthly_salary"] == "0.00"
    url = f"/api/v1/payroll/employees/{created.get_json()['id']}"
    assert client.patch(url, json={"gross_monthly_salary": ""}).status_code == 422
    assert client.patch(url, json={"gross_monthly_salary": "-1"}).status_code == 422
    assert client.patch(url, json={"gross_monthly_salary": "0"}).status_code == 200

    client.post("/auth/login", data={"username": "admin", "password": "admin123"})
    form = {
        "company_id": str(company_id),
        "employee_number": "GF-002",
        "first_name": "Grace",
        "last_name": "Hopper",
        "employment_start": "2021-01-01",
        "wage_expense_account_id": str(account_ids["4120"]),
        "employer_social_security_expense_account_id": str(account_ids["4130"]),
        "payroll_liability_account_id": str(account_ids["1740"]),
        "wage_tax_liability_account_id": str(account_ids["1741"]),
        "social_security_liability_account_id": str(account_ids["1742"]),
    }
    page = client.post(
        "/lohn/mitarbeiter", data=form | {"gross_monthly_salary": ""}, follow_redirects=True
    )
    assert "Bruttogehalt ist Pflicht" in page.get_data(as_text=True)
    page = client.post(
        "/lohn/mitarbeiter", data=form | {"gross_monthly_salary": "0"}, follow_redirects=True
    )
    assert "GF-002 wurde angelegt" in page.get_data(as_text=True)


def _draft(session: Session, company: Company, period: str, paid_on: date) -> PayrollRun:
    return create_payroll_run(
        session=session,
        payload=PayrollRunInput(
            company_id=company.id, period_label=period, payment_date=paid_on, changed_by="pytest"
        ),
    )


def _audit_entries(session: Session, action: str) -> list[AuditLog]:
    return list(
        session.scalars(
            select(AuditLog).where(
                AuditLog.entity_type == "payroll_run", AuditLog.action == action
            )
        )
    )


def test_draft_payment_date_can_be_changed() -> None:
    engine = create_engine("sqlite+pysqlite:///:memory:")
    Base.metadata.create_all(engine)
    with Session(engine) as session:
        company, _ = _seed(session)
        create_payroll_employee(session=session, payload=_employee_input(company))
        run = _draft(session, company, "2026-05", date(2026, 5, 1))
        net_total = run.net_total

        updated = update_payroll_run(
            session=session,
            payroll_run_id=run.id,
            payment_date=date(2026, 5, 29),
            changed_by="pytest",
        )
        assert updated.payment_date == date(2026, 5, 29)
        assert updated.status == "draft" and updated.net_total == net_total
        [entry] = _audit_entries(session, "updated")
        assert entry.payload["changes"]["payment_date"] == {
            "before": "2026-05-01",
            "after": "2026-05-29",
        }

        # Dasselbe Datum noch einmal ist keine Änderung.
        update_payroll_run(
            session=session, payroll_run_id=run.id, payment_date=date(2026, 5, 29)
        )
        assert len(_audit_entries(session, "updated")) == 1


def test_payment_date_change_must_not_change_who_is_paid() -> None:
    engine = create_engine("sqlite+pysqlite:///:memory:")
    Base.metadata.create_all(engine)
    with Session(engine) as session:
        company, _ = _seed(session)
        create_payroll_employee(
            session=session,
            payload=replace(_employee_input(company), employment_end=date(2026, 5, 20)),
        )
        create_payroll_employee(
            session=session,
            payload=replace(
                _employee_input(company),
                employee_number="P-002",
                employment_start=date(2026, 5, 10),
            ),
        )
        run = _draft(session, company, "2026-05", date(2026, 5, 15))
        assert len(run.lines) == 2

        for day in (date(2026, 5, 5), date(2026, 5, 29)):
            with pytest.raises(PayrollError, match="andere Mitarbeiter"):
                update_payroll_run(session=session, payroll_run_id=run.id, payment_date=day)
            session.rollback()
        update_payroll_run(
            session=session, payroll_run_id=run.id, payment_date=date(2026, 5, 20)
        )

        delete_payroll_run(session=session, payroll_run_id=run.id)
        early = _draft(session, company, "2026-05", date(2026, 5, 5))
        assert len(early.lines) == 1
        with pytest.raises(PayrollError, match="andere Mitarbeiter"):
            update_payroll_run(
                session=session, payroll_run_id=early.id, payment_date=date(2026, 5, 15)
            )


def test_payment_date_is_fixed_when_external_pap_used_it() -> None:
    engine = create_engine("sqlite+pysqlite:///:memory:")
    Base.metadata.create_all(engine)
    with Session(engine) as session:
        company, _ = _seed(session)
        create_payroll_employee(session=session, payload=_employee_input(company))
        run = _draft(session, company, "2026-05", date(2026, 5, 15))
        run.lines[0].calculation = {"tax": {"mode": "pap_command"}}
        session.commit()
        with pytest.raises(PayrollError, match="externe PAP"):
            update_payroll_run(
                session=session, payroll_run_id=run.id, payment_date=date(2026, 5, 29)
            )


def test_draft_can_be_deleted_and_created_again_but_posted_run_is_locked() -> None:
    engine = create_engine("sqlite+pysqlite:///:memory:")
    Base.metadata.create_all(engine)
    with Session(engine) as session:
        company, _ = _seed(session)
        create_payroll_employee(session=session, payload=_employee_input(company))
        run = _draft(session, company, "2026-05", date(2026, 5, 15))
        delete_payroll_run(session=session, payroll_run_id=run.id, changed_by="pytest")
        assert session.scalars(select(PayrollRun)).all() == []
        assert session.scalars(select(PayrollRunLine)).all() == []
        [entry] = _audit_entries(session, "deleted")
        assert entry.payload["period_label"] == "2026-05"
        assert entry.payload["gross_total"] == "4000.00"

        again = _draft(session, company, "2026-05", date(2026, 5, 29))
        post_payroll_run(session=session, payroll_run_id=again.id, changed_by="pytest")
        with pytest.raises(PayrollError, match="Nur Entwürfe"):
            delete_payroll_run(session=session, payroll_run_id=again.id)
        with pytest.raises(PayrollError, match="Nur Entwürfe"):
            update_payroll_run(
                session=session, payroll_run_id=again.id, payment_date=date(2026, 5, 30)
            )
        session.refresh(again)
        assert again.payment_date == date(2026, 5, 29)


def _app_with_drafts(tmp_path: Path):
    app, company_id, _ = _create_test_app(tmp_path)
    with app.extensions["db_session_factory"]() as session:
        company = session.get(Company, company_id)
        create_payroll_employee(session=session, payload=_employee_input(company))
        draft = _draft(session, company, "2026-05", date(2026, 5, 1))
        posted = _draft(session, company, "2026-04", date(2026, 4, 30))
        post_payroll_run(session=session, payroll_run_id=posted.id, changed_by="pytest")
        return app, company_id, draft.id, posted.id


def test_draft_change_and_delete_via_api(tmp_path: Path) -> None:
    app, _, draft_id, posted_id = _app_with_drafts(tmp_path)
    client = app.test_client()
    path = f"/api/v1/payroll/runs/{draft_id}"

    changed = client.patch(path, json={"payment_date": "2026-05-29"})
    assert changed.status_code == 200, changed.get_json()
    assert changed.get_json()["payment_date"] == "2026-05-29"
    assert client.patch(path, json={"payment_date": "29.05.2026"}).status_code == 400
    assert client.patch(path, json={}).status_code == 400
    unknown = {"payment_date": "2026-05-29", "gross_total": "1"}
    assert client.patch(path, json=unknown).status_code == 422

    posted = f"/api/v1/payroll/runs/{posted_id}"
    assert client.patch(posted, json={"payment_date": "2026-04-29"}).status_code == 422
    assert client.post(f"{posted}/delete").status_code == 422
    assert client.post("/api/v1/payroll/runs/999/delete").status_code == 404

    assert client.post(f"{path}/delete").get_json() == {"deleted": True, "id": draft_id}
    assert client.delete(path).status_code == 404


def test_draft_change_and_delete_via_ui(tmp_path: Path) -> None:
    app, company_id, draft_id, posted_id = _app_with_drafts(tmp_path)
    client = app.test_client()
    client.post("/auth/login", data={"username": "admin", "password": "admin123"})

    html = client.get("/lohn", query_string={"company_id": company_id}).get_data(as_text=True)
    assert f"/lohn/laeufe/{draft_id}/zahlungsdatum" in html
    assert f"/lohn/laeufe/{draft_id}/loeschen" in html
    assert f"/lohn/laeufe/{posted_id}/loeschen" not in html

    page = client.post(
        f"/lohn/laeufe/{draft_id}/zahlungsdatum",
        data={"payment_date": "2026-05-29"},
        follow_redirects=True,
    ).get_data(as_text=True)
    assert "Zahlungsdatum des Lohnlaufs 2026-05 ist jetzt 29.05.2026." in page
    invalid = client.post(
        f"/lohn/laeufe/{draft_id}/zahlungsdatum", data={}, follow_redirects=True
    ).get_data(as_text=True)
    assert "Zahlungsdatum ist ungültig." in invalid

    locked = client.post(f"/lohn/laeufe/{posted_id}/loeschen", follow_redirects=True)
    assert "Nur Entwürfe" in locked.get_data(as_text=True)
    deleted = client.post(f"/lohn/laeufe/{draft_id}/loeschen", follow_redirects=True)
    assert "Lohnlauf-Entwurf 2026-05 wurde gelöscht." in deleted.get_data(as_text=True)
    with app.extensions["db_session_factory"]() as session:
        assert session.get(PayrollRun, draft_id) is None
        assert session.get(PayrollRun, posted_id) is not None
