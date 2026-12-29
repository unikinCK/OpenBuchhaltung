"""Steuerbuch: Unterschiede, Ausgleichsposten, Überleitung, Sperren und Schnittstellen (ADR-016)."""

from __future__ import annotations

import csv
import io
import json
import re
import zipfile
from datetime import date, datetime, timezone
from decimal import Decimal
from pathlib import Path

import pytest
from alembic import command
from pypdf import PdfReader
from sqlalchemy import create_engine, inspect, select, text

from app import create_app
from app.auth import hash_api_token, hash_password
from app.db import _alembic_config, create_session_factory
from app.services.audit_export import build_audit_export_package
from app.services.audit_log import verify_audit_log_integrity
from app.services.chat import chat_tool_blocked, chat_tool_requires_confirmation
from app.services.compliance_integrity import verify_compliance_integrity
from app.services.corporate_tax import corporate_tax_declaration_proposal
from app.services.datev_export import build_datev_export
from app.services.ebilanz import compute_e_balance_sheet, save_e_balance_sheet
from app.services.elster import (
    ElsterError,
    preflight_corporate_tax_return,
    preflight_e_balance_sheet,
    preflight_trade_tax_return,
    submit_corporate_tax_return,
    submit_e_balance_sheet,
    submit_trade_tax_return,
)
from app.services.elster_ebilanz_xml import build_ebilanz_elster_xml
from app.services.elster_xml import ElsterXmlOptions
from app.services.income_taxes import IncomeTaxError, compute_income_tax_return
from app.services.internal_api import InProcessApiClient
from app.services.journal_entries import finalize_journal_entries_until
from app.services.mcp_server import MCPServer
from app.services.periods import close_fiscal_year
from app.services.reports import (
    balance_sheet_for_company,
    income_statement_for_company,
    trial_balance_for_company,
)
from app.services.tax_ledger import (
    OFF_BALANCE_TOPICS,
    TaxLedgerError,
    TaxLedgerNotFound,
    changed_accounts,
    create_tax_adjustment,
    delete_tax_adjustment,
    json_ready,
    list_tax_adjustments,
    set_tax_ledger_year,
    tax_reconciliation,
    topic_catalog,
    update_tax_adjustment,
)
from app.services.tax_ledger_export import BALANCE_SHEET, RECONCILIATION, tax_ledger_csv
from app.services.trade_tax import save_trade_tax_declaration, trade_tax_declaration_proposal
from domain.models import (
    AuditLog,
    EBalanceSheet,
    FiscalYear,
    IncomeTaxReturn,
    JournalEntry,
    TaxAdjustment,
    TaxAdjustmentLine,
    TaxLedgerYear,
    User,
)
from tests.ebilanz_cases import Books, profit
from tests.test_elster_gewst import _seed as kst_seed
from tests.test_elster_kst import _save as kst_save

D = Decimal
CHECK = {"transport": "mock", "environment": "test"}
SEND = {**CHECK, "changed_by": "pytest"}


def _app(tmp_path: Path, **config):
    return create_app(
        {
            "TESTING": True,
            "DATABASE_URL": f"sqlite+pysqlite:///{tmp_path / 'steuerbuch.db'}",
            **config,
        }
    )


@pytest.fixture()
def app(tmp_path: Path):
    return _app(tmp_path)


@pytest.fixture()
def db(app):
    with app.extensions["db_session_factory"]() as session:
        yield session


def _year(books: Books, year: int) -> FiscalYear:
    """Das Wirtschaftsjahr; der Jahresabschluss legt das nächste schon selbst an."""
    found = books.db.scalar(
        select(FiscalYear).where(
            FiscalYear.company_id == books.company.id, FiscalYear.start_date == date(year, 1, 1)
        )
    )
    return found or books.add_year(year)


def _switch(books: Books, year: int = 2026, enabled: bool = True) -> dict:
    return set_tax_ledger_year(
        session=books.db,
        company_id=books.company.id,
        fiscal_year_id=_year(books, year).id,
        enabled=enabled,
        changed_by="pytest",
    )


def _record(books: Books, year: int = 2026, **changes) -> TaxAdjustment:
    values = {
        "kind": "impending_losses",
        "description": "Verlust aus Mietvertrag",
        "reason": "Steuerlich keine Rückstellung für drohende Verluste.",
        **changes,
    }
    return create_tax_adjustment(
        session=books.db,
        company_id=books.company.id,
        fiscal_year_id=_year(books, year).id,
        changed_by="pytest",
        **values,
    )


def _code(books: Books, key: str) -> str:
    return books.accounts[key].code


def _debit(books: Books, key: str, amount: str) -> dict[str, str]:
    return {"account_code": _code(books, key), "debit_amount": amount}


def _credit(books: Books, key: str, amount: str) -> dict[str, str]:
    return {"account_code": _code(books, key), "credit_amount": amount}


def _report(books: Books, year: int = 2026, *, notices: bool = False) -> dict:
    report = tax_reconciliation(books.db, books.company.id, _year(books, year).id)
    _check_sums(report, notices=notices)
    return report


def _check_sums(report: dict, *, notices: bool = False) -> None:
    """Handelsbilanz + Unterschiede = Steuerbilanz, Aktiva = Passiva, zwei Wege zum Ergebnis."""
    assert bool(report["problems"]) is notices
    sheet, balancing = report["balance_sheet"], report["balancing_item"]
    for row in (*sheet["assets"], *sheet["liabilities"], *sheet["equity"]):
        assert (
            row["commercial"] + row["previous_difference"] + row["current_difference"]
            == row["tax"]
        )
    for totals in sheet["totals"].values():
        assert totals["assets"] == totals["liabilities_and_equity"]
        assert totals["assets"] == totals["liabilities"] + totals["equity"]
    assert sheet["is_balanced"]
    assert (
        sheet["totals"]["tax"]["equity"] - sheet["totals"]["commercial"]["equity"]
        == balancing["closing"]
    )
    assert (
        balancing["opening"] + balancing["previous_years"] + balancing["current"]
        == balancing["closing"]
    )
    statement = report["income_statement"]["totals"]
    assert (
        statement["revenues"]["tax"] - statement["expenses"]["tax"]
        == report["result"]["tax_net_income"]
    )
    assert sum(item["amount"] for item in report["result"]["items"]) == (
        report["result"]["difference"]
    )
    assert sum(topic["closing"] for topic in report["topics"]) == balancing["closing"]


def _row(rows: list[dict], code: str) -> dict:
    return next(row for row in rows if row["code"] == code)


def _with_loss_accrual(books: Books) -> None:
    """Handelsrechtlich 3.000 € Rückstellung für einen drohenden Verlust."""
    profit(books)
    books.book(books.on(12, 31), ("rent", "3000"), ("loss_accrual", "-3000"))


# --- Rechnung -----------------------------------------------------------------------------------


@pytest.mark.parametrize("chart", ["skr03", "skr04"])
def test_difference_reverses_over_two_years(db, chart: str) -> None:
    books = Books(db, chart=chart)
    _with_loss_accrual(books)
    _switch(books)
    first = _record(
        books, tax_value={
            "account_code": _code(books, "loss_accrual"),
            "amount": "0",
            "counter_account_code": _code(books, "rent"),
        }
    )
    assert [(line.account.code, line.debit_amount, line.credit_amount) for line in first.lines] == [
        (_code(books, "loss_accrual"), D("3000.00"), D("0.00")),
        (_code(books, "rent"), D("0.00"), D("3000.00")),
    ]
    assert first.legal_basis.startswith("§ 5 Abs. 4a EStG")

    report = _report(books)
    commercial = income_statement_for_company(
        session=db, company_id=books.company.id,
        date_from=date(2026, 1, 1), date_to=date(2026, 12, 31), include_closing_entries=True,
    )["totals"]["net_income"]
    assert report["result"]["commercial_net_income"] == commercial
    assert report["result"]["tax_net_income"] == commercial + 3000
    assert report["balancing_item"]["closing"] == 3000
    accrual = _row(report["balance_sheet"]["liabilities"], _code(books, "loss_accrual"))
    assert (accrual["commercial"], accrual["tax"]) == (3000, 0)
    assert [row["code"] for row in changed_accounts(report)] == [_code(books, "loss_accrual")]

    # Folgejahr nach Abschluss und Vortrag: Der Verlust tritt ein, der Unterschied kehrt sich um.
    close_fiscal_year(session=db, fiscal_year_id=books.fiscal_year.id, changed_by="pytest")
    before = _report(books, 2027)
    assert before["balancing_item"]["previous"] == 3000
    assert before["result"]["difference"] == 0
    books.book(date(2027, 6, 30), ("loss_accrual", "3000"), ("bank", "-3000"))
    _record(
        books, 2027, reason="Rückstellung verbraucht.",
        lines=[_debit(books, "rent", "3000"), _credit(books, "loss_accrual", "3000")],
    )
    report = _report(books, 2027)
    assert report["result"]["difference"] == -3000
    assert report["balancing_item"] == {
        "opening": 0, "previous_years": 3000, "previous": 3000, "current": -3000, "closing": 0,
    }
    sheet = report["balance_sheet"]["totals"]
    assert sheet["commercial"] == sheet["tax"]
    # Das erste Jahr bleibt, wie es war, auch nach dem Abschluss.
    assert _report(books)["balancing_item"]["closing"] == 3000


def test_open_year_before_shows_result_not_carried_forward(db) -> None:
    """Ohne Jahresabschluss steckt das Vorjahresergebnis noch nicht im Eigenkapital."""
    books = Books(db)
    _with_loss_accrual(books)
    _switch(books)
    _record(books, lines=[_debit(books, "loss_accrual", "3000"), _credit(books, "rent", "3000")])
    first = _report(books)
    second = _report(books, 2027)
    assert second["balance_sheet"]["not_carried_forward"] == (
        first["result"]["commercial_net_income"]
    )
    assert second["result"]["commercial_net_income"] == 0
    assert second["balancing_item"]["closing"] == 3000


def test_opening_difference_has_no_effect_on_the_result(db) -> None:
    books = Books(db)
    _with_loss_accrual(books)
    _switch(books)
    opening = _record(
        books, kind="opening_difference", description="Altfall", reason="Prüfung der Vorjahre.",
        lines=[_debit(books, "loss_accrual", "1200.50"), _credit(books, "office", "200.50")],
    )
    report = _report(books)
    assert report["balancing_item"]["opening"] == 1000
    assert report["result"]["difference"] == 0
    assert report["adjustments"][0]["opening_balancing_item"] == 1000
    assert report["result"]["items"] == []
    office = _row(report["balance_sheet"]["assets"], _code(books, "office"))
    assert (office["commercial"], office["previous_difference"], office["tax"]) == (
        0, D("-200.50"), D("-200.50"),
    )
    assert opening.legal_basis == "§ 4 Abs. 1 Satz 1 EStG"
    assert _report(books, 2027)["balancing_item"]["closing"] == 1000


def test_tax_value_counts_existing_differences(db) -> None:
    books = Books(db)
    _with_loss_accrual(books)
    _switch(books)

    def value(amount: str, account: str = "loss_accrual") -> dict:
        return {
            "account_code": _code(books, account),
            "amount": amount,
            "counter_account_code": _code(books, "rent"),
        }

    first = _record(books, kind="provisions", tax_value=value("2000"))
    second = _record(books, kind="provisions", tax_value=value("2500.10"))
    assert (first.lines[0].debit_amount, second.lines[0].credit_amount) == (1000, D("500.10"))
    with pytest.raises(TaxLedgerError, match="steht in der Steuerbilanz schon mit 2.500,10 €"):
        _record(books, kind="provisions", tax_value=value("2500.10"))
    # Beim Ändern zählt der ersetzte Satz nicht mit.
    changed, did_change = update_tax_adjustment(
        session=db, company_id=books.company.id, adjustment_id=second.id, changed_by="pytest",
        values={"tax_value": value("1900")},
    )
    assert did_change and changed.lines[0].debit_amount == 100
    accrual = _row(_report(books)["balance_sheet"]["liabilities"], _code(books, "loss_accrual"))
    assert accrual["tax"] == 1900
    # Aktivkonto ohne Buchung: Der Wert entsteht nur in der Steuerbilanz.
    asset = _record(books, kind="foreign_currency", tax_value=value("70", "software_own"))
    assert asset.lines[0].debit_amount == 70


# --- Prüfen der Eingaben ------------------------------------------------------------------------


def test_invalid_entries_are_rejected(db) -> None:
    books = Books(db)
    _with_loss_accrual(books)
    _switch(books)
    good = [_debit(books, "loss_accrual", "10"), _credit(books, "rent", "10")]
    value = {
        "account_code": _code(books, "loss_accrual"), "amount": "0",
        "counter_account_code": _code(books, "rent"),
    }
    cases = [
        ({"lines": [good[0], _credit(books, "rent", "9.99")]}, "Soll 10,00, Haben 9,99"),
        ({"lines": good[:1]}, "mindestens zwei Zeilen"),
        ({"lines": [good[0], _credit(books, "retained", "10")]}, "Ausgleichsposten"),
        (
            {"lines": [_debit(books, "salaries", "10"), good[1]]},
            "gehört in die Steuererklärung",
        ),
        ({"lines": [_debit(books, "bank", "10"), good[1]]}, "passt nicht zu"),
        ({"lines": [_debit(books, "loss_accrual", "-10"), good[1]]}, "positiven Betrag"),
        ({"lines": [{**good[0], "credit_amount": "10"}, good[1]]}, "positiven Betrag"),
        ({"lines": [_debit(books, "loss_accrual", "10.001"), good[1]]}, "Nachkommastellen"),
        ({"lines": [_debit(books, "loss_accrual", "NaN"), good[1]]}, "keine gültige Zahl"),
        ({"lines": [_debit(books, "loss_accrual", "abc"), good[1]]}, "keine gültige Zahl"),
        ({"lines": [{"account_code": "9999", "debit_amount": "10"}, good[1]]}, "gibt es nicht"),
        ({"lines": ["x", good[1]]}, "Kontonummer fehlt"),
        ({"lines": good, "reason": "  "}, "Begründung ist Pflicht"),
        ({"lines": good, "description": None}, "Bezeichnung ist Pflicht"),
        ({"lines": good, "kind": "unknown"}, "Sachverhalt ist unbekannt"),
        ({"lines": good, "kind": "other"}, "Rechtsgrundlage Pflicht"),
        ({"lines": good, "tax_value": value}, "entweder den Wert laut Steuerbilanz"),
        ({}, "entweder den Wert laut Steuerbilanz"),
        ({"tax_value": {**value, "amount": ""}}, "Wert laut Steuerbilanz ist Pflicht"),
        ({"tax_value": {**value, "account_code": _code(books, "rent")}}, "kein Aktiv-"),
        (
            {"kind": "opening_difference", "lines": good},
            "nur Aktiv- und Fremdkapitalkonten",
        ),
        ({"kind": "opening_difference", "tax_value": value}, "Zeilen selbst angeben"),
    ]
    for changes, message in cases:
        with pytest.raises(TaxLedgerError, match=message):
            _record(books, **changes)
        db.rollback()
    books.accounts["rent"].is_active = False
    db.commit()
    with pytest.raises(TaxLedgerError, match="ist inaktiv"):
        _record(books, lines=good)
    assert list_tax_adjustments(db, books.company.id) == []


@pytest.mark.parametrize(
    ("kind", "legal_basis", "expected"),
    [
        *((kind, "", label) for kind, label in OFF_BALANCE_TOPICS.items()),
        ("other", "§ 7g Abs. 1 EStG", "Investitionsabzugsbetrag"),
        ("other", "§ 7g Abs. 2 Satz 1 EStG", "Investitionsabzugsbetrag"),
        ("other", "§ 4 Abs. 5 Nr. 2 EStG", "nicht abziehbare Ausgaben"),
        ("other", "§ 10 Nr. 2 KStG", "Steuern vom Einkommen"),
        ("other", "§ 4 Abs. 5b EStG", "Steuern vom Einkommen"),
        ("other", "§ 8b Abs. 1 KStG", "steuerfreie Erträge"),
        ("other", "§ 10d EStG", "Verlustabzug"),
    ],
)
def test_off_balance_topics_point_to_the_tax_return(db, kind, legal_basis, expected) -> None:
    books = Books(db)
    _switch(books)
    with pytest.raises(TaxLedgerError) as caught:
        _record(
            books, kind=kind, legal_basis=legal_basis,
            lines=[_debit(books, "machines", "10"), _credit(books, "depreciation", "10")],
        )
    assert expected in str(caught.value)
    assert "Gewerbesteuererklärung angeben" in str(caught.value)


@pytest.mark.parametrize(
    "legal_basis", ["§ 7g Abs. 2 Satz 3 EStG", "§ 7g Abs. 5 EStG", "§ 6b EStG"]
)
def test_balance_sheet_rules_stay_allowed(db, legal_basis: str) -> None:
    books = Books(db)
    _switch(books)
    item = _record(
        books, kind="other", legal_basis=legal_basis,
        lines=[_debit(books, "depreciation", "10"), _credit(books, "machines", "10")],
    )
    assert item.legal_basis == legal_basis


def test_update_and_delete_keep_the_audit_trail(db) -> None:
    books = Books(db)
    _switch(books)
    item = _record(
        books, lines=[_debit(books, "loss_accrual", "10"), _credit(books, "rent", "10")]
    )
    scope = {
        "session": db, "company_id": books.company.id, "adjustment_id": item.id,
        "changed_by": "pytest",
    }
    assert update_tax_adjustment(values={"description": item.description}, **scope)[1] is False
    item, changed = update_tax_adjustment(
        values={
            "kind": "provisions",
            "lines": [_debit(books, "loss_accrual", "12"), _credit(books, "rent", "12")],
        },
        **scope,
    )
    assert changed and item.legal_basis.startswith("§ 6 Abs. 1 Nr. 3a EStG")
    with pytest.raises(TaxLedgerNotFound):
        delete_tax_adjustment(**{**scope, "company_id": Books(db, name="Andere GmbH").company.id})
    db.rollback()
    delete_tax_adjustment(reason="doppelt erfasst", **scope)
    assert db.scalars(select(TaxAdjustmentLine)).all() == []
    log = db.scalars(
        select(AuditLog).where(AuditLog.entity_type == "tax_adjustment").order_by(AuditLog.id)
    ).all()
    assert [row.action for row in log] == ["created", "updated", "deleted"]
    assert log[1].payload["before"]["lines"][0]["debit_amount"] == "10.00"
    assert log[2].payload["before"]["lines"][0]["debit_amount"] == "12.00"
    assert log[2].payload["reason"] == "doppelt erfasst"
    assert verify_audit_log_integrity(session=db, tenant_id=books.company.tenant_id).valid


# --- Ein- und Ausschalten -----------------------------------------------------------------------


def test_switching_on_and_off(db) -> None:
    books = Books(db)
    for year in (2025, 2027, 2028):
        _year(books, year)
    entry = {"lines": [_debit(books, "loss_accrual", "10"), _credit(books, "rent", "10")]}
    with pytest.raises(TaxLedgerError, match="Bitte zuerst einschalten"):
        _record(books, **entry)
    assert _switch(books)["spans"][0]["from_label"] == "2026"
    with pytest.raises(TaxLedgerError, match="schon eingeschaltet"):
        _switch(books, 2027)
    with pytest.raises(TaxLedgerError, match="Bitte zuerst einschalten"):
        _record(books, 2025, **entry)

    # Offene Unterschiede halten das Steuerbuch eingeschaltet, auch in Folgejahren.
    _record(books, **entry)
    with pytest.raises(TaxLedgerError, match="noch Sätze für 2026"):
        _switch(books, enabled=False)
    with pytest.raises(TaxLedgerError, match="Offen: 0976 "):
        _switch(books, 2027, enabled=False)
    _record(
        books, 2027, lines=[_debit(books, "rent", "10"), _credit(books, "loss_accrual", "10")]
    )
    status = _switch(books, 2028, enabled=False)
    assert status["enabled"] is False
    assert status["spans"][0]["until_before_label"] == "2028"
    with pytest.raises(TaxLedgerError, match="nicht eingeschaltet"):
        _switch(books, 2028, enabled=False)
    # Wieder einschalten hebt das Ausschalten auf; früher einschalten verlängert nach vorn.
    assert _switch(books, 2028)["spans"] == [
        {
            "from_fiscal_year_id": _year(books, 2026).id, "from_label": "2026",
            "until_before_fiscal_year_id": None, "until_before_label": None,
        }
    ]
    assert _switch(books, 2025)["spans"][0]["from_label"] == "2025"
    assert len(db.scalars(select(TaxLedgerYear)).all()) == 1


def test_opening_difference_belongs_to_the_first_year(db) -> None:
    books = Books(db)
    _year(books, 2025)
    _switch(books)
    opening = {"kind": "opening_difference", "lines": [_debit(books, "loss_accrual", "10")]}
    with pytest.raises(TaxLedgerError, match=r"erste Jahr des Steuerbuchs \(2026\)"):
        _record(books, 2027, **opening)
    _record(books, **opening)
    with pytest.raises(TaxLedgerError, match="Eröffnungsunterschied erfasst"):
        _switch(books, 2025)


def test_unsupported_companies_and_filed_returns_cannot_switch_on(db) -> None:
    foreign = Books(db, name="Dollar GmbH")
    foreign.company.currency_code = "USD"
    db.commit()
    with pytest.raises(TaxLedgerError, match="in Euro"):
        _switch(foreign)
    db.rollback()

    broken = Books(db, name="Abweichend GmbH")
    broken.fiscal_year.end_date = date(2027, 6, 30)
    db.commit()
    with pytest.raises(TaxLedgerError, match="am 31.12. endet"):
        _switch(broken)
    db.rollback()

    books = Books(db)
    sheet = save_e_balance_sheet(
        session=db, company_id=books.company.id, fiscal_year_id=books.fiscal_year.id,
        values=profit(books), confirmed=True, changed_by="pytest",
    )
    sheet.status = "uebermittelt"
    db.commit()
    with pytest.raises(TaxLedgerError, match="Schon abgegeben: E-Bilanz 2026"):
        _switch(books)
    db.rollback()
    assert _switch(books, 2027)["enabled"] is True


# --- Sperre der Steuermeldungen -----------------------------------------------------------------


def _saved_filings(books: Books) -> tuple[EBalanceSheet, IncomeTaxReturn]:
    values = profit(books)
    sheet = save_e_balance_sheet(
        session=books.db, company_id=books.company.id, fiscal_year_id=books.fiscal_year.id,
        values=values, confirmed=True, changed_by="pytest",
    )
    trade_tax = save_trade_tax_declaration(
        session=books.db, company_id=books.company.id, year=books.year,
        values={
            "legal_form": "gmbh", "business_purpose": "Softwareentwicklung",
            "municipality_postal_code": "12345", "municipality_city": "Musterstadt",
            "municipality_multiplier": "400", "net_income": "50000",
            "income_tax_expense": "7500", "trade_tax_expense": "0", "special_cases": [],
        },
        confirmed=True, changed_by="pytest",
    )
    return sheet, trade_tax


def test_every_tax_filing_names_the_reason(app, db) -> None:
    books = Books(db, year=2025)
    sheet, trade_tax = _saved_filings(books)
    assert preflight_trade_tax_return(
        session=db, income_tax_return_id=trade_tax.id, config=app.config, **CHECK
    )["errors"] == []
    _year(books, 2026)
    _switch(books, 2025)
    company_id = books.company.id

    calls = [
        lambda year, year_id: trade_tax_declaration_proposal(
            session=db, company_id=company_id, year=year
        ),
        lambda year, year_id: corporate_tax_declaration_proposal(
            session=db, company_id=company_id, year=year
        ),
        lambda year, year_id: compute_e_balance_sheet(
            session=db, company_id=company_id, fiscal_year_id=year_id, values=books.values()
        ),
        *(
            lambda year, year_id, kind=kind: compute_income_tax_return(
                session=db, company_id=company_id, tax_type=kind, year=year
            )
            for kind in ("corporate_income", "trade_tax")
        ),
    ]
    for call in calls:
        for year in (2025, 2026):
            with pytest.raises(IncomeTaxError, match="Gesperrt: .* ab 2025 ein Steuerbuch"):
                call(year, _year(books, year).id)

    for errors in (
        preflight_trade_tax_return(
            session=db, income_tax_return_id=trade_tax.id, config=app.config, **CHECK
        )["errors"],
        preflight_e_balance_sheet(
            session=db, e_balance_sheet_id=sheet.id, config=app.config, **CHECK
        )["errors"],
    ):
        assert any("Gesperrt: " in error for error in errors)
    with pytest.raises(ElsterError, match="Gesperrt: .* Die Gewerbesteuererklärung"):
        submit_trade_tax_return(
            session=db, income_tax_return_id=trade_tax.id, config=app.config, **SEND
        )
    with pytest.raises(ElsterError, match="Gesperrt: .* Die E-Bilanz"):
        submit_e_balance_sheet(
            session=db, e_balance_sheet_id=sheet.id, config=app.config, **SEND
        )


def test_corporate_tax_return_cannot_be_checked_or_sent(app, db) -> None:
    company = kst_seed(db)
    item = kst_save(db, company)
    fiscal_year = db.scalar(select(FiscalYear).where(FiscalYear.company_id == company.id))
    if fiscal_year is None:
        fiscal_year = FiscalYear(
            tenant_id=company.tenant_id, company_id=company.id, label=str(item.date_to.year),
            start_date=item.date_from, end_date=item.date_to,
        )
        db.add(fiscal_year)
        db.commit()
    scope = {"session": db, "income_tax_return_id": item.id, "config": app.config}
    assert preflight_corporate_tax_return(**scope, **CHECK)["errors"] == []
    set_tax_ledger_year(
        session=db, company_id=company.id, fiscal_year_id=fiscal_year.id, enabled=True,
        changed_by="pytest",
    )
    assert "Gesperrt: " in preflight_corporate_tax_return(**scope, **CHECK)["errors"][0]
    with pytest.raises(ElsterError, match="Gesperrt: .* Die Körperschaftsteuererklärung"):
        submit_corporate_tax_return(**scope, **SEND)


def test_years_before_the_tax_ledger_stay_open(db) -> None:
    books = Books(db, year=2025)
    values = profit(books)
    _switch(books, 2026)
    scope = {"session": db, "company_id": books.company.id}
    assert trade_tax_declaration_proposal(year=2025, **scope)
    assert compute_e_balance_sheet(
        fiscal_year_id=books.fiscal_year.id, values=values, **scope
    )
    with pytest.raises(IncomeTaxError, match="ab 2026 ein Steuerbuch"):
        trade_tax_declaration_proposal(year=2026, **scope)


# --- Hauptbuch bleibt unberührt -----------------------------------------------------------------


def _ledger_outputs(books: Books) -> str:
    """Alles, was aus dem Hauptbuch entsteht, in vergleichbarer Form."""
    db, company_id = books.db, books.company.id
    span = {"date_from": books.on(1, 1), "date_to": books.on(12, 31)}
    reports = [
        balance_sheet_for_company(session=db, company_id=company_id, date_to=span["date_to"]),
        income_statement_for_company(session=db, company_id=company_id, **span),
        trial_balance_for_company(session=db, company_id=company_id, **span),
    ]
    entries = db.scalars(
        select(JournalEntry).where(JournalEntry.company_id == company_id).order_by(JournalEntry.id)
    ).all()
    hashes = [(item.id, item.content_hash) for item in entries]
    assert all(item.content_hash for item in entries)
    datev = build_datev_export(
        session=db, company_id=company_id, generated_at=datetime(2027, 1, 2, tzinfo=timezone.utc)
    )
    return json.dumps([json_ready(reports), hashes, datev], default=str, sort_keys=True)


def test_general_ledger_outputs_do_not_change(db) -> None:
    books = Books(db)
    values = profit(books)
    sheet = save_e_balance_sheet(
        session=db, company_id=books.company.id, fiscal_year_id=books.fiscal_year.id,
        values=values, confirmed=True, changed_by="pytest",
    )

    def compute() -> dict:
        return compute_e_balance_sheet(
            session=db, company_id=books.company.id, fiscal_year_id=books.fiscal_year.id,
            values=values,
        )

    def record() -> str:
        return build_ebilanz_elster_xml(
            sheet=sheet, company=books.company, created_on=date(2027, 1, 2),
            options=ElsterXmlOptions(hersteller_id="12345"),
        )

    finalize_journal_entries_until(
        session=db, company_id=books.company.id, up_to_date=date(2026, 12, 31), changed_by="pytest"
    )
    before, computed, xml = _ledger_outputs(books), compute(), record()
    # Ein Steuerbuch ab dem Folgejahr lässt dieses Jahr samt E-Bilanz unverändert.
    _switch(books, 2027)
    assert (_ledger_outputs(books), compute(), record()) == (before, computed, xml)
    # Auch Sätze im selben Jahr erreichen Journal, Berichte und DATEV-Export nicht.
    _switch(books, 2026)
    _record(
        books, lines=[_debit(books, "loss_accrual", "999"), _credit(books, "rent", "999")]
    )
    assert _ledger_outputs(books) == before


# --- Prüferexport und Integrität ----------------------------------------------------------------


def test_audit_export_contains_the_tax_ledger(db) -> None:
    books = Books(db)
    _switch(books)
    lines = [_debit(books, "loss_accrual", "10"), _credit(books, "rent", "10")]
    kept, removed = _record(books, lines=lines), _record(books, lines=lines)
    delete_tax_adjustment(
        session=db, company_id=books.company.id, adjustment_id=removed.id, changed_by="pytest"
    )
    other = Books(db, name="Andere GmbH")
    _switch(other)
    _record(other, lines=lines)

    package = build_audit_export_package(
        session=db, company_id=books.company.id, generated_at=datetime.now(timezone.utc)
    )
    with zipfile.ZipFile(io.BytesIO(package.payload)) as archive:
        def table(name: str) -> list[dict]:
            return json.loads(archive.read(f"data/{name}.json"))

        assert [row["is_enabled"] for row in table("tax_ledger_years")] == [True]
        assert [row["id"] for row in table("tax_adjustments")] == [kept.id]
        assert len(table("tax_adjustment_lines")) == 2
        assert [row["action"] for row in table("tax_adjustment_history")] == [
            "enabled", "created", "created", "deleted",
        ]


def _tax_issues(db, books: Books) -> list[str]:
    result = verify_compliance_integrity(session=db, company_id=books.company.id)
    return [issue.code for issue in result.issues if issue.area == "tax_adjustment"]


def test_integrity_check_finds_manipulated_adjustments(db) -> None:
    books = Books(db)
    _switch(books)
    item = _record(
        books, lines=[_debit(books, "loss_accrual", "10"), _credit(books, "rent", "10")]
    )
    assert _tax_issues(db, books) == []
    item.lines[0].debit_amount = D("11")
    db.commit()
    assert _tax_issues(db, books) == ["unbalanced"]
    item.lines[0].debit_amount = D("10")
    item.lines[1].account = books.accounts["retained"]
    db.commit()
    assert _tax_issues(db, books) == ["equity_account"]
    item.lines[1].account = Books(db, name="Andere GmbH").accounts["rent"]
    db.commit()
    assert _tax_issues(db, books) == ["foreign_reference"]
    item.lines[1].account = books.accounts["rent"]
    db.delete(db.scalars(select(TaxLedgerYear)).one())
    db.commit()
    assert _tax_issues(db, books) == ["ledger_disabled"]


# --- Schnittstellen -----------------------------------------------------------------------------


def _world(app) -> dict:
    """Zwei Mandanten; je Rolle ein Benutzer."""
    with app.extensions["db_session_factory"]() as db:
        books, foreign = Books(db), Books(db, name="Fremde GmbH")
        _with_loss_accrual(books)
        for username, role, tenant_id in (
            ("anna", "Buchhalter", books.company.tenant_id),
            ("paul", "Pruefer", books.company.tenant_id),
            ("fritz", "Buchhalter", foreign.company.tenant_id),
        ):
            db.add(
                User(
                    username=username, password_hash=hash_password("passwort1234"), role=role,
                    tenant_id=tenant_id, api_token_hash=hash_api_token(f"obk_{username}"),
                )
            )
        db.commit()
        return {
            "company_id": books.company.id,
            "fiscal_year_id": books.fiscal_year.id,
            "foreign_year_id": foreign.fiscal_year.id,
        }


def _headers(username: str) -> dict[str, str]:
    return {"Authorization": f"Bearer obk_{username}"}


ENTRY = {
    "kind": "impending_losses",
    "description": "Verlust aus Mietvertrag",
    "reason": "Steuerlich verboten",
    "tax_value": {"account_code": "0976", "amount": "0", "counter_account_code": "4210"},
}


def test_api_flow_rights_and_tenant_scope(tmp_path: Path) -> None:
    app = _app(tmp_path, API_REQUIRE_AUTH=True)
    world = _world(app)
    client = app.test_client()
    scope = {key: world[key] for key in ("company_id", "fiscal_year_id")}
    url = "/api/v1/tax-ledger"

    def post(path: str, body: dict, user: str = "anna"):
        return client.post(f"{url}{path}", json=body, headers=_headers(user))

    def get(path: str, user: str = "anna", base: str = url, **more):
        return client.get(f"{base}{path}", query_string={**scope, **more}, headers=_headers(user))

    on = {**scope, "enabled": True}
    assert post("/years", on, "paul").status_code == 403
    assert post("/years", on, "fritz").status_code == 404
    assert post("/years", {**on, "fiscal_year_id": world["foreign_year_id"]}).status_code == 404
    assert post("/years", {**on, "enabled": "yes"}).status_code == 422
    assert post("/years", {**on, "extra": 1}).status_code == 400
    assert post("/years", {"enabled": True}).status_code == 400
    assert post("/adjustments", {**scope, **ENTRY}).status_code == 422
    assert post("/years", on).get_json()["enabled"] is True

    assert post("/adjustments", {**scope, **ENTRY}, "paul").status_code == 403
    assert post("/adjustments", {**scope, **ENTRY}, "fritz").status_code == 404
    created = post("/adjustments", {**scope, **ENTRY})
    assert created.status_code == 201, created.get_json()
    item = created.get_json()
    assert item["result_effect"] == "3000.00"
    path = f"/adjustments/{item['id']}"
    assert post(path, {"reason": "x"}, "paul").status_code == 403
    assert post(path, {"reason": "x"}, "fritz").status_code == 404
    assert post(path, {"company_id": 1}).status_code == 400
    assert post(path, {"reason": ""}).status_code == 422
    assert post(path, {"reason": "Neu"}).get_json()["changed"] is True
    assert post(path, {"reason": "Neu"}).get_json()["changed"] is False
    rejected = post("/adjustments", {**scope, **ENTRY, "kind": "investment_deduction"})
    assert rejected.status_code == 422
    assert "§ 7g Abs. 1" in rejected.get_json()["error"]

    status = get("", "paul").get_json()
    assert status["enabled"] and len(status["kinds"]) == len(topic_catalog())
    assert set(status["not_in_tax_ledger"]) == set(OFF_BALANCE_TOPICS)
    assert get("", "fritz").status_code == 404
    assert len(get("/adjustments", "paul").get_json()["adjustments"]) == 1
    report = get("/reconciliation", "paul").get_json()
    assert report["balancing_item"]["closing"] == "3000.00"
    assert get("/reconciliation", "fritz").status_code == 404

    exports = "/api/v1/exports"
    for report_kind, title in ((None, "Überleitungsrechnung"), ("balance_sheet", "Steuerbilanz")):
        more = {"report": report_kind} if report_kind else {}
        response = get("/tax-ledger.csv", "paul", exports, **more)
        assert response.status_code == 200
        assert response.get_data(as_text=True).startswith(title)
        pdf = get("/tax-ledger.pdf", "paul", exports, **more)
        assert pdf.mimetype == "application/pdf" and pdf.data.startswith(b"%PDF")
        content = " ".join(page.extract_text() for page in PdfReader(io.BytesIO(pdf.data)).pages)
        assert title in content and "3.000,00" in content
    assert get("/tax-ledger.csv", "paul", exports, report="x").status_code == 400
    assert get("/tax-ledger.pdf", "fritz", exports).status_code == 404

    assert post(f"{path}/delete", {}, "paul").status_code == 403
    assert post(f"{path}/delete", {}, "fritz").status_code == 404
    assert post(f"{path}/delete", {"reason": "Test"}).get_json()["deleted"] is True
    assert post(f"{path}/delete", {}).status_code == 404
    assert post("/years", {**scope, "enabled": False}).get_json()["enabled"] is False


def test_csv_reports_add_up(db) -> None:
    books = Books(db)
    _with_loss_accrual(books)
    _switch(books)
    _record(
        books, description="=SUMME(A1)",
        lines=[_debit(books, "loss_accrual", "3000"), _credit(books, "rent", "3000")],
    )
    report = _report(books)
    rows = list(csv.reader(io.StringIO(tax_ledger_csv(report, BALANCE_SHEET))))
    totals = {row[1]: [D(cell) for cell in row[2:]] for row in rows if "Summe" in str(row[1:2])}
    assert totals["Summe Aktiva"] == [
        report["balance_sheet"]["totals"]["commercial"]["assets"], 0, 0,
        report["balance_sheet"]["totals"]["tax"]["assets"],
    ]
    for label in ("Summe Fremdkapital", "Summe Eigenkapital", "Summe Passiva"):
        commercial, previous, current, tax = totals[label]
        assert commercial + previous + current == tax
    assert totals["Summe Passiva"][3] == totals["Summe Aktiva"][3]
    text_rows = tax_ledger_csv(report, RECONCILIATION)
    assert "Rückstellung für drohende Verluste: =SUMME(A1)" in text_rows
    assert "\n=" not in text_rows


def test_mcp_tools_reach_the_api(tmp_path: Path) -> None:
    app = _app(tmp_path, API_REQUIRE_AUTH=True)
    world = _world(app)
    scope = {key: world[key] for key in ("company_id", "fiscal_year_id")}
    with app.extensions["db_session_factory"]() as db:
        user = db.scalars(select(User).where(User.username == "anna")).one()
        api_user = {key: getattr(user, key) for key in ("id", "username", "role", "tenant_id")}
    server = MCPServer(http=InProcessApiClient(app, api_user=api_user, global_access=False))

    def call(tool: str, /, **arguments) -> dict:
        response = server.handle(
            {
                "jsonrpc": "2.0", "id": 1, "method": "tools/call",
                "params": {"name": tool, "arguments": arguments},
            }
        )
        result = response["result"]
        assert not result.get("isError"), result
        return json.loads(result["content"][0]["text"])

    assert call("set_tax_ledger_year", enabled=True, **scope)["enabled"]
    item = call("create_tax_adjustment", **scope, **ENTRY)
    listed = call("list_tax_adjustments", company_id=scope["company_id"])
    assert [row["id"] for row in listed["adjustments"]] == [item["id"]]
    assert call("update_tax_adjustment", adjustment_id=item["id"], reason="Neu")["changed"]
    assert call("get_tax_reconciliation", **scope)["balancing_item"]["closing"] == "3000.00"
    assert call("delete_tax_adjustment", adjustment_id=item["id"], reason="Test")["deleted"]


def test_chat_reads_freely_confirms_changes_and_never_switches() -> None:
    for name in ("get_tax_reconciliation", "list_tax_adjustments"):
        assert not chat_tool_blocked(name) and not chat_tool_requires_confirmation(name)
    for name in ("create_tax_adjustment", "update_tax_adjustment", "delete_tax_adjustment"):
        assert not chat_tool_blocked(name) and chat_tool_requires_confirmation(name)
    assert chat_tool_blocked("set_tax_ledger_year")


# --- Oberfläche ---------------------------------------------------------------------------------


def _login(app, username: str):
    client = app.test_client()
    client.post("/auth/login", data={"username": username, "password": "passwort1234"})
    return client


def _page(response) -> str:
    assert response.status_code == 200, response.status_code
    return re.sub(r"\s+", " ", response.get_data(as_text=True))


def test_page_flow(tmp_path: Path) -> None:
    app = _app(tmp_path)
    world = _world(app)
    scope = {key: world[key] for key in ("company_id", "fiscal_year_id")}
    anna, paul, fritz = (_login(app, name) for name in ("anna", "paul", "fritz"))

    def post(client, path: str, **data):
        return client.post(f"/steuerbilanz{path}", data={**scope, **data}, follow_redirects=True)

    page = _page(anna.get("/steuerbilanz", query_string=scope))
    assert "zugleich die Steuerbilanz" in page and "Ab 2026 einschalten" in page
    assert "einschalten</button>" not in _page(paul.get("/steuerbilanz", query_string=scope))
    assert "Muster GmbH" not in _page(fritz.get("/steuerbilanz", query_string=scope))

    assert "Bitte bestätigen" in _page(post(anna, "/einschalten", enabled="1"))
    page = _page(post(anna, "/einschalten", enabled="1", confirmed="1"))
    assert "Das Steuerbuch ist eingeschaltet." in page and "Steuerbuch ab 2026" in page

    form = {
        "kind": "impending_losses", "description": "Mietvertrag „Halle“", "legal_basis": "",
        "reason": "Steuerlich verboten", "value_account_code": "0976",
        "value_amount": "1.000,50", "value_counter_account_code": "4210",
        "line_account_code": ["", ""], "line_debit_amount": ["", ""],
        "line_credit_amount": ["", ""],
    }
    failed = _page(post(anna, "/saetze", **{**form, "value_amount": "3.000,00"}))
    assert "Ein Satz ist nicht nötig" in failed and "Mietvertrag „Halle“" in failed
    page = _page(post(anna, "/saetze", **form))
    assert "ist gespeichert" in page and "1.999,50" in page
    assert "Abweichende Abschreibungen erfassen Sie am Anlagegut" in page
    with app.extensions["db_session_factory"]() as db:
        item_id = db.scalars(select(TaxAdjustment.id)).one()

    page = _page(anna.get("/steuerbilanz", query_string={**scope, "edit": item_id}))
    assert 'value="1.999,50"' in page and "Satz ändern" in page
    lines = {
        "line_account_code": ["0976 Rückstellungen", "4210"],
        "line_debit_amount": ["3.000,00", ""], "line_credit_amount": ["", "3.000,00"],
        "value_account_code": "", "value_amount": "", "value_counter_account_code": "",
    }
    page = _page(post(anna, "/saetze", **{**form, **lines}, adjustment_id=item_id))
    assert "Stand am Jahresende" in page and "3.000,00" in page
    # Ein neuer steuerlicher Wert ersetzt die vorbelegten Zeilen; beim Anlegen geht nur ein Weg.
    both = {**form, **lines, "value_account_code": "0976", "value_amount": "500",
            "value_counter_account_code": "4210"}
    assert "2.500,00" in _page(post(anna, "/saetze", **both, adjustment_id=item_id))
    assert "entweder den Wert laut Steuerbilanz" in _page(post(anna, "/saetze", **both))
    assert "Satz erfassen" not in _page(paul.get("/steuerbilanz", query_string=scope))

    assert "erlaubt nur Lesezugriff" in _page(post(paul, f"/saetze/{item_id}/loeschen"))
    assert post(fritz, f"/saetze/{item_id}/loeschen").status_code in (403, 404)
    assert anna.get("/steuerbilanz", query_string={**scope, "edit": 999}).status_code == 404
    with app.extensions["db_session_factory"]() as db:
        assert db.scalars(select(TaxAdjustment.id)).one() == item_id
    # Die gesperrte E-Bilanz nennt den Grund.
    assert "Gesperrt: " in _page(anna.get("/e-bilanz", query_string=scope))

    page = _page(post(anna, f"/saetze/{item_id}/loeschen"))
    assert "Noch keine Unterschiede erfasst" in page
    assert "ausgeschaltet" in _page(post(anna, "/einschalten", enabled="0"))


# --- Migration ----------------------------------------------------------------------------------


def test_migration_roundtrip(tmp_path: Path) -> None:
    url = f"sqlite+pysqlite:///{tmp_path / 'migration.db'}"
    with create_session_factory(url)() as db:
        Books(db)
    engine = create_engine(url)
    config = _alembic_config(engine)
    names = {"tax_ledger_year", "tax_adjustment", "tax_adjustment_line"}
    assert names <= set(inspect(engine).get_table_names())
    command.downgrade(config, "20261225_0082")
    assert not names & set(inspect(engine).get_table_names())
    command.upgrade(config, "head")
    assert names <= set(inspect(engine).get_table_names())
    with engine.connect() as connection:
        assert connection.execute(text("SELECT count(*) FROM company")).scalar_one() == 1
