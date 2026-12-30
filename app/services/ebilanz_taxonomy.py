"""Positionen der E-Bilanz-Taxonomie und die eigene Zuordnung der Kontenrahmen.

Die Taxonomie des XBRL Deutschland e. V. liegt nicht im Repo. ``data/ebilanz/positionen.csv``
enthält nur, was der Datensatz braucht: Positionsnamen, Summenbezug und Pflichtkennzeichen, dazu
eigene Bezeichnungen. ``data/ebilanz/kontenzuordnung.csv`` ordnet Nummernbereiche des SKR03 und
SKR04 je Saldoseite einer Position zu oder nennt den Grund, warum ein Konto nicht zugeordnet wird.
"""

from __future__ import annotations

import csv
import re
from bisect import bisect_right
from collections.abc import Iterator
from dataclasses import dataclass
from datetime import date
from functools import lru_cache
from pathlib import Path

_DATA_DIR = Path(__file__).resolve().parents[2] / "data" / "ebilanz"
_ACCOUNT_CODE_RE = re.compile(r"^[0-9]{4}$")

CHARTS = {"skr03": "SKR03", "skr04": "SKR04"}

ASSETS = "bs.ass"
LIABILITIES = "bs.eqLiab"
EQUITY = "bs.eqLiab.equity"
# Steuerlicher Ausgleichsposten: Unterschiede zur Handelsbilanz aus Vorjahren und laufendem Jahr.
BALANCING_ITEM = f"{EQUITY}.netIncome.taxBalanceGenerally"
BALANCING_PREVIOUS = f"{BALANCING_ITEM}.finalPrev"
BALANCING_CURRENT = f"{BALANCING_ITEM}.transferDiffTaxAccounts"
FIXED_ASSETS = "bs.ass.fixAss"
NET_INCOME = "is.netIncome"
APPROPRIATION = "incomeUse.gainLoss"
CAPITAL_COMPARISON = "BVV.profitLoss"
SPECIAL_DEPRECIATION = "is.netIncome.regular.operatingTC.deprAmort.fixAss.specific.impairment"
COST_REDUCTION_7G = "is.netIncome.regular.operatingTC.otherCost.deductValueEStG7g_2"

# Warum ein Konto nicht zugeordnet wird; der Schlüssel steht in ``kontenzuordnung.csv``.
UNSUPPORTED_REASONS = {
    "intan": (
        "Selbst geschaffene immaterielle Werte dürfen in der Steuerbilanz nicht stehen "
        "(§ 5 Abs. 2 EStG). Bitte im Steuerbuch ausbuchen (Steuern & Berichte → "
        "„Steuerbilanz“, Sachverhalt „Selbst geschaffene immaterielle Werte“)."
    ),
    "latent": (
        "Latente Steuern gehören nicht in die Steuerbilanz. Bitte im Steuerbuch ausbuchen "
        "(Steuern & Berichte → „Steuerbilanz“, Sachverhalt „Latente Steuern“)."
    ),
    "drohverlust": (
        "Rückstellungen für drohende Verluste sind steuerlich nicht zulässig "
        "(§ 5 Abs. 4a EStG). Bitte im Steuerbuch ausbuchen (Steuern & Berichte → "
        "„Steuerbilanz“, Sachverhalt „Rückstellung für drohende Verluste“)."
    ),
    "privat": "Das Konto gilt für Einzelunternehmen und Personengesellschaften.",
    "geno": "Das Konto gilt für Genossenschaften.",
    "unternehmer": "Das Konto gilt für Aufwendungen des Einzelunternehmers.",
    "euer": "Das Konto gilt für die Einnahmenüberschussrechnung.",
    "organ": "Organschaft und Ergebnisabführung sind nicht abgebildet.",
    "kalk": "Kalkulatorische Konten dürfen im Jahresabschluss keinen Saldo haben.",
    "ukv": "Das Umsatzkostenverfahren ist nicht abgebildet.",
    "stat": "Vortrags- und statistische Konten dürfen im Jahresabschluss keinen Saldo haben.",
    "bwa": "Das Konto dient nur der unterjährigen Auswertung.",
}


@dataclass(frozen=True, slots=True)
class Taxonomy:
    """Eine Taxonomieversion und die Wirtschaftsjahre, für die OpenBuchhaltung sie verwendet."""

    version: str
    release: str
    # Wirtschaftsjahre, die in diesem Kalenderjahr beginnen.
    fiscal_year_start: int

    @property
    def datenart_version(self) -> str:
        return f"Bilanz_{self.version}"


TAXONOMIES = (
    Taxonomy(version="6.8", release="2024-04-01", fiscal_year_start=2025),
    Taxonomy(version="6.9", release="2025-04-01", fiscal_year_start=2026),
)


@dataclass(frozen=True, slots=True)
class Position:
    name: str
    parent: str | None
    weight: int
    # ``debit`` oder ``credit``: auf dieser Seite ist der Betrag positiv.
    balance: str
    # ``M`` Mussfeld, ``S`` Summenmussfeld, ``r`` nur soweit vorhanden.
    requirement: str
    label: str

    @property
    def selectable(self) -> bool:
        """Unterste Position mit Bezeichnung; nur ihr lassen sich Konten zuordnen."""
        return bool(self.label) and self.requirement != "S" and self.parent is not None


@dataclass(frozen=True, slots=True)
class AccountRange:
    first: str
    last: str
    debit_position: str | None
    credit_position: str | None
    group: str | None
    hint: str | None


def taxonomy_for(fiscal_year_start: date) -> Taxonomy | None:
    return next(
        (item for item in TAXONOMIES if item.fiscal_year_start == fiscal_year_start.year), None
    )


def taxonomy_by_version(version: str) -> Taxonomy | None:
    return next((item for item in TAXONOMIES if item.version == version), None)


def _rows(name: str) -> Iterator[dict[str, str]]:
    with (_DATA_DIR / name).open(encoding="utf-8", newline="") as handle:
        yield from csv.DictReader(handle)


@lru_cache(maxsize=len(TAXONOMIES))
def positions(version: str) -> dict[str, Position]:
    """Alle Positionen der Taxonomieversion in der Reihenfolge der Gliederung."""
    return {
        row["position"]: Position(
            name=row["position"],
            parent=row["eltern"] or None,
            weight=int(row["gewicht"] or 1),
            balance=row["saldo"],
            requirement=row["pflicht"],
            label=row["bezeichnung"],
        )
        for row in _rows("positionen.csv")
        if version in row["taxonomien"].split()
    }


@lru_cache(maxsize=1)
def _replacements() -> dict[str, str]:
    return {
        row["position"]: row["ersatz_6_8"]
        for row in _rows("positionen.csv")
        if row["ersatz_6_8"]
    }


def position_for_version(name: str, version: str) -> str:
    """Ersatzposition, wenn es die Position in einer älteren Taxonomie noch nicht gab."""
    return name if name in positions(version) else _replacements().get(name, name)


@lru_cache(maxsize=len(CHARTS))
def account_ranges(chart: str) -> tuple[AccountRange, ...]:
    return tuple(
        AccountRange(
            first=row["von"],
            last=row["bis"],
            debit_position=row["soll"] or None,
            credit_position=row["haben"] or None,
            group=row["gruppe"] or None,
            hint=row["hinweis"] or None,
        )
        for row in _rows("kontenzuordnung.csv")
        if row["kontenrahmen"] == chart
    )


def account_range(chart: str, code: str) -> AccountRange | None:
    """Der Nummernbereich eines vierstelligen Sachkontos."""
    if not _ACCOUNT_CODE_RE.match(code):
        return None
    ranges = account_ranges(chart)
    index = bisect_right(ranges, code, key=lambda item: item.first) - 1
    if index < 0 or code > ranges[index].last:
        return None
    return ranges[index]


def ancestors(version: str, name: str) -> Iterator[str]:
    """Die Position selbst und alle Oberpositionen."""
    tree = positions(version)
    current: str | None = name
    while current is not None:
        yield current
        current = tree[current].parent


def is_part_of(name: str, prefix: str) -> bool:
    return name == prefix or name.startswith(prefix + ".")
