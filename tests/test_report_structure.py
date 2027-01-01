"""Gegliederte Bilanz und GuV: Gruppen, Positionen, Staffelform, Steuerbilanz, Schnittstellen."""

from __future__ import annotations

import re
from datetime import date
from decimal import Decimal
from pathlib import Path

import pytest

from app import create_app
from app.services.mcp_server import TOOLS
from app.services.report_structure import (
    ReportStructureError,
    parse_basis,
    structured_balance_sheet,
    structured_income_statement,
)
from app.services.reports import balance_sheet_for_company, income_statement_for_company
from app.services.tax_ledger import create_tax_adjustment, set_tax_ledger_year
from tests.ebilanz_cases import Books, profit
from tests.test_tax_ledger import (
    _code,
    _headers,
    _login,
    _record,
    _switch,
    _with_loss_accrual,
    _world,
)

D = Decimal
YEAR_END = date(2026, 12, 31)
YEAR = {"date_from": date(2026, 1, 1), "date_to": YEAR_END, "include_closing_entries": True}


@pytest.fixture()
def app(tmp_path: Path):
    return create_app(
        {"TESTING": True, "DATABASE_URL": f"sqlite+pysqlite:///{tmp_path / 'berichte.db'}"}
    )


@pytest.fixture()
def db(app):
    with app.extensions["db_session_factory"]() as session:
        yield session


def _sheet(books: Books, **changes) -> dict:
    scope = {"date_to": YEAR_END, "include_closing_entries": True} | changes
    return structured_balance_sheet(session=books.db, company_id=books.company.id, **scope)


def _statement(books: Books, **changes) -> dict:
    return structured_income_statement(
        session=books.db, company_id=books.company.id, **(YEAR | changes)
    )


def _find(nodes: list[dict], label: str) -> dict:
    return next(node for node in nodes if node["label"] == label)


def _codes(node: dict) -> list[str]:
    return [account["code"] for account in node["accounts"]]


def _check_sums(side: dict) -> None:
    """Jede Ebene ist die Summe der Ebene darunter."""
    for key in ("amount", "commercial", "difference"):
        assert side[key] == sum(group[key] for group in side["groups"])
        for group in side["groups"]:
            below = [*group["positions"], *group["accounts"]]
            assert group[key] == sum(node[key] for node in below)
            for position in group["positions"]:
                assert position[key] == sum(account[key] for account in position["accounts"])


def _with_tax_difference(books: Books) -> None:
    """Drohverlustrückstellung von 3.000 €, die das Steuerbuch ausbucht."""
    _with_loss_accrual(books)
    _switch(books)
    _record(
        books,
        tax_value={
            "account_code": _code(books, "loss_accrual"),
            "amount": "0",
            "counter_account_code": _code(books, "rent"),
        },
    )


@pytest.mark.parametrize("chart", ["skr03", "skr04"])
def test_balance_sheet_groups_accounts_by_position(db, chart: str) -> None:
    books = Books(db, chart=chart)
    _with_loss_accrual(books)
    sheet = _sheet(books)
    flat = balance_sheet_for_company(
        session=db, company_id=books.company.id, date_to=YEAR_END, include_closing_entries=True
    )

    assert sheet["chart"] == chart and sheet["basis"] == "commercial"
    assert sheet["totals"] == flat["totals"] and sheet["totals"]["is_balanced"]
    assets, passive = sheet["assets"], sheet["liabilities_and_equity"]
    _check_sums(assets)
    _check_sums(passive)
    assert [group["label"] for group in assets["groups"]] == ["Umlaufvermögen"]
    assert [group["label"] for group in passive["groups"]] == [
        "Eigenkapital", "Rückstellungen", "Verbindlichkeiten",
    ]
    current = assets["groups"][0]["positions"]
    assert _codes(_find(current, "Flüssige Mittel")) == [_code(books, "bank")]
    equity = _find(passive["groups"], "Eigenkapital")
    result = _find(equity["positions"], "Jahresüberschuss oder Jahresfehlbetrag")
    assert (_codes(result), result["amount"]) == (["P&L"], D("39500.00"))
    # Nur in der Handelsbilanz erlaubt, in der Zuordnung zur E-Bilanz deshalb ohne Position.
    accruals = _find(passive["groups"], "Rückstellungen")
    assert _codes(_find(accruals["positions"], "Sonstige Rückstellungen")) == [
        _code(books, "loss_accrual")
    ]


@pytest.mark.parametrize("chart", ["skr03", "skr04"])
def test_income_statement_in_staffel_form(db, chart: str) -> None:
    books = Books(db, chart=chart)
    profit(books)
    books.book(books.on(12, 30), ("interest", "420"), ("bank", "-420"))
    statement = _statement(books)
    flat = income_statement_for_company(session=db, company_id=books.company.id, **YEAR)

    assert statement["totals"] == flat["totals"]
    assert [(line["kind"], line["label"], line["amount"]) for line in statement["lines"]] == [
        ("position", "Gesamtleistung", D("100000.00")),
        ("position", "Materialaufwand", D("-30000.00")),
        ("subtotal", "Rohergebnis", D("70000.00")),
        ("position", "Personalaufwand", D("-20000.00")),
        ("subtotal", "Betriebsergebnis", D("50000.00")),
        ("position", "Zinsaufwendungen", D("-420.00")),
        ("position", "Ertragsteuern", D("-7500.00")),
        ("subtotal", "Ergebnis nach Steuern", D("42080.00")),
        ("total", "Jahresergebnis", D("42080.00")),
    ]
    assert _codes(statement["lines"][0]) == [_code(books, "revenue")]
    positions = [line for line in statement["lines"] if line["kind"] == "position"]
    assert sum(line["amount"] for line in positions) == flat["totals"]["net_income"]


def test_tax_basis_shows_differences_and_balancing_item(db) -> None:
    books = Books(db)
    _with_tax_difference(books)
    # Zeitraum und Schalter zählen nicht: Die Steuerbilanz gilt für das ganze Wirtschaftsjahr.
    sheet = _sheet(books, basis="tax", date_to=date(2026, 6, 30), include_closing_entries=False)
    commercial = _sheet(books)

    assert sheet["period"] == {
        "as_of": "2026-12-31", "fiscal_year": "2026", "include_closing_entries": True,
    }
    assert sheet["tax_ledger"]["enabled"] and not sheet["tax_ledger"]["problems"]
    assert sheet["totals"]["is_balanced"]
    assert sheet["totals"]["total_assets"] == commercial["totals"]["total_assets"]
    passive = sheet["liabilities_and_equity"]
    _check_sums(passive)
    assert passive["commercial"] == commercial["liabilities_and_equity"]["amount"]
    equity = _find(passive["groups"], "Eigenkapital")
    assert (equity["amount"] - equity["commercial"], equity["difference"]) == (3000, 3000)
    balancing = _find(equity["positions"], "Steuerlicher Ausgleichsposten")
    assert (balancing["amount"], balancing["commercial"]) == (3000, 0)
    accruals = _find(passive["groups"], "Rückstellungen")
    other = _find(accruals["positions"], "Sonstige Rückstellungen")
    assert (other["amount"], other["commercial"], other["difference"]) == (0, 3000, -3000)

    statement = _statement(books, basis="tax", date_from=None, date_to=date(2026, 3, 31))
    assert statement["period"]["date_from"] == "2026-01-01"
    total = statement["lines"][-1]
    assert (total["amount"] - total["commercial"], total["difference"]) == (3000, 3000)
    assert total["amount"] == statement["totals"]["net_income"]
    rent = _find(statement["lines"], "Sonstige betriebliche Aufwendungen")
    assert (rent["amount"], rent["difference"]) == (0, 3000)


def test_tax_basis_without_tax_ledger_equals_commercial(db) -> None:
    books = Books(db)
    profit(books)
    sheet, commercial = _sheet(books, basis="tax"), _sheet(books)
    assert sheet["tax_ledger"]["enabled"] is False
    assert sheet["totals"] == commercial["totals"]
    assert sheet["liabilities_and_equity"]["difference"] == 0
    with pytest.raises(ReportStructureError, match="kein Wirtschaftsjahr"):
        _sheet(books, basis="tax", date_to=date(2031, 12, 31))


def test_unknown_chart_falls_back_to_account_types(db, monkeypatch) -> None:
    books = Books(db)
    profit(books)
    monkeypatch.setattr(
        "app.services.report_structure.detect_company_chart", lambda **_: None
    )
    sheet, statement = _sheet(books), _statement(books)
    assert sheet["chart"] is None and sheet["totals"]["is_balanced"]
    assert [group["label"] for group in sheet["liabilities_and_equity"]["groups"]] == [
        "Eigenkapital", "Rückstellungen und Verbindlichkeiten",
    ]
    _check_sums(sheet["liabilities_and_equity"])
    assert [line["label"] for line in statement["lines"]] == [
        "Erträge", "Aufwendungen", "Jahresergebnis",
    ]


def test_parse_basis() -> None:
    assert [parse_basis(value) for value in (None, "", "commercial", "HB", "tax", "StB")] == [
        "commercial", "commercial", "commercial", "commercial", "tax", "tax",
    ]
    with pytest.raises(ReportStructureError):
        parse_basis("ifrs")


def test_api_adds_structure_on_request(tmp_path: Path) -> None:
    app = create_app(
        {
            "TESTING": True,
            "DATABASE_URL": f"sqlite+pysqlite:///{tmp_path / 'api.db'}",
            "API_REQUIRE_AUTH": True,
        }
    )
    world = _world(app)
    client = app.test_client()

    def get(path: str, user: str = "anna", **query):
        return client.get(
            f"/api/v1/{path}",
            query_string={"company_id": world["company_id"], "date_to": "2026-12-31", **query},
            headers=_headers(user),
        )

    plain = get("balance-sheet").get_json()
    assert "structure" not in plain
    structured = get("balance-sheet", structured="true").get_json()
    # Die bisherigen Felder bleiben unverändert.
    assert {key: value for key, value in structured.items() if key != "structure"} == plain
    structure = structured["structure"]
    assert structure["basis"] == "commercial"
    assert structure["totals"]["total_assets"] == plain["totals"]["total_assets"]
    assert structure["assets"]["groups"][0]["label"] == "Umlaufvermögen"

    tax = get("balance-sheet", basis="tax").get_json()["structure"]
    assert tax["basis"] == "tax" and tax["tax_ledger"]["enabled"] is False
    statement = get("income-statement", structured="1", date_from="2026-01-01").get_json()
    assert statement["structure"]["lines"][-1] == {
        "key": "is.netIncome", "label": "Jahresergebnis", "kind": "total",
        "amount": statement["totals"]["net_income"],
        "commercial": statement["totals"]["net_income"], "difference": "0.00",
    }
    assert "structure" not in get("income-statement").get_json()

    assert get("balance-sheet", basis="ifrs").status_code == 400
    assert get("balance-sheet", basis="tax", date_to="2031-12-31").status_code == 422
    assert get("balance-sheet", "fritz", structured="true").status_code == 404


def test_mcp_tools_offer_structure() -> None:
    by_name = {tool.name: tool.to_mcp() for tool in TOOLS}
    for name in ("get_balance_sheet", "get_income_statement"):
        properties = by_name[name]["inputSchema"]["properties"]
        assert properties["structured"]["type"] == "boolean"
        assert properties["basis"]["enum"] == ["commercial", "tax"]
    assert "structured" not in by_name["get_trial_balance"]["inputSchema"]["properties"]


def _page(response) -> str:
    assert response.status_code == 200, response.status_code
    return re.sub(r"\s+", " ", response.get_data(as_text=True))


def test_reports_page_tabs_and_basis_switch(app) -> None:
    world = _world(app)
    with app.extensions["db_session_factory"]() as db:
        ids = {"company_id": world["company_id"], "fiscal_year_id": world["fiscal_year_id"]}
        set_tax_ledger_year(session=db, enabled=True, changed_by="pytest", **ids)
        create_tax_adjustment(
            session=db,
            changed_by="pytest",
            kind="impending_losses",
            description="Verlust aus Mietvertrag",
            reason="Steuerlich keine Rückstellung für drohende Verluste.",
            tax_value={"account_code": "0976", "amount": "0", "counter_account_code": "4210"},
            **ids,
        )
        db.commit()
    anna = _login(app, "anna")
    scope = {"company_id": world["company_id"]}

    page = _page(anna.get("/berichte", query_string=scope))
    for label in ("Bilanz", "GuV", "Summen und Salden", "Exporte"):
        assert f">{label}</a>" in page
    assert 'data-tab-panel="bilanz" >' in page and 'data-tab-panel="guv" hidden>' in page
    assert "Summe Aktiva" in page and "Summe Passiva" in page and "Rohergebnis" in page
    assert "Bilanzgleichheit: <span class=\"badge badge-success\">Ja</span>" in page
    assert "Steuerlicher Ausgleichsposten" not in page

    tax_args = {"tab": "guv", "basis": "tax", "date_to": YEAR_END.isoformat()}
    page = _page(anna.get("/berichte", query_string={**scope, **tax_args}))
    assert 'data-tab-panel="guv" >' in page and 'data-tab-panel="bilanz" hidden>' in page
    assert "Steuerlicher Ausgleichsposten" in page and "Abweichung zur Handelsbilanz" in page
    assert 'name="basis" value="tax"' in page and 'name="tab" value="guv"' in page
    assert ">+3.000,00</span>" in page and ">−3.000,00</span>" in page

    # Ohne Wirtschaftsjahr am Stichtag: Grund nennen und die Handelsbilanz zeigen.
    page = _page(
        anna.get("/berichte", query_string={**scope, "basis": "tax", "date_to": "2031-12-31"})
    )
    assert "lässt sich gerade nicht zeigen" in page and "kein Wirtschaftsjahr" in page
    assert "Steuerlicher Ausgleichsposten" not in page
    assert "Muster GmbH" not in _page(_login(app, "fritz").get("/berichte", query_string=scope))
