"""Schnellauswahl des Auswertungszeitraums auf der Seite „Berichte“."""

from __future__ import annotations

import re
from datetime import date
from pathlib import Path
from types import SimpleNamespace

import pytest

from app import create_app
from app.services import report_periods as module
from app.services.report_periods import report_periods
from tests.test_tax_ledger import _login, _world


def _periods(monkeypatch, today: date, *, start_month: int = 1, years=()) -> dict:
    def stored_year(_session, _company_id, dt):
        return next((year for year in years if year.start_date <= dt <= year.end_date), None)

    monkeypatch.setattr(module, "fiscal_year_for_date", stored_year)
    company = SimpleNamespace(id=1, fiscal_year_start_month=start_month)
    return {
        item.key: (item.date_from.isoformat(), item.date_to.isoformat())
        for item in report_periods(session=None, company=company, today=today)
    }


def test_new_year_looks_back_into_the_old_year(monkeypatch) -> None:
    assert _periods(monkeypatch, date(2027, 1, 1)) == {
        "last_month": ("2026-12-01", "2026-12-31"),
        "last_quarter": ("2026-10-01", "2026-12-31"),
        "last_year": ("2026-01-01", "2026-12-31"),
        "ytd": ("2027-01-01", "2027-01-01"),
    }


@pytest.mark.parametrize(
    ("today", "month", "quarter"),
    [
        (date(2028, 3, 31), ("2028-02-01", "2028-02-29"), ("2027-10-01", "2027-12-31")),
        (date(2027, 4, 1), ("2027-03-01", "2027-03-31"), ("2027-01-01", "2027-03-31")),
        (date(2027, 12, 31), ("2027-11-01", "2027-11-30"), ("2027-07-01", "2027-09-30")),
    ],
)
def test_last_finished_month_and_quarter(monkeypatch, today, month, quarter) -> None:
    periods = _periods(monkeypatch, today)
    assert periods["last_month"] == month
    assert periods["last_quarter"] == quarter


def test_year_follows_the_fiscal_year(monkeypatch) -> None:
    periods = _periods(monkeypatch, date(2027, 5, 15), start_month=7)
    assert periods["last_year"] == ("2025-07-01", "2026-06-30")
    assert periods["ytd"] == ("2026-07-01", "2027-05-15")


def test_stored_short_fiscal_year_wins(monkeypatch) -> None:
    short = SimpleNamespace(start_date=date(2026, 9, 1), end_date=date(2026, 12, 31))
    periods = _periods(monkeypatch, date(2027, 2, 10), years=[short])
    assert periods["last_year"] == ("2026-09-01", "2026-12-31")


def test_reports_page_applies_the_selection(tmp_path: Path) -> None:
    app = create_app(
        {"TESTING": True, "DATABASE_URL": f"sqlite+pysqlite:///{tmp_path / 'zeitraum.db'}"}
    )
    world = _world(app)
    client = _login(app, "anna")
    scope = {"company_id": world["company_id"], "tab": "guv"}

    def page(**args) -> str:
        response = client.get("/berichte", query_string={**scope, **args})
        assert response.status_code == 200
        return re.sub(r"\s+", " ", response.get_data(as_text=True))

    plain = page()
    for label in ("Letzter Monat", "Letztes Quartal", "Letztes Jahr", "YTD"):
        assert f">{label}</button>" in plain
    assert 'aria-pressed="true"' not in plain
    # Die Eingabetaste löst den ersten Absendeknopf aus: Das muss „Anzeigen“ bleiben.
    assert plain.index(">Anzeigen</button>") < plain.index('name="zeitraum"')

    # Die alten Werte der Datumsfelder kommen mit, die Schnellauswahl geht vor.
    last_year = date.today().year - 1
    chosen = page(
        zeitraum="last_year",
        date_from="2020-01-01",
        date_to="2020-01-31",
        include_closing_entries="1",
    )
    assert f'name="date_from" type="date" value="{last_year}-01-01"' in chosen
    assert f'name="date_to" type="date" value="{last_year}-12-31"' in chosen
    assert re.search(r'value="last_year"[^>]*class="active" aria-pressed="true"', chosen)
    assert re.search(r'name="include_closing_entries" type="checkbox" value="1" checked', chosen)
    assert 'name="tab" value="guv"' in chosen

    unknown = page(zeitraum="quatsch", date_from="2020-01-01")
    assert 'name="date_from" type="date" value="2020-01-01"' in unknown
