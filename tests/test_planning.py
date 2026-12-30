"""Vom Programm gerechnet statt vom Sprachmodell: Werktage, Steuerfristen, Liquidität."""

from __future__ import annotations

from datetime import date
from decimal import Decimal

import pytest

from app import create_app
from app.auth import hash_api_token, hash_password
from app.services.liquidity import LiquidityError, liquidity_forecast
from app.services.tax_deadlines import tax_deadlines, vat_due_date, zm_due_date
from app.services.wage_tax_returns import wage_tax_due_date
from app.services.workdays import (
    add_months,
    easter_sunday,
    is_working_day,
    next_working_day,
    social_security_due_date,
)
from domain.models import (
    Account,
    BankTransaction,
    Company,
    FiscalYear,
    JournalEntry,
    JournalEntryLine,
    OpenItem,
    PayrollEmployee,
    PayrollRun,
    PayrollRunLine,
    Period,
    TaxCode,
    Tenant,
    User,
    VatReturn,
)

TODAY = date(2026, 12, 30)


@pytest.fixture()
def app(tmp_path):
    app = create_app(
        {"TESTING": True, "DATABASE_URL": f"sqlite+pysqlite:///{tmp_path / 'planning.db'}"}
    )
    with app.extensions["db_session_factory"]() as session:
        for number in (1, 2):
            tenant = Tenant(name=f"Mandant {number}")
            company = Company(name=f"Firma {number} GmbH", currency_code="EUR", tenant=tenant)
            session.add(company)
            session.flush()
            for code, name, kind in (
                ("1200", "Bank", "asset"),
                ("1576", "Vorsteuer 19 %", "asset"),
                ("1776", "Umsatzsteuer 19 %", "liability"),
                ("1740", "Lohn", "liability"),
                ("1741", "Lohnsteuer", "liability"),
                ("1742", "Sozialversicherung", "liability"),
                ("4120", "Gehälter", "expense"),
                ("8400", "Erlöse", "revenue"),
            ):
                session.add(
                    Account(
                        code=code,
                        name=name,
                        account_type=kind,
                        tenant_id=tenant.id,
                        company_id=company.id,
                    )
                )
            session.add(
                User(
                    username=f"user{number}",
                    password_hash=hash_password("geheim12345"),
                    role="Buchhalter",
                    tenant_id=tenant.id,
                    api_token_hash=hash_api_token(f"user{number}"),
                )
            )
        session.commit()
    return app


@pytest.fixture()
def session(app):
    with app.app_context(), app.extensions["db_session_factory"]() as session:
        yield session


def account(session, code):
    return session.query(Account).filter_by(company_id=1, code=code).one()


def entry(session, day, *lines, number=None):
    """Buchung aus (Konto, Betrag); positiv = Soll, negativ = Haben."""
    count = session.query(JournalEntry).count() + 1
    period = session.query(Period).one_or_none()
    if period is None:
        year = {"start_date": date(2026, 1, 1), "end_date": date(2026, 12, 31)}
        fiscal_year = FiscalYear(tenant_id=1, company_id=1, label="2026", **year)
        period = Period(tenant_id=1, fiscal_year=fiscal_year, period_number=1, **year)
        session.add(period)
        session.flush()
    row = JournalEntry(
        tenant_id=1,
        company_id=1,
        fiscal_year_id=period.fiscal_year_id,
        period_id=period.id,
        entry_date=day,
        posting_number=number or f"2026-{count:04d}",
        description="Test",
    )
    for index, line in enumerate(lines, start=1):
        code, amount, *tax = line
        amount = Decimal(str(amount))
        row.lines.append(
            JournalEntryLine(
                tenant_id=1,
                line_number=index,
                account_id=account(session, code).id,
                **{"debit_amount" if amount > 0 else "credit_amount": abs(amount)},
                tax_code_id=tax[0] if tax else None,
            )
        )
    session.add(row)
    session.flush()
    return row


def transaction(session, day, amount, counterparty="Kunde AG", **values):
    count = session.query(BankTransaction).count()
    row = BankTransaction(
        tenant_id=1,
        company_id=1,
        bank_account_id=account(session, "1200").id,
        booking_date=day,
        amount=Decimal(str(amount)),
        counterparty=counterparty,
        purpose=values.pop("purpose", ""),
        dedup_hash=f"hash-{count}",
        **values,
    )
    session.add(row)
    session.flush()
    return row


def open_item(session, reference, amount, due, kind="payable", counterparty="Lieferant"):
    row = OpenItem(
        tenant_id=1,
        company_id=1,
        account_id=account(session, "1740").id,
        item_type=kind,
        reference=reference,
        counterparty=counterparty,
        entry_date=date(2026, 12, 1),
        due_date=due,
        original_amount=Decimal(str(amount)),
        open_amount=Decimal(str(amount)),
    )
    session.add(row)
    session.flush()
    return row


def employee(session):
    row = PayrollEmployee(
        tenant_id=1,
        company_id=1,
        employee_number="1",
        first_name="Erika",
        last_name="Beispiel",
        employment_start=date(2026, 1, 1),
        gross_monthly_salary=Decimal("3000"),
        wage_expense_account_id=account(session, "4120").id,
        employer_social_security_expense_account_id=account(session, "4120").id,
        payroll_liability_account_id=account(session, "1740").id,
        wage_tax_liability_account_id=account(session, "1741").id,
        social_security_liability_account_id=account(session, "1742").id,
    )
    session.add(row)
    session.flush()
    return row


def payroll_run(session, person, day, *, status="posted"):
    """Brutto 3.000: netto 2.000, Lohnsteuer 400, Sozialversicherung 600 + 600."""
    booked = None
    if status == "posted":
        booked = entry(
            session, day, ("4120", 3600), ("1740", -2000), ("1741", -400), ("1742", -1200)
        )
    amounts = {"gross": 3000, "wage_tax": 400, "net": 2000}
    social = {"employee_social_security": 600, "employer_social_security": 600}
    row = PayrollRun(
        tenant_id=1,
        company_id=1,
        journal_entry_id=booked.id if booked else None,
        period_label=f"{day:%Y-%m}",
        payment_date=day,
        status=status,
        created_by="pytest",
        **{f"{key}_total": Decimal(value) for key, value in {**amounts, **social}.items()},
    )
    row.lines.append(
        PayrollRunLine(
            tenant_id=1,
            company_id=1,
            employee_id=person.id,
            gross_pay=Decimal(3000),
            wage_tax=Decimal(400),
            employee_social_security=Decimal(600),
            employer_social_security=Decimal(600),
            net_pay=Decimal(2000),
            employer_total=Decimal(3600),
            calculation={},
        )
    )
    session.add(row)
    session.flush()
    return row


def forecast(session, **values):
    values.setdefault("as_of", TODAY)
    return liquidity_forecast(session, session.get(Company, 1), **values)


def flows(result, kind=None):
    return [
        (flow["due_date"], flow["amount"], flow["text"])
        for week in result["weeks"]
        for flow in week["flows"]
        if kind is None or flow["kind"] == kind
    ]


# --- Werktage ------------------------------------------------------------------------------


def test_working_days():
    assert easter_sunday(2026) == date(2026, 4, 5)
    assert easter_sunday(2027) == date(2027, 3, 28)
    assert not is_working_day(date(2026, 4, 3))  # Karfreitag
    assert not is_working_day(date(2026, 5, 14))  # Christi Himmelfahrt
    assert next_working_day(date(2026, 12, 25)) == date(2026, 12, 28)
    assert add_months(date(2026, 1, 31), 1) == date(2026, 2, 28)
    # Drittletzter Bankarbeitstag; Heiligabend und Silvester zählen nicht.
    assert social_security_due_date(date(2026, 12, 15)) == date(2026, 12, 28)
    assert social_security_due_date(date(2026, 10, 1)) == date(2026, 10, 28)


def test_due_dates_move_to_the_next_working_day():
    assert vat_due_date(date(2026, 11, 30)) == date(2026, 12, 10)
    assert vat_due_date(date(2026, 9, 30)) == date(2026, 10, 12)  # Samstag
    assert vat_due_date(date(2026, 3, 31), extended=True) == date(2026, 5, 11)  # Sonntag
    assert zm_due_date(date(2026, 11, 30)) == date(2026, 12, 28)  # erster Weihnachtstag
    assert wage_tax_due_date(date(2026, 11, 30)) == date(2026, 12, 10)


# --- Steuerfristen -------------------------------------------------------------------------


@pytest.fixture()
def sales(session):
    code = TaxCode(
        tenant_id=1,
        company_id=1,
        code="USt19",
        rate=Decimal("19"),
        vat_account_id=account(session, "1776").id,
    )
    session.add(code)
    session.flush()
    for month in (10, 11):
        entry(
            session,
            date(2026, month, 15),
            ("1200", 1190),
            ("8400", -1000, code.id),
            ("1776", -190, code.id),
        )
    session.commit()


def deadlines(session, as_of=TODAY):
    return tax_deadlines(session, session.get(Company, 1), as_of=as_of)


def test_open_periods_with_amount_and_days(session, sales):
    result = deadlines(session)
    rows = [
        (row.kind, row.period, row.due_date, row.status, row.amount, row.days_left)
        for row in result["deadlines"]
    ]
    assert rows == [
        ("ustva", "2026-10", date(2026, 11, 10), "offen", Decimal("190.00"), -50),
        ("ustva", "2026-11", date(2026, 12, 10), "offen", Decimal("190.00"), -20),
        ("ustva", "2026-12", date(2027, 1, 11), "laeuft", Decimal("0.00"), 12),
    ]
    # Ohne EU-Umsätze keine ZM; ein angenommener Zeitraum wird genannt.
    assert any("monatlich (angenommen)" in note for note in result["notes"])


def test_master_data_decides_period_and_extension(session, sales):
    company = session.get(Company, 1)
    company.vat_filing_period, company.vat_deadline_extension = "quarterly", True
    (row,) = deadlines(session)["deadlines"]
    assert (row.period, row.due_date, row.amount) == (
        "2026-Q4",
        date(2027, 2, 10),
        Decimal("380.00"),
    )
    company.vat_filing_period = "yearly"
    result = deadlines(session)
    assert result["deadlines"] == []
    assert any("nur Jahreserklärung" in note for note in result["notes"])
    company.vat_filing_period, company.is_small_business = None, True
    assert deadlines(session)["deadlines"] == []


def test_filed_returns_are_not_overdue(session, sales):
    for period, status in (("2026-10", "uebermittelt"), ("2026-11", "erstellt")):
        session.add(
            VatReturn(
                tenant_id=1,
                company_id=1,
                period_label=period,
                date_from=date.fromisoformat(f"{period}-01"),
                date_to=date(2026, 10, 31) if period == "2026-10" else date(2026, 11, 30),
                status=status,
                kennzahlen=[{"kennziffer": "83", "label": "Zahllast", "amount": "200.00"}],
                created_by="pytest",
            )
        )
    session.flush()
    october, november, _ = deadlines(session)["deadlines"]
    assert (october.status, october.overdue) == ("uebermittelt", False)
    assert (november.status, november.overdue, november.amount) == (
        "festgehalten",
        True,
        Decimal("200.00"),
    )


# --- Liquidität ----------------------------------------------------------------------------


def test_start_balance_counts_every_payment_once(session):
    entry(session, date(2026, 11, 1), ("1200", 1000), ("8400", -1000))
    entry(session, date(2026, 12, 4), ("4120", 300), ("1200", -300))  # gebucht, nicht zugeordnet
    transaction(session, date(2026, 12, 5), -300, "Vermieter")
    transaction(session, date(2026, 12, 20), -50, "Stadtwerke")
    transaction(session, date(2026, 12, 21), 999, "Schon gebucht", status="booked")
    result = forecast(session)
    assert result["book_balance"] == "700.00"
    assert result["unbooked_transactions"] == {"count": 1, "total": "-50.00"}
    assert result["start_balance"] == "650.00"
    assert result["end_balance"] == "650.00" and len(result["weeks"]) == 8


def test_open_items_by_due_date_and_overdue_receivables_apart(session):
    entry(session, date(2026, 12, 1), ("1200", 1000), ("8400", -1000))
    open_item(session, "ER-1", 200, date(2026, 12, 10))
    open_item(session, "ER-2", 300, date(2027, 1, 15))
    open_item(session, "ER-3", 999, date(2027, 6, 1))
    open_item(session, "RE-1", 400, date(2027, 1, 8), "receivable", "Kunde AG")
    open_item(session, "RE-2", 500, date(2026, 12, 1), "receivable", "Säumig GmbH")
    paid = open_item(session, "RE-3", 600, date(2027, 1, 9), "receivable", "Zahler GmbH")
    transaction(session, date(2026, 12, 28), 600, "Zahler GmbH", purpose=paid.reference)
    result = forecast(session)
    assert result["start_balance"] == "1600.00"
    assert flows(result) == [
        ("2026-12-30", "-200.00", "ER-1 Lieferant (überfällig)"),
        ("2027-01-08", "400.00", "RE-1 Kunde AG"),
        ("2027-01-15", "-300.00", "ER-2 Lieferant"),
    ]
    assert [flow["text"] for flow in result["uncertain"]] == ["RE-2 Säumig GmbH (überfällig)"]
    assert result["lowest"] == {"week": 1, "balance": "1400.00"}
    assert result["end_balance"] == "1500.00"
    balances = [week["closing_balance"] for week in result["weeks"]]
    assert balances[1:] == [week["opening_balance"] for week in result["weeks"][2:]] + [
        result["end_balance"]
    ]


def test_payroll_open_amounts_draft_and_projection(session):
    entry(session, date(2026, 10, 1), ("1200", 20000), ("8400", -20000))
    person = employee(session)
    payroll_run(session, person, date(2026, 10, 30))
    payroll_run(session, person, date(2026, 11, 30))
    payroll_run(session, person, date(2026, 12, 30), status="draft")
    # Oktober ist samt Abgaben bezahlt, November nur überwiesen und noch nicht gebucht.
    paid = [("1740", 2000), ("1741", 400), ("1742", 1200), ("1200", -3600)]
    entry(session, date(2026, 11, 5), *paid)
    transaction(session, date(2026, 11, 30), -2000, "Beispiel, Erika")
    result = forecast(session)
    assert result["start_balance"] == "14400.00"
    assert flows(result, "lohn") == [
        ("2026-12-30", "-2000.00", "Nettolohn 2026-12 (Entwurf)"),
        ("2026-12-30", "-1200.00", "Sozialversicherung 2026-11 (überfällig)"),
        ("2026-12-30", "-1200.00", "Sozialversicherung 2026-12 (Entwurf)"),
        ("2026-12-30", "-400.00", "Lohnsteuer 2026-11 (überfällig)"),
        ("2027-01-11", "-400.00", "Lohnsteuer 2026-12 (Entwurf)"),
        ("2027-01-27", "-1200.00", "Sozialversicherung 01/2027"),
        ("2027-01-30", "-2000.00", "Nettolohn 01/2027"),
        ("2027-02-10", "-400.00", "Lohnsteuer 01/2027"),
    ]
    # Der Lohn erscheint nicht noch einmal als regelmäßige Zahlung.
    assert flows(result, "regelmaessig") == []


def test_monthly_payments_are_projected_and_income_is_only_mentioned(session):
    for month in (10, 11, 12):
        transaction(session, date(2026, month, 5), -100, "Vermieter KG", status="booked")
        transaction(session, date(2026, month, 6), 250, "Dauerkunde GmbH", status="booked")
        transaction(session, date(2026, month, 10), -400, "Finanzamt Musterstadt", status="booked")
    transaction(session, date(2026, 12, 1), -70, "Einmal GmbH", status="booked")
    transaction(session, date(2026, 11, 20), -10, "Wechselnd GmbH", status="booked")
    transaction(session, date(2026, 12, 20), -90, "Wechselnd GmbH", status="booked")
    result = forecast(session)
    assert flows(result) == [
        ("2027-01-05", "-100.00", "Vermieter KG (monatlich)"),
        ("2027-02-05", "-100.00", "Vermieter KG (monatlich)"),
    ]
    assert {flow["text"] for flow in result["uncertain"]} == {"Dauerkunde GmbH (monatlich)"}


def test_vat_is_part_of_the_forecast(session, sales):
    assert flows(forecast(session), "steuer") == [
        ("2026-12-30", "-190.00", "Umsatzsteuer 2026-10 (überfällig)"),
        ("2026-12-30", "-190.00", "Umsatzsteuer 2026-11 (überfällig)"),
    ]


def test_booked_payables_without_open_item_are_mentioned(session):
    account(session, "1742").subledger = "creditor"
    entry(session, date(2026, 12, 1), ("4120", 500), ("1742", -500))
    open_item(session, "ER-1", 200, date(2027, 1, 5))
    result = forecast(session)
    assert result["unscheduled_payables"] == "300.00"
    lowest = Decimal(result["lowest"]["balance"])
    assert Decimal(result["lowest_with_unscheduled"]) == lowest - 300
    assert any("300,00 EUR ohne offenen Posten" in note for note in result["notes"])


def test_old_bank_data_is_mentioned_and_weeks_are_checked(session):
    transaction(session, date(2026, 12, 1), -5, "Bank")
    assert any("vom 01.12.2026" in note for note in forecast(session)["notes"])
    for weeks in (0, 27):
        with pytest.raises(LiquidityError):
            forecast(session, weeks=weeks)


# --- API, UI und Firmendaten ---------------------------------------------------------------


def get(app, path, user="user1"):
    return app.test_client().get(f"/api/v1{path}", headers={"Authorization": f"Bearer {user}"})


@pytest.mark.parametrize("path", ["/tax-deadlines", "/liquidity-forecast"])
def test_api_is_scoped_and_validates(app, path):
    assert get(app, f"{path}?company_id=1&as_of=2026-12-30").get_json()["as_of"] == "2026-12-30"
    assert get(app, path).status_code == 400
    assert get(app, f"{path}?company_id=1&as_of=gestern").status_code == 400
    assert get(app, f"{path}?company_id=1", user="user2").status_code == 404


def test_api_limits_weeks(app):
    base = "/liquidity-forecast?company_id=1"
    assert len(get(app, f"{base}&weeks=3").get_json()["weeks"]) == 3
    assert get(app, f"{base}&weeks=99").status_code == 400
    assert get(app, f"{base}&weeks=viele").status_code == 400


def test_filing_periods_in_master_data(app):
    def patch(**values):
        return app.test_client().patch(
            "/api/v1/companies/1/master-data",
            headers={"Authorization": "Bearer user1"},
            json=values,
        )

    response = patch(vat_filing_period="quarterly", vat_deadline_extension=True)
    assert response.status_code == 200, response.get_json()
    assert response.get_json()["vat_filing_period"] == "quarterly"
    assert response.get_json()["vat_deadline_extension"] is True
    assert patch(vat_filing_period="").get_json()["vat_filing_period"] is None
    assert patch(wage_tax_filing_period="weekly").status_code in (400, 422)
    assert patch(vat_deadline_extension="ja").status_code in (400, 422)


def test_pages(app, session, sales):
    client = app.test_client()
    client.post("/auth/login", data={"username": "user1", "password": "geheim12345"})
    deadlines_page = client.get("/fristen?company_id=1").get_data(as_text=True)
    assert "Umsatzsteuer-Voranmeldung" in deadlines_page and "überfällig" in deadlines_page
    liquidity_page = client.get("/liquiditaet?company_id=1&weeks=4").get_data(as_text=True)
    assert "Niedrigster Stand" in liquidity_page and "Umsatzsteuer 2026-10" in liquidity_page
    assert client.get("/liquiditaet?company_id=1&weeks=abc").status_code == 200
    master_data = client.get("/verwaltung/firmendaten?company_id=1").get_data(as_text=True)
    assert 'name="wage_tax_filing_period"' in master_data
