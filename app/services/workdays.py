"""Werktage in Deutschland für Steuer- und Beitragsfristen.

Berücksichtigt sind Wochenenden und die bundesweiten gesetzlichen Feiertage. Feiertage einzelner
Länder (etwa Fronleichnam, 31. Oktober, 1. November) fehlen: Eine Frist ist dort höchstens einen
Tag später, nie früher.
"""

from __future__ import annotations

from datetime import date, timedelta
from functools import lru_cache


def easter_sunday(year: int) -> date:
    """Ostersonntag nach dem gregorianischen Kalender (Algorithmus von Meeus/Jones/Butcher)."""
    a, b, c = year % 19, year // 100, year % 100
    d, e = divmod(b, 4)
    g = (8 * b + 13) // 25
    h = (19 * a + b - d - g + 15) % 30
    i, k = divmod(c, 4)
    m = (32 + 2 * e + 2 * i - h - k) % 7
    n = (a + 11 * h + 22 * m) // 451
    month, day = divmod(h + m - 7 * n + 114, 31)
    return date(year, month, day + 1)


@lru_cache(maxsize=64)
def national_holidays(year: int) -> frozenset[date]:
    easter = easter_sunday(year)
    return frozenset(
        {
            date(year, 1, 1),
            easter - timedelta(days=2),  # Karfreitag
            easter + timedelta(days=1),  # Ostermontag
            date(year, 5, 1),
            easter + timedelta(days=39),  # Christi Himmelfahrt
            easter + timedelta(days=50),  # Pfingstmontag
            date(year, 10, 3),
            date(year, 12, 25),
            date(year, 12, 26),
        }
    )


def is_working_day(day: date) -> bool:
    return day.weekday() < 5 and day not in national_holidays(day.year)


def next_working_day(day: date) -> date:
    """Der Tag selbst oder der nächste Werktag (§ 108 Abs. 3 AO)."""
    while not is_working_day(day):
        day += timedelta(days=1)
    return day


def month_end(day: date) -> date:
    return (day.replace(day=28) + timedelta(days=4)).replace(day=1) - timedelta(days=1)


def add_months(day: date, months: int) -> date:
    """Gleicher Tag ``months`` Monate später, höchstens der letzte des Monats."""
    index = day.year * 12 + day.month - 1 + months
    first = date(index // 12, index % 12 + 1, 1)
    return min(first + timedelta(days=day.day - 1), month_end(first))


def social_security_due_date(day: date) -> date:
    """Drittletzter Bankarbeitstag des Monats (§ 23 Abs. 1 SGB IV).

    Der 24. und der 31. Dezember sind keine Bankarbeitstage.
    """
    current, remaining = month_end(day), 3
    while True:
        bank_day = is_working_day(current) and (current.month, current.day) not in {
            (12, 24),
            (12, 31),
        }
        remaining -= bank_day
        if not remaining:
            return current
        current -= timedelta(days=1)
