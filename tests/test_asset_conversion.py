"""Bestehende Anlagegüter geführt umstellen (ADR-016, PR 6)."""

from __future__ import annotations

import json
from datetime import date
from decimal import Decimal
from pathlib import Path

import pytest
from sqlalchemy import func, select

from app.services import asset_conversion
from app.services.asset_conversion import convert_assets, list_conversion_candidates
from app.services.asset_tax import set_tax_value_change, tax_valuation_detail
from app.services.audit_log import verify_audit_log_integrity
from app.services.chat import chat_tool_blocked, chat_tool_requires_confirmation
from app.services.fixed_assets import (
    FixedAssetInput,
    create_fixed_asset,
    current_book_value,
    post_depreciation,
    record_impairment,
)
from app.services.internal_api import InProcessApiClient
from app.services.journal_entries import (
    JournalEntryCreationError,
    finalize_journal_entries_until,
    reverse_journal_entry,
)
from app.services.mcp_server import MCPServer
from app.services.periods import lock_period
from app.services.tax_ledger import TaxLedgerError, TaxLedgerNotFound, set_tax_ledger_year
from domain.models import (
    Account,
    AssetTaxValuation,
    AuditLog,
    DepreciationEntry,
    FixedAsset,
    JournalEntry,
    JournalEntryLine,
    TaxAdjustment,
    TaxAdjustmentLine,
    User,
)
from tests.ebilanz_cases import Books
from tests.test_asset_tax import (
    _asset,
    _check_register,
    _depreciate,
    _integrity,
    _lines,
    _post,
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
    _world,
    _year,
)

D = Decimal
NOTE = "Digitales Wirtschaftsgut, Teil des Prüfsystems (BMF 22.02.2022)."
CONFIRMED = {
    "impairment_is_special_7g": True,
    "profit_limit_confirmed": True,
    "business_use_confirmed": True,
}


@pytest.fixture()
def db(tmp_path: Path):
    with _app(tmp_path).extensions["db_session_factory"]() as session:
        yield session


@pytest.fixture()
def books(db) -> Books:
    return _books(db)


def _books(db, chart: str = "skr03") -> Books:
    result = Books(db, chart=chart)
    result.open_with_capital()
    _switch(result)
    return result


def _table(books: Books, **more) -> FixedAsset:
    """Gut A: degressiv 30 % und die Sonderabschreibung als außerplanmäßige Buchung."""
    asset = _asset(
        books, "A", "6000", date(2026, 7, 15), 120,
        **{"method": "degressive", "degressive_rate": D("30"), "notes": "Wahlrecht § 7 Abs. 2",
           **more},
    )
    _depreciate(books, asset)
    record_impairment(
        session=books.db, fixed_asset_id=asset.id, fiscal_year=2026, amount=D("2400"),
        changed_by="pytest", note="Sonder-AfA § 7g",
    )
    return asset


def _digital(books: Books, number: str, cost: str, day: date, *, booked: bool = True):
    asset = _asset(books, number, cost, day, None, method="digital", notes=NOTE)
    if booked:
        _depreciate(books, asset)
    return asset


def _item(asset, months: int = 36, **more) -> dict:
    return {
        "asset_id": asset.id, "commercial_method": "linear",
        "commercial_useful_life_months": months, **more,
    }


def _preview(books: Books, *items: dict) -> dict:
    return convert_assets(books.db, books.company.id, list(items), "pytest", preview=True)


def _convert(books: Books, *items: dict, **more) -> dict:
    checksum = more.pop("checksum", None) or _preview(books, *items)["checksum"]
    return convert_assets(
        books.db, books.company.id, list(items), "pytest", preview=False, checksum=checksum,
        **{"create_accounts": True, **more},
    )


def _state(books: Books) -> str:
    """Alles, was die Umstellung ändern könnte."""
    db = books.db
    db.rollback()
    db.expire_all()
    result = []
    for model in (
        FixedAsset, DepreciationEntry, JournalEntry, JournalEntryLine, AssetTaxValuation,
        TaxAdjustment, TaxAdjustmentLine, Account, AuditLog,
    ):
        columns = [column.key for column in model.__mapper__.column_attrs]
        for row in db.scalars(select(model).order_by(model.id)):
            result.append((model.__name__, [str(getattr(row, key)) for key in columns]))
    return json.dumps(result)


# --- Beispiel aus dem Phasenplan ----------------------------------------------------------------


@pytest.mark.parametrize("chart", ["skr03", "skr04"])
def test_example_keeps_tax_values(db, chart: str) -> None:
    books = _books(db, chart)
    a = _table(books)
    b = _digital(books, "B", "2400", date(2026, 10, 5))
    c = _digital(books, "C", "1500", date(2026, 11, 20))
    items = [_item(a, 120, **CONFIRMED), _item(b), _item(c)]
    before = _report(books)
    assert current_book_value(session=db, asset=a) == D("2700.00")

    untouched = _state(books)
    preview = _preview(books, *items)
    assert _state(books) == untouched
    assert preview["preview"] and not preview["changed"]
    special = "4851" if chart == "skr03" else "6241"
    assert [item["code"] for item in preview["accounts_to_create"]] == [special]
    assert preview["totals"] == {
        "tax_book_value_before": D("2700.00"), "tax_book_value": D("2700.00"),
        "commercial_book_value": D("9316.67"),
    }

    result = _convert(books, *items, checksum=preview["checksum"])
    assert result["changed"] and result["checksum"] == preview["checksum"]
    assert {key: value for key, value in result.items() if key not in ("preview", "changed")} == {
        key: value for key, value in preview.items() if key not in ("preview", "changed")
    }
    values = [current_book_value(session=db, asset=asset) for asset in (a, b, c)]
    assert values == [D("5700.00"), D("2200.00"), D("1416.67")]
    register = _rows(_check_register(books, 2026))
    assert [register[key]["tax_book_value"] for key in "ABC"] == [D("2700.00"), 0, 0]
    after = _report(books)
    tax, commercial = "tax_net_income", "commercial_net_income"
    assert after["result"][tax] == before["result"][tax] == before["result"][commercial]
    assert after["result"][commercial] - before["result"][commercial] == D("6616.67")

    valuation = tax_valuation_detail(db, a)["valuation"]
    assert valuation["method"] == "degressive" and valuation["degressive_rate"] == 30
    assert valuation["special_per_year"] == {"2026": "2400.00"}
    assert valuation["reason"] == "Wahlrecht § 7 Abs. 2"
    for asset in (b, c):
        valuation = tax_valuation_detail(db, asset)["valuation"]
        assert (valuation["method"], valuation["reason"]) == ("digital", NOTE)
        assert (asset.method, asset.useful_life_months, asset.notes) == ("linear", 36, NOTE)
        assert asset.status == "active"
    adjustment = db.scalars(select(TaxAdjustment).order_by(TaxAdjustment.id)).first()
    assert _lines(adjustment)[special] == D("2400.00")
    assert _integrity(books) == []
    assert verify_audit_log_integrity(session=db, tenant_id=books.company.tenant_id).valid

    # Danach geht es wie gewohnt weiter.
    _year(books, 2027)
    for asset in (a, b, c):
        _depreciate(books, asset, 2027)
    _post(books, 2027)
    assert _rows(_check_register(books, 2027))["A"]["tax_book_value"] == D("1890.00")


def test_second_call_changes_nothing(books, db) -> None:
    b = _digital(books, "B", "2400", date(2026, 10, 5))
    checksum = _preview(books, _item(b))["checksum"]
    _convert(books, _item(b), checksum=checksum)
    before = _state(books)
    again = _convert(books, _item(b), checksum=checksum)
    assert not again["changed"] and again["assets"][0]["state"] == "unchanged"
    assert not _preview(books, _item(b))["changed"]
    assert _state(books) == before
    with pytest.raises(TaxLedgerError, match="B Gut B: Es gibt schon eigene steuerliche Werte"):
        _preview(books, _item(b, 48))


@pytest.mark.parametrize(
    "step",
    ["store_valuation", "reverse_journal_entry", "set_commercial_plan",
     "post_planned_depreciation", "post_valuation_year", "_compare", "_checksum"],
)
def test_failure_midway_leaves_nothing(books, monkeypatch, step: str) -> None:
    """Scheitert das zweite Gut, bleibt auch das erste, wie es war."""
    items = [
        _item(_digital(books, "B", "2400", date(2026, 10, 5))),
        _item(_digital(books, "C", "1500", date(2026, 11, 20))),
    ]
    checksum = _preview(books, *items)["checksum"]
    before = _state(books)
    original, calls = getattr(asset_conversion, step), []

    def fail(*args, **kwargs):
        result = original(*args, **kwargs)
        calls.append(step)
        if len(calls) == (1 if step == "_checksum" else 2):
            raise RuntimeError("Abbruch")
        return result

    monkeypatch.setattr(asset_conversion, step, fail)
    with pytest.raises(RuntimeError, match="Abbruch"):
        _convert(books, *items, checksum=checksum)
    assert _state(books) == before
    monkeypatch.undo()
    assert _convert(books, *items, checksum=checksum)["changed"]


def _deactivate(books: Books, code: str) -> None:
    books.db.scalars(select(Account).where(Account.code == code)).one().is_active = False
    books.db.commit()


def _balance(books: Books, code: str) -> Decimal:
    return books.db.scalar(
        select(
            func.coalesce(
                func.sum(JournalEntryLine.debit_amount - JournalEntryLine.credit_amount), 0
            )
        )
        .join(Account, Account.id == JournalEntryLine.account_id)
        .where(Account.company_id == books.company.id, Account.code == code)
    )


def _cleaned_up(books: Books) -> tuple[list[FixedAsset], str, str]:
    """Abschreibung zweier Güter auf ein neues Konto umgebucht, das alte ist abgeschaltet."""
    goods = [
        _digital(books, "B", "2400", date(2026, 10, 5)),
        _digital(books, "C", "1500", date(2026, 11, 20)),
    ]
    books.accounts["new"] = books.account("4831", "Abschreibungen neu", "expense")
    old = goods[0].depreciation_account
    books.accounts["old"] = old
    books.book(books.on(12, 31), ("new", "3900"), ("old", "-3900"), text="Bereinigung")
    _deactivate(books, old.code)
    move = books.db.scalars(select(JournalEntry).order_by(JournalEntry.id.desc())).first()
    return goods, old.code, move.posting_number


def _reverse(books: Books, posting_number: str) -> None:
    entry = books.db.scalars(
        select(JournalEntry).where(JournalEntry.posting_number == posting_number)
    ).one()
    reverse_journal_entry(
        session=books.db, journal_entry_id=entry.id, reversal_date=entry.entry_date,
        changed_by="pytest",
    )


def test_moved_depreciation_names_the_entry_to_reverse(books, db) -> None:
    goods, old, move = _cleaned_up(books)
    for row in list_conversion_candidates(db, books.company.id)["assets"]:
        assert row["state"] == "blocked"
        assert f"({move})" in row["obstacle"] and old in row["obstacle"]
        assert "Wirtschaftsjahr 2026" in row["obstacle"]
        assert row["needs_depreciation_account"]
    items = [_item(asset, depreciation_account_code="4831") for asset in goods]
    before = _state(books)
    with pytest.raises(TaxLedgerError, match="umgebucht"):
        _preview(books, *items)
    assert _state(books) == before

    # Der Storno geht trotz inaktivem Konto, eine neue Buchung darauf nicht.
    _reverse(books, move)
    assert _balance(books, old) == 3900 and _balance(books, "4831") == 0
    with pytest.raises(JournalEntryCreationError, match="Inaktive Konten"):
        books.book(books.on(12, 31), ("new", "1"), ("old", "-1"))
    db.rollback()
    rows = list_conversion_candidates(db, books.company.id)["assets"]
    assert {row["state"] for row in rows} == {"ready"}


def test_inactive_depreciation_account_is_replaced(books, db) -> None:
    goods, old, move = _cleaned_up(books)
    _reverse(books, move)
    tax_before = _report(books)["result"]["tax_net_income"]
    with pytest.raises(TaxLedgerError, match="B Gut B: Das Abschreibungskonto .* ist inaktiv"):
        _preview(books, _item(goods[0]))
    for code, message in (("9999", "gibt es nicht"), (old, "kein aktives"), ("1200", "kein akt")):
        with pytest.raises(TaxLedgerError, match=message):
            _preview(books, _item(goods[0], depreciation_account_code=code))

    # Einzeln geht es auch; der Rest bleibt solange auf dem alten Konto.
    items = [_item(asset, depreciation_account_code="4831") for asset in goods]
    first = _convert(books, items[0])["assets"][0]
    assert first["depreciation_account_before"].startswith(old)
    assert first["depreciation_account"].startswith("4831")
    assert _balance(books, old) == 1500
    _convert(books, items[1])
    assert _balance(books, old) == 0
    assert _balance(books, "4831") == D("283.33")
    assert _report(books)["result"]["tax_net_income"] == tax_before
    assert _integrity(books) == []
    assert not _convert(books, *items)["changed"]

    change = db.scalars(
        select(AuditLog).where(
            AuditLog.entity_type == "fixed_asset", AuditLog.action == "updated"
        ).order_by(AuditLog.id)
    ).first()
    assert "depreciation_account_code" in json.dumps(change.payload)
    _year(books, 2027)
    for asset in goods:
        _depreciate(books, asset, 2027)
    _post(books, 2027)
    assert _balance(books, old) == 0


def test_partly_moved_depreciation_is_refused_together(books) -> None:
    """Jedes Gut für sich passt noch auf das alte Konto, beide zusammen nicht."""
    goods, old, move = _cleaned_up(books)
    _reverse(books, move)
    account = books.accounts["old"]
    account.is_active = True
    books.db.commit()
    books.book(books.on(12, 31), ("new", "1000"), ("old", "-1000"))
    _deactivate(books, old)
    items = [_item(asset, depreciation_account_code="4831") for asset in goods]
    assert _preview(books, items[0])["assets"][0]["state"] == "converted"
    with pytest.raises(TaxLedgerError, match="umgebucht"):
        _preview(books, *items)


def test_inactive_asset_account_is_named(books, db) -> None:
    asset = _digital(books, "B", "2400", date(2026, 10, 5))
    _deactivate(books, asset.asset_account.code)
    row = list_conversion_candidates(db, books.company.id)["assets"][0]
    assert row["state"] == "blocked" and "Anlagekonto" in row["obstacle"]


def test_finalized_entries_are_only_reversed(books, db) -> None:
    b = _digital(books, "B", "2400", date(2026, 10, 5))
    finalize_journal_entries_until(
        session=db, company_id=books.company.id, up_to_date=date(2026, 12, 31), changed_by="pytest"
    )
    entry_id = db.scalar(select(DepreciationEntry.journal_entry_id))
    entry = db.get(JournalEntry, entry_id)
    seal = (entry.content_hash, entry.finalized_at, entry.entry_date, entry.description)
    result = _convert(books, _item(b))
    assert result["assets"][0]["reversals"][0]["is_finalized"]
    db.refresh(entry)
    assert (entry.content_hash, entry.finalized_at, entry.entry_date, entry.description) == seal
    reversal = db.scalars(
        select(JournalEntry).where(JournalEntry.reversal_of_id == entry_id)
    ).one()
    assert reversal.is_finalized and reversal.entry_date == entry.entry_date
    assert "journal" not in " ".join(_integrity(books))


# --- Schutz -------------------------------------------------------------------------------------


def test_checksum_binds_the_preview(books, db) -> None:
    b = _digital(books, "B", "2400", date(2026, 10, 5))
    item = _item(b)
    call = {"db": db, "company": books.company.id}

    def run(checksum, given=item):
        return convert_assets(
            call["db"], call["company"], [given], "pytest", preview=False, checksum=checksum
        )

    before = _state(books)
    with pytest.raises(TaxLedgerError, match="zuerst die Vorschau"):
        run(None)
    checksum = _preview(books, item)["checksum"]
    with pytest.raises(TaxLedgerError, match="seit der Vorschau geändert"):
        run(checksum, _item(b, 48))
    with pytest.raises(TaxLedgerError, match="seit der Vorschau geändert"):
        run(checksum, {**item, "reason": "Andere Begründung"})
    assert _state(books) == before
    assert run(checksum)["changed"]


def test_other_bookings_do_not_change_the_checksum(books) -> None:
    item = _item(_digital(books, "B", "2400", date(2026, 10, 5)))
    checksum = _preview(books, item)["checksum"]
    books.book(date(2026, 12, 1), ("office", "10"), ("bank", "-10"))
    assert _preview(books, item)["checksum"] == checksum


def test_missing_account_needs_consent(books) -> None:
    item = _item(_table(books), 120, **CONFIRMED)
    before = _state(books)
    with pytest.raises(TaxLedgerError, match="Es fehlt das Konto 4851"):
        _convert(books, item, create_accounts=False)
    assert _state(books) == before


def test_impairment_must_be_confirmed_as_special(books) -> None:
    a = _table(books)
    for given, message in (
        ({}, "bestätigen, dass sie die Sonderabschreibung"),
        ({"impairment_is_special_7g": True}, "200.000"),
        ({**CONFIRMED, "business_use_confirmed": False}, "bewegliches Gut"),
    ):
        with pytest.raises(TaxLedgerError, match=message):
            _preview(books, _item(a, 120, **given))
    b = _digital(books, "B", "2400", date(2026, 10, 5))
    with pytest.raises(TaxLedgerError, match="keine außerplanmäßige"):
        _preview(books, _item(b, **CONFIRMED))


def test_special_alone_moves_to_tax_ledger(books, db) -> None:
    """Gleicher linearer Plan in beiden Bilanzen, nur die Sonderabschreibung ist steuerlich."""
    a = _table(books, method="linear", degressive_rate=None)
    _convert(books, _item(a, 120, **CONFIRMED))
    assert current_book_value(session=db, asset=a) == D("5700.00")
    assert _rows(_check_register(books, 2026))["A"]["tax_book_value"] == D("3300.00")


def test_user_must_state_commercial_values(books) -> None:
    b = _digital(books, "B", "2400", date(2026, 10, 5))
    plain = _item(b)
    for changes, message in (
        ({"commercial_method": ""}, "Verfahren für die Handelsbilanz"),
        ({"commercial_method": "digital"}, "Verfahren für die Handelsbilanz"),
        ({"commercial_useful_life_months": None}, "schlägt keine vor"),
        ({"commercial_useful_life_months": "drei"}, "ganzen Monaten"),
        ({"commercial_useful_life_months": 0}, "zwischen 1 und"),
        ({"commercial_method": "degressive"}, "degressiven Satz"),
        ({"commercial_method": "degressive", "commercial_degressive_rate": "100"}, "unter 100"),
        ({"foo": 1}, "Unbekannte Angaben"),
        ({"asset_id": "1"}, "ganze Zahl"),
        ({"business_use_confirmed": "ja"}, "true oder false"),
        ({"acquisition_date": "2026-13-01"}, "gültiges Datum"),
    ):
        with pytest.raises(TaxLedgerError, match=message):
            _preview(books, {**plain, **changes})
    for items, message in (([], "mindestens ein"), ("x", "mindestens ein"), ([1], "eigene Angaben"),
                           ([plain, plain], "mehrfach")):
        with pytest.raises(TaxLedgerError, match=message):
            convert_assets(books.db, books.company.id, items, "pytest", preview=True)
    result = _preview(
        books, {**plain, "commercial_method": "degressive", "commercial_degressive_rate": "40"}
    )
    assert result["assets"][0]["commercial"]["degressive_rate"] == 40


def test_reason_is_required_without_note(books, db) -> None:
    asset = _asset(books, "D", "900", date(2026, 3, 2), None, method="digital")
    _depreciate(books, asset)
    with pytest.raises(TaxLedgerError, match="Begründung"):
        _preview(books, _item(asset))
    _convert(books, _item(asset, reason="BMF 22.02.2022"))
    assert tax_valuation_detail(db, asset)["valuation"]["reason"] == "BMF 22.02.2022"
    assert asset.notes is None


def test_same_plan_needs_no_conversion(books) -> None:
    asset = _asset(books, "L", "3600", date(2026, 1, 2), notes="Test")
    with pytest.raises(TaxLedgerError, match="dieselben wie bisher"):
        _preview(books, _item(asset))


def test_closed_and_earlier_years_stay_untouched(books, db) -> None:
    old = _asset(books, "O", "3600", date(2025, 1, 2), notes="Alt")
    b = _digital(books, "B", "2400", date(2026, 10, 5))
    _depreciate(books, old, 2025)
    states = {row["asset_number"]: row for row in list_conversion_candidates(
        db, books.company.id)["assets"]}
    assert states["B"]["state"] == "ready"
    assert states["O"]["state"] == "blocked"
    assert "vorhandene Buchwert in beiden Bilanzen" in states["O"]["obstacle"]
    with pytest.raises(TaxLedgerError, match="vorhandene Buchwert"):
        _preview(books, _item(old, 48))

    books.fiscal_year.is_closed = True
    db.commit()
    before = _state(books)
    with pytest.raises(TaxLedgerError, match="B Gut B: Das Wirtschaftsjahr 2026 ist abgeschlossen"):
        _preview(books, _item(b))
    assert _state(books) == before


def test_locked_period_blocks(books, db) -> None:
    b = _digital(books, "B", "2400", date(2026, 10, 5))
    period_id = db.scalar(
        select(JournalEntry.period_id).join(
            DepreciationEntry, DepreciationEntry.journal_entry_id == JournalEntry.id
        )
    )
    lock_period(session=db, period_id=period_id, locked_by="pytest")
    before = _state(books)
    with pytest.raises(TaxLedgerError, match="B Gut B: Die Periode ist gesperrt"):
        _preview(books, _item(b))
    assert _state(books) == before


@pytest.mark.parametrize(
    "method, cost, tax", [("gwg", "600", "0"), ("sammelposten", "900", "720")]
)
def test_small_assets(books, db, method: str, cost: str, tax: str) -> None:
    asset = _asset(books, "K", cost, date(2026, 7, 1), None, method=method, notes="Kleines Gut")
    _depreciate(books, asset)
    _convert(books, _item(asset, 60))
    assert _rows(_check_register(books, 2026))["K"]["tax_book_value"] == D(tax)
    assert current_book_value(session=db, asset=asset) == D(cost) * D("0.9")


def test_two_open_years(books, db) -> None:
    a = _table(books)
    _year(books, 2027)
    _depreciate(books, a, 2027)
    result = _convert(books, _item(a, 120, **CONFIRMED))["assets"][0]
    assert [row["tax_book_value"] for row in result["years"]] == [D("2700.00"), D("1890.00")]
    assert [row["commercial_book_value"] for row in result["years"]] == [D("5700"), D("5100")]
    assert len(result["reversals"]) == 3 and len(result["bookings"]) == 2
    for year in (2026, 2027):
        _check_register(books, year)


def test_different_tax_value_is_refused(books, db) -> None:
    """Die AfA wurde von Hand gekürzt: Der steuerliche Plan träfe den Buchwert nicht mehr."""
    b = _digital(books, "B", "2400", date(2026, 10, 5))
    entry = db.scalars(select(DepreciationEntry)).one()
    entry.amount = D("2399.99")
    db.commit()
    before = _state(books)
    with pytest.raises(TaxLedgerError, match="wäre nach der Umstellung 0,00 € statt bisher 0,01 €"):
        _preview(books, _item(b))
    assert _state(books) == before


def test_asset_without_bookings(books, db) -> None:
    b = _digital(books, "B", "2400", date(2026, 10, 5), booked=False)
    result = _convert(books, _item(b))["assets"][0]
    assert result["reversals"] == result["bookings"] == result["years"] == []
    _depreciate(books, b)
    _post(books)
    assert _rows(_check_register(books, 2026))["B"]["tax_book_value"] == 0
    assert current_book_value(session=db, asset=b) == D("2200.00")


def test_different_months_need_the_acquisition_date(books) -> None:
    asset = _asset(
        books, "M", "1200", date(2026, 3, 30), 12, in_service_date=date(2026, 4, 2), notes="Test"
    )
    _depreciate(books, asset)
    row = list_conversion_candidates(books.db, books.company.id)["assets"][0]
    assert row["needs_acquisition_date"]
    with pytest.raises(TaxLedgerError, match="verschiedenen Monaten"):
        _preview(books, _item(asset))
    with pytest.raises(TaxLedgerError, match="Er muss gleich bleiben"):
        _preview(books, _item(asset, acquisition_date="2026-03-30"))
    assert _preview(books, _item(asset, acquisition_date="2026-04-02"))["assets"]


def test_unsupported_assets_are_listed_with_obstacle(books, db) -> None:
    manual = _asset(books, "H", "500", date(2026, 2, 1), None, method="manuell")
    missing = _asset(books, "F", "6000", date(2026, 7, 15), 120)
    record_impairment(
        session=db, fixed_asset_id=missing.id, fiscal_year=2026, amount=D("100"),
        changed_by="pytest",
    )
    own = _asset(books, "E", "900", date(2026, 2, 1))
    _value(books, own, method="digital")
    rows = {row["asset_number"]: row for row in list_conversion_candidates(
        db, books.company.id)["assets"]}
    assert {key: row["state"] for key, row in rows.items()} == {
        "H": "blocked", "F": "blocked", "E": "separate_values",
    }
    assert "von Hand" in rows["H"]["obstacle"]
    assert "zuerst die Abschreibung 2026" in rows["F"]["obstacle"]
    assert rows["F"]["impairments"][0]["amount"] == D("100.00")
    with pytest.raises(TaxLedgerError, match="von Hand"):
        _preview(books, _item(manual))


def test_foreign_company_is_not_found(books) -> None:
    b = _digital(books, "B", "2400", date(2026, 10, 5))
    other = Books(books.db, name="Andere GmbH")
    with pytest.raises(TaxLedgerNotFound):
        convert_assets(books.db, other.company.id, [_item(b)], "pytest", preview=True)


# --- Kontenvorschlag ----------------------------------------------------------------------------


@pytest.mark.parametrize("chart", ["skr03", "skr04"])
def test_account_with_other_meaning_is_not_used(db, chart: str) -> None:
    books = _books(db, chart)
    code = "4851" if chart == "skr03" else "6241"
    books.account(code, "Abschreibung Mietereinbauten", "expense")
    a = _table(books)
    with pytest.raises(TaxLedgerError, match=f"{code} steht hier „Abschreibung Mietereinbauten“"):
        _preview(books, _item(a, 120, **CONFIRMED))
    result = _preview(books, _item(a, 120, special_account_code=code, **CONFIRMED))
    assert result["assets"][0]["tax"]["special_account_code"] == code


@pytest.mark.parametrize("chart", ["skr03", "skr04"])
@pytest.mark.parametrize(
    "name, fits",
    [
        ("Erträge aus Zuschreibungen des Sachanlagevermögens", True),
        ("Zuschreibung Sachanlagen", True),
        ("Mieterträge Lagerhalle", False),
        ("Zuschreibungen des Umlaufvermögens", False),
    ],
)
def test_write_up_account_must_mean_the_same(db, chart: str, name: str, fits: bool) -> None:
    books = _books(db, chart)
    code = "2710" if chart == "skr03" else "4910"
    books.account(code, name, "income")
    asset = _asset(books, "Z", "1200", date(2026, 1, 5), 120)
    _value(books, asset, method="linear", useful_life_months=120)
    _year(books, 2027)

    def change(year: int, kind: str, amount: str, **more):
        return set_tax_value_change(
            session=db, company_id=books.company.id, asset_id=asset.id,
            fiscal_year_id=_year(books, year).id, kind=kind, amount=amount, reason="Test",
            permanent_confirmed=True, create_accounts=True, changed_by="pytest", **more,
        )

    change(2026, "lower_value", "50")
    if fits:
        assert change(2027, "write_up", "40")["value_changes"][1]["account_code"] == code
        return
    with pytest.raises(TaxLedgerError, match=f"{code} steht hier „{name}“"):
        change(2027, "write_up", "40")
    db.rollback()
    changed = change(2027, "write_up", "40", account_code=code)
    assert changed["value_changes"][1]["account_code"] == code


# --- Schnittstellen -----------------------------------------------------------------------------


@pytest.fixture()
def world(tmp_path: Path) -> dict:
    app = _app(tmp_path, API_REQUIRE_AUTH=True)
    return {**_prepared(app), "app": app}


def _prepared(app) -> dict:
    """Notebook, digital abgeschrieben, im ersten Jahr des Steuerbuchs."""
    world = _world(app)
    with app.extensions["db_session_factory"]() as db:
        set_tax_ledger_year(
            session=db, company_id=world["company_id"], fiscal_year_id=world["fiscal_year_id"],
            enabled=True, changed_by="pytest",
        )
        accounts = {
            code: db.scalar(select(Account.id).where(
                Account.company_id == world["company_id"], Account.code == code))
            for code in ("0420", "4830")
        }
        world["asset_id"] = create_fixed_asset(
            session=db,
            payload=FixedAssetInput(
                company_id=world["company_id"], asset_number="B", name="Notebook",
                acquisition_date=date(2026, 10, 5), acquisition_cost=D("2400"), method="digital",
                asset_account_id=accounts["0420"], depreciation_account_id=accounts["4830"],
                notes=NOTE, changed_by="pytest",
            ),
        ).id
        post_depreciation(
            session=db, fixed_asset_id=world["asset_id"], fiscal_year=2026, changed_by="pytest"
        )
    return world


def test_api(world) -> None:
    client, base = world["app"].test_client(), "/api/v1/fixed-assets/conversion"
    scope = {"company_id": world["company_id"]}
    body = {**scope, "assets": [{
        "asset_id": world["asset_id"], "commercial_method": "linear",
        "commercial_useful_life_months": 36,
    }]}

    def call(path: str, payload: dict, user: str = "anna", status: int = 200) -> dict:
        response = client.post(f"{base}{path}", json=payload, headers=_headers(user))
        assert response.status_code == status, response.get_json()
        return response.get_json()

    listed = client.get(base, query_string=scope, headers=_headers("paul")).get_json()
    assert listed["assets"][0]["state"] == "ready"
    assert client.get(base, query_string=scope, headers=_headers("fritz")).status_code == 404
    assert client.get(base, headers=_headers("anna")).status_code == 400
    for path in ("/preview", ""):
        call(path, body, "paul", 403)
        call(path, body, "fritz", 404)
        call(path, {**body, "extra": 1}, status=400)
        call(path, {**scope, "assets": []}, status=422)
        call(path, {**scope, "assets": [{**body["assets"][0], "asset_id": 999}]}, status=404)
    call("/preview", {**body, "checksum": "x"}, status=400)
    call("", {**body, "create_accounts": "ja"}, status=400)
    preview = call("/preview", body)
    assert preview["totals"]["commercial_book_value"] == "2200.00"
    call("", body, status=422)
    call("", {**body, "checksum": "x"}, status=422)
    done = call("", {**body, "checksum": preview["checksum"]})
    assert done["changed"] and done["assets"][0]["tax"]["reason"] == NOTE
    assert not call("", {**body, "checksum": preview["checksum"]})["changed"]


def test_mcp(world) -> None:
    app = world["app"]
    with app.extensions["db_session_factory"]() as db:
        user = db.scalars(select(User).where(User.username == "anna")).one()
        api_user = {key: getattr(user, key) for key in ("id", "username", "role", "tenant_id")}
    server = MCPServer(http=InProcessApiClient(app, api_user=api_user, global_access=False))

    def call(tool: str, /, **arguments) -> dict:
        result = server.handle({
            "jsonrpc": "2.0", "id": 1, "method": "tools/call",
            "params": {
                "name": tool, "arguments": {"company_id": world["company_id"], **arguments},
            },
        })["result"]
        assert not result.get("isError"), result
        return json.loads(result["content"][0]["text"])

    assert call("list_fixed_asset_conversions")["assets"][0]["asset_notes"] == NOTE
    assets = [{
        "asset_id": world["asset_id"], "commercial_method": "linear",
        "commercial_useful_life_months": 36,
    }]
    preview = call("preview_fixed_asset_conversion", assets=assets)
    assert not preview["changed"]
    assert call("convert_fixed_assets", assets=assets, checksum=preview["checksum"])["changed"]
    for name, confirm in (
        ("list_fixed_asset_conversions", False),
        ("preview_fixed_asset_conversion", False),
        ("convert_fixed_assets", True),
    ):
        assert not chat_tool_blocked(name) and chat_tool_requires_confirmation(name) is confirm


def test_page_flow(tmp_path: Path) -> None:
    app = _app(tmp_path)
    world = _prepared(app)
    anna, paul, fritz = (_login(app, name) for name in ("anna", "paul", "fritz"))
    url, asset_id = "/anlagen/umstellung", world["asset_id"]
    query = f"?company_id={world['company_id']}"

    def post(client, **data):
        return client.post(url, data={
            "company_id": world["company_id"], "asset_id": [asset_id], **data,
        }, follow_redirects=True)

    assert "Auf zwei Bilanzen umstellen" in _page(anna.get(f"/anlagen{query}"))
    page = _page(anna.get(url + query))
    assert "B Notebook" in page and NOTE in page and "Vorschau rechnen" in page
    assert "Vorschau rechnen" not in _page(paul.get(url + query))
    assert "mindestens ein Anlagegut" in _page(post(anna, action="preview"))
    form = {
        f"selected-{asset_id}": "1", f"method-{asset_id}": "linear", f"life-{asset_id}": "",
        f"reason-{asset_id}": NOTE,
    }
    assert "schlägt keine vor" in _page(post(anna, action="preview", **form))
    form[f"life-{asset_id}"] = "36"
    page = _page(post(anna, action="preview", **form))
    assert "Vorschau, noch nichts gebucht" in page and "2.200,00" in page and "Storno von" in page
    # Die Eingabetaste löst den ersten Knopf aus; das darf nie die Umstellung sein.
    form_html = page.split('action="/anlagen/umstellung"')[1]
    assert form_html.index('value="preview" hidden') < form_html.index('value="convert"')
    checksum = page.split('name="checksum" value="')[1].split('"')[0]
    assert "seit der Vorschau geändert" in _page(
        post(anna, action="convert", checksum=checksum, **{**form, f"life-{asset_id}": "48"})
    )
    assert "erlaubt nur Lesezugriff" in _page(post(paul, action="convert", **form))
    assert post(fritz, action="convert", checksum=checksum, **form).status_code in (403, 404)
    with app.extensions["db_session_factory"]() as db:
        assert db.scalar(select(func.count(AssetTaxValuation.id))) == 0
    page = _page(post(anna, action="convert", checksum=checksum, **form))
    assert "Umgestellt: B" in page and "Schon getrennt" in page
    page = _page(post(anna, action="convert", checksum=checksum, **form))
    assert "nichts geändert" in page


def test_page_asks_for_a_new_depreciation_account(tmp_path: Path) -> None:
    app = _app(tmp_path)
    world = _prepared(app)
    asset_id, company_id = world["asset_id"], world["company_id"]
    with app.extensions["db_session_factory"]() as db:
        asset = db.get(FixedAsset, asset_id)
        asset.depreciation_account.is_active = False
        old = asset.depreciation_account.code
        db.add(Account(
            tenant_id=asset.tenant_id, company_id=company_id, code="4831",
            name="Abschreibungen neu", account_type="expense",
        ))
        db.commit()
    anna = _login(app, "anna")
    page = _page(anna.get(f"/anlagen/umstellung?company_id={company_id}"))
    assert "Neues Abschreibungskonto" in page and f"Abschreibungskonto {old}" in page

    def preview(code: str) -> str:
        return _page(anna.post("/anlagen/umstellung", data={
            "company_id": company_id, "asset_id": [asset_id], "action": "preview",
            f"selected-{asset_id}": "1", f"method-{asset_id}": "linear",
            f"life-{asset_id}": "36", f"reason-{asset_id}": NOTE, f"depreciation-{asset_id}": code,
        }, follow_redirects=True))

    assert "ist inaktiv" in preview("")
    page = preview("4831 Abschreibungen neu")
    assert "Vorschau, noch nichts gebucht" in page
    assert "Abschreibungskonto: 4831 Abschreibungen neu (bisher" in page
