"""KSt, GewSt und Schätzung aus der Steuerbilanz, Prüfsumme und Sperren (ADR-016)."""

from __future__ import annotations

import json
from datetime import date
from decimal import Decimal
from pathlib import Path

import pytest
from sqlalchemy import select

from app.services.corporate_tax import (
    compute_corporate_tax_declaration,
    corporate_tax_declaration_proposal,
    corporate_tax_ledger_problem,
    save_corporate_tax_declaration,
)
from app.services.elster import ElsterError, preflight_trade_tax_return, submit_trade_tax_return
from app.services.elster_gewst_xml import gewst_datenart_version
from app.services.elster_kst_xml import kst_datenart_version
from app.services.fixed_assets import dispose_fixed_asset
from app.services.income_taxes import (
    IncomeTaxConflict,
    IncomeTaxError,
    compute_income_tax_return,
    corporate_tax_rate,
    save_income_tax_return,
)
from app.services.internal_api import InProcessApiClient
from app.services.mcp_server import MCPServer
from app.services.periods import close_fiscal_year
from app.services.reports import income_statement_for_company
from app.services.tax_ledger import delete_tax_adjustment, update_tax_adjustment
from app.services.trade_tax import (
    TradeTaxInputs,
    compute_trade_tax_declaration,
    save_trade_tax_declaration,
    trade_tax_declaration_proposal,
    trade_tax_ledger_problem,
)
from domain.models import FiscalYear, User
from tests.ebilanz_cases import Books, profit
from tests.test_asset_tax import DIGITAL, SPECIAL, _asset, _depreciate, _post, _value
from tests.test_elster_gewst import BASE as TRADE_TAX_BASE
from tests.test_elster_gewst import ERIC_LIBRARY
from tests.test_elster_gewst import _build as build_trade_tax_xml
from tests.test_elster_gewst import _seed as seed_company
from tests.test_elster_kst import BASE as CORPORATE_TAX_BASE
from tests.test_elster_kst import _build as build_corporate_tax_xml
from tests.test_tax_ledger import (
    CHECK,
    SEND,
    _app,
    _credit,
    _debit,
    _headers,
    _login,
    _record,
    _report,
    _switch,
    _with_loss_accrual,
    _world,
    _year,
)

D = Decimal


@pytest.fixture()
def app(tmp_path: Path):
    return _app(tmp_path)


@pytest.fixture()
def db(app):
    with app.extensions["db_session_factory"]() as session:
        yield session


@pytest.fixture()
def books(db) -> Books:
    """Gewinn 42.500 € nach 7.500 € Steuern und 3.000 € Drohverlust; steuerlich 3.000 € mehr."""
    result = Books(db)
    _with_loss_accrual(result)
    _switch(result)
    _loss_adjustment(result, 2026)
    return result


def _loss_adjustment(books: Books, year: int, amount: str = "3000", *, release: bool = False):
    """Die Drohverlustrückstellung gibt es steuerlich nicht (§ 5 Abs. 4a EStG)."""
    sides = (_debit, _credit) if not release else (_credit, _debit)
    lines = [sides[0](books, "loss_accrual", amount), sides[1](books, "rent", amount)]
    return _record(books, year, lines=lines)


def _trade_values(**changes) -> dict[str, object]:
    values = {**TRADE_TAX_BASE, "income_tax_expense": "7500", "trade_tax_expense": "0"}
    values.pop("net_income")
    return {**values, **changes}


def _corporate_values(**changes) -> dict[str, object]:
    values = {
        **CORPORATE_TAX_BASE,
        "corporate_tax_expense": "7500",
        "solidarity_surcharge_expense": "0",
        "trade_tax_expense": "0",
    }
    values.pop("net_income")
    return {**values, **changes}


def _trade(books: Books, year: int = 2026, **changes) -> dict:
    return compute_trade_tax_declaration(
        session=books.db, company_id=books.company.id, year=year, values=_trade_values(**changes)
    )


def _corporate(books: Books, year: int = 2026, **changes) -> dict:
    return compute_corporate_tax_declaration(
        session=books.db, company_id=books.company.id, year=year,
        values=_corporate_values(**changes),
    )


def _estimate(books: Books, kind: str, year: int = 2026, add="0", less="0", **more) -> dict:
    return compute_income_tax_return(
        session=books.db, company_id=books.company.id, year=year, tax_type=kind,
        additions=[{"amount": add}], reductions=[{"amount": less}],
        **({"municipality_multiplier": "400"} if kind == "trade_tax" else {}), **more,
    )


def _amounts(result: dict) -> dict[str, Decimal]:
    return {row["code"]: D(row["amount"]) for row in result["calculation"]["rows"]}


def _save(books: Books, year: int = 2026, **changes):
    return save_trade_tax_declaration(
        session=books.db, company_id=books.company.id, year=year,
        values=_trade_values(**changes), confirmed=True, changed_by="pytest",
    )


def _save_corporate(books: Books, year: int = 2026, **changes):
    return save_corporate_tax_declaration(
        session=books.db, company_id=books.company.id, year=year,
        values=_corporate_values(**changes), confirmed=True, changed_by="pytest",
    )


# --- Beispiel aus dem Phasenplan ----------------------------------------------------------------

# Jahr: (Ergebnis vor Steuern HB, Unterschied, nicht abziehbar, IAB, Hinzurechnung,
#        GewSt, KSt, SolZ, Jahresüberschuss HB, Jahresüberschuss StB)
EXAMPLE = {
    2026: ("40000", "-3616.67", "300", "2000", "0",
           "4844.00", "5202.00", "286.11", "29667.89", "26051.22"),
    2027: ("35000", "-3660.00", "250", "0", "2000",
           "4688.00", "5038.00", "277.09", "24996.91", "21336.91"),
    2028: ("45000", "2183.00", "400", "0", "0",
           "6648.00", "6661.00", "366.35", "31324.65", "33507.65"),
}


def _commercial_net_income(books: Books, year: int) -> Decimal:
    return income_statement_for_company(
        session=books.db, company_id=books.company.id, date_from=date(year, 1, 1),
        date_to=date(year, 12, 31), include_closing_entries=True,
    )["totals"]["net_income"]


def _example_goods(books: Books) -> dict[str, object]:
    """Die vier Güter des Beispiels mit ihren steuerlichen Werten."""
    books.open_with_capital()
    _switch(books)
    books.accounts["trade_tax"] = books.account(
        "4320" if books.chart == "skr03" else "7610", "Gewerbesteuer", "expense"
    )
    goods = {
        "A": _asset(books, "A", "6000", date(2026, 7, 15), 120),
        "B": _asset(books, "B", "2400", date(2026, 10, 5)),
        "C": _asset(books, "C", "1500", date(2026, 11, 20)),
        "E": _asset(books, "E", "10000", date(2027, 1, 4), 96, account="machines"),
    }
    _value(
        books, goods["A"], method="degressive", useful_life_months=120, degressive_rate="30",
        **SPECIAL,
    )
    _value(books, goods["B"], **DIGITAL)
    _value(books, goods["C"], **DIGITAL)
    _value(
        books, goods["E"], method="linear", useful_life_months=96, cost_reduction="2000",
        income_addition="2000", business_use_confirmed=True,
    )
    return goods


def _book_example_year(books: Books, goods: dict, year: int) -> None:
    """Alle Buchungen und steuerlichen Werte des Jahres vor den Ertragsteuern."""
    books.year = year
    for name, asset in goods.items():
        if asset.acquisition_date.year <= year and not (name == "B" and year == 2028):
            _depreciate(books, asset, year)
    if year == 2026:
        books.book(books.on(12, 30), ("rent", "3000"), ("loss_accrual", "-3000"))
        _loss_adjustment(books, year)
    if year == 2027:
        books.book(books.on(6, 30), ("loss_accrual", "3000"), ("rent", "-3000"))
        _loss_adjustment(books, year, release=True)
    if year == 2028:
        dispose_fixed_asset(
            session=books.db, fixed_asset_id=goods["B"].id, disposal_date=date(2028, 6, 15),
            changed_by="pytest",
        )
    _post(books, year)
    missing = D(EXAMPLE[year][0]) - _commercial_net_income(books, year)
    books.book(books.on(12, 29), ("bank", missing), ("revenue", -missing))


def _book_example_taxes(books: Books, year: int) -> None:
    trade_tax, corporate_tax, surcharge = map(D, EXAMPLE[year][5:8])
    books.book(
        books.on(12, 31), ("corporate_tax", corporate_tax + surcharge), ("trade_tax", trade_tax),
        ("tax_accrual", -(corporate_tax + surcharge + trade_tax)), text="Steuerrückstellung",
    )


def _example_inputs(year: int) -> tuple[dict[str, object], dict[str, object]]:
    """Angaben für Gewerbe- und Körperschaftsteuererklärung des Jahres."""
    non_deductible, deduction, reversal = EXAMPLE[year][2:5]
    trade_tax, corporate_tax, surcharge = EXAMPLE[year][5:8]
    shared = {
        "other_non_deductible": non_deductible, "trade_tax_expense": trade_tax,
        "investment_deduction": deduction,
    }
    trade = {
        **shared, "income_tax_expense": str(D(corporate_tax) + D(surcharge)),
        "investment_deduction_reversal": reversal,
    }
    corporate = {
        **shared, "corporate_tax_expense": corporate_tax,
        "solidarity_surcharge_expense": surcharge,
        "investment_deduction_reversals": {"2026": "2000"} if D(reversal) else {},
    }
    return trade, corporate


@pytest.mark.parametrize("chart", ["skr03", "skr04"])
def test_example_from_the_plan(db, chart: str) -> None:
    books = Books(db, chart=chart)
    goods = _example_goods(books)
    expected_equity = D("40000.00")
    for year, row in EXAMPLE.items():
        before_taxes, difference, non_deductible, deduction, reversal = map(D, row[:5])
        trade_tax, corporate_tax, surcharge, commercial, tax = map(D, row[5:])
        _book_example_year(books, goods, year)

        # Schätzung vor der Rückstellung, danach mit gebuchten Steuern: dieselbe Steuer.
        def estimates(booked: Decimal, year=year, add=non_deductible + reversal, less=deduction):
            return [
                _estimate(books, kind, year, str(add + booked), str(less))
                for kind in ("trade_tax", "corporate_income")
            ]

        first = [_amounts(item) for item in estimates(D(0))]
        assert first[0]["trade_tax"] == trade_tax
        assert first[1]["corporate_tax"] == corporate_tax
        assert first[1]["solidarity_surcharge"] == surcharge
        assert first[1]["taxable_income"] == (
            before_taxes + difference + non_deductible + reversal - deduction
        )
        _book_example_taxes(books, year)
        taxes = corporate_tax + surcharge + trade_tax
        assert [_amounts(item) for item in estimates(taxes)] == first

        # Überleitung, Schätzung und beide Erklärungen nennen denselben Wert.
        report = _report(books, year)["result"]
        assert (report["commercial_net_income"], report["difference"], report["tax_net_income"]) \
            == (commercial, difference, tax)
        trade_inputs, corporate_inputs = _example_inputs(year)
        trade = _trade(books, year, **trade_inputs)
        assert D(trade["basis"]["net_income"]) == tax
        assert _amounts(trade)["trade_tax"] == trade_tax
        assert trade["warnings"] == []
        if year <= 2027:
            corporate = _corporate(books, year, **corporate_inputs)
            assert D(corporate["basis"]["net_income"]) == tax
            assert _amounts(corporate)["solidarity_surcharge"] == surcharge
            # Der Vordruck rundet je Zeile: Er darf höchstens einen Euro abweichen.
            assert 0 <= corporate_tax - _amounts(corporate)["corporate_tax"] <= 1
            assert corporate["declaration"]["tax_basis"] == trade["declaration"]["tax_basis"]
        basis = trade["declaration"]["tax_basis"]
        if year > 2026:
            assert D(basis["previous_equity"]) == expected_equity
        expected_equity += tax
        close_fiscal_year(
            session=db, fiscal_year_id=_year(books, year).id, changed_by="pytest"
        )
        # Der Jahresabschluss ändert nur den Ausweis, nicht die Grundlage der Erklärung.
        closed = _trade(books, year, investment_deduction_reversal=str(reversal))
        assert closed["declaration"]["tax_basis"] == basis


def test_tax_base_is_rounded_down_with_and_without_the_ledger(db) -> None:
    """R 14.1 Satz 3 GewStR: 1.172,50 € Messbetrag werden 1.172 €."""
    books = Books(db)
    books.open_with_capital()
    books.book(books.on(3, 1), ("bank", "33590"), ("revenue", "-33590"))
    for enabled in (False, True):
        if enabled:
            _switch(books)
        declared = _trade(
            books, income_tax_expense="0", **({} if enabled else {"net_income": "33590"})
        )
        for result in (_estimate(books, "trade_tax"), declared):
            amounts = _amounts(result)
            assert (amounts["tax_base_amount"], amounts["trade_tax"]) == (D("1172"), D("4688"))


def test_corporate_tax_rate_by_year(db) -> None:
    """§ 23 Abs. 1 KStG."""
    assert [corporate_tax_rate(year) for year in (2022, 2027, 2028, 2029, 2030, 2031, 2032, 2040)] \
        == [15, 15, 14, 13, 12, 11, 10, 10]
    books = Books(db, year=2028)
    books.book(books.on(3, 1), ("bank", "1000"), ("revenue", "-1000"))
    result = _estimate(books, "corporate_income", 2028)
    assert _amounts(result)["corporate_tax"] == D("140.00")
    assert result["calculation"]["rates"]["corporate_tax_percent"] == "14.00"
    assert "14 % KSt" in result["legal_basis"]["summary"]


# --- Eine Zahl ----------------------------------------------------------------------------------


def test_deviating_net_income_is_rejected(books, db) -> None:
    scope = {"session": db, "company_id": books.company.id, "year": 2026}
    assert _report(books)["result"]["tax_net_income"] == D("42500.00")
    for compute in (_trade, _corporate):
        assert compute(books)["basis"]["net_income"] == "42500.00"
        assert compute(books, net_income="42500")["basis"]["net_income"] == "42500.00"
        for wrong in ("39500", "42500.01"):
            with pytest.raises(IncomeTaxError, match="42.500,00 €; angegeben"):
                compute(books, net_income=wrong)
    with pytest.raises(IncomeTaxError, match="laut Steuerbilanz"):
        _save(books, net_income="39500")
    for proposal in (
        trade_tax_declaration_proposal(**scope), corporate_tax_declaration_proposal(**scope)
    ):
        assert proposal["inputs"]["net_income"] == "42500.00"
        assert proposal["booked_net_income"] == "39500.00"
        assert proposal["tax_basis"]["difference"] == "3000.00"


def test_estimate_always_includes_closing_entries(books) -> None:
    result = _estimate(books, "corporate_income", include_closing_entries=False)
    assert result["include_closing_entries"] is True
    assert result["basis"]["net_income"] == "42500.00"


def test_missing_tax_depreciation_blocks_the_calculation(books) -> None:
    asset = _asset(books, "A", "2400", date(2026, 10, 5))
    _value(books, asset, **DIGITAL)
    _depreciate(books, asset)
    for call in (_trade, _corporate, lambda item: _estimate(item, "trade_tax")):
        with pytest.raises(IncomeTaxError, match="Steuerliches Ergebnis 2026: .*fehlen"):
            call(books)
    _post(books)
    assert _trade(books)["basis"]["net_income"] == "40100.00"


def test_missing_fiscal_year_is_named(books, db) -> None:
    db.delete(_year(books, 2027))
    db.commit()
    with pytest.raises(IncomeTaxError, match="Wirtschaftsjahr 2027 anlegen"):
        _estimate(books, "trade_tax", 2027)


def test_equity_of_the_previous_year(books, db) -> None:
    """Vorjahr mit Steuerbuch: Handelsbilanz 79.500 € plus Ausgleichsposten 3.000 €."""
    books.year = 2027
    _year(books, 2027)
    paid = {
        "nominal_capital_previous_year": "25000",
        "distributions": [
            {"resolved_on": "2027-05-01", "paid_on": "2027-05-02", "amount": "1000"}
        ],
    }
    result = _corporate(books, 2027, **paid)["declaration"]
    assert result["inputs"]["equity_previous_year"] == "82500.00"
    assert result["result"]["distributable_profit"] == "57500.00"
    assert _corporate(books, 2027, **paid, equity_previous_year="82500")
    with pytest.raises(IncomeTaxError, match="82.500,00 €; angegeben sind 79.500,00 €"):
        _corporate(books, 2027, **paid, equity_previous_year="79500")
    # Ohne Ausschüttung fragt der Vordruck nicht danach.
    assert _corporate(books, 2027, equity_previous_year="0")
    proposal = corporate_tax_declaration_proposal(
        session=db, company_id=books.company.id, year=2027
    )
    assert proposal["inputs"]["equity_previous_year"] == "82500.00"


def test_equity_with_opening_difference_and_without_earlier_books(db) -> None:
    books = Books(db, year=2025)
    profit(books)
    books.year = 2026
    _switch(books)
    paid = {
        "nominal_capital_previous_year": "25000",
        "distributions": [
            {"resolved_on": "2026-05-01", "paid_on": "2026-05-02", "amount": "1000"}
        ],
    }
    assert _corporate(books, **paid)["declaration"]["tax_basis"]["previous_equity"] == "82500.00"
    # Der Unterschied bestand schon am Ende des Vorjahres.
    _record(books, kind="opening_difference", lines=[_credit(books, "machines", "500")])
    assert _corporate(books, **paid)["declaration"]["inputs"]["equity_previous_year"] == "82000.00"

    first = Books(db, name="Neu GmbH")
    first.open_with_capital()
    _switch(first)
    assert _corporate(first)["declaration"]["tax_basis"]["previous_equity"] is None
    with pytest.raises(IncomeTaxError, match="Eigenkapital laut Steuerbilanz"):
        _corporate(first, **paid)
    given = _corporate(first, **paid, equity_previous_year="40000")["declaration"]["inputs"]
    assert given["equity_previous_year"] == "40000.00"


# --- § 7g EStG ----------------------------------------------------------------------------------


def test_cost_reduction_needs_the_declared_addition(books) -> None:
    asset = _asset(books, "E", "10000", date(2026, 2, 4), 96)
    _value(
        books, asset, method="linear", useful_life_months=96, cost_reduction="2000",
        income_addition="2000", business_use_confirmed=True,
    )
    _depreciate(books, asset)
    _post(books)
    message = "um 2.000,00 € gekürzt, hinzugerechnet sind nur"
    for declared in ("0", "1999.99"):
        with pytest.raises(IncomeTaxError, match=message):
            _trade(books, investment_deduction_reversal=declared)
        with pytest.raises(IncomeTaxError, match=message):
            _corporate(books, investment_deduction_reversals={"2025": declared})
    # Andere Hinzurechnungen ersetzen sie nicht.
    with pytest.raises(IncomeTaxError, match=message):
        _trade(books, other_non_deductible="5000")
    trade = _trade(books, investment_deduction_reversal="2000")
    corporate = _corporate(
        books, investment_deduction_reversals={"2024": "500", "2025": "1500"}
    )
    assert trade["declaration"]["result"]["profit"] == corporate["declaration"]["result"]["profit"]
    for add, warned in (("100", True), ("2000", False)):
        warnings = _estimate(books, "trade_tax", add=add)["warnings"]
        assert any(message in item for item in warnings) is warned


def test_trade_tax_fields_for_the_investment_deduction() -> None:
    """Ohne die neuen Felder bleiben die festgehaltenen Angaben, wie sie waren."""
    plain = TradeTaxInputs.parse(TRADE_TAX_BASE, year=2025)
    assert "investment_deduction" not in str(plain.as_json())
    given = TradeTaxInputs.parse(
        {**TRADE_TAX_BASE, "investment_deduction": "700", "investment_deduction_reversal": "200"},
        year=2025,
    )
    assert plain.profit_before_donations - given.profit_before_donations == 500
    assert TradeTaxInputs.parse(given.as_json(), year=2025) == given


# --- Prüfsumme und Sperre -----------------------------------------------------------------------


def test_changes_after_saving_outdate_the_version(books, db) -> None:
    adjustment = _loss_adjustment(books, 2026, "10")
    adjustment_id = adjustment["id"] if isinstance(adjustment, dict) else adjustment.id
    trade, corporate = _save(books), _save_corporate(books)

    def problems() -> list[str]:
        return [
            trade_tax_ledger_problem(db, trade), corporate_tax_ledger_problem(db, corporate)
        ]

    def outdated() -> bool:
        proposal = trade_tax_declaration_proposal(
            session=db, company_id=books.company.id, year=2026
        )
        flags = {"haben sich seit dem Festhalten geändert" in item for item in problems()}
        assert flags == {proposal["latest_is_outdated"]}
        return flags.pop()

    assert not outdated()
    assert all("noch nicht festgeschrieben" in item for item in problems())
    with pytest.raises(IncomeTaxConflict, match="genau diesen Angaben"):
        _save(books)

    # Nur der Text: kein Wert ändert sich.
    scope = {"session": db, "company_id": books.company.id, "adjustment_id": adjustment_id}
    update_tax_adjustment(**scope, values={"reason": "Anders begründet"}, changed_by="pytest")
    assert not outdated()
    # Gleiches Ergebnis, andere Salden im Hauptbuch.
    books.book(books.on(12, 1), ("cash", "5"), ("bank", "-5"))
    assert outdated()
    trade, corporate = _save(books), _save_corporate(books)
    assert trade.version == corporate.version == 2 and not outdated()
    delete_tax_adjustment(**scope, changed_by="pytest")
    assert outdated()


def test_checking_and_sending_stay_blocked(app, books, db) -> None:
    item = _save(books)
    scope = {"session": db, "income_tax_return_id": item.id, "config": app.config}
    errors = preflight_trade_tax_return(**scope, **CHECK)["errors"]
    assert len(errors) == 1 and "Gesperrt: Das Steuerbuch 2026 ist noch nicht" in errors[0]
    with pytest.raises(ElsterError, match="noch nicht festgeschrieben"):
        submit_trade_tax_return(**scope, **SEND)
    books.book(books.on(12, 1), ("cash", "5"), ("bank", "-5"))
    with pytest.raises(ElsterError, match="seit dem Festhalten geändert"):
        submit_trade_tax_return(**scope, **SEND)


def test_versions_from_before_or_after_the_ledger(db) -> None:
    books = Books(db)
    profit(books)
    item = _save(books, net_income="42500")
    assert "tax_basis" not in item.calculation["declaration"]
    assert trade_tax_ledger_problem(db, item) is None
    _switch(books)
    assert "vor dem Einschalten" in trade_tax_ledger_problem(db, item)
    item = _save(books)
    assert item.version == 2
    _switch(books, enabled=False)
    assert "ausgeschaltet" in trade_tax_ledger_problem(db, item)


def test_estimate_snapshot_keeps_its_basis(books, db) -> None:
    item = save_income_tax_return(
        session=db, company_id=books.company.id, year=2026, tax_type="corporate_income",
        declaration_type="declaration", changed_by="pytest",
    )
    assert item.calculation["tax_basis"]["net_income"] == "42500.00"
    assert len(item.calculation["tax_basis"]["fingerprint"]) == 64


# --- Echte ERiC-Prüfung (nur lokal, ohne Senden) ------------------------------------------------


@pytest.mark.skipif(not ERIC_LIBRARY, reason="OBH_TEST_ERIC_LIBRARY zeigt nicht auf ERiC")
def test_records_from_the_tax_balance_sheet_pass_real_eric(db, tmp_path: Path) -> None:
    """Die Datensätze selbst sind gültig; gesperrt ist nur der Weg dorthin."""
    from app.services.eric import EricClient

    company = seed_company(db)
    books = Books(db, year=2025)
    _with_loss_accrual(books)
    for column in ("tax_number", "tax_office_number", "street", "postal_code", "city"):
        setattr(books.company, column, getattr(company, column))
    db.commit()
    _switch(books, 2025)
    _loss_adjustment(books, 2025)
    trade = _save(books, 2025, investment_deduction="700", investment_deduction_reversal="200")
    corporate = _save_corporate(
        books, 2025, investment_deduction="700", investment_deduction_reversals={"2024": "200"}
    )
    assert trade.calculation["basis"]["net_income"] == "42500.00"
    with EricClient(ERIC_LIBRARY, tmp_path) as client:
        for xml, version in (
            (build_trade_tax_xml(trade), gewst_datenart_version(2025)),
            (build_corporate_tax_xml(corporate), kst_datenart_version(2025)),
        ):
            result = client.process(xml, version, send=False, hints=True)
            assert result.ok, (result.message, result.findings)


# --- Schnittstellen und Oberfläche --------------------------------------------------------------


def _ledger_world(tmp_path: Path):
    app = _app(tmp_path, API_REQUIRE_AUTH=True)
    world = _world(app)
    with app.extensions["db_session_factory"]() as db:
        from app.services.tax_ledger import create_tax_adjustment, set_tax_ledger_year

        scope = {
            "session": db, "company_id": world["company_id"],
            "fiscal_year_id": world["fiscal_year_id"], "changed_by": "pytest",
        }
        set_tax_ledger_year(**scope, enabled=True)
        create_tax_adjustment(
            **scope, kind="impending_losses", description="Verlust", reason="Test",
            lines=[
                {"account_code": "0976", "debit_amount": "1200"},
                {"account_code": "4210", "credit_amount": "1200"},
            ],
        )
        world["year"] = db.get(FiscalYear, world["fiscal_year_id"]).end_date.year
    return app, world


def test_api_and_mcp_use_the_tax_result(tmp_path: Path) -> None:
    app, world = _ledger_world(tmp_path)
    client = app.test_client()
    scope = {key: world[key] for key in ("company_id", "fiscal_year_id")}
    path = "/api/v1/income-tax-returns/trade-tax-declaration"
    proposal = client.get(path, query_string=scope, headers=_headers("anna")).get_json()
    basis = proposal["tax_basis"]
    assert basis["difference"] == "1200.00"
    wrong = {**scope, "inputs": _trade_values(net_income="1")}
    response = client.post(f"{path}/preview", json=wrong, headers=_headers("anna"))
    assert response.status_code == 422 and "laut Steuerbilanz" in response.get_json()["error"]

    with app.extensions["db_session_factory"]() as db:
        user = db.scalars(select(User).where(User.username == "anna")).one()
        api_user = {key: getattr(user, key) for key in ("id", "username", "role", "tenant_id")}
    server = MCPServer(http=InProcessApiClient(app, api_user=api_user, global_access=False))

    def call(tool: str, **arguments) -> dict:
        result = server.handle(
            {
                "jsonrpc": "2.0", "id": 1, "method": "tools/call",
                "params": {"name": tool, "arguments": arguments},
            }
        )["result"]
        assert not result.get("isError"), result
        return json.loads(result["content"][0]["text"])

    inputs = _trade_values(net_income=basis["net_income"], investment_deduction="10")
    preview = call("preview_trade_tax_declaration", **scope, inputs=inputs)
    assert preview["declaration"]["tax_basis"] == basis
    saved = call("create_trade_tax_declaration", **scope, inputs=inputs, confirmed=True)
    assert saved["calculation"]["declaration"]["inputs"]["investment_deduction"] == "10.00"
    estimate = call("preview_income_tax_return", **scope, tax_type="corporate_income")
    assert estimate["tax_basis"] == basis


def test_pages_show_the_origin_of_the_result(tmp_path: Path) -> None:
    app, world = _ledger_world(tmp_path)
    client = _login(app, "anna")
    query = f"?company_id={world['company_id']}&fiscal_year_id={world['fiscal_year_id']}"
    for path in ("gewerbesteuererklaerung", "koerperschaftsteuererklaerung"):
        page = client.get(f"/ertragsteuern/{path}{query}").get_data(as_text=True)
        assert "Jahresergebnis laut Steuerbilanz" in page and "Unterschied laut Steuerbuch" in page
        field = page[page.index('<input id="net_income"'):]
        assert "readonly" in field[: field.index(">")]
        assert "Laut GuV" not in page
    page = client.get(f"/ertragsteuern{query}").get_data(as_text=True)
    assert "Jahresergebnis laut Steuerbilanz" in page and "Steuerrückstellung" in page
