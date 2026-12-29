"""Steuerbuch: Katalog der Sachverhalte, gültige Jahre und Sperre der Steuermeldungen (ADR-016).

Greift nur auf die Modelle zu, damit Schätzung, Erklärungen und E-Bilanz die Sperre ohne
Ringimport prüfen können.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import date

from sqlalchemy import select
from sqlalchemy.orm import Session

from domain.models import FiscalYear, TaxLedgerYear

BALANCE_TYPES = frozenset({"asset", "liability"})
RESULT_TYPES = frozenset({"revenue", "income", "expense"})

OPENING_KIND = "opening_difference"
OTHER_KIND = "other"
# Bildet das Programm aus den steuerlichen Werten der Anlagegüter, nie von Hand erfasst.
ASSET_KIND = "fixed_assets"


@dataclass(frozen=True, slots=True)
class TaxTopic:
    """Sachverhalt, bei dem die Steuerbilanz von der Handelsbilanz abweicht."""

    label: str
    legal_basis: str
    account_types: frozenset[str]
    # Wie sich der Unterschied wieder auflöst.
    reversal: str


TOPICS: dict[str, TaxTopic] = {
    ASSET_KIND: TaxTopic(
        "Abschreibung von Anlagegütern",
        "§ 5 Abs. 1 Satz 1, §§ 6, 7 und 7g EStG; § 253 Abs. 3 HGB",
        frozenset({"asset", "expense"}),
        "Kehrt sich über die Nutzungsdauer oder beim Abgang um.",
    ),
    "impending_losses": TaxTopic(
        "Rückstellung für drohende Verluste",
        "§ 5 Abs. 4a EStG; § 249 Abs. 1 HGB",
        RESULT_TYPES | {"liability"},
        "Kehrt sich um, wenn die Rückstellung verbraucht oder aufgelöst wird.",
    ),
    "provisions": TaxTopic(
        "Bewertung und Abzinsung von Rückstellungen",
        "§ 6 Abs. 1 Nr. 3a EStG; § 253 Abs. 2 HGB",
        RESULT_TYPES | {"liability"},
        "Kehrt sich bis zum Verbrauch oder zur Auflösung der Rückstellung um.",
    ),
    "pensions": TaxTopic(
        "Pensionsrückstellungen",
        "§ 6a EStG; § 253 Abs. 1 und 2 HGB",
        RESULT_TYPES | BALANCE_TYPES,
        "Kehrt sich über die Laufzeit der Zusage um.",
    ),
    "internal_intangibles": TaxTopic(
        "Selbst geschaffene immaterielle Werte",
        "§ 5 Abs. 2 EStG; § 248 Abs. 2 HGB",
        RESULT_TYPES | {"asset"},
        "Kehrt sich mit den handelsrechtlichen Abschreibungen um.",
    ),
    "foreign_currency": TaxTopic(
        "Fremdwährungsbewertung",
        "§ 6 Abs. 1 Nr. 1 und 2 EStG; § 256a HGB",
        RESULT_TYPES | BALANCE_TYPES,
        "Kehrt sich mit der Zahlung um.",
    ),
    "deferred_taxes": TaxTopic(
        "Latente Steuern",
        "§ 274 HGB; § 5 Abs. 1 Satz 1 EStG",
        RESULT_TYPES | BALANCE_TYPES,
        "Kehrt sich mit den zugrunde liegenden Unterschieden um.",
    ),
    "accruals": TaxTopic(
        "Rechnungsabgrenzung",
        "§ 5 Abs. 5 EStG; § 250 HGB",
        RESULT_TYPES | BALANCE_TYPES,
        "Kehrt sich mit der Auflösung des Abgrenzungspostens um.",
    ),
    OPENING_KIND: TaxTopic(
        "Eröffnungsunterschied",
        "§ 4 Abs. 1 Satz 1 EStG",
        BALANCE_TYPES,
        "Unterschiede aus der Zeit vor dem Steuerbuch; spätere Sätze bauen sie ab.",
    ),
    OTHER_KIND: TaxTopic(
        "Sonstiger Unterschied",
        "",
        RESULT_TYPES | BALANCE_TYPES,
        "Hängt vom Sachverhalt ab; bitte in der Begründung nennen.",
    ),
}

MANUAL_TOPICS = {kind: topic for kind, topic in TOPICS.items() if kind != ASSET_KIND}

# Ändert keinen Bilanzwert und gehört deshalb in die Steuererklärung, nicht ins Steuerbuch.
OFF_BALANCE_TOPICS: dict[str, str] = {
    "investment_deduction": (
        "Investitionsabzugsbetrag und seine Hinzurechnung (§ 7g Abs. 1 und Abs. 2 Satz 1 EStG)"
    ),
    "non_deductible_expenses": "nicht abziehbare Ausgaben (§ 4 Abs. 5 EStG, § 10 KStG)",
    "income_taxes": "Steuern vom Einkommen und Gewerbesteuer (§ 10 Nr. 2 KStG, § 4 Abs. 5b EStG)",
    "tax_free_income": "steuerfreie Erträge (§ 3 EStG, § 8b KStG)",
    "loss_deduction": "Verlustabzug (§ 10d EStG, § 10a GewStG)",
}

_SECTION = r"§§?\s*"
_PARAGRAPH = r"\s*Abs(?:\.|atz)?\s*"
_OFF_BALANCE_PATTERNS = (
    ("investment_deduction", rf"{_SECTION}7g{_PARAGRAPH}1\b"),
    ("investment_deduction", rf"{_SECTION}7g{_PARAGRAPH}2,?\s*S(?:\.|atz)\s*1\b"),
    ("income_taxes", rf"{_SECTION}4{_PARAGRAPH}5b\b"),
    ("income_taxes", rf"{_SECTION}10\s*(?:Nr\.?|Nummer)\s*2\s*KStG"),
    ("non_deductible_expenses", rf"{_SECTION}4{_PARAGRAPH}5\b"),
    ("non_deductible_expenses", rf"{_SECTION}10\s*(?:(?:Nr\.?|Nummer)\s*\d\s*)?KStG"),
    ("tax_free_income", rf"{_SECTION}8b\b"),
    ("tax_free_income", rf"{_SECTION}3\s*(?:Nr\.?|Nummer)"),
    ("loss_deduction", rf"{_SECTION}10[da]\b"),
)


def off_balance_problem(kind: str, legal_basis: str = "") -> str | None:
    """Warum der Sachverhalt nicht ins Steuerbuch gehört (sonst ``None``)."""
    topic = kind if kind in OFF_BALANCE_TOPICS else None
    if topic is None:
        topic = next(
            (
                name
                for name, pattern in _OFF_BALANCE_PATTERNS
                if re.search(pattern, legal_basis, re.IGNORECASE)
            ),
            None,
        )
    if topic is None:
        return None
    return (
        f"Nicht ins Steuerbuch gehören: {OFF_BALANCE_TOPICS[topic]}. Sie ändern keinen Bilanzwert. "
        "Bitte in der Körperschaft- und Gewerbesteuererklärung angeben."
    )


@dataclass(frozen=True, slots=True)
class TaxLedgerSpan:
    """Zusammenhängende Jahre mit Steuerbuch; ``end`` nennt das erste Jahr ohne."""

    start: FiscalYear
    end: FiscalYear | None

    def overlaps(self, date_from: date, date_to: date) -> bool:
        return self.start.start_date <= date_to and (
            self.end is None or date_from < self.end.start_date
        )


def ledger_switches(session: Session, company_id: int) -> list[TaxLedgerYear]:
    """Ein- und Ausschalten des Steuerbuchs, zeitlich geordnet."""
    return list(
        session.scalars(
            select(TaxLedgerYear)
            .join(FiscalYear, FiscalYear.id == TaxLedgerYear.fiscal_year_id)
            .where(TaxLedgerYear.company_id == company_id)
            .order_by(FiscalYear.start_date, TaxLedgerYear.id)
        )
    )


def ledger_spans(session: Session, company_id: int) -> list[TaxLedgerSpan]:
    spans: list[TaxLedgerSpan] = []
    start: FiscalYear | None = None
    for switch in ledger_switches(session, company_id):
        if switch.is_enabled and start is None:
            start = switch.fiscal_year
        elif not switch.is_enabled and start is not None:
            spans.append(TaxLedgerSpan(start, switch.fiscal_year))
            start = None
    if start is not None:
        spans.append(TaxLedgerSpan(start, None))
    return spans


def span_for(
    session: Session, company_id: int, date_from: date, date_to: date
) -> TaxLedgerSpan | None:
    return next(
        (
            span
            for span in ledger_spans(session, company_id)
            if span.overlaps(date_from, date_to)
        ),
        None,
    )


def ledger_block(
    session: Session, company_id: int, date_from: date, date_to: date, *, subject: str
) -> str | None:
    """Warum ``subject`` für den Zeitraum gesperrt ist (``None`` ohne Steuerbuch).

    Bis eine Meldung das steuerliche Ergebnis selbst liest, wird sie abgelehnt, statt den Wert
    der Handelsbilanz zu melden.
    """
    span = span_for(session, company_id, date_from, date_to)
    if span is None:
        return None
    return (
        f"Gesperrt: Diese Gesellschaft führt ab {span.start.label} ein Steuerbuch mit den "
        f"Unterschieden zwischen Handels- und Steuerbilanz. {subject} berücksichtigt es noch "
        "nicht und würde falsche Werte ausweisen."
    )
