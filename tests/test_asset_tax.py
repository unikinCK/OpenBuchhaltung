"""Steuerliche Werte je Anlagegut: Sätze, Sperren, Doppelzählung und Verzeichnis (ADR-016)."""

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
from sqlalchemy import create_engine, func, inspect, select, text

from app.db import _alembic_config, create_session_factory
from app.services.asset_tax import (
    delete_tax_valuation,
    post_tax_depreciation,
    set_tax_valuation,
    tax_valuation_detail,
)
from app.services.asset_tax_register import tax_asset_register
from app.services.audit_export import build_audit_export_package
from app.services.audit_log import verify_audit_log_integrity
from app.services.chat import chat_tool_blocked, chat_tool_requires_confirmation
from app.services.compliance_integrity import verify_compliance_integrity
from app.services.fixed_assets import (
    FixedAssetError,
    FixedAssetInput,
    cancel_fixed_asset,
    create_fixed_asset,
    dispose_fixed_asset,
    post_depreciation,
    record_impairment,
)
from app.services.internal_api import InProcessApiClient
from app.services.journal_entries import JournalEntryCreationError, reverse_journal_entry
from app.services.mcp_server import MCPServer
from app.services.reports import trial_balance_for_company
from app.services.tax_ledger import (
    TaxLedgerError,
    TaxLedgerNotFound,
    TaxLedgerStale,
    create_tax_adjustment,
    delete_tax_adjustment,
    list_tax_adjustments,
    serialize_tax_adjustment,
    tax_reconciliation,
    topic_catalog,
    update_tax_adjustment,
)
from app.services.tax_ledger_export import ASSET_REGISTER, tax_ledger_csv
from domain.models import (
    Account,
    AssetTaxMovement,
    AssetTaxValuation,
    AuditLog,
    FixedAsset,
    JournalEntry,
    TaxAdjustment,
    TaxAdjustmentAsset,
    TaxAdjustmentLine,
    User,
)
from tests.ebilanz_cases import Books
from tests.test_tax_ledger import (
    _app,
    _credit,
    _debit,
    _headers,
    _login,
    _page,
    _record,
    _report,
    _switch,
    _world,
    _year,
)

D = Decimal
REASON = "Steuerliches Wahlrecht, betrieblich genutzt."
SPECIAL = {
    "special_per_year": {"2026": "2400"},
    "profit_limit_confirmed": True,
    "business_use_confirmed": True,
}
DIGITAL = {"method": "digital", "reason": "BMF 22.02.2022"}


@pytest.fixture()
def app(tmp_path: Path):
    return _app(tmp_path)


@pytest.fixture()
def db(app):
    with app.extensions["db_session_factory"]() as session:
        yield session


@pytest.fixture()
def books(db) -> Books:
    result = Books(db)
    result.open_with_capital()
    _switch(result)
    return result


def _asset(books: Books, number: str, cost: str, day: date, months: int | None = 36, **more):
    """Anlagegut samt Zugangsbuchung."""
    account = more.pop("account", "office")
    _year(books, day.year)
    books.book(day, (account, cost), ("bank", f"-{cost}"))
    return create_fixed_asset(
        session=books.db,
        payload=FixedAssetInput(
            **{
                "company_id": books.company.id,
                "asset_number": number,
                "name": f"Gut {number}",
                "acquisition_date": day,
                "acquisition_cost": D(cost),
                "method": "linear",
                "useful_life_months": months,
                "asset_account_id": books.accounts[account].id,
                "depreciation_account_id": books.accounts["depreciation"].id,
                "changed_by": "pytest",
                **more,
            }
        ),
    )


def _value(books: Books, asset, **values) -> dict:
    options = {key: values.pop(key) for key in ("create_accounts", "preview") if key in values}
    return set_tax_valuation(
        session=books.db,
        company_id=books.company.id,
        asset_id=asset.id,
        values={"reason": REASON, **values},
        changed_by="pytest",
        **{"create_accounts": True, **options},
    )


def _depreciate(books: Books, asset, year: int = 2026) -> None:
    post_depreciation(
        session=books.db, fixed_asset_id=asset.id, fiscal_year=year, changed_by="pytest"
    )


def _post(books: Books, year: int = 2026, asset=None) -> dict:
    return post_tax_depreciation(
        session=books.db,
        company_id=books.company.id,
        fiscal_year_id=_year(books, year).id,
        asset_id=asset.id if asset else None,
        changed_by="pytest",
    )


def _notebook(books: Books, number: str = "B", **more):
    asset = _asset(books, number, "2400", date(2026, 10, 5), **more)
    _value(books, asset, **DIGITAL)
    return asset


def _register(books: Books, year: int = 2026) -> dict:
    return tax_asset_register(books.db, books.company.id, _year(books, year).id)


def _rows(register: dict) -> dict[str, dict]:
    return {
        row["asset_number"]: {**row, "section": section["key"]}
        for section in register["sections"]
        for row in section["assets"]
    }


def _check_register(books: Books, year: int) -> dict:
    """Buchwerte laut Verzeichnis = Anlagekonten in der Steuerbilanz, je Konto und in Summe."""
    register, report = _register(books, year), _report(books, year)
    assert register["is_reconciled"] and register["problems"] == []
    ledger = {row["code"]: row for row in report["balance_sheet"]["assets"]}
    for account in register["accounts"]:
        row = ledger.get(account["code"], {"tax": 0, "commercial": 0})
        assert account["register_tax"] == row["tax"]
        assert account["register_commercial"] == row["commercial"]
    rows = _rows(register).values()
    assert sum(row["tax_book_value"] for row in rows) == register["totals"]["tax_book_value"]
    assert register["totals"]["difference"] == report["balancing_item"]["closing"]
    return register


def _generated(books: Books) -> list[TaxAdjustment]:
    return list(
        books.db.scalars(
            select(TaxAdjustment)
            .where(TaxAdjustment.kind == "fixed_assets")
            .order_by(TaxAdjustment.id)
        )
    )


def _lines(item: TaxAdjustment) -> dict[str, Decimal]:
    return {line.account.code: line.debit_amount - line.credit_amount for line in item.lines}


def _integrity(books: Books) -> list[str]:
    result = verify_compliance_integrity(session=books.db, company_id=books.company.id)
    return [issue.code for issue in result.issues if "tax" in issue.area]


# --- Beispiel aus dem Phasenplan ----------------------------------------------------------------


@pytest.mark.parametrize("chart", ["skr03", "skr04"])
def test_example_over_all_years(db, chart: str) -> None:
    """Güter A, B, C und E je in eigenem Konto; am Ende sind alle Unterschiede null."""
    books = Books(db, chart=chart)
    books.open_with_capital()
    _switch(books)
    for key in "ABCE":
        books.accounts[key] = books.account(f"04{ord(key)}", f"Anlagekonto {key}", "asset")
    a = _asset(books, "A", "6000", date(2026, 7, 15), 120, account="A")
    b = _asset(books, "B", "2400", date(2026, 10, 5), account="B")
    c = _asset(books, "C", "1500", date(2026, 11, 20), account="C")
    e = _asset(books, "E", "10000", date(2027, 1, 4), 96, account="E")
    degressive = {"method": "degressive", "useful_life_months": 120, "degressive_rate": "30"}
    _value(books, a, **degressive, **SPECIAL)
    _value(books, b, **DIGITAL)
    _value(books, c, **DIGITAL)
    _value(
        books, e, method="linear", useful_life_months=96, cost_reduction="2000",
        income_addition="2000", business_use_confirmed=True,
    )
    last_year = {a.id: 2036, b.id: 2029, c.id: 2029, e.id: 2034}
    before = {}
    differences = {}
    for year in range(2026, 2037):
        for asset in (a, b, c, e):
            if asset.acquisition_date.year <= year <= last_year[asset.id]:
                _depreciate(books, asset, year)
        before[year] = db.scalar(select(func.count(JournalEntry.id)))
        _post(books, year)
        assert db.scalar(select(func.count(JournalEntry.id))) == before[year]
        register = _check_register(books, year)
        differences[year] = _report(books, year)["result"]["difference"]
        if year == 2026:
            rows = _rows(register)
            assert rows["A"]["tax_book_value"] == D("2700.00")
            assert rows["B"]["tax_book_value"] == rows["C"]["tax_book_value"] == 0
            assert rows["A"]["section"] == "elections"
            assert rows["B"]["section"] == "useful_life"
        if year == 2027:
            assert _rows(register)["E"]["tax_book_value"] == D("7000.00")
    # Wie im Rechenkern, aber ohne die Verschrottung von B im Juni 2028 (kommt mit PR 5).
    assert differences == {
        2026: D("-6616.67"), 2027: D("-660.00"), 2028: D("1583.00"), 2029: D("1469.77"),
        2030: D("572.17"), 2031: D("732.13"), 2032: D("732.13"), 2033: D("732.13"),
        2034: D("732.13"), 2035: D("482.13"), 2036: D("241.08"),
    }
    assert sum(differences.values()) == 0
    special, reduction = ("4851", "4853") if chart == "skr03" else ("6241", "6243")
    depreciation = books.accounts["depreciation"].code
    first = _generated(books)[0]
    assert _lines(first) == {
        depreciation: D("600.00"), special: D("2400.00"), books.accounts["A"].code: D("-3000.00"),
    }
    assert first.reason == REASON
    assert first.legal_basis == "§ 7 Abs. 2 EStG; § 7g Abs. 5 EStG"
    machine = next(
        item for item in _generated(books)
        if item.fiscal_year.label == "2027" and books.accounts["E"].code in _lines(item)
    )
    assert _lines(machine) == {
        depreciation: D("-250.00"), reduction: D("2000.00"),
        books.accounts["E"].code: D("-1750.00"),
    }
    assert _integrity(books) == []
    assert verify_audit_log_integrity(session=db, tenant_id=books.company.tenant_id).valid


def test_general_ledger_and_asset_stay_untouched(books, db) -> None:
    asset = _asset(books, "A", "6000", date(2026, 7, 15), 120)
    _depreciate(books, asset)

    def state() -> tuple:
        db.expire_all()
        rows = trial_balance_for_company(session=db, company_id=books.company.id)
        return (
            json.dumps(rows, default=str, sort_keys=True),
            db.scalar(select(func.count(JournalEntry.id))),
            asset.method, asset.useful_life_months, asset.status, asset.updated_at
            if hasattr(asset, "updated_at") else None,
        )

    before = state()
    _value(
        books, asset, method="degressive", useful_life_months=120, degressive_rate="30",
        create_accounts=False,
    )
    _post(books)
    assert state() == before


# --- Aktualität und Reihenfolge -----------------------------------------------------------------


def test_changed_commercial_value_blocks_reports_until_renewed(books, db) -> None:
    asset = _notebook(books)
    _depreciate(books, asset)
    _post(books)
    adjustment_id = _generated(books)[0].id
    assert _report(books)["result"]["difference"] == D("-2200.00")

    record_impairment(
        session=db, fixed_asset_id=asset.id, fiscal_year=2026, amount=D("500"), changed_by="pytest"
    )
    with pytest.raises(TaxLedgerStale, match="B Gut B.*2026 passt nicht mehr"):
        tax_reconciliation(db, books.company.id, books.fiscal_year.id)
    with pytest.raises(TaxLedgerStale):
        _register(books)
    stale = tax_reconciliation(db, books.company.id, books.fiscal_year.id, allow_stale=True)
    assert len(stale["blocking"]) == 1
    assert _integrity(books) == ["outdated"]
    detail = tax_valuation_detail(db, asset)
    assert detail["schedule"][0]["is_booked"] and not detail["schedule"][0]["is_current"]

    assert _post(books)["assets"][0]["changed_years"] == [2026]
    assert _report(books)["result"]["difference"] == D("-1700.00")
    assert _generated(books)[0].id == adjustment_id
    assert _post(books)["changed"] is False
    assert _integrity(books) == []


def test_years_are_posted_in_order_after_the_commercial_ones(books, db) -> None:
    asset = _notebook(books)
    with pytest.raises(TaxLedgerError, match="zuerst die handelsrechtliche Abschreibung 2026"):
        _post(books)
    _depreciate(books, asset)
    # Handelsrechtlich gebucht, steuerlich nicht: Die Auswertung wäre falsch.
    with pytest.raises(TaxLedgerStale, match="2026 ist noch nicht gebucht"):
        _report(books)
    _year(books, 2027)
    _depreciate(books, asset, 2027)
    with pytest.raises(TaxLedgerError, match="zuerst die steuerliche Abschreibung 2026"):
        _post(books, 2027)
    db.rollback()
    _post(books, 2026)
    _post(books, 2027)
    assert _check_register(books, 2027)["totals"]["difference"] == D("-1400.00")


def test_year_without_any_posting_is_only_a_notice(books) -> None:
    _notebook(books)
    report = tax_reconciliation(books.db, books.company.id, books.fiscal_year.id)
    assert report["blocking"] == []
    assert "weder handelsrechtlich noch steuerlich" in report["problems"][0]


def test_changed_tax_values_renew_posted_years(books, db) -> None:
    asset = _asset(books, "A", "6000", date(2026, 7, 15), 120)
    values = {"method": "degressive", "useful_life_months": 120, "degressive_rate": "30"}
    _value(books, asset, **values)
    for year in (2026, 2027):
        _year(books, year)
        _depreciate(books, asset, year)
        _post(books, year)
    first = _generated(books)[0]
    # Nicht genannte Angaben bleiben.
    result = _value(books, asset, **SPECIAL)
    assert result["renewed_years"] == [2026, 2027]
    assert result["valuation"]["degressive_rate"] == D("30")
    assert [item["code"] for item in result["accounts_created"]] == ["4851"]
    assert _generated(books)[0].id == first.id
    _check_register(books, 2027)
    assert _value(books, asset)["changed"] is False

    # Gleicher Wert wie in der Handelsbilanz: kein Satz mehr, das Jahr gilt trotzdem als gebucht.
    _value(books, asset, method="linear", special_per_year={})
    assert _generated(books) == []
    assert db.scalar(select(func.count(AssetTaxMovement.id))) == 2
    assert _check_register(books, 2027)["totals"]["difference"] == 0
    assert _integrity(books) == []
    actions = db.scalars(
        select(AuditLog.action)
        .where(AuditLog.entity_type == "asset_tax_valuation")
        .order_by(AuditLog.id)
    ).all()
    assert actions[:3] == ["created", "depreciation_posted", "depreciation_posted"]
    assert actions.count("updated") == 2 and actions.count("depreciation_renewed") == 4


def test_preview_and_failed_save_leave_nothing_behind(books, db) -> None:
    asset = _asset(books, "A", "6000", date(2026, 7, 15), 120)
    values = {"method": "linear", "useful_life_months": 120, **SPECIAL}

    def counts() -> list[int]:
        return [
            db.scalar(select(func.count()).select_from(model))
            for model in (Account, AssetTaxValuation, AuditLog)
        ]

    before = counts()
    preview = _value(books, asset, **values, preview=True, create_accounts=False)
    assert preview["accounts_to_create"] == [
        {"code": "4851", "name": "Sonderabschreibungen nach § 7g Abs. 5 EStG (ohne Fahrzeuge)"}
    ]
    assert preview["schedule"][0]["tax_depreciation"] == D("2700.00")
    assert counts() == before
    with pytest.raises(TaxLedgerError, match="Es fehlt das Konto 4851"):
        _value(books, asset, **values, create_accounts=False)
    db.rollback()
    assert counts() == before


def test_vehicle_and_own_accounts(books, db) -> None:
    books.accounts["vehicles"] = books.account("4832", "Abschreibungen auf Kfz", "expense")
    car = _asset(
        books, "K", "6000", date(2026, 7, 15), 72,
        depreciation_account_id=books.accounts["vehicles"].id,
    )
    values = {"method": "linear", "useful_life_months": 72, **SPECIAL}
    assert _value(books, car, **values, preview=True)["accounts_to_create"][0]["code"] == "4852"
    with pytest.raises(TaxLedgerError, match="kein aktives Aufwandskonto"):
        _value(books, car, **values, special_account_code="1200")
    db.rollback()
    with pytest.raises(TaxLedgerError, match="9999 gibt es nicht"):
        _value(books, car, **values, special_account_code="9999")
    db.rollback()
    saved = _value(books, car, **values, special_account_code="4210")
    assert saved["accounts_created"] == []
    assert saved["valuation"]["special_account_code"] == "4210"


# --- Eingaben -----------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("values", "message"),
    [
        ({"method": "manuell"}, "Verfahren ist unbekannt"),
        ({**DIGITAL, "reason": " "}, "Begründung"),
        ({"method": "linear"}, "Nutzungsdauer"),
        ({"method": "linear", "useful_life_months": "zwölf"}, "ganzen Monaten"),
        ({"method": "degressive", "useful_life_months": 120, "degressive_rate": "31"}, "höchstens"),
        ({"method": "gwg"}, "höchstens 800"),
        ({**DIGITAL, "acquisition_date": "2026-08-01"}, "zwischen dem Anschaffungsdatum"),
        ({**DIGITAL, "acquisition_date": "bald"}, "gültiges Datum"),
        ({**DIGITAL, "acquired_on": "2026-07-15"}, "Unbekannte Angaben"),
        ({**DIGITAL, "keep_memo_value": "ja"}, "true oder false"),
        ({"method": "sammelposten", "independently_usable": False}, "selbständig"),
        (
            {"method": "linear", "useful_life_months": 120, **SPECIAL,
             "profit_limit_confirmed": False},
            "200.000 €",
        ),
        (
            {"method": "linear", "useful_life_months": 120, **SPECIAL,
             "business_use_confirmed": False},
            "fast ausschließlich",
        ),
        (
            {"method": "linear", "useful_life_months": 120, **SPECIAL,
             "special_per_year": {"2026": "2400.01"}},
            "40",
        ),
        (
            {"method": "linear", "useful_life_months": 120, **SPECIAL,
             "special_per_year": {"2031": "100"}},
            "2026 bis 2030",
        ),
        (
            {"method": "linear", "useful_life_months": 120, "cost_reduction": "1000",
             "business_use_confirmed": True},
            "Hinzurechnung",
        ),
        (
            {"method": "linear", "useful_life_months": 120, "cost_reduction": "1000",
             "business_use_confirmed": True, "income_addition": "3000.01"},
            "höchstens 50 %",
        ),
        ({**DIGITAL, "income_addition": "100"}, "gehört in die Steuererklärung"),
        (
            {"method": "leistung", "total_units": "1000", "units_per_year": {"2027": "10"},
             "cost_reduction": "1000", "income_addition": "1000", "business_use_confirmed": True},
            "auch die Leistung",
        ),
    ],
)
def test_invalid_values_are_rejected(books, db, values, message) -> None:
    asset = _asset(books, "A", "6000", date(2026, 7, 15), 120)
    with pytest.raises(TaxLedgerError, match=re.escape(message)):
        _value(books, asset, **values)
    db.rollback()
    assert db.scalar(select(func.count(AssetTaxValuation.id))) == 0


def test_acquisition_day_must_be_given_when_the_months_differ(books, db) -> None:
    asset = _asset(books, "A", "2400", date(2026, 7, 28), in_service_date=date(2026, 9, 2))
    linear = {"method": "linear", "useful_life_months": 36}
    with pytest.raises(TaxLedgerError, match="§ 9a EStDV"):
        _value(books, asset, **linear)
    db.rollback()
    # Lieferung im August: steuerlich ab August, handelsrechtlich ab September.
    result = _value(books, asset, **linear, acquisition_date="2026-08-10")
    assert result["schedule"][0]["planned"] == D("333.33")
    assert result["schedule"][0]["commercial_depreciation"] == D("266.67")


def test_later_acquisition_year_removes_the_booked_year(books, db) -> None:
    """Lieferung im Dezember, Inbetriebnahme im Januar: steuerlich zählt die Lieferung."""
    asset = _asset(books, "A", "3600", date(2026, 12, 20), in_service_date=date(2027, 1, 10))
    linear = {"method": "linear", "useful_life_months": 36}
    _value(books, asset, **linear, acquisition_date="2026-12-20")
    _post(books)
    assert _check_register(books, 2026)["totals"]["difference"] == D("-100.00")
    _year(books, 2027)
    result = _value(books, asset, acquisition_date="2027-01-10")
    assert result["renewed_years"] == [2026] and _generated(books) == []
    assert _check_register(books, 2026)["totals"]["difference"] == 0
    _depreciate(books, asset, 2027)
    _post(books, 2027)
    assert _check_register(books, 2027)["totals"]["difference"] == 0
    assert _integrity(books) == []


def test_units_of_production(books) -> None:
    asset = _asset(books, "L", "10000", date(2026, 1, 5), 60)
    values = {"method": "leistung", "total_units": "1000", "units_per_year": {"2026": "300"}}
    _value(books, asset, **values)
    _depreciate(books, asset)
    _post(books)
    row = _rows(_check_register(books, 2026))["L"]
    assert row["tax_book_value"] == D("7000.00") and row["section"] == "useful_life"
    _year(books, 2027)
    _depreciate(books, asset, 2027)
    _value(books, asset, units_per_year={"2026": "300", "2027": "700"})
    _post(books, 2027)
    assert _rows(_check_register(books, 2027))["L"]["tax_book_value"] == 0


def test_older_assets_and_companies_without_ledger_are_refused(db) -> None:
    books = Books(db)
    books.open_with_capital()
    asset = _asset(books, "A", "2400", date(2026, 7, 28))
    with pytest.raises(TaxLedgerError, match="nicht eingeschaltet"):
        _value(books, asset, **DIGITAL)
    db.rollback()
    _switch(books, 2027)
    with pytest.raises(TaxLedgerError, match="ab dem ersten Jahr des Steuerbuchs"):
        _value(books, asset, **DIGITAL)
    db.rollback()
    with pytest.raises(TaxLedgerNotFound):
        set_tax_valuation(
            session=db, company_id=Books(db, name="Andere GmbH").company.id, asset_id=asset.id,
            values=DIGITAL, changed_by="pytest",
        )


def test_pool_must_be_used_for_all_small_assets_of_the_year(books, db) -> None:
    first = _asset(books, "P1", "600", date(2026, 3, 2))
    second = _asset(books, "P2", "900", date(2026, 4, 2))
    _value(books, first, method="sammelposten")
    _depreciate(books, first)
    with pytest.raises(TaxLedgerError, match="P2 Gut P2.*§ 6 Abs. 2a|§ 6 Abs. 2a.*P2 Gut P2"):
        _post(books)
    db.rollback()
    _value(books, second, method="sammelposten")
    _depreciate(books, second)
    result = _post(books)
    assert [item["movements"]["planned"] for item in result["assets"]] == [D("120"), D("180")]
    # Ein nicht selbständig nutzbares Gut gehört nicht zur Gruppe.
    third = _asset(books, "P3", "500", date(2026, 5, 2))
    assert any("Sammelposten 2026" in text for text in _register(books)["problems"])
    _value(books, third, method="linear", useful_life_months=36, independently_usable=False)
    _depreciate(books, third)
    _post(books)
    _check_register(books, 2026)


# --- Doppelzählung ------------------------------------------------------------------------------


def _manual(books: Books, asset_key: str = "office", **more) -> TaxAdjustment:
    return _record(
        books, kind="other", legal_basis="§ 6 Abs. 1 EStG",
        lines=[_debit(books, "depreciation", "100"), _credit(books, asset_key, "100")], **more,
    )


def test_manual_adjustments_name_the_asset_or_none(books, db) -> None:
    asset = _asset(books, "A", "2400", date(2026, 7, 28))
    with pytest.raises(TaxLedgerError, match="welches Anlagegut"):
        _manual(books)
    db.rollback()
    with pytest.raises(TaxLedgerError, match="entweder ein Anlagegut"):
        _manual(books, fixed_asset_id=asset.id, no_fixed_asset=True)
    db.rollback()
    with pytest.raises(TaxLedgerError, match="gibt es nicht"):
        _manual(books, fixed_asset_id=asset.id + 99)
    db.rollback()
    linked = serialize_tax_adjustment(_manual(books, fixed_asset_id=asset.id))
    assert linked["asset_number"] == "A" and not linked["is_generated"]
    # Dasselbe Gut kann jetzt keine eigenen steuerlichen Werte bekommen.
    with pytest.raises(TaxLedgerError, match=f"Satz {linked['id']}.*doppelt zählen"):
        _value(books, asset, **DIGITAL)
    db.rollback()
    # Ohne Angabe bleibt die Zuordnung beim Ändern; der Wechsel wird geprüft.
    update = {
        "session": db, "company_id": books.company.id, "adjustment_id": linked["id"],
        "changed_by": "pytest",
    }
    item, changed = update_tax_adjustment(**update, values={"reason": "Neu"})
    assert changed and item.asset_link.fixed_asset_id == asset.id
    with pytest.raises(TaxLedgerError, match="welches Anlagegut"):
        update_tax_adjustment(**update, values={"fixed_asset_id": None})
    db.rollback()
    item, changed = update_tax_adjustment(**update, values={"no_fixed_asset": True})
    assert changed and serialize_tax_adjustment(item)["no_fixed_asset"]
    assert not update_tax_adjustment(**update, values={"no_fixed_asset": True})[1]

    _value(books, asset, **DIGITAL)
    with pytest.raises(TaxLedgerError, match="hat eigene steuerliche Werte"):
        update_tax_adjustment(**update, values={"fixed_asset_id": asset.id})
    db.rollback()
    with pytest.raises(TaxLedgerError, match="hat eigene steuerliche Werte"):
        _manual(books, fixed_asset_id=asset.id)


def test_older_adjustments_without_assignment_block_the_valuation(books, db) -> None:
    """Sätze aus der Zeit vor der Zuordnung müssen erst geklärt werden."""
    item = _manual(books)  # Noch gibt es kein Anlagegut auf dem Konto.
    asset = _asset(books, "A", "2400", date(2026, 7, 28))
    with pytest.raises(TaxLedgerError, match=f"nicht angegeben.*Satz {item.id}"):
        _value(books, asset, **DIGITAL)
    db.rollback()
    update_tax_adjustment(
        session=db, company_id=books.company.id, adjustment_id=item.id,
        values={"no_fixed_asset": True}, changed_by="pytest",
    )
    _value(books, asset, **DIGITAL)


def test_generated_adjustments_cannot_be_edited_by_hand(books, db) -> None:
    asset = _notebook(books)
    _depreciate(books, asset)
    _post(books)
    item = _generated(books)[0]
    scope = {
        "session": db, "company_id": books.company.id, "adjustment_id": item.id,
        "changed_by": "pytest",
    }
    with pytest.raises(TaxLedgerError, match="entsteht aus den steuerlichen Werten von B Gut B"):
        update_tax_adjustment(**scope, values={"reason": "x"})
    db.rollback()
    with pytest.raises(TaxLedgerError, match="entsteht aus"):
        delete_tax_adjustment(**scope)
    db.rollback()
    with pytest.raises(TaxLedgerError, match="bildet das Programm selbst"):
        create_tax_adjustment(
            session=db, company_id=books.company.id, fiscal_year_id=books.fiscal_year.id,
            changed_by="pytest", kind="fixed_assets", description="x", reason="x",
            lines=[_debit(books, "rent", "1"), _credit(books, "bank", "1")],
        )
    db.rollback()
    assert "fixed_assets" not in {topic["kind"] for topic in topic_catalog()}
    data = serialize_tax_adjustment(list_tax_adjustments(db, books.company.id)[0])
    assert data["is_generated"] and data["fixed_asset_id"] == asset.id


def test_integrity_check_finds_double_counting_and_manipulation(books, db) -> None:
    asset = _notebook(books)
    _depreciate(books, asset)
    _post(books)
    assert _integrity(books) == []
    manual = _manual(books, no_fixed_asset=True)
    manual.asset_link.fixed_asset_id = asset.id
    db.commit()
    assert _integrity(books) == ["counted_twice"]
    manual.asset_link.fixed_asset_id = None
    generated = _generated(books)[0]
    for line in generated.lines:
        line.debit_amount, line.credit_amount = line.debit_amount * 2, line.credit_amount * 2
    db.commit()
    assert _integrity(books) == ["outdated"]
    with pytest.raises(TaxLedgerStale):
        _report(books)


# --- Sperren ------------------------------------------------------------------------------------


def test_disposal_and_reversal_wait_until_values_are_removed(books, db) -> None:
    asset, plain = _notebook(books), _asset(books, "N", "2400", date(2026, 10, 5))
    for item in (asset, plain):
        _depreciate(books, item)
    _post(books)
    entries = {
        item.id: db.get(FixedAsset, item.id).depreciation_entries[0].journal_entry_id
        for item in (asset, plain)
    }

    def reverse(item) -> None:
        reverse_journal_entry(
            session=db, journal_entry_id=entries[item.id], reversal_date=date(2026, 12, 31),
            changed_by="pytest",
        )

    for error, action in (
        (FixedAssetError, lambda: dispose_fixed_asset(
            session=db, fixed_asset_id=asset.id, disposal_date=date(2026, 12, 31),
            changed_by="pytest")),
        (JournalEntryCreationError, lambda: reverse(asset)),
    ):
        with pytest.raises(error, match="eigene steuerliche Werte"):
            action()
        db.rollback()
    fresh = _notebook(books, "F")
    with pytest.raises(FixedAssetError, match="eigene steuerliche Werte"):
        cancel_fixed_asset(session=db, fixed_asset_id=fresh.id, reason="x", changed_by="pytest")
    db.rollback()
    reverse(plain)

    scope = {"session": db, "company_id": books.company.id, "changed_by": "pytest"}
    assert delete_tax_valuation(**scope, asset_id=asset.id, reason="Storno") == [2026]
    assert _generated(books) == []
    assert db.scalar(select(func.count(AssetTaxMovement.id))) == 0
    log = db.scalars(select(AuditLog).order_by(AuditLog.id.desc())).first()
    assert log.action == "deleted"
    payload = log.payload if isinstance(log.payload, dict) else json.loads(log.payload)
    assert payload["before"]["years"]["2026"]["movements"] == {"planned": "2400.00"}
    assert payload["before"]["years"]["2026"]["tax_adjustment"]["lines"]
    with pytest.raises(TaxLedgerNotFound):
        delete_tax_valuation(**scope, asset_id=asset.id)
    db.rollback()
    reverse(asset)


def test_ledger_stays_on_while_differences_continue(books, db) -> None:
    asset = _notebook(books)
    with pytest.raises(TaxLedgerError, match="Eigene steuerliche Werte haben noch: B Gut B"):
        _switch(books, enabled=False)
    db.rollback()
    for year in range(2026, 2030):
        _year(books, year)
        _depreciate(books, asset, year)
        _post(books, year)
    with pytest.raises(TaxLedgerError):
        _switch(books, 2029, enabled=False)
    db.rollback()
    assert not _switch(books, 2030, enabled=False)["enabled"]


def test_nothing_to_post_and_missing_values(books) -> None:
    asset, plain = _notebook(books), _asset(books, "N", "2400", date(2026, 10, 5))
    with pytest.raises(TaxLedgerError, match="keine eigenen steuerlichen Werte"):
        _post(books, asset=plain)
    books.db.rollback()
    _depreciate(books, asset)
    _post(books)
    # Beide Seiten ohne Bewegung ab 2030.
    for year in range(2027, 2030):
        _year(books, year)
        _depreciate(books, asset, year)
        _post(books, year)
    with pytest.raises(TaxLedgerError, match="nichts zu buchen"):
        _post(books, 2030, asset)
    books.db.rollback()
    assert _post(books, 2030)["assets"] == []


# --- Verzeichnis und Prüferexport ---------------------------------------------------------------


def test_register_is_complete_and_names_deviations(books, db) -> None:
    asset = _asset(books, "A", "6000", date(2026, 7, 15), 120, notes="Bestellung vom 1. Juli")
    plain = _asset(books, "N", "2400", date(2026, 10, 5))
    _value(
        books, asset, method="degressive", useful_life_months=120, degressive_rate="30", **SPECIAL
    )
    for item in (asset, plain):
        _depreciate(books, item)
    _post(books)
    register = _check_register(books, 2026)
    row = _rows(register)["A"]
    assert row["acquisition_date"] == date(2026, 7, 15)
    assert row["acquisition_cost"] == D("6000") and row["useful_life_months"] == 120
    assert row["reason"] == REASON and row["asset_notes"] == "Bestellung vom 1. Juli"
    assert row["years"] == [
        {
            "year": 2026, "planned": D("900.00"), "special": D("2400.00"),
            "cost_reduction": D("0.00"), "other": D("0.00"), "book_value": D("2700.00"),
        }
    ]
    assert _rows(register)["N"]["section"] == "same"
    rows = list(csv.reader(io.StringIO(tax_ledger_csv(register, ASSET_REGISTER))))
    flat = " ".join(cell for line in rows for cell in line)
    for expected in ("A Gut A", REASON, "Bestellung vom 1. Juli", "§ 7a Abs. 8", "2700.00"):
        assert expected in flat

    # Ein Zugang ohne Anlagegut fällt in der Abstimmung auf.
    books.book(books.on(12, 1), ("office", "50"), ("bank", "-50"))
    register = _register(books)
    assert not register["is_reconciled"]
    assert "besteht schon in der Handelsbilanz" in register["problems"][0]


def test_audit_export_contains_the_asset_values(books, db) -> None:
    asset = _notebook(books)
    _depreciate(books, asset)
    _post(books)
    _manual(books, no_fixed_asset=True)
    package = build_audit_export_package(
        session=db, company_id=books.company.id, generated_at=datetime.now(timezone.utc)
    )
    with zipfile.ZipFile(io.BytesIO(package.payload)) as archive:
        def table(name: str) -> list[dict]:
            return json.loads(archive.read(f"data/{name}.json"))

        assert [row["fixed_asset_id"] for row in table("asset_tax_valuations")] == [asset.id]
        movement = table("asset_tax_movements")[0]
        assert movement["tax_adjustment_id"] in {row["id"] for row in table("tax_adjustments")}
        assert [row["fixed_asset_id"] for row in table("tax_adjustment_assets")] == [None]
        assert {"asset_tax_valuation", "tax_adjustment"} <= {
            row["entity_type"] for row in table("tax_adjustment_history")
        }


# --- Schnittstellen -----------------------------------------------------------------------------


def _asset_world(app) -> dict:
    world = _world(app)
    with app.extensions["db_session_factory"]() as db:
        account = {
            code: db.scalar(
                select(Account.id).where(
                    Account.company_id == world["company_id"], Account.code == code
                )
            )
            for code in ("0420", "4830")
        }
        world["asset_id"] = create_fixed_asset(
            session=db,
            payload=FixedAssetInput(
                company_id=world["company_id"], asset_number="A", name="Messgerät",
                acquisition_date=date(2026, 7, 15), acquisition_cost=D("6000"), method="linear",
                useful_life_months=120, asset_account_id=account["0420"],
                depreciation_account_id=account["4830"], changed_by="pytest",
            ),
        ).id
    return world


def _ledger_on(app, world: dict) -> None:
    from app.services.tax_ledger import set_tax_ledger_year

    with app.extensions["db_session_factory"]() as db:
        set_tax_ledger_year(
            session=db, company_id=world["company_id"], fiscal_year_id=world["fiscal_year_id"],
            enabled=True, changed_by="pytest",
        )


def _commercial(app, world: dict) -> None:
    with app.extensions["db_session_factory"]() as db:
        post_depreciation(
            session=db, fixed_asset_id=world["asset_id"], fiscal_year=2026, changed_by="pytest"
        )


BODY = {
    "method": "degressive", "useful_life_months": 120, "degressive_rate": "30",
    "reason": REASON, "special_per_year": {"2026": "2400.00"},
    "profit_limit_confirmed": True, "business_use_confirmed": True,
}


def test_api_flow_rights_and_tenant_scope(tmp_path: Path) -> None:
    app = _app(tmp_path, API_REQUIRE_AUTH=True)
    world = _asset_world(app)
    _ledger_on(app, world)
    client = app.test_client()
    scope = {key: world[key] for key in ("company_id", "fiscal_year_id")}
    path = f"/api/v1/fixed-assets/{world['asset_id']}/tax-valuation"
    booking = "/api/v1/tax-ledger/depreciation"

    def post(url: str, body: dict, user: str = "anna"):
        return client.post(url, json=body, headers=_headers(user))

    def get(url: str, user: str = "anna", **query):
        return client.get(url, query_string=query, headers=_headers(user))

    empty = get(path, "paul").get_json()
    assert empty["valuation"] is None and empty["defaults"]["acquisition_date"] == "2026-07-15"
    assert get(path, "fritz").status_code == 404
    assert post(path, BODY, "paul").status_code == 403
    assert post(path, BODY, "fritz").status_code == 404
    assert post(path, {**BODY, "extra": 1}).status_code == 400
    assert post(path, {**BODY, "preview": "yes"}).status_code == 400
    assert post(path, BODY).status_code == 422
    preview = post(path, {**BODY, "preview": True}).get_json()
    assert preview["accounts_to_create"][0]["code"] == "4851"
    assert get(path).get_json()["valuation"] is None
    saved = post(path, {**BODY, "create_accounts": True})
    assert saved.status_code == 200, saved.get_json()
    assert saved.get_json()["valuation"]["special_per_year"] == {"2026": "2400.00"}

    assert post(booking, scope).status_code == 422
    _commercial(app, world)
    blocked = get("/api/v1/tax-ledger/reconciliation", **scope)
    assert blocked.status_code == 422 and "gesperrt" in blocked.get_json()["error"]
    assert post(booking, scope, "paul").status_code == 403
    assert post(booking, scope, "fritz").status_code == 404
    assert post(booking, {**scope, "asset_id": "x"}).status_code == 400
    assert post(booking, {**scope, "asset_id": 999}).status_code == 404
    booked = post(booking, {**scope, "asset_id": world["asset_id"]}).get_json()
    assert booked["assets"][0]["result_effect"] == "-3000.00"
    schedule = get(path, "paul").get_json()["schedule"]
    assert schedule[0]["is_booked"] and schedule[0]["is_current"]

    register = get("/api/v1/tax-ledger/asset-register", "paul", **scope).get_json()
    assert register["sections"][0]["assets"][0]["tax_book_value"] == "2700.00"
    assert get("/api/v1/tax-ledger/asset-register", "fritz", **scope).status_code == 404
    for suffix in ("csv", "pdf"):
        response = get(
            f"/api/v1/exports/tax-ledger.{suffix}", "paul", **scope, report="asset_register"
        )
        assert response.status_code == 200
        assert "verzeichnis-anlagegueter" in response.headers["Content-Disposition"]
    content = " ".join(page.extract_text() for page in PdfReader(io.BytesIO(response.data)).pages)
    assert "2.700,00" in content and "Messgerät" in content

    assert post(f"{path}/delete", {}, "paul").status_code == 403
    assert post(f"{path}/delete", {}, "fritz").status_code == 404
    assert post(f"{path}/delete", {"reason": "x"}).get_json()["removed_years"] == [2026]
    assert post(f"{path}/delete", {}).status_code == 404


def test_mcp_tools_reach_the_api(tmp_path: Path) -> None:
    app = _app(tmp_path, API_REQUIRE_AUTH=True)
    world = _asset_world(app)
    _ledger_on(app, world)
    _commercial(app, world)
    scope = {key: world[key] for key in ("company_id", "fiscal_year_id")}
    with app.extensions["db_session_factory"]() as db:
        user = db.scalars(select(User).where(User.username == "anna")).one()
        api_user = {key: getattr(user, key) for key in ("id", "username", "role", "tenant_id")}
    server = MCPServer(http=InProcessApiClient(app, api_user=api_user, global_access=False))

    def call(tool: str, /, **arguments) -> dict:
        result = server.handle(
            {
                "jsonrpc": "2.0", "id": 1, "method": "tools/call",
                "params": {"name": tool, "arguments": arguments},
            }
        )["result"]
        assert not result.get("isError"), result
        return json.loads(result["content"][0]["text"])

    asset = {"asset_id": world["asset_id"]}
    assert call("set_fixed_asset_tax_valuation", **asset, **BODY, preview=True)["preview"]
    call("set_fixed_asset_tax_valuation", **asset, **BODY, create_accounts=True)
    assert call("post_tax_depreciation", **scope)["changed"]
    assert call("get_fixed_asset_tax_schedule", **asset)["schedule"][0]["is_current"]
    assert call("get_tax_asset_register", **scope)["totals"]["difference"] == "-3000.00"
    assert call("delete_fixed_asset_tax_valuation", **asset)["deleted"]


def test_chat_confirms_changes() -> None:
    for name in ("get_fixed_asset_tax_schedule", "get_tax_asset_register"):
        assert not chat_tool_blocked(name) and not chat_tool_requires_confirmation(name)
    for name in (
        "set_fixed_asset_tax_valuation", "delete_fixed_asset_tax_valuation",
        "post_tax_depreciation",
    ):
        assert not chat_tool_blocked(name) and chat_tool_requires_confirmation(name)


# --- Oberfläche ---------------------------------------------------------------------------------


def test_page_flow(tmp_path: Path) -> None:
    app = _app(tmp_path)
    world = _asset_world(app)
    scope = {key: world[key] for key in ("company_id", "fiscal_year_id")}
    anna, paul, fritz = (_login(app, name) for name in ("anna", "paul", "fritz"))
    url = f"/anlagen/{world['asset_id']}/steuerrecht"
    listing = {"company_id": world["company_id"], "asset_id": world["asset_id"]}

    assert "brauchen das Steuerbuch" in _page(anna.get(url))
    assert url not in _page(anna.get("/anlagen", query_string=listing))
    _ledger_on(app, world)
    assert url in _page(anna.get("/anlagen", query_string=listing))
    assert fritz.get(url).status_code in (403, 404)
    assert "Vorschau rechnen" not in _page(paul.get(url))

    form = {
        "method": "degressive", "useful_life_months": "120", "degressive_rate": "30",
        "acquisition_date": "2026-07-15", "reason": REASON, "independently_usable": "1",
        "special_year": ["2026", "2027"], "special_amount": ["2.400,00", ""],
        "profit_limit_confirmed": "1", "business_use_confirmed": "1",
        "units_year": ["2026"], "units_amount": [""], "residual_value": "", "cost_reduction": "",
        "income_addition": "", "total_units": "", "special_account_code": "",
        "reduction_account_code": "",
    }

    def post(client, target: str, **data):
        return client.post(target, data=data, follow_redirects=True)

    page = _page(post(anna, url, **form, action="preview"))
    assert "Vorschau, noch nicht gespeichert" in page and "4851" in page and "2.700,00" in page
    assert 'value="2.400,00"' in page
    page = _page(post(anna, url, **form, action="save"))
    assert "Es fehlt das Konto 4851" in page and REASON in page
    page = _page(post(anna, url, **form, action="save", create_accounts="1"))
    assert "sind gespeichert" in page and "Angelegt: 4851" in page
    assert 'value="2.400,00"' in page and 'value="30"' in page
    assert "erlaubt nur Lesezugriff" in _page(post(paul, url, **form, action="save"))

    year = {"fiscal_year_id": world["fiscal_year_id"]}
    assert "zuerst die handelsrechtliche" in _page(post(anna, f"{url}/buchen", **year))
    _commercial(app, world)
    page = _page(anna.get("/steuerbilanz", query_string=scope))
    assert "Bitte zuerst die steuerliche Abschreibung buchen" in page
    assert "Jahresergebnis laut Steuerbilanz" not in page and "tax-ledger.pdf" not in page
    page = _page(anna.get("/steuerbilanz/anlagen", query_string=scope))
    assert "Das Verzeichnis ist gesperrt" in page and "tax-ledger.pdf" not in page
    page = _page(post(anna, "/steuerbilanz/anlagen/buchen", **scope))
    assert "Steuerliche Abschreibung 2026 gebucht: A." in page
    assert "Abstimmung mit der Steuerbilanz" in page and "2.700,00" in page
    assert "schon auf dem aktuellen Stand" in _page(post(anna, f"{url}/buchen", **year))

    page = _page(anna.get("/steuerbilanz", query_string=scope))
    assert "Am Anlagegut ändern" in page and "Löschen</button>" not in page
    with app.extensions["db_session_factory"]() as db:
        item_id = db.scalars(select(TaxAdjustment.id)).one()
    edit = {**scope, "edit": item_id}
    assert anna.get("/steuerbilanz", query_string=edit).status_code == 404
    assert "entsteht aus" in _page(post(anna, f"/steuerbilanz/saetze/{item_id}/loeschen", **scope))
    assert "Abgang und Storno sind deshalb gesperrt" in _page(
        anna.get("/anlagen", query_string=listing)
    )
    assert "buchen</button>" not in _page(paul.get("/steuerbilanz/anlagen", query_string=scope))
    assert "Messgerät" not in _page(fritz.get("/steuerbilanz/anlagen", query_string=scope))

    page = _page(post(anna, f"{url}/entfernen"))
    assert "sind entfernt" in page and "Bisher gleiche Werte" in page


def test_manual_entry_page_asks_for_the_asset(tmp_path: Path) -> None:
    app = _app(tmp_path)
    world = _asset_world(app)
    _ledger_on(app, world)
    scope = {key: world[key] for key in ("company_id", "fiscal_year_id")}
    anna = _login(app, "anna")
    form = {
        **scope, "kind": "other", "description": "Teilwert", "legal_basis": "§ 6 Abs. 1 EStG",
        "reason": "Test", "line_account_code": ["4830", "0420"],
        "line_debit_amount": ["100,00", ""], "line_credit_amount": ["", "100,00"],
    }

    def save(**more) -> str:
        return _page(
            anna.post("/steuerbilanz/saetze", data={**form, **more}, follow_redirects=True)
        )

    assert "welches Anlagegut" in save(asset="")
    assert "Anlagegut A" in save(asset=str(world["asset_id"]))
    assert "ist gespeichert" in save(asset="none")
    with app.extensions["db_session_factory"]() as db:
        links = db.scalars(
            select(TaxAdjustmentAsset.fixed_asset_id).order_by(TaxAdjustmentAsset.adjustment_id)
        ).all()
    assert links == [world["asset_id"], None]


# --- Migration ----------------------------------------------------------------------------------


def test_migration_roundtrip_with_data(tmp_path: Path) -> None:
    url = f"sqlite+pysqlite:///{tmp_path / 'migration.db'}"
    with create_session_factory(url)() as db:
        books = Books(db)
        books.open_with_capital()
        _switch(books)
        asset = _notebook(books)
        _depreciate(books, asset)
        _post(books)
        _manual(books, no_fixed_asset=True)
        assert db.scalar(select(func.count(TaxAdjustment.id))) == 2
    engine = create_engine(url)
    config = _alembic_config(engine)
    names = {"asset_tax_valuation", "asset_tax_movement", "tax_adjustment_asset"}
    assert names <= set(inspect(engine).get_table_names())
    command.downgrade(config, "20261229_0083")
    assert not names & set(inspect(engine).get_table_names())
    with engine.connect() as connection:
        # Ohne die Tabellen wären gebildete Sätze nicht mehr zuzuordnen; andere bleiben.
        assert connection.execute(text("SELECT kind FROM tax_adjustment")).scalars().all() == [
            "other"
        ]
        assert connection.execute(text("SELECT count(*) FROM tax_adjustment_line")).scalar() == 2
    command.upgrade(config, "head")
    assert names <= set(inspect(engine).get_table_names())


def test_line_model_keeps_two_decimal_places(books, db) -> None:
    """Rundung: 1.000 € über 36 Monate ergibt über alle Jahre genau null Unterschied."""
    asset = _asset(books, "R", "1000", date(2026, 2, 3))
    _value(books, asset, method="linear", useful_life_months=84)
    for year in range(2026, 2034):
        _year(books, year)
        if year <= 2029:
            _depreciate(books, asset, year)
        _post(books, year)
        _check_register(books, year)
    total = db.scalars(
        select(TaxAdjustmentLine).where(
            TaxAdjustmentLine.account_id == books.accounts["office"].id
        )
    )
    assert sum(line.debit_amount - line.credit_amount for line in total) == 0
