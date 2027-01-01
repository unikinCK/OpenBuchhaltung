"""E-Bilanz: Zuordnung, Abstimmung, Datensatz, Prüfen und Senden (ADR-011, ADR-015)."""

from __future__ import annotations

import csv
import os
from collections import Counter
from datetime import date, datetime, timezone
from decimal import Decimal
from io import BytesIO
from pathlib import Path
from xml.etree import ElementTree as ET
from zipfile import ZipFile

import pytest
from sqlalchemy import select

from app.auth import generate_api_token, hash_api_token
from app.services.audit_export import build_audit_export_package
from app.services.ebilanz import (
    SPECIAL_CASES,
    EBalanceBlocked,
    compute_e_balance_sheet,
    e_balance_positions,
    propose_e_balance_sheet,
    save_e_balance_sheet,
    set_account_position,
)
from app.services.ebilanz_books import AccountBalance, AccountMapper
from app.services.ebilanz_taxonomy import (
    CHARTS,
    TAXONOMIES,
    UNSUPPORTED_REASONS,
    account_range,
    account_ranges,
    position_for_version,
    positions,
    taxonomy_for,
)
from app.services.elster import (
    ALREADY_FILED,
    ElsterError,
    list_elster_submissions,
    retry_elster_submission,
    submit_e_balance_sheet,
)
from app.services.elster_ebilanz_xml import (
    allowed_text,
    build_ebilanz_elster_xml,
    ebilanz_datenart_version,
)
from app.services.elster_xml import ELSTER_NS, ElsterXmlError, ElsterXmlOptions
from app.services.income_taxes import IncomeTaxConflict, IncomeTaxError
from app.services.periods import close_fiscal_year
from app.services.reports import balance_sheet_for_company, income_statement_for_company
from domain.models import AuditLog, EBalanceSheet, ElsterSubmission, FiscalYear, Tenant, User
from tests.ebilanz_cases import CASES, Books, assets, every_range, profit
from tests.test_elster_gewst import _login, _text, _user
from tests.test_vat_returns import _create_test_app, _make_eric_config

VERSIONS = [item.version for item in TAXONOMIES]
YEARS = [item.fiscal_year_start for item in TAXONOMIES]
GROUPED_TAX_ACCOUNTS = ("input_tax", "output_tax", "vat_payments")
PROJECT_ROOT = Path(__file__).resolve().parents[1]


@pytest.fixture()
def app(tmp_path: Path):
    return _create_test_app(tmp_path)


@pytest.fixture()
def db(app):
    with app.extensions["db_session_factory"]() as session:
        yield session


def _scope(books: Books, fiscal_year: FiscalYear | None = None) -> dict[str, int]:
    return {
        "company_id": books.company.id,
        "fiscal_year_id": (fiscal_year or books.fiscal_year).id,
    }


def _compute(books: Books, values: dict) -> dict:
    return compute_e_balance_sheet(session=books.db, values=values, **_scope(books))


def _propose(books: Books, **changes) -> dict:
    return propose_e_balance_sheet(session=books.db, **{**_scope(books), **changes})


def _save(books: Books, values: dict, **scope) -> EBalanceSheet:
    return save_e_balance_sheet(
        session=books.db,
        values=values,
        confirmed=True,
        changed_by="pytest",
        **{**_scope(books), **scope},
    )


def _continue_in(books: Books, year: int) -> None:
    """Wechselt in das Folgejahr, das der Jahresabschluss angelegt hat."""
    books.year = year
    books.fiscal_year = books.db.scalars(
        select(FiscalYear).where(
            FiscalYear.company_id == books.company.id, FiscalYear.label == str(year)
        )
    ).one()


def _problems(books: Books, values: dict) -> list[str]:
    with pytest.raises(EBalanceBlocked) as caught:
        _compute(books, values)
    return caught.value.problems


# --- Mitgelieferte Zuordnung ------------------------------------------------------------------


@pytest.mark.parametrize("chart", list(CHARTS))
def test_ranges_are_sorted_and_point_to_lowest_positions(chart: str) -> None:
    ranges = account_ranges(chart)
    assert len(ranges) > 400
    for before, after in zip(ranges, ranges[1:], strict=False):
        assert before.first <= before.last < after.first <= after.last
    for item in ranges:
        assert (item.hint is None) == bool(item.debit_position or item.credit_position)
        assert item.hint is None or item.hint in UNSUPPORTED_REASONS
        for name in filter(None, (item.debit_position, item.credit_position)):
            for version in VERSIONS:
                assert positions(version)[position_for_version(name, version)].selectable, name


@pytest.mark.parametrize("version", VERSIONS)
def test_position_tree_is_complete(version: str) -> None:
    tree = positions(version)
    parents = {item.parent for item in tree.values() if item.parent}
    assert parents <= set(tree)
    assert not [name for name in parents if tree[name].selectable]
    assert all(item.weight in (1, -1) for item in tree.values())


@pytest.mark.parametrize("chart", list(CHARTS))
def test_supplied_chart_accounts_have_a_position(chart: str) -> None:
    """Jedes Konto der mitgelieferten Vorlage hat eine Position oder einen genannten Grund."""
    mapper = AccountMapper(chart=chart, version=VERSIONS[-1], legal_form="gmbh", custom={})
    missing = []
    path = PROJECT_ROOT / "data" / "kontenrahmen" / f"{chart}.csv"
    with path.open(encoding="utf-8", newline="") as handle:
        for row in csv.DictReader(handle):
            account = AccountBalance(1, row["code"], row["name"], row["account_type"], Decimal(1))
            found = account_range(chart, row["code"])
            if found and found.hint:
                continue
            if not any(mapper.suggested(account, side)[0] for side in ("debit", "credit")):
                missing.append((row["code"], row["name"], mapper.suggested(account, "debit")[1]))
    assert missing == []


def test_taxonomy_depends_on_the_start_of_the_fiscal_year() -> None:
    assert taxonomy_for(date(2025, 7, 1)).version == "6.8"
    assert taxonomy_for(date(2026, 1, 1)).version == "6.9"
    assert taxonomy_for(date(2024, 1, 1)) is None
    assert taxonomy_for(date(2027, 1, 1)) is None


# --- Berechnung und Abstimmung -----------------------------------------------------------------


@pytest.mark.parametrize("year", YEARS)
@pytest.mark.parametrize("chart", list(CHARTS))
@pytest.mark.parametrize("case", list(CASES))
def test_values_match_the_books(db, case: str, chart: str, year: int) -> None:
    books = Books(db, chart=chart, year=year)
    result = _compute(books, CASES[case](books))
    values = {name: Decimal(amount) for name, amount in result["values"].items()}
    assert values["bs.ass"] == values["bs.eqLiab"]
    reports = {"session": db, "company_id": books.company.id, "include_closing_entries": True}
    sheet = balance_sheet_for_company(date_to=books.on(12, 31), **reports)["totals"]
    income = income_statement_for_company(
        date_from=books.on(1, 1), date_to=books.on(12, 31), **reports
    )["totals"]
    bridge = result["reconciliation"]
    moved = sum(Decimal(move["amount"]) for move in bridge["moves"])
    assert values["bs.ass"] == sheet["total_assets"] + moved + Decimal(bridge["deficit"])
    assert values["is.netIncome"] == income["net_income"] - Decimal(bridge["appropriation"])
    assert values["BVV.profitLoss"] == values["is.netIncome"]
    # Der Kontennachweis ergibt jede unterste Position.
    by_position: Counter[str] = Counter()
    for row in result["accounts"]:
        by_position[row["position"]] += Decimal(row["amount"])
    for name, amount in by_position.items():
        assert values[name] == amount


def test_sides_decide_between_assets_and_liabilities(db) -> None:
    books = Books(db)
    result = _compute(books, CASES["loss"](books))
    by_code = {row["code"]: row for row in result["accounts"]}
    assert by_code["1200"]["position"].startswith("bs.eqLiab.liab.bank")
    assert Decimal(by_code["1200"]["amount"]) > 0
    # Vorsteuerüberhang: Alle Umsatzsteuerkonten stehen zusammen auf der Aktivseite.
    grouped = {by_code[code]["position"] for code in ("1576", "1776")}
    assert len(grouped) == 1 and grouped.pop().startswith("bs.ass.")


def test_deficit_moves_to_the_assets(db) -> None:
    books = Books(db)
    values = _compute(books, CASES["deficit"](books))["values"]
    assert Decimal(values["bs.eqLiab.equity"]) == 0
    assert Decimal(values["bs.ass.deficitNotCoveredByCapital"]) > 0
    assert Decimal(values["BVV.profitLoss.assetsCurrentYear"]) < 0


def test_appropriation_shows_the_balance_sheet_profit(db) -> None:
    books = Books(db)
    result = _compute(books, CASES["appropriation"](books))
    values = result["values"]
    assert result["with_appropriation"] is True
    assert values["bs.eqLiab.equity.profitLoss"] == values["incomeUse.gainLoss"]
    assert "bs.eqLiab.equity.netIncome" not in values
    assert "bs.eqLiab.equity.retainedEarnings" not in values
    assert values["incomeUse.gainLoss.netIncome"] == values["is.netIncome"]


def test_accounts_without_position_block_and_are_named(db) -> None:
    books = Books(db)
    values = profit(books)
    books.accounts["odd"] = books.account("9850", "Sonderkonto", "asset")
    books.accounts["short"] = books.account("12", "Kurze Nummer", "expense")
    books.book(books.on(6, 1), ("software_own", "500"), ("bank", "-500"))
    books.book(books.on(6, 1), ("odd", "70"), ("short", "30"), ("bank", "-100"))
    problems = _problems(books, values)
    assert len(problems) == 3
    assert any("0044 Selbst geschaffene Software (Soll 500,00 €)" in item for item in problems)
    assert any("Konto 12 Kurze Nummer (Soll 30,00 €)" in item for item in problems)
    assert any("Konto 9850" in item for item in problems)
    with pytest.raises(EBalanceBlocked):
        _save(books, values)
    assert db.scalars(select(EBalanceSheet)).all() == []

    other_cost = next(
        item["position"]
        for item in e_balance_positions("6.9")
        if item["section"] == "Gewinn- und Verlustrechnung" and ".otherCost." in item["position"]
    )
    receivable = "bs.ass.currAss.receiv.other.other"
    for key, position in (("odd", receivable), ("short", other_cost), ("software_own", receivable)):
        set_account_position(
            session=db,
            company_id=books.company.id,
            account_id=books.accounts[key].id,
            position=position,
            side=None,
            changed_by="pytest",
        )
    result = _compute(books, values)
    assert {row["position"] for row in result["accounts"] if row["code"] == "9850"} == {receivable}
    assert [row["custom"] for row in _propose(books)["accounts"]].count(True) == 3


def test_own_position_is_checked_audited_and_removable(db) -> None:
    books = Books(db)
    profit(books)
    bank = books.accounts["bank"]

    def assign(position: str | None, side: str | None = None, account=bank):
        return set_account_position(
            session=db,
            company_id=books.company.id,
            account_id=account.id,
            position=position,
            side=side,
            changed_by="anna",
        )

    with pytest.raises(IncomeTaxError, match="keine Position"):
        assign("bs.ass")
    with pytest.raises(IncomeTaxError, match="keine Position"):
        assign("bs.eqLiab.equity.netIncome")
    with pytest.raises(IncomeTaxError, match="Bilanzkonto"):
        assign("is.netIncome.regular.operatingTC.otherCost.misc")
    other = "bs.ass.currAss.receiv.other.other"
    row = assign(other, "debit")
    assert (row.debit_position, row.credit_position) == (other, None)
    entry = db.scalars(
        select(AuditLog).where(AuditLog.entity_type == "e_balance_account_position")
    ).one()
    assert entry.changed_by == "anna"
    assert assign(None) is None
    with pytest.raises(IncomeTaxError, match="Konto nicht gefunden"):
        set_account_position(
            session=db, company_id=99, account_id=bank.id, position=other, side=None, changed_by="x"
        )


def test_wrong_equity_and_schedule_are_refused(db) -> None:
    books = Books(db)
    values = assets(books)
    assert any(
        "Betriebsvermögensvergleich" in item
        for item in _problems(books, values | {"previous_equity": "39999.99"})
    )
    schedule = _propose(books)["inputs"]["asset_schedule"]
    schedule[0] = schedule[0] | {"cost_additions": "1"}
    assert any(
        "Buchwert am Jahresende" in item
        for item in _problems(books, values | {"asset_schedule": schedule})
    )


@pytest.mark.parametrize("case", list(SPECIAL_CASES))
def test_special_cases_are_refused(db, case: str) -> None:
    books = Books(db)
    with pytest.raises(IncomeTaxError, match="Nicht abgebildet.*Steuerberatung"):
        _compute(books, profit(books) | {"special_cases": [case]})


@pytest.mark.parametrize(
    ("changes", "message"),
    [
        ({"legal_form": "kg"}, "Rechtsform"),
        ({"chart": "skr49"}, "Kontenrahmen"),
        ({"special_cases": None}, "special_cases"),
        ({"previous_equity": ""}, "Eigenkapital"),
        ({"founded": "ja"}, "founded"),
        ({"founded": True}, "Gründungsjahr"),
        ({"foo": "1"}, "Unbekannt"),
        ({"asset_schedule": [{"position": "bs.ass"}]}, "keine Anlageposition"),
    ],
)
def test_bad_inputs_are_refused(db, changes: dict, message: str) -> None:
    books = Books(db)
    with pytest.raises(IncomeTaxError, match=message):
        _compute(books, profit(books) | changes)


def test_unsupported_year_and_currency_are_refused(db) -> None:
    books = Books(db, year=2027)
    with pytest.raises(IncomeTaxError, match="2025 und 2026 beginnen"):
        _propose(books)
    current = Books(db, name="Franken AG")
    current.company.currency_code = "CHF"
    with pytest.raises(IncomeTaxError, match="in Euro"):
        _propose(current)


@pytest.mark.parametrize("chart", list(CHARTS))
def test_proposal_recognises_chart_and_fills_inputs(db, chart: str) -> None:
    books = Books(db, chart=chart)
    CASES["appropriation"](books)
    proposal = _propose(books, legal_form="ug")
    assert proposal["problems"] == []
    inputs = proposal["inputs"]
    assert inputs["chart"] == chart
    assert (inputs["previous_equity"], inputs["distributions"]) == ("40000.00", "2000.00")
    _compute(books, inputs | {"special_cases": []})


@pytest.mark.parametrize("chart", list(CHARTS))
def test_equity_moved_from_a_foreign_account_is_no_contribution(db, chart: str) -> None:
    """Der Gewinnvortrag stand auf einem Konto des anderen Kontenrahmens."""
    books = Books(db, chart=chart)
    CASES["appropriation"](books)
    expected = _propose(books, legal_form="gmbh")["inputs"]
    foreign, known = ("2970", "0860") if chart == "skr03" else ("0860", "2970")
    books.accounts["foreign"] = books.account(foreign, "Gewinnvortrag alt", "equity")
    if known not in {account.code for account in books.accounts.values()}:
        books.accounts["known"] = books.account(known, "Gewinnvortrag", "equity")
    else:
        books.accounts["known"] = next(a for a in books.accounts.values() if a.code == known)
    books.book(books.on(1, 1), ("bank", "1300"), ("foreign", "-1300"))
    assert _propose(books, legal_form="gmbh")["problems"]
    books.book(books.on(10, 9), ("foreign", "1300"), ("known", "-1300"))
    proposal = _propose(books, legal_form="gmbh")
    assert proposal["problems"] == []
    inputs = proposal["inputs"]
    assert Decimal(inputs["previous_equity"]) == Decimal(expected["previous_equity"]) + 1300
    for key in ("contributions", "distributions"):
        assert inputs[key] == expected[key]
    _compute(books, inputs | {"special_cases": []})


def test_account_type_against_the_number_is_not_guessed(db) -> None:
    """Eine Nummer mit fremder Kontoart gehört nicht zum Kontenrahmen."""
    books = Books(db)
    values = profit(books)
    books.accounts["wrong"] = books.account("4930", "Kasse Filiale", "asset")
    books.book(books.on(6, 1), ("wrong", "10"), ("bank", "-10"))
    assert "Die Kontoart passt nicht" in _problems(books, values)[0]


def test_following_year_continues_the_closed_one(db) -> None:
    books = Books(db, year=2025)
    values = assets(books)
    first = _save(books, values)
    close_fiscal_year(session=db, fiscal_year_id=books.fiscal_year.id, changed_by="pytest")
    # Der Ergebnisvortrag des Abschlusses ändert die festgehaltenen Werte nicht.
    assert _compute(books, first.calculation["inputs"]) == first.calculation

    _continue_in(books, 2026)
    books.trade(sales="2000", purchases="100", salaries="300")
    proposal = _propose(books)
    assert proposal["problems"] == []
    assert proposal["inputs"]["legal_form"] == "gmbh"
    equity = first.calculation["values"]["bs.eqLiab.equity"]
    assert proposal["inputs"]["previous_equity"] == equity
    result = _compute(books, proposal["inputs"] | {"special_cases": []})
    assert result["previous_period"] == {"start": "2025-01-01", "end": "2025-12-31"}
    fixed = {row["position"]: row for row in result["inputs"]["asset_schedule"]}
    machines = next(row for name, row in fixed.items() if ".tan." in name)
    assert Decimal(machines["cost_start"]) == 12000
    assert Decimal(machines["depreciation_start"]) > 0
    wrong = proposal["inputs"] | {"special_cases": [], "previous_equity": "1"}
    assert any("laut Buchhaltung" in item for item in _problems(books, wrong))


def test_versions_keep_corrected_inputs(db) -> None:
    books = Books(db)
    values = assets(books)
    first = _save(books, values)
    with pytest.raises(IncomeTaxConflict, match="genau diesen Werten"):
        _save(books, values)
    schedule = [dict(row) for row in first.calculation["inputs"]["asset_schedule"]]
    row = next(item for item in schedule if Decimal(item["cost_additions"]) > 0)
    row["cost_start"] = "700.00"
    row["depreciation_start"] = "700.00"
    second = _save(books, values | {"asset_schedule": schedule})
    assert second.version == 2
    kept = _propose(books)
    assert kept["inputs_from_version"] == 2
    assert kept["inputs"]["asset_schedule"] == schedule
    fresh = _propose(books, from_books=True)
    assert fresh["inputs_from_version"] is None
    assert fresh["inputs"]["asset_schedule"] == first.calculation["inputs"]["asset_schedule"]
    log = db.scalars(select(AuditLog).where(AuditLog.entity_type == "e_balance_sheet")).all()
    assert [entry.action for entry in log] == ["created", "created"]
    with pytest.raises(IncomeTaxError, match="bestätigen"):
        save_e_balance_sheet(
            session=db, values=values, confirmed=False, changed_by="x", **_scope(books)
        )


# --- Datensatz ---------------------------------------------------------------------------------


def _build(sheet: EBalanceSheet, *, test: bool = True) -> str:
    return build_ebilanz_elster_xml(
        sheet=sheet,
        company=sheet.company,
        options=ElsterXmlOptions(hersteller_id="12345", product_version="1.0", test=test),
        created_on=date(2026, 12, 23),
    )


@pytest.mark.parametrize("year", YEARS)
def test_record_has_the_official_structure(db, year: int) -> None:
    books = Books(db, year=year)
    sheet = _save(books, assets(books))
    root = ET.fromstring(_build(sheet))

    def text(tag: str) -> str:
        return next(root.iter(f"{{{ELSTER_NS}}}{tag}")).text

    assert (text("Verfahren"), text("DatenArt")) == ("ElsterBilanz", "Bilanz")
    assert text("Testmerker") == "700000004"
    assert "Testmerker" not in _build(sheet, test=False)
    release = taxonomy_for(sheet.date_from).release
    gaap = f"{{http://www.xbrl.de/taxonomies/de-gaap-ci-{release}}}"
    xsi = "{http://www.w3.org/2001/XMLSchema-instance}nil"
    facts = {
        element.tag.removeprefix(gaap): element
        for element in root.iter()
        if element.tag.startswith(gaap) and element.get("contextRef", "").endswith("AKTJAHR")
    }
    assert facts["bs.ass"].text == sheet.calculation["values"]["bs.ass"]
    assert facts["bs.eqLiab.liab.bank"].get(xsi) == "true"
    accounts = list(root.iter(f"{gaap}detailedInformation.accountBalances"))
    assert len(accounts) == len(sheet.calculation["accounts"])
    assert [child.tag.rsplit(".", 1)[-1] for child in accounts[0]] == [
        "positionName",
        "accountNumber",
        "accountDescription",
        "amount",
    ]
    totals = {
        element.get("contextRef"): element.text for element in root.iter(f"{gaap}all")
    }
    assert totals["D-BAL-bs.ass.fixAss"] == sheet.calculation["values"]["bs.ass.fixAss"]


def test_record_names_missing_master_data(db) -> None:
    books = Books(db)
    sheet = _save(books, profit(books))
    books.company.postal_code = None
    with pytest.raises(ElsterXmlError):
        _build(sheet)


def test_text_stays_in_the_official_character_set() -> None:
    assert allowed_text("Büro – „Miete“ € …") == 'Büro - "Miete" EUR ...'
    assert allowed_text("Čapek Łódź") == "Capek ?ódz"


# --- Prüfen und Senden ---------------------------------------------------------------------------


def _submit(db, app, sheet: EBalanceSheet, environment="production", transport="eric"):
    return submit_e_balance_sheet(
        session=db,
        e_balance_sheet_id=sheet.id,
        environment=environment,
        transport=transport,
        changed_by="anna",
        config=app.config,
    )


def _setup(app, db, tmp_path: Path, *, role="Buchhalter", closed=True, **kw):
    app.config.update({**_make_eric_config(tmp_path, **kw), "ELSTER_ENVIRONMENT": "production"})
    books = Books(db, year=2025)
    sheet = _save(books, profit(books))
    if closed:
        close_fiscal_year(session=db, fiscal_year_id=books.fiscal_year.id, changed_by="pytest")
    _user(db, role=role)
    return _login(app), books, sheet


def _url(sheet: EBalanceSheet) -> str:
    return f"/e-bilanz/{sheet.id}/elster-senden"


def _send(client, sheet: EBalanceSheet, environment: str) -> str:
    data = {"environment": environment, "confirmed": "1"}
    return _text(client.post(_url(sheet), data=data, follow_redirects=True))


def _state(db, sheet: EBalanceSheet):
    db.expire_all()
    items = list_elster_submissions(
        session=db, company_id=sheet.company_id, e_balance_sheet_id=sheet.id
    )
    return sheet.status, sorted((item.environment, item.status) for item in items)


def test_page_tests_first_and_files_once(app, db, tmp_path: Path) -> None:
    client, books, sheet = _setup(app, db, tmp_path)
    page = _text(client.get(_url(sheet)))
    assert "Verbindlich an das Finanzamt senden</button>" in page
    assert "Kontennachweis" in page and "Abstimmung mit der Buchhaltung" in page
    assert "nicht als abgegeben" in _send(client, sheet, "test")
    assert _state(db, sheet) == ("erstellt", [("test", "transmitted")])
    submission = db.scalars(select(ElsterSubmission)).one()
    assert "<Testmerker>700000004</Testmerker>" in submission.payload_xml
    assert (submission.procedure, submission.period_label) == ("ebilanz", "2025")

    assert "beim Finanzamt eingegangen" in _send(client, sheet, "production")
    expected = ("uebermittelt", [("production", "transmitted"), ("test", "transmitted")])
    assert _state(db, sheet) == expected
    assert ALREADY_FILED in _send(client, sheet, "production")
    assert _state(db, sheet) == expected
    with pytest.raises(IncomeTaxConflict, match="schon übermittelt"):
        _save(books, sheet.calculation["inputs"])
    query = {"company_id": sheet.company_id, "fiscal_year_id": sheet.fiscal_year_id}
    form = _text(client.get("/e-bilanz", query_string=query))
    assert "Protokoll ansehen" in form and "Festhalten</button>" not in form


def test_open_fiscal_year_is_only_tested(app, db, tmp_path: Path) -> None:
    client, _, sheet = _setup(app, db, tmp_path, closed=False)
    assert "noch nicht abgeschlossen" in _text(client.get(_url(sheet)))
    with pytest.raises(ElsterError, match="noch nicht abgeschlossen"):
        _submit(db, app, sheet)
    assert _state(db, sheet) == ("erstellt", [])
    assert _submit(db, app, sheet, "test").status == "transmitted"


def test_only_current_values_are_filed(app, db, tmp_path: Path) -> None:
    _, books, sheet = _setup(app, db, tmp_path)
    set_account_position(
        session=db,
        company_id=books.company.id,
        account_id=books.accounts["bank"].id,
        position="bs.ass.currAss.receiv.other.other",
        side="debit",
        changed_by="pytest",
    )
    with pytest.raises(ElsterError, match="seit dem Festhalten geändert"):
        _submit(db, app, sheet)
    newer = _save(books, sheet.calculation["inputs"])
    with pytest.raises(ElsterError, match="neuere Fassung"):
        _submit(db, app, sheet)
    assert _submit(db, app, newer).status == "transmitted"


def test_failed_submission_is_retried(app, db, tmp_path: Path) -> None:
    _, _, sheet = _setup(app, db, tmp_path, status="failed")
    failed = _submit(db, app, sheet)
    assert (failed.status, sheet.status) == ("failed", "erstellt")
    app.config.update(_make_eric_config(tmp_path))
    retried = retry_elster_submission(
        session=db, submission_id=failed.id, changed_by="anna", config=app.config
    )
    assert (retried.status, retried.procedure) == ("transmitted", "ebilanz")
    assert _state(db, sheet)[0] == "uebermittelt"


def test_auditor_and_other_tenant_cannot_send(app, db, tmp_path: Path) -> None:
    client, books, sheet = _setup(app, db, tmp_path, role="Pruefer")
    assert "darf prüfen, aber nicht senden" in _text(client.get(_url(sheet)))
    _send(client, sheet, "production")
    assert _state(db, sheet) == ("erstellt", [])
    tenant = Tenant(name="Fremd")
    db.add(tenant)
    db.flush()
    user = db.scalars(select(User).where(User.username == "anna")).one()
    user.tenant_id, user.role = tenant.id, "Buchhalter"
    db.commit()
    assert client.get(_url(sheet)).status_code in (403, 404)
    form = {"environment": "production", "confirmed": "1"}
    assert client.post(_url(sheet), data=form).status_code in (403, 404)
    assign = {"company_id": books.company.id, "account_id": books.accounts["bank"].id}
    assert client.post("/e-bilanz/konto-zuordnen", data=assign).status_code in (403, 404)
    assert _state(db, sheet) == ("erstellt", [])


# --- Oberfläche, REST, Prüferexport ------------------------------------------------------------


def _form(books: Books, proposal: dict) -> dict:
    inputs = proposal["inputs"]
    schedule = inputs["asset_schedule"] + [{}]
    keys = [key for key in schedule[0] if key != "position"]

    def german(raw: str) -> str:
        return raw.replace(".", ",")

    return {
        **_scope(books),
        "basis": "1",
        "chart": inputs["chart"],
        "legal_form": "gmbh",
        **{key: german(inputs[key]) for key in ("previous_equity", "distributions")},
        "contributions": german(inputs["contributions"]),
        "asset-position": [row.get("position", "") for row in schedule],
        **{f"asset-{key}": [german(row.get(key, "")) for row in schedule] for key in keys},
        "action": "preview",
    }


def test_form_previews_keeps_inputs_and_saves(app, db, tmp_path: Path) -> None:
    app.config.update(_make_eric_config(tmp_path))
    books = Books(db)
    assets(books)
    _user(db)
    client = _login(app)
    page = _text(client.get(f"/e-bilanz?company_id={books.company.id}"))
    assert "stimmt überein" in page and "Anlageposition 1" in page
    form = _form(books, _propose(books))

    wrong = _text(client.post("/e-bilanz", data=form | {"previous_equity": "39.000,00"}))
    assert "Betriebsvermögensvergleich:" in wrong and 'value="39.000,00"' in wrong
    assert "Nicht abgebildet: Konzernabschluss" in _text(
        client.post("/e-bilanz", data=form | {"special_case": "group_accounts"})
    )
    assert "Summe" not in wrong
    preview = _text(client.post("/e-bilanz", data=form))
    assert "Bilanzsumme der E-Bilanz" in preview and "stimmt überein" in preview
    assert "Bitte bestätigen Sie" in _text(client.post("/e-bilanz", data=form | {"action": "save"}))
    assert db.scalars(select(EBalanceSheet)).all() == []
    saved = client.post(
        "/e-bilanz", data=form | {"action": "save", "confirmed": "1"}, follow_redirects=True
    )
    assert "festgehalten (Fassung 1)" in _text(saved)
    assert "stammen aus Fassung 1" in _text(saved)
    sheet = db.scalars(select(EBalanceSheet)).one()
    assert _url(sheet) in _text(saved)


def test_form_assigns_accounts(app, db) -> None:
    books = Books(db)
    profit(books)
    books.accounts["odd"] = books.account("9850", "Sonderkonto", "asset")
    books.book(books.on(6, 1), ("odd", "70"), ("bank", "-70"))
    _user(db)
    client = _login(app)
    page = _text(client.get(f"/e-bilanz?company_id={books.company.id}"))
    assert "1 ohne Position" in page and "noch nicht vollständig" in page
    form = {
        **_scope(books),
        "account_id": books.accounts["odd"].id,
        "position": "bs.ass.currAss.receiv.other.other",
        "side": "debit",
        "chart": "skr03",
    }
    page = _text(client.post("/e-bilanz/konto-zuordnen", data=form, follow_redirects=True))
    assert "Zuordnung gespeichert" in page and "eigene Zuordnung" in page
    assert "stimmt überein" in page


def test_page_without_supported_year_explains(app, db) -> None:
    books = Books(db, year=2024)
    _user(db)
    client = _login(app)
    page = _text(client.get(f"/e-bilanz?company_id={books.company.id}"))
    assert "die 2025 oder 2026 beginnen" in page


def test_rest_prepares_saves_checks_and_sends(app, db, tmp_path: Path) -> None:
    app.config.update({**_make_eric_config(tmp_path), "ELSTER_ENVIRONMENT": "production"})
    books = Books(db, year=2025)
    profit(books)
    token = generate_api_token()
    _user(db).api_token_hash = hash_api_token(token)
    db.commit()
    client = app.test_client()
    client.environ_base["HTTP_AUTHORIZATION"] = f"Bearer {token}"
    base = "/api/v1/e-balance-sheets"
    scope = _scope(books)

    assert client.get(f"{base}/proposal", query_string={"company_id": 1}).status_code == 400
    foreign = client.get(f"{base}/proposal", query_string={**scope, "company_id": 99})
    assert foreign.status_code == 404
    proposal = client.get(
        f"{base}/proposal", query_string={**scope, "legal_form": "gmbh"}
    ).get_json()
    assert proposal["taxonomy"] == "6.8" and proposal["problems"] == []
    listed = client.get(f"{base}/positions", query_string={"taxonomy": "6.8"}).get_json()
    assert {item["section"] for item in listed["positions"]} >= {"Bilanz"}
    assert client.get(f"{base}/positions", query_string={"taxonomy": "1"}).status_code == 400

    body = {**scope, "inputs": proposal["inputs"] | {"special_cases": []}}
    assert client.post(f"{base}/preview", json=body).status_code == 200
    wrong = {**scope, "inputs": body["inputs"] | {"distributions": "5"}}
    refused = client.post(f"{base}/preview", json=wrong)
    assert refused.status_code == 422 and len(refused.get_json()["problems"]) == 1
    assert client.post(base, json={**body, "confirmed": "ja"}).status_code == 422
    created = client.post(base, json={**body, "confirmed": True})
    assert created.status_code == 201
    item = created.get_json()
    assert client.post(base, json={**body, "confirmed": True}).status_code == 409
    listing = client.get(base, query_string={"company_id": books.company.id}).get_json()
    assert [row["id"] for row in listing["e_balance_sheets"]] == [item["id"]]
    assert client.get(f"{base}/{item['id']}").get_json()["calculation"]["accounts"]

    assign = {
        "company_id": books.company.id,
        "account_id": books.accounts["cash"].id,
        "position": "bs.ass.currAss.receiv.other.other",
        "side": "debit",
    }
    assert client.post(f"{base}/account-position", json=assign).status_code == 200
    send = {"e_balance_sheet_id": item["id"], "environment": "production", "transport": "eric"}
    early = client.post("/api/v1/elster/ebilanz/preflight", json=send)
    assert early.status_code == 422
    close_fiscal_year(session=db, fiscal_year_id=books.fiscal_year.id, changed_by="pytest")
    checked = client.post("/api/v1/elster/ebilanz/preflight", json=send)
    assert checked.status_code == 200, checked.get_json()
    refused = client.post("/api/v1/elster/ebilanz/submit", json=send)
    assert refused.status_code == 422 and "confirmed=true" in refused.get_json()["error"]
    send["confirmed"] = True
    sent = client.post("/api/v1/elster/ebilanz/submit", json=send)
    assert sent.status_code == 201
    assert sent.get_json()["e_balance_sheet_id"] == item["id"]
    assert client.post("/api/v1/elster/ebilanz/submit", json=send).status_code == 422


def test_mock_test_is_no_filing_and_audit_export_contains_it(app, db) -> None:
    books = Books(db)
    sheet = _save(books, profit(books))
    set_account_position(
        session=db,
        company_id=books.company.id,
        account_id=books.accounts["cash"].id,
        position="bs.ass.currAss.receiv.other.other",
        side="debit",
        changed_by="pytest",
    )
    submission = _submit(db, app, sheet, "test", "mock")
    assert submission.transfer_ticket.startswith("MOCK-EBILANZ")
    assert sheet.status == "erstellt"
    content = build_audit_export_package(
        session=db,
        company_id=sheet.company_id,
        generated_at=datetime(2026, 12, 1, tzinfo=timezone.utc),
        commit_sha="test-commit",
    ).payload
    with ZipFile(BytesIO(content)) as archive:
        texts = {name: archive.read(name).decode("utf-8", "replace") for name in archive.namelist()}
    assert any(submission.transfer_ticket in text for text in texts.values())
    for table, marker in (
        ("e_balance_sheets", "bs.eqLiab.equity"),
        ("e_balance_account_positions", "bs.ass.currAss.receiv.other.other"),
    ):
        assert any(marker in text for name, text in texts.items() if table in name)


# --- Echte ERiC-Prüfung (nur lokal, ohne Senden) ----------------------------------------------

ERIC_LIBRARY = os.environ.get("OBH_TEST_ERIC_LIBRARY")
ERIC_CASES = CASES | {
    "every_debit": lambda books: every_range(books, "debit"),
    "every_credit": lambda books: every_range(books, "credit"),
}


@pytest.mark.skipif(not ERIC_LIBRARY, reason="OBH_TEST_ERIC_LIBRARY zeigt nicht auf ERiC")
@pytest.mark.parametrize("year", YEARS)
@pytest.mark.parametrize("chart", list(CHARTS))
@pytest.mark.parametrize("case", list(ERIC_CASES))
def test_record_passes_real_eric_validation(
    db, tmp_path: Path, case: str, chart: str, year: int
) -> None:
    from app.services.eric import EricClient

    books = Books(db, chart=chart, year=year)
    sheet = _save(books, ERIC_CASES[case](books))
    xml = _build(sheet)
    version = ebilanz_datenart_version(sheet)
    with EricClient(ERIC_LIBRARY, tmp_path) as client:
        result = client.process(xml, version, send=False, hints=True)
        assert result.ok, (result.message, result.findings)
        # Gegenprobe: Eine falsche Bilanzsumme weist ERiC zurück.
        total = f'>{sheet.calculation["values"]["bs.ass"]}</de-gaap-ci:bs.ass>'
        assert total in xml
        wrong = xml.replace(total, ">1.00</de-gaap-ci:bs.ass>")
        assert not client.process(wrong, version, send=False).ok


@pytest.mark.skipif(not ERIC_LIBRARY, reason="OBH_TEST_ERIC_LIBRARY zeigt nicht auf ERiC")
def test_following_year_passes_real_eric_validation(db, tmp_path: Path) -> None:
    from app.services.eric import EricClient

    books = Books(db, year=2025)
    assets(books)
    close_fiscal_year(session=db, fiscal_year_id=books.fiscal_year.id, changed_by="pytest")
    _continue_in(books, 2026)
    books.trade(sales="2000", purchases="100", salaries="300")
    inputs = _propose(books, legal_form="gmbh")["inputs"]
    sheet = _save(books, inputs | {"special_cases": []})
    with EricClient(ERIC_LIBRARY, tmp_path) as client:
        result = client.process(_build(sheet), ebilanz_datenart_version(sheet), send=False)
        assert result.ok, (result.message, result.findings)
