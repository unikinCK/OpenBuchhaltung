"""Schnellauswahl des Auswertungszeitraums: letzter Monat, letztes Quartal, letztes Jahr, YTD."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date, timedelta

from sqlalchemy.orm import Session

from app.services.journal_entries import fiscal_year_bounds
from app.services.reports import fiscal_year_for_date
from domain.models import Company


@dataclass(frozen=True)
class ReportPeriod:
    key: str
    label: str
    description: str
    date_from: date
    date_to: date


def _year_bounds(session: Session, company: Company, dt: date) -> tuple[date, date]:
    """Wirtschaftsjahr, das ``dt`` enthält: das angelegte (auch Rumpfjahr), sonst das reguläre."""
    fiscal_year = fiscal_year_for_date(session, company.id, dt)
    if fiscal_year is not None:
        return fiscal_year.start_date, fiscal_year.end_date
    start_date, end_date, _ = fiscal_year_bounds(company.fiscal_year_start_month, dt)
    return start_date, end_date


def report_periods(*, session: Session, company: Company, today: date) -> list[ReportPeriod]:
    """Zeiträume der Schnellauswahl, bezogen auf ``today``.

    Monat und Quartal sind die letzten abgeschlossenen Kalenderzeiträume, Jahr und
    YTD richten sich nach dem Wirtschaftsjahr der Gesellschaft.
    """
    month_end = today.replace(day=1) - timedelta(days=1)
    quarter_start_month = 3 * ((today.month - 1) // 3) + 1
    quarter_end = date(today.year, quarter_start_month, 1) - timedelta(days=1)
    year_start, _ = _year_bounds(session, company, today)
    last_year_start, last_year_end = _year_bounds(session, company, year_start - timedelta(days=1))
    return [
        ReportPeriod(
            "last_month",
            "Letzter Monat",
            "Letzter abgeschlossener Monat",
            month_end.replace(day=1),
            month_end,
        ),
        ReportPeriod(
            "last_quarter",
            "Letztes Quartal",
            "Letztes abgeschlossenes Quartal",
            date(quarter_end.year, quarter_end.month - 2, 1),
            quarter_end,
        ),
        ReportPeriod(
            "last_year",
            "Letztes Jahr",
            "Letztes Wirtschaftsjahr",
            last_year_start,
            last_year_end,
        ),
        ReportPeriod("ytd", "YTD", "Laufendes Wirtschaftsjahr bis heute", year_start, today),
    ]
