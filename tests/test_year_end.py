"""Jahresabschluss: Checkliste, ganzer Ablauf 2026 bis 2028, Freigabe, Schnittstellen (ADR-016)."""

from __future__ import annotations

import json
import re
import zipfile
from datetime import UTC, date, datetime
from io import BytesIO
from pathlib import Path

import pytest
from sqlalchemy import select

from app.auth import generate_api_token, hash_api_token
from app.services import ebilanz_taxonomy
from app.services.audit_export import build_audit_export_package
from app.services.audit_log import verify_audit_log_integrity
from app.services.chat import chat_tool_blocked, chat_tool_requires_confirmation
from app.services.corporate_tax import corporate_tax_ledger_problem
from app.services.ebilanz import e_balance_ledger_problem
from app.services.ebilanz_taxonomy import Taxonomy
from app.services.elster import (
    ElsterError,
    ElsterNoticeRequiredError,
    preflight_corporate_tax_return,
    preflight_e_balance_sheet,
    preflight_trade_tax_return,
    submit_corporate_tax_return,
    submit_e_balance_sheet,
    submit_trade_tax_return,
)
from app.services.income_taxes import save_income_tax_return
from app.services.internal_api import InProcessApiClient
from app.services.mcp_server import MCPServer
from app.services.periods import close_fiscal_year
from app.services.tax_ledger import create_tax_adjustment, set_tax_ledger_year
from app.services.tax_ledger_closing import closing_status
from app.services.tax_ledger_rules import TaxLedgerError
from app.services.trade_tax import trade_tax_ledger_problem
from app.services.year_end_checklist import year_end_checklist
from domain.models import ElsterSubmission, TaxAdjustment, TaxLedgerClosing, User
from tests.ebilanz_cases import Books, profit
from tests.test_ebilanz_tax import _inputs
from tests.test_elster_ebilanz import _save as save_sheet
from tests.test_elster_gewst import _login as _filing_login
from tests.test_elster_gewst import _user
from tests.test_tax_ledger import (
    CHECK,
    ENTRY,
    _app,
    _headers,
    _login,
    _page,
    _switch,
    _world,
    _year,
)
from tests.test_tax_ledger_closing import (
    _close,
    _codes,
    _finish,
    _reopen,
    _status,
    _tamper,
)
from tests.test_tax_result import (
    EXAMPLE,
    _book_example_taxes,
    _book_example_year,
    _example_goods,
    _example_inputs,
    _loss_adjustment,
    _save,
    _save_corporate,
)
from tests.test_vat_returns import _make_eric_config

STEPS = (
    "bookings", "tax_values", "tax_calculation", "tax_provision", "commercial_close",
    "tax_ledger_close", "filings", "disclosure",
)


@pytest.fixture()
def app(tmp_path: Path):
    return _app(tmp_path)


@pytest.fixture()
def db(app):
    with app.extensions["db_session_factory"]() as session:
        yield session


def _states(books: Books, year: int) -> dict[str, str]:
    checklist = year_end_checklist(books.db, books.company.id, _year(books, year).id)
    assert tuple(step["key"] for step in checklist["steps"]) == STEPS
    assert [step["number"] for step in checklist["steps"]] == list(range(1, 9))
    return {step["key"]: step["state"] for step in checklist["steps"]}


def _notes(books: Books, year: int, key: str) -> str:
    checklist = year_end_checklist(books.db, books.company.id, _year(books, year).id)
    return " ".join(next(step["notes"] for step in checklist["steps"] if step["key"] == key))


# --- Freigabe der Steuermeldungen ---------------------------------------------------------------

REPORTS = {
    "e_balance": (e_balance_ledger_problem, preflight_e_balance_sheet, submit_e_balance_sheet),
    "corporate": (
        corporate_tax_ledger_problem, preflight_corporate_tax_return, submit_corporate_tax_return
    ),
    "trade": (trade_tax_ledger_problem, preflight_trade_tax_return, submit_trade_tax_return),
}


def _scope(app, books: Books, name: str, item) -> dict:
    key = "e_balance_sheet_id" if name == "e_balance" else "income_tax_return_id"
    return {"session": books.db, key: item.id, "config": app.config}


def _submit(app, books: Books, name: str, item, *, user="anna", environment="production"):
    return REPORTS[name][2](
        **_scope(app, books, name, item), transport="eric", environment=environment,
        changed_by=user,
    )


def _filing_books(app, db, tmp_path: Path, year: int = 2025) -> Books:
    """Jahr mit Unterschied, für das ERiC alle drei Vordrucke kennt; noch nicht abgeschlossen."""
    app.config.update(_make_eric_config(tmp_path))
    _user(db)  # „anna“ hat die ELSTER-Hinweise bestätigt.
    books = Books(db, year=year)
    books.uploads = tmp_path / "belege"
    _switch(books, year)
    profit(books)
    books.book(books.on(12, 30), ("rent", "3000"), ("loss_accrual", "-3000"))
    _loss_adjustment(books, year)
    books.fiscal_year = _year(books, year)
    books.items = {
        "e_balance": save_sheet(books, _inputs(books)),
        "corporate": _save_corporate(books, year),
        "trade": _save(books, year),
    }
    return books


def _transmitted(db) -> int:
    return len(
        db.scalars(select(ElsterSubmission).where(ElsterSubmission.status == "transmitted")).all()
    )


def test_reports_are_released_together_and_only_when_sealed(app, db, tmp_path: Path) -> None:
    books = _filing_books(app, db, tmp_path)

    def blocked(message: str) -> None:
        for name, item in books.items.items():
            problem, check, _ = REPORTS[name]
            assert re.search(message, problem(db, item) or ""), name
            errors = check(**_scope(app, books, name, item), **CHECK)["errors"]
            assert any(re.search(message, error) for error in errors), name
            for environment in ("test", "production"):
                with pytest.raises(ElsterError, match=message):
                    _submit(app, books, name, item, environment=environment)
        assert db.scalars(select(ElsterSubmission)).all() == []

    blocked("Gesperrt: Das Steuerbuch 2025 ist noch nicht festgeschrieben")
    _finish(books, 2025)
    blocked("noch nicht festgeschrieben")
    _close(books, 2025)
    for name, item in books.items.items():
        assert REPORTS[name][0](db, item) is None, name
        assert REPORTS[name][1](**_scope(app, books, name, item), **CHECK)["errors"] == [], name
    _reopen(books, 2025)
    blocked("noch nicht festgeschrieben")
    _close(books, 2025)
    # Am Programm vorbei geändert: Das Siegel bricht, alle drei sind gesperrt.
    _tamper(
        books, "UPDATE tax_adjustment SET reason = 'anders'", "obk_tax_adjustment_no_update"
    )
    db.expire_all()
    blocked("passt nicht mehr zu seinem Siegel")


def test_sealing_sends_nothing_and_keeps_every_other_barrier(app, db, tmp_path: Path) -> None:
    books = _filing_books(app, db, tmp_path)
    _finish(books, 2025)
    _close(books, 2025)
    assert db.scalars(select(ElsterSubmission)).all() == []
    assert {item.status for item in books.items.values()} == {"erstellt"}
    _user(db, "berta", confirmed=False)
    for name, item in books.items.items():
        with pytest.raises(ElsterNoticeRequiredError):
            _submit(app, books, name, item, user="berta")
        app.config["ELSTER_ENVIRONMENT"] = "test"
        with pytest.raises(ElsterError, match="ELSTER_ENVIRONMENT=production"):
            _submit(app, books, name, item)
        app.config["ELSTER_ENVIRONMENT"] = "production"
        # Ein Testfall ist keine Abgabe.
        _submit(app, books, name, item, environment="test")
        db.refresh(item)
        assert item.status == "erstellt"
    assert _status(books, 2025)["can_reopen"]


@pytest.mark.parametrize("name", list(REPORTS))
def test_filed_year_stays_sealed(app, db, tmp_path: Path, name: str) -> None:
    """Nach der ersten verbindlichen Abgabe geht das Steuerbuch nicht mehr auf."""
    books = _filing_books(app, db, tmp_path)
    _finish(books, 2025)
    _close(books, 2025)
    _submit(app, books, name, books.items[name])
    assert _transmitted(db) == 1
    assert "verbindlich abgegeben" in _notes(books, 2025, "filings")
    with pytest.raises(TaxLedgerError, match="Schon verbindlich abgegeben"):
        _reopen(books, 2025)
    db.rollback()
    # Die übrigen Meldungen bleiben frei, denn der Stand ist derselbe.
    for other in set(REPORTS) - {name}:
        _submit(app, books, other, books.items[other])
    assert _transmitted(db) == 3
    assert _states(books, 2025)["filings"] == "done"
    assert _codes(books) == set()


def test_failed_filing_is_named_before_reopening(app, db, tmp_path: Path) -> None:
    """Ein gescheiterter verbindlicher Versuch kann trotzdem angekommen sein."""
    books = _filing_books(app, db, tmp_path)
    _finish(books, 2025)
    _close(books, 2025)
    assert _status(books, 2025)["reopen_notices"] == []
    command = Path(app.config["ELSTER_ERIC_COMMAND"])
    working = command.read_text(encoding="utf-8")
    command.write_text("#!/bin/sh\nexit 9\n", encoding="utf-8")
    with pytest.raises(ElsterError, match="recorded as failed"):
        _submit(app, books, "trade", books.items["trade"])
    notices = _status(books, 2025)["reopen_notices"]
    assert len(notices) == 1 and "Mein ELSTER prüfen" in notices[0]
    command.write_text(working, encoding="utf-8")
    # Wiederholen ist ebenso verbindlich und braucht über REST und MCP die Bestätigung.
    failed = db.scalars(select(ElsterSubmission)).one().id
    path = f"/api/v1/elster/submissions/{failed}/retry"
    token = generate_api_token()
    db.scalars(select(User).where(User.username == "anna")).one().api_token_hash = (
        hash_api_token(token)
    )
    db.commit()
    client = app.test_client()
    client.environ_base["HTTP_AUTHORIZATION"] = f"Bearer {token}"
    refused = client.post(path, json={})
    assert refused.status_code == 422 and "confirmed=true" in refused.json["error"]
    page = _filing_login(app).post(
        f"/ustva/elster-submissions/{failed}/retry", follow_redirects=True
    )
    assert "dort senden" in page.get_data(as_text=True)
    assert _transmitted(db) == 0
    repeated = client.post(path, json={"confirmed": True})
    assert repeated.status_code == 201, repeated.json
    db.expire_all()
    assert _transmitted(db) == 1
    assert _status(books, 2025)["reopen_obstacles"]


# --- Ganzer Ablauf ------------------------------------------------------------------------------


def _save_estimates(books: Books, year: int) -> None:
    for kind in ("corporate_income", "trade_tax"):
        save_income_tax_return(
            session=books.db, company_id=books.company.id, year=year, tax_type=kind,
            declaration_type="declaration", changed_by="pytest",
            **({"municipality_multiplier": "400"} if kind == "trade_tax" else {}),
        )


@pytest.mark.parametrize("chart", ["skr03", "skr04"])
def test_whole_flow_from_2026_to_2028(app, db, tmp_path: Path, monkeypatch, chart: str) -> None:
    """Drei Jahre in der Reihenfolge der Checkliste.

    Grenzen heute: Die Taxonomie reicht bis 2026, danach steht hier 6.9 nur zum Rechnen. Den
    KSt-Vordruck rechnet OpenBuchhaltung bis 2027, ERiC 44 kennt KSt und GewSt bis 2025.
    """
    app.config.update(_make_eric_config(tmp_path))
    _user(db)
    books = Books(db, chart=chart)
    books.uploads = tmp_path / "belege"
    goods = _example_goods(books)
    for year in EXAMPLE:
        taxonomies = ebilanz_taxonomy.TAXONOMIES
        if year > 2026:
            assert "noch keine Taxonomie" in _notes(books, year, "filings")
            monkeypatch.setattr(
                ebilanz_taxonomy, "TAXONOMIES",
                (*taxonomies, Taxonomy(version="6.9", release="2025-04-01",
                                       fiscal_year_start=year)),
            )
        assert _states(books, year)["tax_ledger_close"] == "waiting"
        _book_example_year(books, goods, year)
        states = _states(books, year)
        assert (states["bookings"], states["tax_values"]) == ("check", "check")
        assert states["tax_calculation"] == "open"
        _save_estimates(books, year)
        assert _states(books, year)["tax_calculation"] == "done"
        _book_example_taxes(books, year)
        assert _states(books, year)["commercial_close"] == "open"
        _finish(books, year)
        states = _states(books, year)
        assert states["tax_ledger_close"] == "open" and states["filings"] == "waiting"
        closed = _close(books, year)
        assert closed["result"]["tax_net_income"] == EXAMPLE[year][9]
        assert _states(books, year)["tax_ledger_close"] == "done"

        books.fiscal_year = _year(books, year)
        trade, corporate = _example_inputs(year)
        items = {
            "e_balance": save_sheet(books, _inputs(books)),
            "trade": _save(books, year, **trade),
        }
        if year <= 2027:
            items["corporate"] = _save_corporate(books, year, **corporate)
        for name, item in items.items():
            assert REPORTS[name][0](db, item) is None, (name, year)
        # KSt und GewSt gibt es für diese Jahre noch nicht; nichts verlässt das Programm.
        for name in set(items) - {"e_balance"}:
            errors = REPORTS[name][1](
                **_scope(app, books, name, items[name]), transport="eric", environment="test"
            )["errors"]
            assert any("neueren ERiC-Version" in error for error in errors), errors
            for environment in ("test", "production"):
                with pytest.raises(ElsterError):
                    _submit(app, books, name, items[name], environment=environment)
        notes = _notes(books, year, "filings")
        assert notes.count("neueren ERiC-Version") == 2 and "bereit zum Prüfen" in notes
        if year == 2026:
            _submit(app, books, "e_balance", items["e_balance"])
        assert _transmitted(db) == 1
        assert _states(books, year)["filings"] == "open"
        assert _codes(books) == set()

    assert [item["version"] for item in _status(books, 2028)["closings"]] == [1]
    assert _status(books, 2026)["reopen_obstacles"][0].startswith("Schon verbindlich abgegeben")
    assert verify_audit_log_integrity(session=db, tenant_id=books.company.tenant_id).valid
    package = build_audit_export_package(
        session=db, company_id=books.company.id, generated_at=datetime(2029, 3, 1, tzinfo=UTC)
    )
    with zipfile.ZipFile(BytesIO(package.payload)) as archive:
        closings, adjustments, history = (
            json.loads(archive.read(f"data/{name}.json"))
            for name in ("tax_ledger_closings", "tax_adjustments", "tax_adjustment_history")
        )
    assert [row["content"]["period_label"] for row in closings] == ["2026", "2027", "2028"]
    assert adjustments and all(row["content_hash"] for row in adjustments)
    assert {"closed", "created"} <= {row["action"] for row in history}


def test_company_without_tax_ledger_uses_the_same_list(db) -> None:
    books = Books(db)
    states = _states(books, 2026)
    assert (states["tax_values"], states["tax_ledger_close"]) == ("not_needed", "not_needed")
    assert (states["commercial_close"], states["disclosure"]) == ("open", "check")
    later = books.add_year(2027)
    db.commit()
    assert _states(books, 2027)["commercial_close"] == "waiting"
    assert "2026" in _notes(books, 2027, "commercial_close") and later.label == "2027"
    status = closing_status(db, books.company.id, books.fiscal_year.id)
    assert not status["enabled"] and status["obstacles"] == [] and not status["can_close"]


def test_missing_depreciation_and_open_bank_lines_are_named(db) -> None:
    from domain.models import BankTransaction
    from tests.test_asset_tax import _asset, _depreciate

    books = Books(db)
    books.open_with_capital()
    asset = _asset(books, "Regal", "3600", date(2026, 1, 10))
    db.add(
        BankTransaction(
            tenant_id=books.company.tenant_id, company_id=books.company.id,
            bank_account_id=books.accounts["bank"].id, booking_date=date(2026, 5, 4),
            amount=-12, purpose="Erfundener Umsatz", dedup_hash="x" * 64,
        )
    )
    db.commit()
    notes = _notes(books, 2026, "bookings")
    assert "Abschreibung noch nicht gebucht" in notes and "Regal" in notes
    assert "Bankumsätze ohne Buchung: 1" in notes
    assert _states(books, 2026)["bookings"] == "open"
    _depreciate(books, asset, 2026)
    assert "Abschreibung" not in _notes(books, 2026, "bookings")


# --- Schnittstellen -----------------------------------------------------------------------------


@pytest.fixture()
def world(tmp_path: Path):
    """Abgeschlossenes Jahr mit einem Satz im Steuerbuch; „chef“ ist Administrator."""
    from app.auth import hash_api_token, hash_password

    app = _app(tmp_path, API_REQUIRE_AUTH=True, DOCUMENT_UPLOAD_DIR=str(tmp_path / "belege"))
    world = _world(app)
    scope = {key: world[key] for key in ("company_id", "fiscal_year_id")}
    with app.extensions["db_session_factory"]() as db:
        tenant_id = db.scalar(select(User.tenant_id).where(User.username == "anna"))
        db.add(
            User(
                username="chef", password_hash=hash_password("passwort1234"),
                role="Admin", tenant_id=tenant_id,
                api_token_hash=hash_api_token("obk_chef"),
            )
        )
        db.commit()
        set_tax_ledger_year(session=db, **scope, enabled=True, changed_by="pytest")
        create_tax_adjustment(session=db, **scope, **ENTRY, changed_by="pytest")
        close_fiscal_year(
            session=db, fiscal_year_id=scope["fiscal_year_id"], changed_by="pytest"
        )
    return app, scope


def test_api_closes_reverses_and_reopens(world) -> None:
    app, scope = world
    client, base = app.test_client(), "/api/v1"

    def get(path: str, user: str = "paul"):
        return client.get(f"{base}{path}", query_string=scope, headers=_headers(user))

    def post(path: str, body: dict, user: str = "chef"):
        return client.post(f"{base}{path}", json=body, headers=_headers(user))

    status = get("/tax-ledger/closing").json
    assert status["can_close"] and status["result"]["tax_net_income"]
    body = {**scope, "confirmed": True, "checksum": status["checksum"]}
    assert get("/tax-ledger/closing", "fritz").status_code == 404
    assert get("/year-end-checklist", "fritz").status_code == 404
    assert [step["key"] for step in get("/year-end-checklist").json["steps"]] == list(STEPS)
    for user in ("anna", "paul", "fritz"):
        assert post("/tax-ledger/close", body, user).status_code == 403
    assert post("/tax-ledger/close", {**scope, "checksum": status["checksum"]}).status_code == 422
    assert post("/tax-ledger/close", {**body, "confirmed": "true"}).status_code == 422
    assert post("/tax-ledger/close", {**body, "checksum": "x"}).status_code == 422
    assert post("/tax-ledger/close", {**body, "extra": 1}).status_code == 400
    closed = post("/tax-ledger/close", body)
    assert closed.status_code == 200 and closed.json["is_closed"], closed.json
    assert len(closed.json["closings"][0]["documents"]) == 3

    item = get("/tax-ledger/adjustments").json["adjustments"][0]
    assert item["is_sealed"] and item["sealed_by"] == "chef"
    path = f"/tax-ledger/adjustments/{item['id']}"
    assert post(path, {"reason": "x"}, "anna").status_code == 422
    assert post(f"{path}/reverse", {"reason": "x"}, "anna").status_code == 422
    again = {**scope, "confirmed": True, "checksum": closed.json["checksum"], "reason": "Fehler"}
    assert post("/tax-ledger/reopen", again, "anna").status_code == 403
    assert post("/tax-ledger/reopen", {**again, "reason": ""}).status_code == 422
    assert post("/tax-ledger/reopen", {**again, "confirmed": False}).status_code == 422
    assert post("/tax-ledger/reopen", again).json["is_closed"] is False
    assert post("/tax-ledger/reopen", again).status_code == 404
    assert post(f"{path}/reverse", {"reason": "x"}, "paul").status_code == 403
    assert post(f"{path}/reverse", {"reason": "x"}, "fritz").status_code == 404
    reversal = post(f"{path}/reverse", {"reason": "Zu hoch"}, "anna")
    assert reversal.status_code == 201 and reversal.json["reversal_of_id"] == item["id"]


def test_mcp_needs_the_confirmed_state(world) -> None:
    app, scope = world
    with app.extensions["db_session_factory"]() as db:
        user = db.scalars(select(User).where(User.username == "chef")).one()
        api_user = {key: getattr(user, key) for key in ("id", "username", "role", "tenant_id")}
    server = MCPServer(http=InProcessApiClient(app, api_user=api_user, global_access=False))

    def call(tool: str, **arguments) -> tuple[bool, str]:
        response = server.handle(
            {
                "jsonrpc": "2.0", "id": 1, "method": "tools/call",
                "params": {"name": tool, "arguments": {**scope, **arguments}},
            }
        )
        if "error" in response:
            return False, json.dumps(response["error"])
        result = response["result"]
        return not result.get("isError"), result["content"][0]["text"]

    status = json.loads(call("get_tax_ledger_closing")[1])
    assert json.loads(call("get_year_end_checklist")[1])["steps"][5]["state"] == "open"
    checksum = status["checksum"]
    assert not call("close_tax_ledger_year")[0]
    assert not call("close_tax_ledger_year", confirmed=False, checksum=checksum)[0]
    assert not call("close_tax_ledger_year", confirmed=True, checksum="geraten")[0]
    ok, answer = call("close_tax_ledger_year", confirmed=True, checksum=checksum)
    closed = json.loads(answer)
    assert ok and closed["is_closed"]
    assert not call("reopen_tax_ledger_year", confirmed=True, checksum=checksum, reason="x")[0]
    assert call(
        "reopen_tax_ledger_year", confirmed=True, checksum=closed["checksum"], reason="Fehler"
    )[0]


def test_chat_never_closes_or_reopens_without_the_user() -> None:
    for tool in ("close_tax_ledger_year", "reopen_tax_ledger_year", "reverse_tax_adjustment"):
        assert chat_tool_requires_confirmation(tool)
    for tool in ("get_year_end_checklist", "get_tax_ledger_closing"):
        assert not chat_tool_blocked(tool) and not chat_tool_requires_confirmation(tool)
    for tool in ("submit_e_balance_sheet_elster", "submit_corporate_tax_return_elster",
                 "submit_trade_tax_return_elster"):
        assert chat_tool_blocked(tool)


def test_pages_lead_through_the_year_end(world) -> None:
    app, scope = world
    chef, anna = _login(app, "chef"), _login(app, "anna")

    def page(client=chef, path: str = "/jahresabschluss") -> str:
        return _page(client.get(path, query_string=scope))

    def post(path: str, client=chef, **data) -> str:
        response = client.post(path, data={**scope, **data}, follow_redirects=True)
        return _page(response)

    seal = "/jahresabschluss/steuerbuch/festschreiben"
    reopen = "/jahresabschluss/steuerbuch/oeffnen"
    shown = page()
    assert "Handelsbilanz offenlegen" in shown and "nie Steuerbuch" in shown
    checksum = re.search(r'name="checksum" value="([0-9a-f]{64})"', shown).group(1)
    assert "Festschreiben kann nur ein Administrator" in page(anna)
    assert "gehen erst, wenn das Steuerbuch" in page(path="/steuerbilanz")
    assert "darf nur ein Administrator" in post(seal, anna, confirmed="1", checksum=checksum)
    assert "ausdrücklich bestätigen" in post(seal, checksum=checksum)
    done = post(seal, confirmed="1", checksum=checksum)
    assert "ist festgeschrieben." in done and "ueberleitungsrechnung-" in done
    ledger = page(path="/steuerbilanz")
    assert "Festgeschrieben am" in ledger and "Satz erfassen" not in ledger
    assert "Ändern</a>" not in ledger and "Stornieren" not in ledger
    with app.extensions["db_session_factory"]() as db:
        item_id = db.scalar(select(TaxAdjustment.id))
        checksum = db.scalar(select(TaxLedgerClosing.content_hash))
    assert chef.get("/steuerbilanz", query_string={**scope, "edit": item_id}).status_code == 404
    pdf = chef.get(
        "/api/v1/exports/tax-ledger.csv", query_string=scope, headers=_headers("chef")
    ).get_data(as_text=True)
    assert "Steuerbuch festgeschrieben am" in pdf

    opened = post(reopen, confirmed="1", checksum=checksum, reason="Beleg nachgereicht")
    assert "ist wieder geöffnet." in opened and "Grund: Beleg nachgereicht" in opened
    ledger = page(anna, "/steuerbilanz")
    assert "Stornieren" in ledger and "Satz erfassen" in ledger
    reversed_page = post(f"/steuerbilanz/saetze/{item_id}/stornieren", anna, reason="Zu hoch")
    assert "Der Satz ist storniert." in reversed_page
    assert f"storniert durch Satz {item_id + 1}" in reversed_page
    assert f"hebt Satz {item_id} auf" in reversed_page
