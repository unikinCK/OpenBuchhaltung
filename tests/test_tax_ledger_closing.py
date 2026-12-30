"""Steuerbuch festschreiben, wieder öffnen, stornieren; Freigabe der Steuermeldungen (ADR-016)."""

from __future__ import annotations

import re
from datetime import date
from decimal import Decimal
from pathlib import Path

import pytest
from sqlalchemy import select, text
from sqlalchemy.exc import DBAPIError

from app.services.asset_tax import delete_tax_valuation
from app.services.audit_log import verify_audit_log_integrity
from app.services.compliance_integrity import verify_compliance_integrity
from app.services.document_signatures import signature_block_reason
from app.services.documents import DocumentReplaceError, replace_document_version
from app.services.fixed_assets import FixedAssetError, dispose_fixed_asset, update_fixed_asset
from app.services.periods import close_fiscal_year
from app.services.tax_ledger import (
    TaxLedgerError,
    TaxLedgerNotFound,
    delete_tax_adjustment,
    reverse_tax_adjustment,
    tax_reconciliation,
    update_tax_adjustment,
)
from app.services.tax_ledger_closing import (
    close_tax_ledger_year,
    closing_status,
    ledger_drift,
    reopen_tax_ledger_year,
)
from app.services.tax_ledger_seal import release_problem
from domain.models import AuditLog, Document, TaxAdjustment, TaxLedgerClosing
from tests.ebilanz_cases import Books
from tests.test_asset_tax import DIGITAL, _asset, _depreciate, _post, _value
from tests.test_tax_ledger import _app, _credit, _debit, _record, _switch, _year

D = Decimal


@pytest.fixture()
def app(tmp_path: Path):
    return _app(tmp_path, DOCUMENT_UPLOAD_DIR=str(tmp_path / "belege"))


@pytest.fixture()
def db(app):
    with app.extensions["db_session_factory"]() as session:
        yield session


def _loss(books: Books, year: int, amount: str = "3000") -> TaxAdjustment:
    books.book(date(year, 12, 30), ("rent", amount), ("loss_accrual", f"-{amount}"))
    return _record(
        books, year,
        lines=[_debit(books, "loss_accrual", amount), _credit(books, "rent", amount)],
    )


def _finish(books: Books, year: int) -> None:
    books.db.commit()
    close_fiscal_year(
        session=books.db, fiscal_year_id=_year(books, year).id, changed_by="pytest"
    )


def _status(books: Books, year: int = 2026) -> dict:
    return closing_status(books.db, books.company.id, _year(books, year).id)


def _close(books: Books, year: int = 2026, **changes) -> dict:
    values = {"confirmed": True, "checksum": _status(books, year)["checksum"], **changes}
    return close_tax_ledger_year(
        session=books.db, company_id=books.company.id, fiscal_year_id=_year(books, year).id,
        changed_by="anna", upload_dir=books.uploads, **values,
    )


def _reopen(books: Books, year: int = 2026, **changes) -> dict:
    values = {
        "confirmed": True,
        "reason": "Rechnung nachgereicht",
        "checksum": _status(books, year)["checksum"],
        **changes,
    }
    return reopen_tax_ledger_year(
        session=books.db, company_id=books.company.id, fiscal_year_id=_year(books, year).id,
        changed_by="anna", **values,
    )


@pytest.fixture()
def books(db, tmp_path: Path) -> Books:
    """Ein abgeschlossenes Jahr mit einem Satz von Hand und einem aus steuerlichen Werten."""
    books = Books(db, chart="skr03", year=2026)
    books.uploads = tmp_path / "belege"
    books.open_with_capital()
    _switch(books, 2026)
    books.loss = _loss(books, 2026)
    books.laptop = _asset(books, "Notebook", "2400", date(2026, 10, 5))
    _value(books, books.laptop, **DIGITAL)
    _depreciate(books, books.laptop, 2026)
    books.desk = _asset(books, "Tisch", "900", date(2026, 12, 1))
    _depreciate(books, books.desk, 2026)
    _post(books, 2026)
    _finish(books, 2026)
    return books


def _codes(books: Books) -> set[tuple[str, str]]:
    books.db.expire_all()
    result = verify_compliance_integrity(session=books.db, company_id=books.company.id)
    return {(item.area, item.code) for item in result.issues}


def _tamper(books: Books, statement: str, *triggers: str) -> None:
    """Ändert die Datenbank am Programm und an den Sperren vorbei."""
    for name in triggers:
        table = re.sub(r"^obk_|(_finalized)?_no_\w+$", "", name)
        target = f" ON {table}" if books.db.get_bind().dialect.name == "postgresql" else ""
        books.db.execute(text(f"DROP TRIGGER {name}{target}"))
    books.db.execute(text(statement))
    books.db.commit()


def test_closing_seals_records_and_stores_reports(books: Books) -> None:
    before = tax_reconciliation(books.db, books.company.id, _year(books, 2026).id)
    status = _status(books)
    assert (status["can_close"], status["obstacles"], status["is_closed"]) == (True, [], False)
    closed = _close(books)
    assert closed["is_closed"] and closed["can_reopen"] and not closed["can_close"]
    closing = books.db.scalars(select(TaxLedgerClosing)).one()
    items = books.db.scalars(select(TaxAdjustment)).all()
    assert len(items) == 2 and all(item.content_hash and item.sealed_by == "anna" for item in items)
    # Der gebildete Satz nennt sein Anlagegut jetzt selbst.
    assert {item.asset_link.fixed_asset_id for item in items if item.asset_link} == {
        books.laptop.id
    }
    assert [row["id"] for row in closing.content["records"]] == [item.id for item in items]
    assert closing.content["result"] == status["result"] == closed["result"]

    after = tax_reconciliation(books.db, books.company.id, _year(books, 2026).id)
    assert after["balance_sheet"] == before["balance_sheet"]
    assert before["closing"] is None and after["closing"]["closed_by"] == "anna"

    documents = books.db.scalars(select(Document)).all()
    assert [item.file_name for item in documents] == [
        "ueberleitungsrechnung-2026-v1.pdf",
        "steuerbilanz-2026-v1.pdf",
        "verzeichnis-anlagegueter-2026-v1.pdf",
    ]
    assert all(Path(item.storage_key).read_bytes().startswith(b"%PDF") for item in documents)
    with pytest.raises(DocumentReplaceError, match="festgeschriebenen Steuerbuch"):
        replace_document_version(
            session=books.db, previous=documents[0], content=b"%PDF-1.4 neu",
            file_name="neu.pdf", mime_type="application/pdf", capture_source="web",
            changed_by="anna", upload_dir=books.uploads,
        )
    books.db.rollback()
    assert _codes(books) == set()
    assert verify_audit_log_integrity(session=books.db, tenant_id=books.company.tenant_id).valid
    assert books.db.scalar(
        select(AuditLog.action).where(AuditLog.entity_type == "tax_ledger_closing")
    ) == "closed"


def test_closing_needs_everything_in_order(db, tmp_path: Path) -> None:
    books = Books(db, chart="skr04", year=2026)
    books.uploads = tmp_path / "belege"
    books.open_with_capital()
    scope = {"checksum": "x"}
    with pytest.raises(TaxLedgerError, match="kein Steuerbuch eingeschaltet"):
        _close(books, **scope)
    _switch(books, 2026)
    item = _loss(books, 2026)
    laptop = _asset(books, "Notebook", "2400", date(2026, 10, 5))
    _value(books, laptop, **DIGITAL)
    _depreciate(books, laptop, 2026)
    # Offenes Wirtschaftsjahr und fehlende steuerliche AfA.
    status = _status(books)
    assert not status["can_close"] and status["checksum"] is None
    assert len(status["obstacles"]) == 2
    _finish(books, 2026)
    with pytest.raises(TaxLedgerError, match="Notebook"):
        _close(books, **scope)
    # Die steuerliche AfA lässt sich auch nach dem Jahresabschluss noch nachholen.
    _post(books, 2026)

    with pytest.raises(TaxLedgerError, match="ausdrücklich bestätigen"):
        _close(books, confirmed=False)
    with pytest.raises(TaxLedgerError, match="ausdrücklich bestätigen"):
        _close(books, confirmed="ja")
    with pytest.raises(TaxLedgerError, match="Prüfsumme fehlt"):
        _close(books, checksum=None)
    seen = _status(books)["checksum"]
    update_tax_adjustment(
        session=db, company_id=books.company.id, adjustment_id=item.id, changed_by="paul",
        values={"reason": "Andere Begründung"},
    )
    with pytest.raises(TaxLedgerError, match="hat sich seit der Anzeige geändert"):
        _close(books, checksum=seen)
    db.rollback()

    _loss(books, 2027, "500")
    _finish(books, 2027)
    assert "noch offen: 2026" in " ".join(_status(books, 2027)["obstacles"])
    assert db.scalars(select(TaxLedgerClosing)).all() == []
    assert not list((tmp_path / "belege").rglob("*.pdf"))
    _close(books, 2026)
    _close(books, 2027)
    assert _codes(books) == set()


def test_sealed_year_rejects_every_change(books: Books) -> None:
    _close(books)
    db, scope = books.db, {"company_id": books.company.id, "changed_by": "paul"}
    closed = "Das Steuerbuch 2026 ist festgeschrieben"
    attempts = (
        lambda: _record(
            books, 2026,
            lines=[_debit(books, "loss_accrual", "10"), _credit(books, "rent", "10")],
        ),
        lambda: update_tax_adjustment(
            session=db, adjustment_id=books.loss.id, values={"reason": "x"}, **scope
        ),
        lambda: delete_tax_adjustment(session=db, adjustment_id=books.loss.id, **scope),
        lambda: reverse_tax_adjustment(
            session=db, adjustment_id=books.loss.id, reason="falsch", **scope
        ),
        lambda: _switch(books, 2026, enabled=False),
        lambda: _post(books, 2026),
        lambda: _close(books, checksum="x"),
    )
    for attempt in attempts:
        with pytest.raises(TaxLedgerError, match=closed.replace("Das Steuerbuch 2026 ist", "")):
            attempt()
        db.rollback()
    for attempt in (
        lambda: _value(books, books.laptop, method="linear", useful_life_months=24),
        # Ein Gut aus dem festgeschriebenen Jahr bekommt nachträglich keine eigenen Werte mehr.
        lambda: _value(books, books.desk, **DIGITAL),
        lambda: delete_tax_valuation(session=db, asset_id=books.laptop.id, **scope),
    ):
        with pytest.raises(TaxLedgerError, match="festgeschriebene Steuerbuch 2026"):
            attempt()
        db.rollback()
    assert _codes(books) == set()


SEALED = {
    "amount": (
        "UPDATE tax_adjustment_line SET debit_amount = debit_amount + 1 WHERE debit_amount > 0",
        "obk_tax_adjustment_line_no_update",
    ),
    "reason": (
        "UPDATE tax_adjustment SET reason = 'anders'", "obk_tax_adjustment_no_update"
    ),
    "asset": (
        "UPDATE tax_adjustment_asset SET fixed_asset_id = NULL",
        "obk_tax_adjustment_asset_no_update",
    ),
    "line_removed": (
        "DELETE FROM tax_adjustment_line WHERE line_number = 1",
        "obk_tax_adjustment_line_no_delete",
    ),
    "result": (
        "UPDATE tax_ledger_closing SET content = '{}'",
        "obk_tax_ledger_closing_no_update",
    ),
    "closing_removed": (
        "DELETE FROM tax_ledger_closing", "obk_tax_ledger_closing_no_delete"
    ),
}


@pytest.mark.parametrize("case", list(SEALED))
def test_database_protects_the_seal(books: Books, case: str) -> None:
    """Die Datenbank lehnt die Änderung ab; ohne ihre Sperre fällt sie bei der Prüfung auf."""
    _close(books)
    statement, trigger = SEALED[case]
    with pytest.raises(DBAPIError, match="immutable"):
        books.db.execute(text(statement))
    books.db.rollback()
    assert _codes(books) == set()
    _tamper(books, statement, trigger)
    found = _codes(books)
    if case == "result":
        assert ("tax_ledger_closing", "closing_hash_mismatch") in found
    elif case == "closing_removed":
        assert ("tax_adjustment", "seal_without_closing") in found
    else:
        assert ("tax_adjustment", "content_hash_mismatch") in found


def test_added_and_missing_records_are_found(books: Books) -> None:
    _close(books)
    _tamper(
        books,
        "INSERT INTO tax_adjustment (tenant_id, company_id, fiscal_year_id, kind, description, "
        "legal_basis, reason, created_at, created_by, updated_at, updated_by) SELECT tenant_id, "
        "company_id, fiscal_year_id, 'other', 'Untergeschoben', 'x', 'x', created_at, 'x', "
        f"updated_at, 'x' FROM tax_adjustment WHERE id = {books.loss.id}",
    )
    assert ("tax_ledger_closing", "record_added") in _codes(books)
    _tamper(
        books, f"DELETE FROM tax_adjustment WHERE id = {books.loss.id}",
        "obk_tax_adjustment_no_delete", "obk_tax_adjustment_line_no_delete",
        "obk_tax_adjustment_asset_no_delete",
    )
    found = _codes(books)
    assert {("tax_ledger_closing", code) for code in ("record_missing", "ledger_changed")} <= found


def test_changed_movements_and_books_are_found(books: Books) -> None:
    _close(books)
    _tamper(books, "UPDATE asset_tax_movement SET amount = amount - 1")
    assert ("tax_ledger_closing", "movements_changed") in _codes(books)
    _tamper(books, "UPDATE asset_tax_movement SET amount = amount + 1")
    assert _codes(books) == set()
    # Am Hauptbuch vorbei gebucht: Das versiegelte Ergebnis passt nicht mehr.
    _tamper(
        books, "UPDATE journal_entry_line SET debit_amount = debit_amount + 5 WHERE id = "
        "(SELECT max(id) FROM journal_entry_line WHERE debit_amount > 0 AND account_id = "
        f"{books.accounts['rent'].id})",
        "obk_journal_entry_line_finalized_no_update",
    )
    assert ("tax_ledger_closing", "ledger_changed") in _codes(books)


def test_reopening_allows_reversal_and_new_records_only(books: Books) -> None:
    _close(books)
    db, scope = books.db, {"company_id": books.company.id, "changed_by": "paul"}
    before = tax_reconciliation(db, books.company.id, _year(books, 2026).id)
    with pytest.raises(TaxLedgerError, match="ausdrücklich bestätigen"):
        _reopen(books, confirmed=False)
    db.rollback()
    with pytest.raises(TaxLedgerError, match="Prüfsumme fehlt"):
        _reopen(books, checksum=None)
    db.rollback()
    with pytest.raises(TaxLedgerError, match="Grund"):
        _reopen(books, reason=" ")
    db.rollback()
    opened = _reopen(books)
    assert not opened["is_closed"] and opened["can_close"]
    with pytest.raises(TaxLedgerNotFound, match="nicht festgeschrieben"):
        _reopen(books)
    db.rollback()

    # Festgeschriebene Sätze bleiben, wie sie sind.
    for attempt in (
        lambda: update_tax_adjustment(
            session=db, adjustment_id=books.loss.id, values={"reason": "x"}, **scope
        ),
        lambda: delete_tax_adjustment(session=db, adjustment_id=books.loss.id, **scope),
    ):
        with pytest.raises(TaxLedgerError, match="unveränderlich"):
            attempt()
        db.rollback()
    with pytest.raises(TaxLedgerError, match="Begründung"):
        reverse_tax_adjustment(session=db, adjustment_id=books.loss.id, **scope)
    db.rollback()
    reversal = reverse_tax_adjustment(
        session=db, adjustment_id=books.loss.id, reason="Zu hoch", **scope
    )
    for item_id, message in ((books.loss.id, "schon storniert"), (reversal.id, "noch nicht")):
        with pytest.raises(TaxLedgerError, match=message):
            reverse_tax_adjustment(session=db, adjustment_id=item_id, reason="x", **scope)
        db.rollback()
    with pytest.raises(TaxLedgerError, match="nur löschen"):
        update_tax_adjustment(
            session=db, adjustment_id=reversal.id, values={"reason": "x"}, **scope
        )
    db.rollback()
    # Ein versehentlicher Storno lässt sich bis zum nächsten Festschreiben zurücknehmen.
    delete_tax_adjustment(session=db, adjustment_id=reversal.id, **scope)
    db.expire_all()
    assert (
        tax_reconciliation(db, books.company.id, _year(books, 2026).id)["balance_sheet"]
        == before["balance_sheet"]
    )
    reversal = reverse_tax_adjustment(
        session=db, adjustment_id=books.loss.id, reason="Zu hoch", **scope
    )
    new = _record(
        books, 2026,
        lines=[_debit(books, "loss_accrual", "2000"), _credit(books, "rent", "2000")],
    )
    assert _codes(books) == set()
    after = tax_reconciliation(db, books.company.id, _year(books, 2026).id)
    assert after["result"]["difference"] == before["result"]["difference"] - 1000

    closed = _close(books)
    assert [item["version"] for item in closed["closings"]] == [2, 1]
    assert closed["closings"][1]["reopen_reason"] == "Rechnung nachgereicht"
    assert closed["closings"][0]["records"] == 4
    assert reversal.content_hash and new.content_hash
    with pytest.raises(DBAPIError, match="immutable"):
        db.execute(text("UPDATE tax_ledger_closing SET reopen_reason = 'x' WHERE version = 1"))
    db.rollback()
    assert _codes(books) == set()
    _reopen(books)
    with pytest.raises(TaxLedgerError, match="Storno lässt sich nicht stornieren"):
        reverse_tax_adjustment(session=db, adjustment_id=reversal.id, reason="x", **scope)
    db.rollback()


def test_years_reopen_in_reverse_order(books: Books) -> None:
    _close(books)
    _depreciate(books, books.laptop, 2027)
    _post(books, 2027)
    _finish(books, 2027)
    _close(books, 2027)
    with pytest.raises(TaxLedgerError, match="zuerst die späteren Jahre wieder öffnen: 2027"):
        _reopen(books, 2026)
    books.db.rollback()
    _reopen(books, 2027)
    _reopen(books, 2026)
    assert _codes(books) == set()


@pytest.mark.parametrize("keep", [True, False])
def test_asset_values_change_by_reversal_after_reopening(books: Books, keep: bool) -> None:
    """Geänderte steuerliche Werte lassen den versiegelten Satz stehen und heben ihn auf."""
    _close(books)
    _reopen(books)
    db, year = books.db, _year(books, 2026)
    sealed = db.scalar(select(TaxAdjustment).where(TaxAdjustment.kind == "fixed_assets"))
    content = sealed.content_hash
    if keep:
        _value(books, books.laptop, method="linear", useful_life_months=24,
               reason="Nutzungsdauer geprüft")
        _post(books, 2026)
    else:
        delete_tax_valuation(
            session=db, company_id=books.company.id, asset_id=books.laptop.id, changed_by="paul"
        )
    db.expire_all()
    items = db.scalars(select(TaxAdjustment).where(TaxAdjustment.kind == "fixed_assets")).all()
    assert len(items) == (3 if keep else 2)
    assert sealed.content_hash == content and sealed.reversed_by.reversal_of_id == sealed.id
    assert bool(items[-1].asset_movements) is keep
    assert _codes(books) == set()
    report = tax_reconciliation(db, books.company.id, year.id)
    if keep:
        row = next(item for item in report["topics"] if item["kind"] == "fixed_assets")
        # 2.400 € auf 24 Monate, Oktober bis Dezember; handelsrechtlich 36 Monate.
        assert row["closing"] == D("-100.00")
    _close(books)
    assert _codes(books) == set()


def test_later_years_go_on_after_closing(books: Books) -> None:
    """Der Abgang im Folgejahr ändert das festgeschriebene Jahr nicht."""
    _close(books)
    _depreciate(books, books.laptop, 2027)
    _post(books, 2027)
    dispose_fixed_asset(
        session=books.db, fixed_asset_id=books.laptop.id, disposal_date=date(2027, 12, 31),
        changed_by="pytest",
    )
    tool = _asset(books, "Werkzeug", "1200", date(2027, 3, 1))
    _value(books, tool, **DIGITAL)
    _depreciate(books, tool, 2027)
    _post(books, 2027)
    assert _codes(books) == set()


def test_pool_asset_can_leave_after_closing(db, tmp_path: Path) -> None:
    """Ohne eigene steuerliche Werte festgeschrieben: Der Abgang bleibt danach möglich."""
    books = Books(db, year=2026)
    books.uploads = tmp_path / "belege"
    books.open_with_capital()
    _switch(books, 2026)
    pool = _asset(books, "P", "900", date(2026, 3, 1), None, method="sammelposten")
    late = _asset(books, "L", "3600", date(2026, 1, 1))
    for asset in (pool, late):
        _depreciate(books, asset, 2026)
    _finish(books, 2026)
    before = _close(books)["result"]
    with pytest.raises(FixedAssetError, match="Sammelposten erfassen"):
        dispose_fixed_asset(
            session=db, fixed_asset_id=pool.id, disposal_date=date(2027, 6, 30),
            changed_by="pytest",
        )
    _value(books, pool, method="sammelposten", independently_usable=True)
    # Andere Werte für das festgeschriebene Jahr gehen nicht, gleiche schon.
    with pytest.raises(TaxLedgerError, match="festgeschriebene Steuerbuch 2026"):
        _value(books, late, **DIGITAL)
    db.rollback()
    _value(books, late, method="linear", useful_life_months=36)
    dispose_fixed_asset(
        session=db, fixed_asset_id=pool.id, disposal_date=date(2027, 6, 30), changed_by="pytest"
    )
    _depreciate(books, late, 2027)
    _post(books, 2027)
    assert _codes(books) == set()
    assert _status(books)["result"] == before
    sealed = db.scalars(select(TaxLedgerClosing)).one()
    assert not ledger_drift(db, sealed)
    assert release_problem(db, sealed.fiscal_year_id, sealed.content["fingerprint"]) is None
    assert all(
        "nicht gemindert" in problem
        for problem in tax_reconciliation(db, books.company.id, _year(books, 2027).id)["problems"]
    )


def test_master_data_of_a_sealed_year_stay(db, tmp_path: Path) -> None:
    """Handelsrechtlich beginnt die Abschreibung erst 2027, steuerlich ist 2026 festgeschrieben."""
    books = Books(db, year=2026)
    books.uploads = tmp_path / "belege"
    books.open_with_capital()
    _switch(books, 2026)
    asset = _asset(
        books, "N", "2400", date(2026, 12, 20), in_service_date=date(2027, 1, 5)
    )
    _value(books, asset, acquisition_date=date(2026, 12, 28), **DIGITAL)
    _post(books, 2026)
    _finish(books, 2026)
    _close(books)
    for changes in ({"acquisition_cost": D("2300")}, {"in_service_date": date(2026, 12, 22)}):
        with pytest.raises(FixedAssetError, match="festgeschriebene Steuerbuch 2026"):
            update_fixed_asset(
                session=db, fixed_asset_id=asset.id, changed_by="pytest", **changes
            )
    update_fixed_asset(
        session=db, fixed_asset_id=asset.id, changed_by="pytest", useful_life_months=48,
        name="Notebook",
    )
    assert _codes(books) == set()


def test_reports_of_the_closing_are_not_signed(books: Books) -> None:
    _close(books)
    documents = books.db.scalars(select(Document)).all()
    assert len(documents) == 3
    assert all("unveränderlich" in signature_block_reason(item) for item in documents)


def test_sealed_ledger_is_not_switched_off(books: Books) -> None:
    _close(books)
    _reopen(books)
    with pytest.raises(TaxLedgerError, match="ab einem späteren Jahr"):
        _switch(books, 2026, enabled=False)
