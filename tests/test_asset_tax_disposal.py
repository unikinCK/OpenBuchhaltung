"""Abgang, Storno und Wertänderungen bei Gütern mit steuerlichen Werten (ADR-016, PR 5)."""

from __future__ import annotations

import io
import json
import zipfile
from datetime import date, datetime, timezone
from decimal import Decimal
from pathlib import Path

import pytest
from alembic import command
from sqlalchemy import create_engine, func, inspect, select, text

from app.db import _alembic_config, create_session_factory
from app.services.asset_tax import (
    delete_tax_valuation,
    disposal_summary,
    set_tax_value_change,
    tax_valuation_detail,
)
from app.services.audit_export import build_audit_export_package
from app.services.audit_log import verify_audit_log_integrity
from app.services.chat import chat_tool_blocked, chat_tool_requires_confirmation
from app.services.fixed_assets import (
    FixedAssetError,
    cancel_fixed_asset,
    current_book_value,
    dispose_fixed_asset,
    post_depreciation,
    record_impairment,
    reverse_disposal,
)
from app.services.internal_api import InProcessApiClient
from app.services.journal_entries import JournalEntryCreationError, reverse_journal_entry
from app.services.mcp_server import MCPServer
from app.services.tax_ledger import TaxLedgerError, tax_reconciliation
from domain.models import (
    AssetTaxMovement,
    AssetTaxValuation,
    AssetTaxValueChange,
    DepreciationReversal,
    FiscalYear,
    JournalEntry,
    TaxAdjustment,
    User,
)
from tests.ebilanz_cases import Books
from tests.test_asset_tax import (
    BODY,
    DIGITAL,
    SPECIAL,
    _asset,
    _asset_world,
    _check_register,
    _depreciate,
    _generated,
    _integrity,
    _ledger_on,
    _lines,
    _notebook,
    _post,
    _register,
    _rows,
    _value,
)
from tests.test_tax_ledger import (
    _app,
    _headers,
    _login,
    _page,
    _report,
    _switch,
    _year,
)

D = Decimal
DEGRESSIVE = {"method": "degressive", "useful_life_months": 120, "degressive_rate": "30"}


@pytest.fixture()
def db(tmp_path: Path):
    with _app(tmp_path).extensions["db_session_factory"]() as session:
        yield session


@pytest.fixture()
def books(db) -> Books:
    result = Books(db)
    result.open_with_capital()
    _switch(result)
    return result


def _dispose(books: Books, asset, day: date, **more):
    _year(books, day.year)
    return dispose_fixed_asset(
        session=books.db, fixed_asset_id=asset.id, disposal_date=day, changed_by="pytest", **more
    )


def _undo(books: Books, asset, day: date):
    _year(books, day.year)
    return reverse_disposal(
        session=books.db, fixed_asset_id=asset.id, reversal_date=day, changed_by="pytest"
    )


def _reverse(books: Books, entry_id: int, day: date) -> None:
    _year(books, day.year)
    reverse_journal_entry(
        session=books.db, journal_entry_id=entry_id, reversal_date=day, changed_by="pytest"
    )


def _until(books: Books, asset, last: int, first: int = 2026) -> None:
    """Beide Abschreibungen je Jahr bis einschließlich ``last``."""
    for year in range(first, last + 1):
        _year(books, year)
        _depreciate(books, asset, year)
        _post(books, year)


def _change(books: Books, asset, year: int, kind: str, amount: str, **more):
    return set_tax_value_change(
        session=books.db, company_id=books.company.id, asset_id=asset.id,
        fiscal_year_id=_year(books, year).id, kind=kind, amount=amount, changed_by="pytest",
        **{"reason": "Test", "permanent_confirmed": True, "create_accounts": True, **more},
    )


def _close(books: Books, year: int) -> None:
    """Schließt das Jahr nur für die Prüfung ab, ohne den Vortrag zu buchen."""
    item = books.db.get(FiscalYear, _year(books, year).id)
    item.is_closed = True
    books.db.commit()


def _difference(books: Books, asset, year: int) -> Decimal:
    return _rows(_register(books, year))[asset.asset_number]["difference"]


def _movements(books: Books, asset, year: int) -> dict[str, Decimal]:
    return {
        item.kind: item.amount
        for item in books.db.scalars(
            select(AssetTaxMovement)
            .join(AssetTaxValuation)
            .join(FiscalYear, FiscalYear.id == AssetTaxMovement.fiscal_year_id)
            .where(
                AssetTaxValuation.fixed_asset_id == asset.id,
                FiscalYear.start_date == date(year, 1, 1),
            )
        )
    }


def _healthy(books: Books) -> None:
    assert _integrity(books) == []
    assert verify_audit_log_integrity(
        session=books.db, tenant_id=books.company.tenant_id
    ).valid


# --- Abgang -------------------------------------------------------------------------------------


def test_scrapping_with_two_residual_values(books, db) -> None:
    """Gut B: Notebook, steuerlich 2026 voll abgeschrieben, verschrottet im Juni 2028."""
    asset = _notebook(books)
    _until(books, asset, 2027)
    entries = db.scalar(select(func.count(JournalEntry.id)))
    _dispose(books, asset, date(2028, 6, 15))
    assert db.scalar(select(func.count(JournalEntry.id))) == entries + 1

    booked = {item.kind: item.amount for item in asset.depreciation_entries
              if item.fiscal_year == 2028}
    assert booked == {"planmaessig": D("400.00"), "abgang": D("1000.00")}
    assert _movements(books, asset, 2028) == {"planned": D("0.00")}
    assert disposal_summary(db, asset) == {
        "disposal_date": date(2028, 6, 15), "commercial_residual_value": D("1000.00"),
        "tax_residual_value": D("0.00"), "warnings": [],
    }
    item = _generated(books)[-1]
    assert _lines(item) == {
        books.accounts["depreciation"].code: D("-1400.00"),
        books.accounts["office"].code: D("1400.00"),
    }
    assert "Abgang am 15.06.2028." in item.reason
    _check_register(books, 2028)
    assert _difference(books, asset, 2028) == 0
    assert _report(books, 2028)["result"]["difference"] == D("1400.00")
    _year(books, 2029)
    assert _rows(_check_register(books, 2029)) == {}
    _healthy(books)


@pytest.mark.parametrize("year", range(2026, 2037))
def test_sale_in_every_year_leaves_no_difference(books, db, year: int) -> None:
    """Gut A: Büromöbel, degressiv mit Sonderabschreibung; Verkauf im September jedes Jahres."""
    asset = _asset(books, "A", "6000", date(2026, 7, 15), 120)
    _value(books, asset, **DEGRESSIVE, **SPECIAL)
    _until(books, asset, year - 1)
    day = date(year, 7 if year == 2036 else 9, 20)
    _dispose(books, asset, day, proceeds=D("500"))
    register = _check_register(books, year, notices=year <= 2027)
    row = _rows(register)["A"]
    assert row["tax_book_value"] == row["commercial_book_value"] == row["difference"] == 0
    effects = [
        _report(books, key, notices=key == year <= 2027)["result"]["difference"]
        for key in range(2026, year + 1)
    ]
    assert sum(effects) == 0
    warnings = disposal_summary(db, asset)["warnings"]
    notices = _report(books, year, notices=year <= 2027)["problems"]
    assert bool(warnings) is (year <= 2027)
    assert any("§ 7g Abs. 4" in text for text in notices) is (year <= 2027)
    detail = tax_valuation_detail(db, asset)
    assert detail["problems"] == [] or year <= 2027
    assert detail["schedule"][-1]["difference"] == 0
    _healthy(books)


def test_sale_splits_depreciation_and_residual_value(books, db) -> None:
    asset = _asset(books, "A", "6000", date(2026, 7, 15), 120)
    _value(books, asset, **DEGRESSIVE, **SPECIAL)
    _until(books, asset, 2026)
    _dispose(books, asset, date(2027, 3, 31))
    # Steuerlich 2.700 € zu Beginn, 30 % für drei Monate; handelsrechtlich 5.700 €, 50 € je Monat.
    assert _movements(books, asset, 2027) == {
        "planned": D("202.50"), "disposal": D("2497.50")
    }
    assert disposal_summary(db, asset)["commercial_residual_value"] == D("5550.00")
    assert disposal_summary(db, asset)["tax_residual_value"] == D("2497.50")


def test_assets_without_tax_values_behave_as_before(books, db) -> None:
    asset = _asset(books, "N", "2400", date(2026, 10, 5))
    _depreciate(books, asset)
    _dispose(books, asset, date(2027, 6, 15), fiscal_year=2027)
    assert {item.kind: item.amount for item in asset.depreciation_entries} == {
        "planmaessig": D("200.00"), "abgang": D("2200.00")
    }
    assert disposal_summary(db, asset) is None and _generated(books) == []
    assert _difference(books, asset, 2027) == 0


def test_disposal_needs_complete_earlier_years(books, db) -> None:
    asset = _notebook(books)
    day = date(2027, 6, 15)

    def refused(match: str, **more) -> None:
        before = db.scalar(select(func.count(JournalEntry.id)))
        with pytest.raises(FixedAssetError, match=match):
            _dispose(books, asset, more.pop("day", day), **more)
        assert db.scalar(select(func.count(JournalEntry.id))) == before
        assert asset.status == "active" and asset.disposal_date is None

    refused("zuerst die handelsrechtliche Abschreibung 2026")
    _depreciate(books, asset)
    refused("zuerst die steuerliche Abschreibung 2026")
    _post(books)
    refused("Jahr des Abgangs", fiscal_year=2026)
    refused("vor dem steuerlichen Tag", day=date(2026, 10, 4))
    with pytest.raises(FixedAssetError, match="2030 gibt es noch kein Wirtschaftsjahr"):
        dispose_fixed_asset(
            session=db, fixed_asset_id=asset.id, disposal_date=date(2030, 1, 1),
            changed_by="pytest",
        )
    _depreciate(books, asset, 2027)
    refused("Für 2027 ist schon eine Abschreibung", day=date(2026, 12, 31))
    # Die volle Jahres-AfA bleibt, wenn sie schon gebucht war.
    _dispose(books, asset, day)
    assert disposal_summary(db, asset)["commercial_residual_value"] == D("1400.00")
    assert _difference(books, asset, 2027) == 0


def test_values_can_change_after_an_early_disposal(books, db) -> None:
    """§ 7g Abs. 4 EStG: Die Sonderabschreibung lässt sich nach dem Abgang zurücknehmen."""
    asset = _asset(books, "A", "6000", date(2026, 7, 15), 120)
    _value(books, asset, **DEGRESSIVE, **SPECIAL)
    _until(books, asset, 2026)
    _dispose(books, asset, date(2027, 3, 31))
    result = _value(
        books, asset, **DEGRESSIVE, special_per_year={}, profit_limit_confirmed=False,
        business_use_confirmed=False,
    )
    assert result["renewed_years"] == [2026, 2027]
    assert disposal_summary(db, asset)["warnings"] == []
    assert _movements(books, asset, 2026) == {"planned": D("900.00")}
    assert _difference(books, asset, 2027) == 0
    _healthy(books)
    other = _asset(books, "O", "500", date(2027, 1, 5))
    _dispose(books, other, date(2027, 2, 1))
    with pytest.raises(TaxLedgerError, match="bereits abgegangen"):
        _value(books, other, **DIGITAL)


def test_pool_continues_after_the_disposal(books, db) -> None:
    """§ 6 Abs. 2a Satz 3 EStG: Der Abgang mindert den Sammelposten nicht."""
    asset = _asset(books, "P", "900", date(2026, 3, 1), 36)
    _value(books, asset, method="sammelposten", independently_usable=True)
    _until(books, asset, 2026)
    _dispose(books, asset, date(2027, 6, 30))
    summary = disposal_summary(db, asset)
    assert summary["tax_residual_value"] is None and "2030" in summary["warnings"][0]
    differences = []
    for year in range(2027, 2031):
        _year(books, year)
        _post(books, year)
        _check_register(books, year, notices=year == 2027)
        differences.append(_difference(books, asset, year))
    assert differences == [D("540.00"), D("360.00"), D("180.00"), D("0.00")]
    _year(books, 2031)
    assert _rows(_check_register(books, 2031)) == {}


def test_commercial_pool_needs_the_tax_pool_first(books, db) -> None:
    asset = _asset(books, "P", "900", date(2026, 3, 1), None, method="sammelposten")
    _depreciate(books, asset)
    with pytest.raises(FixedAssetError, match="Sammelposten erfassen"):
        _dispose(books, asset, date(2027, 6, 30))
    _value(books, asset, method="sammelposten", independently_usable=True)
    _post(books)
    _dispose(books, asset, date(2027, 6, 30))
    assert asset.status == "disposed"


# --- Storno -------------------------------------------------------------------------------------


def test_depreciation_reversed_in_the_same_year(books, db) -> None:
    asset = _notebook(books)
    _until(books, asset, 2026)
    entry = asset.depreciation_entries[0].journal_entry_id
    _reverse(books, entry, date(2026, 12, 31))
    assert _generated(books) == [] and _movements(books, asset, 2026) == {}
    assert current_book_value(session=db, asset=asset) == D("2400.00")
    _healthy(books)
    _until(books, asset, 2026)
    assert _difference(books, asset, 2026) == D("-2200.00")
    _check_register(books, 2026)


def test_depreciation_reversed_after_the_year_was_closed(books, db) -> None:
    asset = _notebook(books)
    _until(books, asset, 2027)
    entry = next(e.journal_entry_id for e in asset.depreciation_entries if e.fiscal_year == 2026)
    _close(books, 2026)
    untouched = _movements(books, asset, 2026)
    _reverse(books, entry, date(2027, 12, 31))
    # 2026 steht in beiden Bilanzen unverändert, 2027 ist neu zu buchen.
    assert _movements(books, asset, 2026) == untouched
    assert _movements(books, asset, 2027) == {}
    assert _report(books, 2026)["result"]["difference"] == D("-2200.00")
    with pytest.raises(TaxLedgerError, match="handelsrechtliche Abschreibung 2026"):
        _post(books, 2027)
    db.rollback()
    post_depreciation(
        session=db, fixed_asset_id=asset.id, fiscal_year=2026,
        depreciation_date=date(2027, 12, 31), changed_by="pytest",
    )
    _post(books, 2027)
    _check_register(books, 2027)
    assert _report(books, 2027)["result"]["difference"] == D("800.00")
    _healthy(books)


def test_disposal_reversed_in_the_same_year(books, db) -> None:
    asset = _notebook(books)
    _until(books, asset, 2027)
    _dispose(books, asset, date(2028, 6, 15))
    _undo(books, asset, date(2028, 7, 1))
    assert asset.status == "active" and asset.disposal_date is None
    assert _movements(books, asset, 2028) == {}
    assert current_book_value(session=db, asset=asset) == D("1400.00")
    _until(books, asset, 2028, first=2028)
    assert _difference(books, asset, 2028) == D("-600.00")
    _check_register(books, 2028)
    _healthy(books)


@pytest.mark.parametrize("closed", [False, True])
def test_disposal_reversed_in_a_later_year(books, db, closed: bool) -> None:
    """Das alte Jahr bleibt stehen, das Gut kommt mit nachgeholter Abschreibung zurück."""
    asset = _asset(books, "A", "6000", date(2026, 7, 15), 120)
    _value(books, asset, **DEGRESSIVE)
    _until(books, asset, 2027)
    _dispose(books, asset, date(2028, 6, 15))
    residual = disposal_summary(db, asset)["tax_residual_value"]
    if closed:
        _close(books, 2028)
    _undo(books, asset, date(2029, 2, 1))
    assert _movements(books, asset, 2028)["disposal"] == residual
    assert _difference(books, asset, 2028) == 0
    with pytest.raises(TaxLedgerError, match="handelsrechtliche Abschreibung 2028"):
        _post(books, 2029)
    db.rollback()
    for year in (2028, 2029):
        post_depreciation(
            session=db, fixed_asset_id=asset.id, fiscal_year=year,
            depreciation_date=date(2029, 12, 31), changed_by="pytest",
        )
    _post(books, 2029)
    _check_register(books, 2028)
    _check_register(books, 2029)
    assert _movements(books, asset, 2029)["disposal_reversal"] == residual
    # Ab hier wieder derselbe Wert wie ohne Abgang: 6.000 − 900 − 1.530 − 1.071 − 749,70.
    row = _rows(_register(books, 2029))["A"]
    assert row["tax_book_value"] == D("1749.30")
    assert row["commercial_book_value"] == D("3900.00")
    _until(books, asset, 2036, first=2030)
    assert _difference(books, asset, 2036) == 0
    _healthy(books)


def test_asset_leaves_again_in_the_year_it_came_back(books, db) -> None:
    asset = _asset(books, "A", "6000", date(2026, 7, 15), 120)
    _value(books, asset, **DEGRESSIVE)
    _until(books, asset, 2027)
    _dispose(books, asset, date(2028, 6, 15))
    _undo(books, asset, date(2029, 2, 1))
    post_depreciation(
        session=db, fixed_asset_id=asset.id, fiscal_year=2028,
        depreciation_date=date(2029, 2, 1), changed_by="pytest",
    )
    with pytest.raises(FixedAssetError, match="vor dem Storno"):
        _dispose(books, asset, date(2029, 1, 15))
    _dispose(books, asset, date(2029, 8, 1))
    assert {"disposal", "disposal_reversal"} <= set(_movements(books, asset, 2029))
    _check_register(books, 2029)
    assert _difference(books, asset, 2029) == 0
    _healthy(books)


def test_disposal_of_a_fully_depreciated_asset_can_be_undone(books, db) -> None:
    asset = _notebook(books)
    _until(books, asset, 2029)
    entries = db.scalar(select(func.count(JournalEntry.id)))
    _dispose(books, asset, date(2030, 5, 1))
    with pytest.raises(FixedAssetError, match="nicht vor dem Abgang"):
        _undo(books, asset, date(2030, 4, 30))
    _close(books, 2030)
    with pytest.raises(FixedAssetError, match="abgeschlossen"):
        _undo(books, asset, date(2030, 5, 2))
    _undo(books, asset, date(2031, 5, 2))
    assert asset.status == "fully_depreciated" and asset.disposal_date is None
    assert db.scalar(select(func.count(JournalEntry.id))) == entries
    record = db.scalars(select(DepreciationReversal)).one()
    assert (record.amount, record.journal_entry_id) == (D("0.00"), None)
    assert _difference(books, asset, 2031) == 0
    with pytest.raises(FixedAssetError, match="nicht abgegangen"):
        _undo(books, asset, date(2031, 5, 2))
    _healthy(books)


def test_depreciation_of_a_disposed_asset_waits_for_the_disposal(books, db) -> None:
    asset = _notebook(books)
    _until(books, asset, 2027)
    entry = next(e.journal_entry_id for e in asset.depreciation_entries if e.fiscal_year == 2027)
    _dispose(books, asset, date(2028, 6, 15))
    with pytest.raises(JournalEntryCreationError, match="zuerst den Abgang zurücknehmen"):
        _reverse(books, entry, date(2028, 6, 20))
    db.rollback()
    _undo(books, asset, date(2028, 6, 20))
    _reverse(books, entry, date(2028, 6, 20))
    assert _movements(books, asset, 2028) == {}


def test_cancelled_asset_loses_its_tax_values(books, db) -> None:
    asset = _asset(books, "B", "2400", date(2026, 10, 5))
    _value(books, asset, **DIGITAL)
    cancel_fixed_asset(session=db, fixed_asset_id=asset.id, reason="Fehlkauf", changed_by="pytest")
    assert asset.status == "cancelled"
    assert db.scalar(select(func.count(AssetTaxValuation.id))) == 0
    _healthy(books)


# --- Abwertung und Zuschreibung -----------------------------------------------------------------


@pytest.mark.parametrize("chart", ["skr03", "skr04"])
def test_write_down_and_write_up(db, chart: str) -> None:
    books = Books(db, chart=chart)
    books.open_with_capital()
    _switch(books)
    asset = _asset(books, "A", "6000", date(2026, 1, 10), 60)
    _value(books, asset, method="linear", useful_life_months=60)
    _until(books, asset, 2027)
    result = _change(books, asset, 2027, "lower_value", "1800", reason="Marktpreis gefallen")
    assert result["renewed_years"] == [2027] and result["changed"]
    item = _generated(books)[-1]
    assert _lines(item) == {
        books.accounts["depreciation"].code: D("1800.00"),
        books.accounts["office"].code: D("-1800.00"),
    }
    assert "Niedrigerer Teilwert: Marktpreis gefallen" in item.reason
    assert "§ 6 Abs. 1 Nr. 1 Satz 2 EStG" in item.legal_basis
    row = _rows(_check_register(books, 2027))["A"]
    assert row["section"] == "elections" and row["years"][-1]["other"] == D("1800.00")
    assert "2027 Niedrigerer Teilwert 1.800,00 €: Marktpreis gefallen" in row["reason"]

    _year(books, 2028)
    _depreciate(books, asset, 2028)
    with pytest.raises(TaxLedgerError, match="höchstens 1200.00"):
        _change(books, asset, 2028, "write_up", "1300")
    db.rollback()
    with pytest.raises(TaxLedgerError, match="Ertragskonto"):
        _change(books, asset, 2028, "write_up", "1200", create_accounts=False)
    db.rollback()
    _change(books, asset, 2028, "write_up", "1200", reason="Wert erholt")
    _post(books, 2028)
    income = "2710" if chart == "skr03" else "4910"
    assert _lines(_generated(books)[-1]) == {
        books.accounts["depreciation"].code: D("-600.00"), income: D("-1200.00"),
        books.accounts["office"].code: D("1800.00"),
    }
    assert _rows(_check_register(books, 2028))["A"]["difference"] == 0
    assert _rows(_register(books, 2028))["A"]["years"][-1]["other"] == D("-1200.00")
    _healthy(books)


def test_value_change_rules(books, db) -> None:
    asset = _asset(books, "A", "6000", date(2026, 1, 10), 60)
    with pytest.raises(TaxLedgerError, match="eigene steuerliche Werte voraus"):
        _change(books, asset, 2026, "lower_value", "10")
    db.rollback()
    _value(books, asset, method="linear", useful_life_months=60)
    for kind, amount, more, match in (
        ("lower_value", "10", {"permanent_confirmed": False}, "dauernde Wertminderung"),
        ("lower_value", "10", {"permanent_confirmed": "ja"}, "dauernde Wertminderung"),
        ("lower_value", "10", {"reason": " "}, "Begründung"),
        ("lower_value", "9000", {}, "höchstens den Buchwert"),
        ("lower_value", "-1", {}, "negativ"),
        ("lower_value", "0", {}, "keine solche Wertänderung"),
        ("planned", "10", {}, "Unbekannte Art"),
        ("write_up", "10", {}, "höchstens 0"),
    ):
        with pytest.raises(TaxLedgerError, match=match):
            _change(books, asset, 2026, kind, amount, **more)
        db.rollback()
    preview = _change(books, asset, 2026, "extraordinary", "500", preview=True)
    assert preview["schedule"][0]["extraordinary"] == D("500.00")
    assert db.scalar(select(func.count(AssetTaxValueChange.id))) == 0
    _change(books, asset, 2026, "extraordinary", "500")
    assert _change(books, asset, 2026, "extraordinary", "500")["changed"] is False
    _change(books, asset, 2026, "extraordinary", "0")
    assert db.scalar(select(func.count(AssetTaxValueChange.id))) == 0
    _change(books, asset, 2026, "lower_value", "500")
    with pytest.raises(TaxLedgerError, match="digital|voll abgeschrieben"):
        _value(books, asset, **DIGITAL)
    db.rollback()
    delete_tax_valuation(
        session=db, company_id=books.company.id, asset_id=asset.id, changed_by="pytest"
    )
    assert db.scalar(select(func.count(AssetTaxValueChange.id))) == 0
    _healthy(books)


def test_write_down_followed_by_disposal(books, db) -> None:
    asset = _asset(books, "A", "6000", date(2026, 1, 10), 60)
    _value(books, asset, method="linear", useful_life_months=60)
    _until(books, asset, 2026)
    _change(books, asset, 2026, "extraordinary", "800")
    record_impairment(
        session=db, fixed_asset_id=asset.id, fiscal_year=2027, amount=D("100"),
        changed_by="pytest",
    )
    _dispose(books, asset, date(2027, 6, 30))
    assert _difference(books, asset, 2027) == 0
    _check_register(books, 2027)
    with pytest.raises(TaxLedgerError, match="schon abgegangen"):
        _change(books, asset, 2028, "extraordinary", "1")
    db.rollback()
    assert tax_reconciliation(db, books.company.id, _year(books, 2028).id)["blocking"] == []


def test_audit_export_contains_reversals_and_value_changes(books, db) -> None:
    asset = _asset(books, "A", "6000", date(2026, 1, 10), 60)
    _value(books, asset, method="linear", useful_life_months=60)
    _until(books, asset, 2026)
    _change(books, asset, 2026, "extraordinary", "800", reason="Wasserschaden")
    _reverse(books, asset.depreciation_entries[0].journal_entry_id, date(2026, 12, 31))
    package = build_audit_export_package(
        session=db, company_id=books.company.id, generated_at=datetime.now(timezone.utc)
    )
    with zipfile.ZipFile(io.BytesIO(package.payload)) as archive:
        change = json.loads(archive.read("data/asset_tax_value_changes.json"))[0]
        reversal = json.loads(archive.read("data/depreciation_reversals.json"))[0]
    assert (change["kind"], change["reason"]) == ("extraordinary", "Wasserschaden")
    assert reversal["fixed_asset_id"] == asset.id and reversal["reversal_journal_entry_id"]


# --- Schnittstellen -----------------------------------------------------------------------------


@pytest.fixture()
def world(tmp_path: Path) -> dict:
    app = _app(tmp_path, API_REQUIRE_AUTH=True)
    world = _asset_world(app)
    _ledger_on(app, world)
    return {**world, "app": app, "path": f"/api/v1/fixed-assets/{world['asset_id']}"}


def test_api_disposal_and_value_change(world) -> None:
    client, path = world["app"].test_client(), world["path"]
    year = world["fiscal_year_id"]

    def post(url: str, body: dict, user: str = "anna", status: int = 200) -> dict:
        response = client.post(f"{path}/{url}", json=body, headers=_headers(user))
        assert response.status_code == status, response.get_json()
        return response.get_json()

    post("tax-valuation", {**BODY, "create_accounts": True})
    change = {"fiscal_year_id": year, "kind": "lower_value", "amount": "100", "reason": "Test"}
    post("tax-value-change", change, "paul", 403)
    post("tax-value-change", change, "fritz", 404)
    post("tax-value-change", {**change, "extra": 1}, status=400)
    post("tax-value-change", {**change, "preview": "yes"}, status=400)
    post("tax-value-change", {"kind": "lower_value", "amount": "1"}, status=400)
    post("tax-value-change", {**change, "fiscal_year_id": 999}, status=404)
    assert "dauernde" in post("tax-value-change", change, status=422)["error"]
    change["permanent_confirmed"] = True
    preview = post("tax-value-change", {**change, "preview": True})
    assert preview["schedule"][0]["other"] == "100.00"
    saved = post("tax-value-change", change)
    assert saved["value_changes"][0]["legal_basis"] == "§ 6 Abs. 1 Nr. 1 Satz 2 EStG"
    assert post("tax-value-change", {**change, "amount": "0"})["value_changes"] == []

    post("disposal", {"disposal_date": "2026-09-10"}, "fritz", 404)
    post("disposal", {"disposal_date": "2027-09-10"}, status=422)
    result = post("disposal", {"disposal_date": "2026-09-10", "proceeds": "4000"})
    assert result["status"] == "disposed" and result["disposal_date"] == "2026-09-10"
    assert result["tax_disposal"]["commercial_residual_value"] == "5850.00"
    # 6.000 − 450 (30 % für drei Monate) − 2.400 Sonderabschreibung.
    assert result["tax_disposal"]["tax_residual_value"] == "3150.00"
    assert "§ 7g" in result["tax_disposal"]["warnings"][0]

    undo = {"reversal_date": "2026-09-12"}
    post("reverse-disposal", undo, "paul", 403)
    post("reverse-disposal", undo, "fritz", 404)
    post("reverse-disposal", {}, status=400)
    post("reverse-disposal", {"reversal_date": "2026-09-01"}, status=422)
    assert post("reverse-disposal", undo)["status"] == "active"
    post("reverse-disposal", undo, status=422)
    post("depreciation", {"fiscal_year": 2026, "depreciation_date": "x"}, status=400)
    post("depreciation", {"fiscal_year": 2026, "depreciation_date": "2025-12-31"}, status=422)
    post("depreciation", {"fiscal_year": 2026, "depreciation_date": "2026-12-30"}, status=201)


def test_mcp_disposal_and_value_change(world) -> None:
    app = world["app"]
    with app.extensions["db_session_factory"]() as db:
        user = db.scalars(select(User).where(User.username == "anna")).one()
        api_user = {key: getattr(user, key) for key in ("id", "username", "role", "tenant_id")}
    server = MCPServer(http=InProcessApiClient(app, api_user=api_user, global_access=False))

    def call(tool: str, /, **arguments) -> dict:
        result = server.handle(
            {
                "jsonrpc": "2.0", "id": 1, "method": "tools/call",
                "params": {
                    "name": tool, "arguments": {"asset_id": world["asset_id"], **arguments}
                },
            }
        )["result"]
        assert not result.get("isError"), result
        return json.loads(result["content"][0]["text"])

    call("set_fixed_asset_tax_valuation", **BODY, create_accounts=True)
    changed = call(
        "set_fixed_asset_tax_value_change", fiscal_year_id=world["fiscal_year_id"],
        kind="lower_value", amount="100", reason="Test", permanent_confirmed=True,
    )
    assert changed["changed"]
    disposed = call("dispose_fixed_asset", disposal_date="2026-09-10")
    assert disposed["tax_disposal"]["tax_residual_value"] == "3050.00"
    call("reverse_fixed_asset_disposal", reversal_date="2026-09-10")
    entry = call("post_depreciation", fiscal_year=2026, depreciation_date="2026-12-31")
    assert entry["amount"] == "300.00"
    for name in ("reverse_fixed_asset_disposal", "set_fixed_asset_tax_value_change"):
        assert not chat_tool_blocked(name) and chat_tool_requires_confirmation(name)


def test_page_flow_for_disposal_and_value_change(tmp_path: Path) -> None:
    app = _app(tmp_path)
    world = _asset_world(app)
    _ledger_on(app, world)
    anna, paul, fritz = (_login(app, name) for name in ("anna", "paul", "fritz"))
    base = f"/anlagen/{world['asset_id']}"
    listing = f"/anlagen?company_id={world['company_id']}&asset_id={world['asset_id']}"

    def post(client, url: str, **data):
        return client.post(f"{base}/{url}", data=data, follow_redirects=True)

    form = {
        "method": "degressive", "useful_life_months": "120", "degressive_rate": "30",
        "acquisition_date": "2026-07-15", "reason": "Test", "special_year": ["2026"],
        "special_amount": ["2.400,00"], "profit_limit_confirmed": "1",
        "business_use_confirmed": "1", "create_accounts": "1", "action": "save",
    }
    assert "sind gespeichert" in _page(post(anna, "steuerrecht", **form))
    assert "bis zum 31.12.2027 im Betrieb bleiben" in _page(anna.get(listing))

    change = {
        "fiscal_year_id": world["fiscal_year_id"], "kind": "lower_value", "amount": "1.000,00",
        "reason": "Marktpreis gefallen", "account_code": "",
    }
    url = "steuerrecht/wertaenderung"
    page = _page(post(anna, url, **change, action="save"))
    assert "dauernde Wertminderung" in page and "Marktpreis gefallen" in page
    change["permanent_confirmed"] = "1"
    page = _page(post(anna, url, **change, action="preview"))
    assert "Vorschau, noch nicht gespeichert" in page and "Niedrigerer Teilwert" in page
    assert 'value="1.000,00"' in page
    assert "Bitte einen Betrag angeben" in _page(
        post(anna, url, **{**change, "amount": ""}, action="save")
    )
    assert "Die Wertänderung ist gespeichert" in _page(post(anna, url, **change, action="save"))
    assert "erlaubt nur Lesezugriff" in _page(post(paul, url, **change, action="save"))
    assert post(fritz, url, **change, action="save").status_code in (403, 404)
    page = _page(post(anna, url, **{**change, "amount": ""}, action="remove"))
    assert "Die Wertänderung ist entfernt" in page

    page = _page(post(anna, "abgang", disposal_date="2026-09-10", proceeds=""))
    assert "Restbuchwert in der Handelsbilanz 5.850,00 €, in der Steuerbilanz 3.150,00 €" in page
    assert "§ 7g Abs. 4" in page and "Abgang zurücknehmen zum" in page
    page = _page(anna.get(f"{base}/steuerrecht"))
    assert "Abgegangen am 10.09.2026" in page and "Abgang, Restbuchwert" in page
    assert "Steuerliche Werte ändern" in page
    undo = "abgang/zuruecknehmen"
    assert "Stornodatum ist ungültig" in _page(post(anna, undo, reversal_date=""))
    assert "nicht vor dem Abgang" in _page(post(anna, undo, reversal_date="2026-09-01"))
    assert post(fritz, undo, reversal_date="2026-09-11").status_code in (403, 404)
    assert "Der Abgang ist zurückgenommen" in _page(post(anna, undo, reversal_date="2026-09-11"))
    page = _page(post(anna, "abschreiben", fiscal_year="2026", depreciation_date="x"))
    assert "Buchungsdatum ist ungültig" in page
    page = _page(post(anna, "abschreiben", fiscal_year="2026", depreciation_date="2026-12-30"))
    assert "AfA 2026" in page
    with app.extensions["db_session_factory"]() as db:
        assert db.scalars(select(TaxAdjustment)).all() == []


# --- Migration ----------------------------------------------------------------------------------


def test_migration_keeps_older_movements(tmp_path: Path) -> None:
    url = f"sqlite+pysqlite:///{tmp_path / 'migration.db'}"
    with create_session_factory(url)() as db:
        books = Books(db)
        books.open_with_capital()
        _switch(books)
        asset = _asset(books, "A", "6000", date(2026, 7, 15), 120)
        _value(books, asset, **DEGRESSIVE)
        _until(books, asset, 2027)
        _change(books, asset, 2027, "lower_value", "100")
        _dispose(books, asset, date(2028, 6, 15))
        _undo(books, asset, date(2029, 2, 1))
        for year in (2028, 2029):
            post_depreciation(
                session=db, fixed_asset_id=asset.id, fiscal_year=year,
                depreciation_date=date(2029, 12, 31), changed_by="pytest",
            )
        _post(books, 2029)
        movements = db.scalar(select(func.count(AssetTaxMovement.id)))
    engine = create_engine(url)
    config = _alembic_config(engine)
    names = {"asset_tax_value_change", "depreciation_reversal"}

    def count() -> int:
        with engine.connect() as connection:
            return connection.execute(text("SELECT count(*) FROM asset_tax_movement")).scalar()

    assert names <= set(inspect(engine).get_table_names())
    command.downgrade(config, "20261229_0084")
    assert not names & set(inspect(engine).get_table_names())
    assert count() == movements - 1  # Nur die neue Bewegungsart fällt weg.
    command.upgrade(config, "head")
    assert names <= set(inspect(engine).get_table_names())
    assert count() == movements - 1
