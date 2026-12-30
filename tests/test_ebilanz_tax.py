"""E-Bilanz aus der errechneten Steuerbilanz: Werte, Abstimmung, Sperren, ERiC (ADR-016)."""

from __future__ import annotations

import copy
import json
import re
from collections.abc import Callable
from datetime import date
from decimal import Decimal
from pathlib import Path

import pytest
from sqlalchemy import select

from app.services import ebilanz_taxonomy
from app.services.ebilanz import (
    EBalanceBlocked,
    compute_e_balance_sheet,
    e_balance_filing_problem,
    e_balance_ledger_problem,
    propose_e_balance_sheet,
    save_e_balance_sheet,
    set_account_position,
)
from app.services.ebilanz_tax import consistency_problems
from app.services.ebilanz_taxonomy import (
    BALANCING_CURRENT,
    BALANCING_ITEM,
    BALANCING_PREVIOUS,
    COST_REDUCTION_7G,
    SPECIAL_DEPRECIATION,
    Taxonomy,
)
from app.services.elster import ElsterError, preflight_e_balance_sheet, submit_e_balance_sheet
from app.services.elster_ebilanz_xml import ebilanz_datenart_version
from app.services.elster_xml import ElsterXmlError
from app.services.fixed_assets import dispose_fixed_asset
from app.services.income_taxes import IncomeTaxError
from app.services.internal_api import InProcessApiClient
from app.services.mcp_server import MCPServer
from app.services.periods import close_fiscal_year
from app.services.tax_ledger import (
    create_tax_adjustment,
    delete_tax_adjustment,
    set_tax_ledger_year,
)
from app.services.tax_result import tax_result
from domain.models import EBalanceSheet, ElsterSubmission, TaxAdjustment, User
from tests.ebilanz_cases import (
    CASES,
    Books,
    appropriation,
    assets,
    deficit,
    founding,
    loss,
    profit,
)
from tests.test_asset_tax import DIGITAL, _asset, _depreciate, _post, _value
from tests.test_elster_ebilanz import ERIC_LIBRARY, _build, _save
from tests.test_elster_gewst import _user
from tests.test_tax_ledger import (
    CHECK,
    ENTRY,
    SEND,
    _app,
    _credit,
    _debit,
    _headers,
    _login,
    _page,
    _record,
    _switch,
    _world,
    _year,
)
from tests.test_vat_returns import _make_eric_config

D = Decimal
EQUITY = "bs.eqLiab.equity"
DEFICIT = "bs.ass.deficitNotCoveredByCapital"


@pytest.fixture()
def app(tmp_path: Path):
    return _app(tmp_path)


@pytest.fixture()
def db(app):
    with app.extensions["db_session_factory"]() as session:
        yield session


def _scope(books: Books, year: int | None = None) -> dict:
    return {
        "session": books.db,
        "company_id": books.company.id,
        "fiscal_year_id": _year(books, year or books.year).id,
    }


def _propose(books: Books, year: int | None = None, **changes) -> dict:
    return propose_e_balance_sheet(**{**_scope(books, year), "legal_form": "gmbh", **changes})


def _inputs(books: Books, year: int | None = None, **changes) -> dict:
    proposal = _propose(books, year, **changes)
    assert proposal["problems"] == []
    return proposal["inputs"] | {"special_cases": []}


def _compute(books: Books, year: int | None = None, **changes) -> dict:
    return compute_e_balance_sheet(
        **_scope(books, year), values=_inputs(books, year, **changes)
    )


def _values(calculation: dict) -> dict[str, Decimal]:
    return {name: D(amount) for name, amount in calculation["values"].items()}


def _result(books: Books, year: int | None = None):
    fiscal_year = _year(books, year or books.year)
    return tax_result(
        books.db, books.company.id, fiscal_year_id=fiscal_year.id,
        date_from=fiscal_year.start_date, date_to=fiscal_year.end_date,
    )


def _check(books: Books, calculation: dict, *, standard: str = "AO") -> dict[str, Decimal]:
    """Beziehungen, die in jedem Fall gelten, unabhängig vom Rechenweg im Programm."""
    values, result = _values(calculation), _result(books)
    used = D(calculation["reconciliation"]["appropriation"])
    assert calculation["accounting_standard"] == standard
    assert calculation["tax_basis"] == result.as_json()
    assert values["bs.ass"] == values["bs.eqLiab"]
    assert values["is.netIncome"] + used == result.net_income
    assert values["BVV.profitLoss"] == values["is.netIncome"]
    source = "incomeUse.gainLoss" if calculation["with_appropriation"] else EQUITY
    assert values[f"{source}.netIncome"] + used == result.commercial_net_income
    if standard == "AO":
        assert values[BALANCING_CURRENT] == result.difference
        assert values[BALANCING_ITEM] == values[BALANCING_PREVIOUS] + values[BALANCING_CURRENT]
    else:
        assert not any(name.startswith(BALANCING_ITEM) for name in values)
    return values


def _loss_accrual(books: Books, amount: str = "3000") -> None:
    """Drohverlust in der Handelsbilanz, steuerlich nicht zulässig (§ 5 Abs. 4a EStG)."""
    books.book(books.on(12, 31), ("rent", amount), ("loss_accrual", f"-{amount}"))
    _record(
        books, books.year,
        lines=[_debit(books, "loss_accrual", amount), _credit(books, "rent", amount)],
    )


def _higher_provision(books: Books, amount: str) -> None:
    _record(
        books, books.year, kind="provisions",
        lines=[_debit(books, "rent", amount), _credit(books, "payables", amount)],
    )


# --- Fälle --------------------------------------------------------------------------------------


def _with(case: Callable[[Books], dict], adjust: Callable[[Books], None]):
    def build(books: Books) -> dict:
        _switch(books, books.year)
        values = case(books)
        adjust(books)
        return values

    return build


def _deferred_taxes(books: Books) -> None:
    code, expense = ("0983", "2250") if books.chart == "skr03" else ("1950", "7645")
    books.accounts["deferred"] = books.account(code, "Aktive latente Steuern", "asset")
    books.accounts["deferred_result"] = books.account(expense, "Latente Steuern", "expense")
    books.book(books.on(12, 31), ("deferred", "900"), ("deferred_result", "-900"))
    _record(
        books, books.year, kind="deferred_taxes",
        lines=[_debit(books, "deferred_result", "900"), _credit(books, "deferred", "900")],
    )


def _opening(books: Books) -> None:
    """Unterschied aus der Zeit vor dem Steuerbuch, der sich zum Teil auflöst."""
    _record(
        books, books.year, kind="opening_difference",
        lines=[_debit(books, "shares", "800"), _credit(books, "payables", "2000"),
               _debit(books, "receivables", "1200")],
    )
    _record(
        books, books.year, kind="other", legal_basis="§ 6 Abs. 1 Nr. 2 EStG",
        lines=[_debit(books, "payables", "500"), _credit(books, "rent", "500")],
    )


TAX_CASES = {
    "profit": _with(profit, _loss_accrual),
    "loss": _with(loss, lambda books: _higher_provision(books, "750.25")),
    "deficit": _with(deficit, lambda books: _higher_provision(books, "1000")),
    # Handelsrechtlich gedeckt, steuerlich nicht.
    "deficit_only_for_tax": _with(profit, lambda books: _higher_provision(books, "95000")),
    # Handelsrechtlich nicht gedeckt, steuerlich schon.
    "deficit_only_commercial": _with(profit, lambda books: _loss_accrual(books, "90000")),
    "appropriation": _with(appropriation, _loss_accrual),
    "appropriation_with_loss": _with(
        appropriation, lambda books: _higher_provision(books, "60000")
    ),
    "founding": _with(founding, _loss_accrual),
    "deferred_taxes": _with(profit, _deferred_taxes),
    "opening_difference": _with(assets, _opening),
}


def _case_inputs(books: Books, case: str) -> dict:
    """Rechtsform und Gründung aus dem Fall, der Rest aus dem Vorschlag."""
    values = TAX_CASES[case](books)
    books.db.commit()
    return _inputs(
        books, legal_form=values["legal_form"], founded=values.get("founded", False)
    )


@pytest.mark.parametrize("year", [2025, 2026])
@pytest.mark.parametrize("chart", ["skr03", "skr04"])
@pytest.mark.parametrize("case", list(TAX_CASES))
def test_values_come_from_the_tax_balance_sheet(db, case: str, chart: str, year: int) -> None:
    books = Books(db, chart=chart, year=year)
    calculation = compute_e_balance_sheet(**_scope(books), values=_case_inputs(books, case))
    values = _check(books, calculation)
    codes = {row["code"] for row in calculation["accounts"]}
    if case == "profit":
        assert values[BALANCING_CURRENT] == 3000
        assert books.accounts["loss_accrual"].code not in codes
    if case == "deficit_only_for_tax":
        assert values[DEFICIT] > 0 and values[EQUITY] == 0
    if case == "deficit_only_commercial":
        assert DEFICIT not in values and values[EQUITY] > 0
    if case.startswith("appropriation"):
        # Der Bilanzgewinn bleibt handelsrechtlich.
        assert values[f"{EQUITY}.profitLoss"] == values["incomeUse.gainLoss"]
    if case == "deferred_taxes":
        assert not {books.accounts[key].code for key in ("deferred", "deferred_result")} & codes
    if case == "opening_difference":
        assert (values[BALANCING_PREVIOUS], values[BALANCING_CURRENT]) == (0, 500)


# --- Beispiel aus dem Phasenplan ----------------------------------------------------------------

# Je Jahr: Ergebnis vor Steuern (HB), Steuern, JÜ laut HB und StB, Ausgleichsposten (alt, neu).
EXAMPLE = (
    ("40000", "10332.11", "29667.89", "26051.22", "0", "-3616.67"),
    ("35000", "10003.09", "24996.91", "21336.91", "-3616.67", "-3660.00"),
)


def _example_year(books: Books, first: int, goods: dict, index: int) -> None:
    """Bucht ein Jahr des Beispiels samt Steuerrückstellung."""
    before_taxes, taxes = map(D, EXAMPLE[index][:2])
    books.year = first + index
    if index == 0:
        a = _asset(books, "A", "6000", date(first, 7, 15), 120)
        b = _asset(books, "B", "2400", date(first, 10, 5))
        c = _asset(books, "C", "1500", date(first, 11, 20))
        _value(
            books, a, method="degressive", useful_life_months=120, degressive_rate="30",
            special_per_year={str(first): "2400"}, profit_limit_confirmed=True,
            business_use_confirmed=True,
        )
        _value(books, b, **DIGITAL)
        _value(books, c, **DIGITAL)
        goods.update(A=a, B=b, C=c)
    else:
        goods["E"] = _asset(books, "E", "10000", date(first + 1, 1, 4), 96, account="machines")
        _value(
            books, goods["E"], method="linear", useful_life_months=96, cost_reduction="2000",
            income_addition="2000", business_use_confirmed=True,
        )
    for asset in goods.values():
        _depreciate(books, asset, books.year)
    if index == 0:
        _loss_accrual(books)
    else:
        books.book(books.on(6, 30), ("loss_accrual", "3000"), ("rent", "-3000"))
        _record(
            books, books.year,
            lines=[_credit(books, "loss_accrual", "3000"), _debit(books, "rent", "3000")],
        )
    _post(books, books.year)
    missing = before_taxes - _result(books).commercial_net_income
    books.book(books.on(12, 29), ("bank", missing), ("revenue", -missing))
    books.book(books.on(12, 31), ("corporate_tax", taxes), ("tax_accrual", -taxes))


def _example(books: Books, check: Callable[[EBalanceSheet, int], None]) -> None:
    """Beide Jahre; zwischen ihnen der Jahresabschluss."""
    first = books.year
    books.open_with_capital()
    _switch(books, first)
    goods: dict = {}
    for index in range(len(EXAMPLE)):
        _example_year(books, first, goods, index)
        books.fiscal_year = _year(books, books.year)
        sheet = _save(books, _inputs(books))
        check(sheet, index)
        close_fiscal_year(
            session=books.db, fiscal_year_id=books.fiscal_year.id, changed_by="pytest"
        )
        # Der Abschluss ändert die festgehaltene Fassung nicht.
        assert _compute(books) == sheet.calculation


def _allow_2027(monkeypatch) -> None:
    """Die Taxonomie für 2027 ist noch nicht eingebunden; die Rechnung lässt sich schon prüfen."""
    current = ebilanz_taxonomy.TAXONOMIES
    monkeypatch.setattr(
        ebilanz_taxonomy, "TAXONOMIES",
        (*current, Taxonomy(version="6.9", release="2025-04-01", fiscal_year_start=2027)),
    )


@pytest.mark.parametrize("first", [2025, 2026])
@pytest.mark.parametrize("chart", ["skr03", "skr04"])
def test_example_from_the_plan(db, monkeypatch, chart: str, first: int) -> None:
    _allow_2027(monkeypatch)
    books = Books(db, chart=chart, year=first)

    def check(sheet: EBalanceSheet, index: int) -> None:
        commercial, tax, previous, current = map(D, EXAMPLE[index][2:])
        values = _check(books, sheet.calculation)
        assert values["is.netIncome"] == tax
        assert values[f"{EQUITY}.netIncome"] == commercial
        assert (values[BALANCING_PREVIOUS], values[BALANCING_CURRENT]) == (previous, current)
        schedule = {row["position"]: row for row in sheet.calculation["inputs"]["asset_schedule"]}
        rows = schedule.values()
        special = sum(D(row["depreciation_special"]) for row in rows)
        reduction = sum(D(row["deduction_7g"]) for row in rows)
        assert (special, reduction) == ((2400, 0) if index == 0 else (0, 2000))
        assert values.get(SPECIAL_DEPRECIATION, D(0)) == special
        assert values.get(COST_REDUCTION_7G, D(0)) == reduction
        assert sum(D(row["depreciation_extraordinary"]) for row in rows) == 0
        assert sheet.calculation["notes"] == []

    _example(books, check)


def test_schedule_follows_disposal_and_pool(db) -> None:
    """Abgang mit steuerlichem Restwert; der Sammelposten läuft nach dem Abgang weiter."""
    books = Books(db, year=2025)
    books.open_with_capital()
    _switch(books, 2025)
    sold = _asset(books, "S", "6000", date(2025, 7, 1), 60)
    pool = _asset(books, "P", "500", date(2025, 7, 1), 60, account="machines")
    _value(
        books, sold, method="degressive", useful_life_months=60, degressive_rate="30",
        special_per_year={"2025": "1200"}, profit_limit_confirmed=True,
        business_use_confirmed=True,
    )
    _value(books, pool, method="sammelposten")
    for year in (2025, 2026):
        books.year = year
        if year == 2026:
            for asset in (sold, pool):
                dispose_fixed_asset(
                    session=db, fixed_asset_id=asset.id, disposal_date=date(2026, 6, 30),
                    changed_by="pytest",
                )
        else:
            for asset in (sold, pool):
                _depreciate(books, asset, year)
        _post(books, year)
        calculation = _compute(books)
        _check(books, calculation)
        office, machines = sorted(
            calculation["inputs"]["asset_schedule"], key=lambda row: -D(row["cost_start"])
            - D(row["cost_additions"]),
        )
        if year == 2025:
            assert D(office["depreciation_special"]) == 1200
            close_fiscal_year(
                session=db, fiscal_year_id=_year(books, year).id, changed_by="pytest"
            )
    assert D(office["cost_disposals"]) == 6000
    assert D(office["depreciation_disposals"]) > 0
    assert D(machines["cost_disposals"]) == 0
    assert D(machines["depreciation_start"]) + D(machines["depreciation_regular"]) == 200


# --- Einheitsbilanz -----------------------------------------------------------------------------


@pytest.mark.parametrize("case", list(CASES))
def test_ledger_without_differences_keeps_the_uniform_balance_sheet(db, case: str) -> None:
    """Ohne Unterschiede entsteht derselbe Datensatz wie ohne Steuerbuch."""
    books = Books(db)
    values = CASES[case](books)
    before = _save(books, values)
    xml = _build(before)
    assert "accountingStandard.HAOE" in xml and "tax_basis" not in before.calculation
    _switch(books, 2026)
    after = _save(books, values)
    _check(books, after.calculation, standard="HAOE")
    assert _build(after).replace(f">{after.id}<", f">{before.id}<") == xml
    kept = {key: after.calculation[key] for key in before.calculation if key != "reconciliation"}
    assert kept == {key: before.calculation[key] for key in kept}


# --- Eigene Abstimmung --------------------------------------------------------------------------


@pytest.fixture()
def sheet(db) -> EBalanceSheet:
    """Festgehaltene Steuerbilanz mit Sonderabschreibung und Drohverlust."""
    books = Books(db)
    books.open_with_capital()
    _switch(books, 2026)
    _example_year(books, 2026, {}, 0)
    item = _save(books, _inputs(books))
    item.books = books
    return item


def _changed(sheet: EBalanceSheet, name: str, delta: str) -> dict:
    calculation = copy.deepcopy(sheet.calculation)
    calculation["values"][name] = str(D(calculation["values"].get(name, "0")) + D(delta))
    return calculation


@pytest.mark.parametrize(
    ("name", "message"),
    [
        (BALANCING_PREVIOUS, "Ausgleichsposten aus Vorjahren"),
        (BALANCING_CURRENT, "Ausgleichsposten des laufenden Jahres"),
        ("is.netIncome", "Ergebnis laut Steuerbilanz"),
        (f"{EQUITY}.netIncome", "Ergebnis laut Handelsbilanz"),
        ("BVV.profitLoss", "Betriebsvermögensvergleich"),
        ("BVV.profitLoss.assetsCurrentYear", "Eigenkapital im Betriebsvermögensvergleich"),
        ("bs.ass", "Bilanzsumme"),
        ("bs.ass.fixAss", "Anlagevermögen"),
        (SPECIAL_DEPRECIATION, "Sonderabschreibung"),
        (COST_REDUCTION_7G, "§ 7g"),
        (f"{EQUITY}.subscribed.corp", "Kontennachweis"),
    ],
)
def test_own_check_finds_a_wrong_value(sheet, name: str, message: str) -> None:
    assert consistency_problems(sheet.calculation) == []
    problems = consistency_problems(_changed(sheet, name, "0.01"))
    assert any(message in item for item in problems), problems
    sheet.calculation = _changed(sheet, name, "0.01")
    with pytest.raises(ElsterXmlError, match="müssten gleich sein"):
        _build(sheet)


def test_differences_are_never_sent_as_uniform_balance_sheet(sheet) -> None:
    original = sheet.calculation
    assert "accountingStandard.AO" in _build(sheet)
    without_ledger = {
        key: value for key, value in original.items()
        if key not in ("accounting_standard", "tax_basis", "balancing_item")
    }
    for calculation in (original | {"accounting_standard": "HAOE"}, without_ledger):
        sheet.calculation = calculation
        with pytest.raises(ElsterXmlError, match="eine Einheitsbilanz wäre falsch"):
            _build(sheet)
    for changes in ({"accounting_standard": "HGBM"}, {"tax_basis": None}):
        sheet.calculation = original | changes
        with pytest.raises(ElsterXmlError):
            _build(sheet)


# --- Hindernisse und Sperren --------------------------------------------------------------------


def test_deferred_taxes_block_until_they_are_written_off(db) -> None:
    books = Books(db)
    _switch(books, 2026)
    profit(books)
    _deferred_taxes(books)
    assert _propose(books)["problems"] == []
    adjustment = db.scalars(select(TaxAdjustment)).one()
    delete_tax_adjustment(
        session=db, company_id=books.company.id, adjustment_id=adjustment.id, changed_by="pytest"
    )
    problems = _propose(books)["problems"]
    assert len(problems) == 2
    assert all("Sachverhalt „Latente Steuern“" in item for item in problems)


def test_missing_tax_depreciation_blocks(db) -> None:
    books = Books(db)
    books.open_with_capital()
    _switch(books, 2026)
    asset = _asset(books, "B", "2400", date(2026, 10, 5))
    _value(books, asset, **DIGITAL)
    _depreciate(books, asset)
    with pytest.raises(IncomeTaxError, match="steuerlich"):
        _propose(books)
    _post(books)
    assert _propose(books)["problems"] == []


def test_wrong_previous_equity_and_schedule_are_refused(sheet) -> None:
    books = sheet.books
    inputs = sheet.calculation["inputs"] | {"special_cases": []}
    with pytest.raises(EBalanceBlocked, match="Betriebsvermögensvergleich"):
        compute_e_balance_sheet(**_scope(books), values=inputs | {"previous_equity": "1"})
    # Die Sonderabschreibung darf nicht als planmäßige erscheinen.
    schedule = [dict(row) for row in inputs["asset_schedule"]]
    row = next(item for item in schedule if D(item["depreciation_special"]))
    row["depreciation_regular"] = str(D(row["depreciation_regular"]) + 2400)
    row["depreciation_special"] = "0"
    with pytest.raises(EBalanceBlocked, match="Sonderabschreibung in GuV"):
        compute_e_balance_sheet(**_scope(books), values=inputs | {"asset_schedule": schedule})


PRODUCTION = {"transport": "eric", "environment": "production", "changed_by": "anna"}


def test_outdated_versions_and_every_transmission_are_blocked(app, db, sheet, tmp_path) -> None:
    books = sheet.books
    app.config.update({**_make_eric_config(tmp_path), "ELSTER_ENVIRONMENT": "production"})
    _user(db)  # „anna“ hat die ELSTER-Hinweise bestätigt.
    scope = {"session": db, "e_balance_sheet_id": sheet.id, "config": app.config}

    def blocked(message: str) -> None:
        assert re.search(message, e_balance_ledger_problem(db, sheet))
        assert re.search(message, e_balance_filing_problem(db, sheet))
        errors = preflight_e_balance_sheet(**scope, **CHECK)["errors"]
        assert any(re.search(message, error) for error in errors)
        for changes in ({}, {"transport": "eric", "changed_by": "anna"}, PRODUCTION):
            with pytest.raises(ElsterError, match=message):
                submit_e_balance_sheet(**scope, **{**SEND, **changes})
        assert db.scalars(select(ElsterSubmission)).all() == []

    blocked("Gesperrt: .*noch nicht festgeschrieben")
    assert _propose(books)["latest_is_outdated"] is False
    extra = _record(
        books, 2026, lines=[_debit(books, "payables", "10"), _credit(books, "rent", "10")],
        kind="other", legal_basis="§ 6 EStG",
    )
    blocked("Gesperrt: Hauptbuch oder Steuerbuch haben sich")
    assert _propose(books)["latest_is_outdated"] is True
    delete_tax_adjustment(
        session=db, company_id=books.company.id, adjustment_id=extra.id, changed_by="pytest"
    )
    blocked("noch nicht festgeschrieben")
    # Auch eine andere Zuordnung macht die Fassung ungültig.
    set_account_position(
        session=db, company_id=books.company.id, account_id=books.accounts["bank"].id,
        position="bs.ass.currAss.receiv.other.other", side="debit",
        changed_by="pytest",
    )
    blocked("Gesperrt: Buchhaltung oder Zuordnung haben sich")
    books.book(books.on(12, 1), ("rent", "1"), ("bank", "-1"))
    blocked("Gesperrt: Hauptbuch oder Steuerbuch haben sich")


def test_versions_from_the_other_balance_sheet_are_not_reused(db) -> None:
    books = Books(db)
    values = profit(books)
    before = _save(books, values)
    _switch(books, 2026)
    assert "vor dem Einschalten" in e_balance_ledger_problem(db, before)
    proposal = _propose(books)
    assert proposal["inputs_from_version"] is None and proposal["latest_is_outdated"] is True


# --- REST, MCP und Oberfläche -------------------------------------------------------------------


# Zweiter Unterschied neben der Drohverlustrückstellung (3.000 Euro).
SECOND = {
    "kind": "provisions",
    "description": "Rückstellung mit höherem steuerlichem Wert",
    "reason": "Erfundenes Beispiel",
    "lines": [
        {"account_code": "4210", "debit_amount": "500"},
        {"account_code": "1600", "credit_amount": "500"},
    ],
}


def test_api_reports_the_tax_balance_sheet(tmp_path: Path) -> None:
    app = _app(tmp_path, API_REQUIRE_AUTH=True)
    world = _world(app)
    scope = {key: world[key] for key in ("company_id", "fiscal_year_id")}
    client, base = app.test_client(), "/api/v1"

    def post(path: str, body: dict, user: str = "anna"):
        return client.post(f"{base}{path}", json={**scope, **body}, headers=_headers(user))

    def proposal(user: str = "anna"):
        return client.get(
            f"{base}/e-balance-sheets/proposal", query_string=scope | {"legal_form": "gmbh"},
            headers=_headers(user),
        )

    assert "accounting_standard" not in proposal().json
    assert post("/tax-ledger/years", {"enabled": True}).status_code == 200
    assert proposal().json["accounting_standard"] == "HAOE"
    for entry in (ENTRY, SECOND):
        created = post("/tax-ledger/adjustments", entry)
        assert created.status_code == 201, created.json
    found = proposal("paul").json
    assert (found["accounting_standard"], found["problems"]) == ("AO", [])
    assert found["balancing_item"] == {
        "previous": "0.00", "current": "2500.00", "closing": "2500.00"
    }
    rows = {row["code"]: row["tax_ledger"] for row in found["accounts"]}
    assert (rows["4210"], rows["1600"]) == ("-2500.00", "-500.00")
    assert "0976" not in rows
    assert proposal("fritz").status_code == 404

    body = {"inputs": found["inputs"] | {"special_cases": []}}
    preview = post("/e-balance-sheets/preview", body)
    assert preview.status_code == 200, preview.json
    assert preview.json["accounting_standard"] == "AO"
    assert post("/e-balance-sheets", body | {"confirmed": True}, "paul").status_code == 403
    saved = post("/e-balance-sheets", body | {"confirmed": True})
    assert saved.status_code == 201, saved.json
    assert saved.json["accounting_standard"] == "AO"
    sheet = {"e_balance_sheet_id": saved.json["id"]}
    checked = post("/elster/ebilanz/preflight", sheet)
    assert any("noch nicht festgeschrieben" in error for error in checked.json["errors"])
    sent = post("/elster/ebilanz/submit", sheet | {"environment": "test", "confirmed": True})
    assert sent.status_code in (409, 422) and "Gesperrt: " in sent.json["error"]
    wrong = body["inputs"] | {"previous_equity": "1"}
    refused = post("/e-balance-sheets/preview", {"inputs": wrong})
    assert refused.status_code == 422 and refused.json["problems"]


def test_mcp_reports_the_tax_balance_sheet(tmp_path: Path) -> None:
    app = _app(tmp_path, API_REQUIRE_AUTH=True)
    world = _world(app)
    scope = {key: world[key] for key in ("company_id", "fiscal_year_id")}
    with app.extensions["db_session_factory"]() as session:
        user = session.scalars(select(User).where(User.username == "anna")).one()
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

    call("set_tax_ledger_year", enabled=True, **scope)
    call("create_tax_adjustment", **scope, **ENTRY)
    found = call("get_e_balance_sheet_proposal", legal_form="gmbh", **scope)
    assert (found["accounting_standard"], found["balancing_item"]["current"]) == ("AO", "3000.00")
    inputs = found["inputs"] | {"special_cases": []}
    computed = call("preview_e_balance_sheet", inputs=inputs, **scope)
    assert computed["values"][BALANCING_CURRENT] == "3000.00"
    saved = call("create_e_balance_sheet", inputs=inputs, confirmed=True, **scope)
    assert call("get_e_balance_sheet", e_balance_sheet_id=saved["id"])["accounting_standard"] == (
        "AO"
    )


def test_page_shows_differences_and_the_block(tmp_path: Path) -> None:
    app = _app(tmp_path)
    world = _world(app)
    scope = {key: world[key] for key in ("company_id", "fiscal_year_id")}
    anna = _login(app, "anna")

    def page() -> str:
        return _page(anna.get("/e-bilanz", query_string=scope))

    before = page()
    assert "Handels- und Steuerbilanz sind gleich" in before and "davon Steuerbuch" not in before
    with app.extensions["db_session_factory"]() as session:
        set_tax_ledger_year(session=session, **scope, enabled=True, changed_by="pytest")
        empty = page()
        assert "für dieses Jahr keine Unterschiede" in empty
        assert "deutsches Steuerrecht" not in empty
        for entry in (ENTRY, SECOND):
            create_tax_adjustment(session=session, **scope, **entry, changed_by="pytest")
        shown = page()
        assert "deutsches Steuerrecht" in shown and "2.500,00 €" in shown
        assert "davon Steuerbuch" in shown and "2.500,00 H" in shown
        inputs = propose_e_balance_sheet(session=session, **scope, legal_form="gmbh")["inputs"]
        sheet = save_e_balance_sheet(
            session=session, **scope, values=inputs | {"special_cases": []}, confirmed=True,
            changed_by="pytest",
        )
        assert "gehen erst, wenn das Steuerbuch" in page()
        send = _page(anna.get(f"/e-bilanz/{sheet.id}/elster-senden"))
    assert "Steuerbilanz (deutsches Steuerrecht)" in send and "Gesperrt: " in send
    assert "Unterschied der Steuerbilanz laut Steuerbuch" in send
    assert "Verbindlich an das Finanzamt senden</button>" not in send


# --- Echte ERiC-Prüfung (nur lokal, ohne Senden) ------------------------------------------------

real_eric = pytest.mark.skipif(
    not ERIC_LIBRARY, reason="OBH_TEST_ERIC_LIBRARY zeigt nicht auf ERiC"
)


def _eric_accepts(sheet: EBalanceSheet, log_dir: Path) -> None:
    """Der Datensatz besteht, mit falschem Ausgleichsposten nicht.

    Für 2027 lehnt ERiC die Taxonomie 6.9 allein wegen des Datums ab (6.10 fehlt noch); weitere
    Beanstandungen darf es dort nicht geben.
    """
    expected = int(sheet.date_from.year == 2027)
    from app.services.eric import EricClient

    xml, version = _build(sheet), ebilanz_datenart_version(sheet)
    assert "accountingStandard.AO" in xml and "accountingStandard.HAOE" not in xml
    with EricClient(ERIC_LIBRARY, log_dir) as client:
        result = client.process(xml, version, send=False, hints=True)
        assert result.ok == (not expected), (result.message, result.findings)
        assert len(result.findings) == expected, result.findings
        assert all("Anwendungszeitraum" in item for item in result.findings)
        for name in (BALANCING_PREVIOUS, BALANCING_CURRENT):
            wrong = re.sub(rf"(<de-gaap-ci:{re.escape(name)} [^>]*>)[-\d.]+", r"\g<1>1.23", xml)
            assert wrong != xml
            refused = client.process(wrong, version, send=False)
            assert not refused.ok and len(refused.findings) > expected


@real_eric
@pytest.mark.parametrize("year", [2025, 2026])
@pytest.mark.parametrize("chart", ["skr03", "skr04"])
@pytest.mark.parametrize("case", list(TAX_CASES))
def test_tax_balance_sheet_passes_real_eric_validation(
    db, tmp_path: Path, case: str, chart: str, year: int
) -> None:
    books = Books(db, chart=chart, year=year)
    _eric_accepts(_save(books, _case_inputs(books, case)), tmp_path)


@real_eric
@pytest.mark.parametrize("first", [2025, 2026])
@pytest.mark.parametrize("chart", ["skr03", "skr04"])
def test_example_passes_real_eric_validation(
    db, tmp_path: Path, monkeypatch, chart: str, first: int
) -> None:
    _allow_2027(monkeypatch)
    _example(
        Books(db, chart=chart, year=first), lambda sheet, _: _eric_accepts(sheet, tmp_path)
    )
