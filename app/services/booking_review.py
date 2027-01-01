"""Buchungsprüfung: Auffälligkeiten eines Zeitraums, vom Programm gerechnet.

Alles, was sich aus den Daten nachrechnen lässt, prüft das Programm für **alle** Buchungen des
Zeitraums. Der Agent „Buchungsprüfung“ (ADR-017) bekommt die Ergebnisse als Fakten und beurteilt
sie, statt Doppelbuchungen in einer langen Liste selbst zu suchen.

* **Mögliche Doppelbuchungen:** gleicher Betrag und gleiche Richtung, dazu dieselbe
  Rechnungsnummer oder ein nahes Datum mit gleichen Konten oder gleichem Partner.
* **Buchungen ohne Beleg:** getrennt danach, ob ein Beleg zu erwarten ist. Zahlungen belegt der
  Kontoauszug; Umbuchungen, AfA, Stornos und automatische Buchungen stehen für sich.
* **Partner im Ausland:** Eingangsleistungen brauchen die Steuer nach § 13b UStG oder den
  innergemeinschaftlichen Erwerb. Ausgangsleistungen brauchen keinen Steuercode, sondern ein
  Erlöskonto mit der passenden UStVA-Kennzahl (etwa 8336/4336 mit Kz 21).
* **Stornos:** mit der stornierten Buchung und, bei Anlagegütern, der Buchung, die folgte.

Es sind Anhaltspunkte, keine Fehler. Eine Prüfung sagt dazu, was sie nicht sehen kann.
"""

from __future__ import annotations

import re
from collections import defaultdict
from collections.abc import Iterable
from dataclasses import dataclass, field
from datetime import date, timedelta
from decimal import Decimal
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session, selectinload

from app.services.account_chart_check import detect_company_chart
from app.services.dashboard import money_account_ids
from app.services.journal_entries import (
    CARRYFORWARD_SOURCES,
    SOURCE_FX_DIFFERENCE,
    SOURCE_FX_VALUATION,
    SOURCE_VAT_FX_DIFFERENCE,
)
from app.services.journal_listing import short_text
from app.services.proposal_checks import foreign_partner_sign
from app.services.result_pages import RESULT_PAGE_CHARS, fitting, json_chars, next_offset
from app.services.standard_accounts import GELDTRANSIT, KASSE
from app.services.tax_codes import company_special_tax_accounts, company_tax_accounts
from app.services.vat_returns import EU_COUNTRY_CODES, partner_vat_country, revenue_kennzahl
from domain.models import (
    TAX_KIND_INPUT,
    TAX_KIND_OUTPUT,
    Account,
    BankTransaction,
    BusinessPartner,
    Company,
    DepreciationEntry,
    DepreciationReversal,
    Document,
    FixedAsset,
    JournalEntry,
    JournalEntryLine,
    OpenItem,
    SalesInvoice,
)

ZERO = Decimal("0.00")
DEFAULT_DAYS = 60
MAX_DAYS = 400
# Gleiche Beträge in diesem Abstand sind verdächtig; monatliche Zahlungen liegen darüber.
DUPLICATE_DAYS = 10
# So weit zurück sucht die Prüfung nach derselben Rechnungsnummer.
REFERENCE_LOOKBACK_DAYS = 90
# Neubuchung nach einem Storno: dieselbe AfA, nicht die des nächsten Jahres.
SAME_YEAR_DAYS = 200
# Bis zu diesem Anteil (Skonto, Zinsen, Gebühren) bleibt eine Zahlung eine Zahlung.
SMALL_RESULT_SHARE = Decimal("0.05")

KIND_BOOKING = "booking"
KIND_PAYMENT = "payments"
KIND_TRANSFER = "transfers"
KIND_DEPRECIATION = "depreciation"
KIND_REVERSAL = "reversals"
KIND_AUTOMATIC = "automatic"
# Buchungen, zu denen es keinen eigenen Beleg geben muss
WITHOUT_DOCUMENT = {
    f"without_document_{kind}": kind
    for kind in (KIND_PAYMENT, KIND_TRANSFER, KIND_DEPRECIATION, KIND_REVERSAL, KIND_AUTOMATIC)
}
# Listen, die in der Übersicht mit ihren Einträgen stehen
MAIN_GROUPS = ("duplicates", "missing_documents", "foreign_partners", "reversals")
GROUPS = (*MAIN_GROUPS, *WITHOUT_DOCUMENT)
GROUP_LABELS = {
    "duplicates": "Mögliche Doppelbuchungen",
    "missing_documents": "Ohne Beleg, Beleg zu erwarten",
    "foreign_partners": "Partner im Ausland, Steuer prüfen",
    "reversals": "Stornos",
    "without_document_payments": "Ohne Beleg: Zahlungen",
    "without_document_transfers": "Ohne Beleg: Umbuchungen",
    "without_document_depreciation": "Ohne Beleg: Abschreibungen",
    "without_document_reversals": "Ohne Beleg: Stornos und stornierte Buchungen",
    "without_document_automatic": "Ohne Beleg: automatische Buchungen",
}

REASON_REFERENCE = "gleiche Rechnungsnummer"
REASON_ACCOUNTS = "gleiche Konten und Beträge, nahes Datum"
REASON_PARTNER = "gleicher Partner und Betrag, andere Konten, nahes Datum"
_REASONS = (REASON_REFERENCE, REASON_ACCOUNTS, REASON_PARTNER)

_AUTOMATIC_SOURCES = frozenset(
    {
        *CARRYFORWARD_SOURCES,
        SOURCE_FX_DIFFERENCE,
        SOURCE_FX_VALUATION,
        SOURCE_VAT_FX_DIFFERENCE,
        "payroll",
    }
)
_RESULT_TYPES = frozenset({"expense", "income", "revenue"})
_REVENUE_TYPES = frozenset({"income", "revenue"})
# Umsätze an Unternehmer in der EU stehen in der ZM; Ausfuhren und übrige Umsätze nicht.
_EU_KENNZAHLEN = frozenset({"21", "41", "42"})
_ONLY_EU_KENNZAHLEN = frozenset({"21", "41", "42", "44"})
_NOT_EU_KENNZAHLEN = frozenset({"43", "45"})

# Nummer hinter „Rechnung“, „RE-Nr.“, „Invoice“ … Kunden- und Vertragsnummern zählen nicht,
# denn sie wiederholen sich jeden Monat.
_REFERENCE = re.compile(
    r"\b(?:rechnungs?(?:[\s-]*(?:nr|nummer))?|invoice|beleg(?:[\s-]*nr)?"
    r"|(?:rg|re|rnr|inv)(?=[\s.:#-]|\d))"
    r"(?:[\s.:#-]*(?:nr|no|nummer|number)\b)?[\s.:#-]*"
    r"((?=[a-z0-9/_.-]*\d)[a-z0-9][a-z0-9/_.-]*)",
    re.IGNORECASE,
)
_PERIOD = re.compile(
    r"(?:\d{1,2}[./-])?(?:\d{1,2}[./-])?(?:19|20)\d{2}|(?:19|20)\d{2}[./-]\d{1,2}(?:[./-]\d{1,2})?"
    r"|\d{1,2}\.\d{1,2}\.\d{2}"
)
_ASSET_LINE = re.compile(r"^(?:Abschreibung|Wertminderung) (.+)$")


class BookingReviewError(ValueError):
    """Zeitraum oder Auswahl der Prüfung ist ungültig."""


def invoice_references(text: str | None) -> set[str]:
    """Rechnungsnummern in einem Buchungstext, ohne Monate und Datumsangaben."""
    found = set()
    for match in _REFERENCE.findall(text or ""):
        value = match.strip("/_.-")
        if len(value) >= 3 and not _PERIOD.fullmatch(value):
            found.add(_normalized(value))
    return found


def _normalized(reference: str) -> str:
    return re.sub(r"[^A-Z0-9]", "", reference.upper())


@dataclass(slots=True)
class _Booking:
    """Eine Buchung mit allem, was die Prüfungen wiederholt brauchen."""

    row: JournalEntry
    kind: str
    amount: Decimal
    # +1 Aufwand/Zahlungsausgang, -1 Erlös/Zahlungseingang, 0 ohne Richtung
    direction: int
    partner: BusinessPartner | None
    signature: tuple
    references: set[str] = field(default_factory=set)
    documents: int = 0
    bank_transactions: int = 0

    def brief(self) -> dict[str, Any]:
        values = {
            "id": self.row.id,
            "posting_number": self.row.posting_number,
            "entry_date": self.row.entry_date.isoformat(),
            "description": short_text(self.row.description, 120),
            "amount": str(self.amount),
        }
        if self.partner is not None:
            values["partner"] = self.partner.name
        return values


@dataclass(slots=True)
class _Books:
    """Kontenrollen der Gesellschaft."""

    chart: str | None
    money: set[int]
    asset_accounts: set[int]
    tax_accounts: dict[int, Any]
    special_tax_accounts: dict[int, Any]
    # Buchung → Anlagegut und Datum, für AfA und Abgänge samt stornierter
    assets_by_entry: dict[int, tuple[int, date]]

    def is_fixed_asset(self, account: Account) -> bool:
        # Anlagevermögen ist in SKR03 und SKR04 die Kontenklasse 0.
        return account.id in self.asset_accounts or (
            self.chart is not None
            and account.account_type == "asset"
            and len(account.code) == 4
            and account.code.startswith("0")
        )


def _books(session: Session, company_id: int) -> _Books:
    accounts = session.execute(
        select(Account).where(Account.company_id == company_id, Account.account_type == "asset")
    ).scalars()
    money = set(money_account_ids(session, company_id))
    money |= {row.id for row in accounts if GELDTRANSIT.matches(row) or KASSE.matches(row)}
    assets_by_entry: dict[int, tuple[int, date]] = {}
    for model, day in (
        (DepreciationReversal, DepreciationReversal.booked_on),
        (DepreciationEntry, DepreciationEntry.depreciation_date),
    ):
        for entry_id, asset_id, booked_on in session.execute(
            select(model.journal_entry_id, model.fixed_asset_id, day).where(
                model.company_id == company_id, model.journal_entry_id.is_not(None)
            )
        ).all():
            assets_by_entry[entry_id] = (asset_id, booked_on)
    return _Books(
        chart=detect_company_chart(session=session, company_id=company_id),
        money=money,
        asset_accounts=set(
            session.execute(
                select(FixedAsset.asset_account_id).where(FixedAsset.company_id == company_id)
            ).scalars()
        ),
        tax_accounts=company_tax_accounts(session=session, company_id=company_id),
        special_tax_accounts=company_special_tax_accounts(
            session=session, company_id=company_id
        ),
        assets_by_entry=assets_by_entry,
    )


def _net(lines: Iterable[JournalEntryLine]) -> Decimal:
    return sum((line.debit_amount - line.credit_amount for line in lines), ZERO)


def _sign(value: Decimal) -> int:
    return (value > 0) - (value < 0)


def _classify(row: JournalEntry, books: _Books, reversed_ids: set[int]) -> tuple[str, int]:
    """Art der Buchung und Richtung."""
    lines = row.lines
    amount = sum((line.debit_amount for line in lines), ZERO)
    result = [line for line in lines if line.account.account_type in _RESULT_TYPES]
    assets = [line for line in lines if books.is_fixed_asset(line.account)]
    money = [line for line in lines if line.account_id in books.money]
    direction = _sign(_net([*result, *assets])) or -_sign(_net(money))
    if row.reversal_of_id is not None or row.id in reversed_ids:
        return KIND_REVERSAL, direction
    if row.source in _AUTOMATIC_SOURCES:
        return KIND_AUTOMATIC, direction
    written_off = [line for line in result if "abschreib" in line.account.name.casefold()]
    if row.id in books.assets_by_entry or (written_off and assets and not money):
        return KIND_DEPRECIATION, direction
    share = sum((abs(line.debit_amount - line.credit_amount) for line in result), ZERO)
    if not assets and money and share <= amount * SMALL_RESULT_SHARE:
        kind = KIND_TRANSFER if len(money) == len(lines) else KIND_PAYMENT
        return kind, -_sign(_net(money))
    if result or assets:
        return KIND_BOOKING, direction
    return KIND_TRANSFER, 0


def _load(
    session: Session, company_id: int, date_from: date, date_to: date, books: _Books
) -> list[_Booking]:
    """Buchungen des Zeitraums und der Tage davor, älteste zuerst."""
    in_range = (
        JournalEntry.company_id == company_id,
        JournalEntry.entry_date >= date_from - timedelta(days=REFERENCE_LOOKBACK_DAYS),
        JournalEntry.entry_date <= date_to,
    )
    rows = list(
        session.execute(
            select(JournalEntry)
            .where(*in_range)
            .options(
                selectinload(JournalEntry.lines).selectinload(JournalEntryLine.account),
                selectinload(JournalEntry.lines).selectinload(JournalEntryLine.partner),
            )
            .order_by(JournalEntry.entry_date, JournalEntry.id)
        ).scalars()
    )
    ids = select(JournalEntry.id).where(*in_range)

    def per_entry(column, *conditions) -> dict[int, list[Any]]:
        found: dict[int, list[Any]] = defaultdict(list)
        value = column.class_.journal_entry_id
        for entry_id, item in session.execute(
            select(value, column).where(value.in_(ids), *conditions)
        ).all():
            found[entry_id].append(item)
        return found

    documents = per_entry(Document.id, Document.is_current.is_(True))
    transactions = per_entry(BankTransaction.id)
    references = [per_entry(OpenItem.reference), per_entry(SalesInvoice.invoice_number)]
    reversed_ids = set(
        session.execute(
            select(JournalEntry.reversal_of_id).where(
                JournalEntry.company_id == company_id, JournalEntry.reversal_of_id.in_(ids)
            )
        ).scalars()
    )
    bookings = []
    for row in rows:
        kind, direction = _classify(row, books, reversed_ids)
        partners = {
            line.partner_id: line.partner for line in row.lines if line.partner is not None
        }
        known = {
            _normalized(value)
            for source in references
            for value in source.get(row.id, [])
            if value and any(char.isdigit() for char in value) and not _PERIOD.fullmatch(value)
        }
        bookings.append(
            _Booking(
                row=row,
                kind=kind,
                amount=sum((line.debit_amount for line in row.lines), ZERO),
                direction=direction,
                partner=next(iter(partners.values())) if len(partners) == 1 else None,
                signature=tuple(
                    sorted(
                        (line.account_id, line.debit_amount, line.credit_amount)
                        for line in row.lines
                    )
                ),
                references={
                    *known,
                    *invoice_references(row.description),
                    *(ref for line in row.lines for ref in invoice_references(line.description)),
                }
                - {""},
                documents=len(documents.get(row.id, [])),
                bank_transactions=len(transactions.get(row.id, [])),
            )
        )
    return bookings


# --- Doppelbuchungen -----------------------------------------------------------------------


def _pair_reason(first: _Booking, second: _Booking) -> tuple[str | None, bool]:
    """Warum zwei Buchungen doppelt sein können; dazu, ob nur die Rechnungsnummern trennen."""
    partners = {booking.partner.id for booking in (first, second) if booking.partner}
    if len(partners) > 1:
        return None, False
    if first.references & second.references:
        return REASON_REFERENCE, False
    if abs((first.row.entry_date - second.row.entry_date).days) > DUPLICATE_DAYS:
        return None, False
    if first.signature == second.signature:
        reason = REASON_ACCOUNTS
    elif first.partner is not None and second.partner is not None:
        reason = REASON_PARTNER
    else:
        return None, False
    if first.references and second.references:
        return None, True
    return reason, False


def _duplicates(bookings: list[_Booking], date_from: date) -> tuple[list[dict[str, Any]], int]:
    """Gruppen möglicher Doppelbuchungen und die Zahl der Paare mit verschiedenen Nummern."""
    buckets: dict[tuple, list[_Booking]] = defaultdict(list)
    for booking in bookings:
        if booking.kind in (KIND_BOOKING, KIND_PAYMENT, KIND_TRANSFER) and booking.amount:
            buckets[(booking.kind, booking.direction, booking.amount)].append(booking)
    groups, told_apart = [], 0
    for bucket in buckets.values():
        parent = list(range(len(bucket)))

        def root(index: int, parent: list[int] = parent) -> int:
            while parent[index] != index:
                parent[index] = parent[parent[index]]
                index = parent[index]
            return index

        reasons: dict[int, int] = {}
        for right, second in enumerate(bucket):
            if second.row.entry_date < date_from:
                continue  # Paare ganz vor dem Zeitraum gehören zu einer früheren Prüfung
            for left in range(right):
                reason, differs = _pair_reason(bucket[left], second)
                told_apart += differs
                if reason is None:
                    continue
                new, old = sorted((root(left), root(right)))
                parent[old] = new
                rank = _REASONS.index(reason)
                reasons[new] = min(rank, reasons.get(new, rank), reasons.get(old, rank))
        members: dict[int, list[_Booking]] = defaultdict(list)
        for index, booking in enumerate(bucket):
            members[root(index)].append(booking)
        for key, group in members.items():
            if len(group) < 2:
                continue
            item: dict[str, Any] = {
                "reason": _REASONS[reasons[key]],
                "entries": [booking.brief() for booking in group],
            }
            if all(booking.bank_transactions for booking in group):
                item["note"] = (
                    "Zu jeder Buchung gibt es einen eigenen Bankumsatz: eher doppelt gezahlt oder "
                    "zwei gleiche Käufe als doppelt gebucht."
                )
            groups.append(((reasons[key], -group[0].amount, group[0].row.id), item))
    return [item for _order, item in sorted(groups, key=lambda entry: entry[0])], told_apart


# --- Partner im Ausland --------------------------------------------------------------------


def _purchase_problem(booking: _Booking, books: _Books) -> str | None:
    accounts = {line.account_id for line in booking.row.lines}
    special = {
        account.kind
        for account_id, account in books.special_tax_accounts.items()
        if account_id in accounts
    }
    if TAX_KIND_OUTPUT in special:
        return None
    if special:
        return (
            "Vorsteuer nach § 13b bzw. aus innergemeinschaftlichem Erwerb ohne die geschuldete "
            "Umsatzsteuer."
        )
    if any(
        account.kind == TAX_KIND_INPUT and account_id in accounts
        for account_id, account in books.tax_accounts.items()
    ):
        return (
            "Deutsche Vorsteuer gebucht. Das stimmt nur, wenn die Rechnung deutsche Umsatzsteuer "
            "ausweist; sonst schuldet meist der Empfänger die Steuer (§ 13b UStG)."
        )
    return (
        "Keine Steuer nach § 13b UStG und kein innergemeinschaftlicher Erwerb gebucht. Ausnahmen "
        "sind steuerfreie Leistungen, etwa Versicherung und Zahlungsverkehr."
    )


def _sale_problem(booking: _Booking, books: _Books, country: str | None) -> str | None:
    lines = booking.row.lines
    eu = country in EU_COUNTRY_CODES
    if any(
        line.account_id in books.tax_accounts
        and books.tax_accounts[line.account_id].kind == TAX_KIND_OUTPUT
        for line in lines
    ):
        if eu and not booking.partner.vat_id:
            return None  # Verkauf an Privatkunden in der EU: deutsche Umsatzsteuer ist üblich
        return (
            "Deutsche Umsatzsteuer an einen Kunden im Ausland. Bei Unternehmern liegt der "
            "Leistungsort meist dort, Lieferungen sind meist steuerfrei."
        )
    for line in lines:
        if line.account.account_type not in _REVENUE_TYPES:
            continue
        kennzahl = revenue_kennzahl(books.chart, line.account.code)
        if kennzahl is None:
            return (
                f"Erlös ohne Steuer auf {line.account.code}, einem Konto ohne UStVA-Kennzahl: Er "
                "fehlt in Voranmeldung und ZM. Üblich sind 8336/4336 (Leistung, EU), 8125/4125 "
                "(Lieferung, EU), 8338/4338 (Leistung, Drittland) und 8120/4120 (Ausfuhr)."
            )
        if eu and kennzahl in _EU_KENNZAHLEN and not booking.partner.vat_id:
            return "Die USt-IdNr. des Kunden fehlt; ohne sie ist die ZM unvollständig."
        if eu and kennzahl in _NOT_EU_KENNZAHLEN:
            return (
                f"{line.account.code} meldet Kennzahl {kennzahl}. Für Unternehmer in der EU sind "
                "Kennzahl 21 (Leistung) oder 41 (Lieferung) üblich."
            )
        if not eu and kennzahl in _ONLY_EU_KENNZAHLEN:
            return (
                f"{line.account.code} meldet Kennzahl {kennzahl}, die nur für Kunden in der EU "
                "gilt."
            )
    return None


def _foreign_partners(
    bookings: list[_Booking], books: _Books, *, small_business: bool
) -> tuple[list[dict[str, Any]], dict[str, int]]:
    items: list[dict[str, Any]] = []
    fine = {"purchase": 0, "sale": 0}
    for booking in bookings:
        partner = booking.partner
        if booking.kind != KIND_BOOKING or partner is None:
            continue
        sign = foreign_partner_sign(partner, partner.name)
        if sign is None:
            continue
        country = partner_vat_country(partner.country_code, partner.vat_id)
        revenue = [
            line for line in booking.row.lines if line.account.account_type in _REVENUE_TYPES
        ]
        cost = [
            line
            for line in booking.row.lines
            if line.account.account_type == "expense" or books.is_fixed_asset(line.account)
        ]
        is_sale = abs(_net(revenue)) > abs(_net(cost))
        if is_sale:
            # Nur die Rechtsform: Beim Kunden entscheidet das Land, das hier Deutschland ist.
            if country in (None, "DE") or small_business:
                continue
            problem = _sale_problem(booking, books, country)
        else:
            problem = _purchase_problem(booking, books)
        direction = "sale" if is_sale else "purchase"
        if problem is None:
            fine[direction] += 1
            continue
        items.append(
            {
                "direction": direction,
                "country": country,
                "sign": sign,
                "problem": problem,
                "entry": booking.brief(),
            }
        )
    return items, fine


# --- Stornos -------------------------------------------------------------------------------


def _reversals(
    session: Session, company_id: int, bookings: list[_Booking], books: _Books
) -> list[dict[str, Any]]:
    """Stornos mit der stornierten und, beim selben Anlagegut, der folgenden Buchung."""
    reversals = [booking for booking in bookings if booking.row.reversal_of_id is not None]
    if not reversals:
        return []
    assets = {
        asset.id: asset
        for asset in session.execute(
            select(FixedAsset).where(FixedAsset.company_id == company_id)
        ).scalars()
    }
    by_number = {asset.asset_number: asset.id for asset in assets.values()}

    def asset_of(row: JournalEntry) -> int | None:
        """Anlagegut einer AfA-Buchung; ältere Stornos kennen es nur aus dem Zeilentext."""
        for line in row.lines:
            match = _ASSET_LINE.match(line.description or "")
            if match and match[1] in by_number:
                return by_number[match[1]]
        return None

    def load(ids: Iterable[int]) -> dict[int, JournalEntry]:
        rows = session.execute(
            select(JournalEntry)
            .where(JournalEntry.company_id == company_id, JournalEntry.id.in_(list(ids)))
            .options(selectinload(JournalEntry.lines))
        ).scalars()
        return {row.id: row for row in rows}

    related = load({booking.row.reversal_of_id for booking in reversals})
    entries_by_asset: dict[int, list[tuple[int, date]]] = defaultdict(list)
    for entry_id, (asset_id, day) in books.assets_by_entry.items():
        entries_by_asset[asset_id].append((entry_id, day))
    wanted: dict[int, tuple[int | None, int | None]] = {}
    for booking in reversals:
        original = related.get(booking.row.reversal_of_id)
        known = books.assets_by_entry.get(booking.row.reversal_of_id)
        asset_id = known[0] if known else asset_of(booking.row)
        later = [
            entry_id
            for entry_id, day in entries_by_asset.get(asset_id, [])
            if entry_id > booking.row.id
            and original is not None
            and abs((day - original.entry_date).days) <= SAME_YEAR_DAYS
        ]
        wanted[booking.row.id] = (asset_id, min(later, default=None))
    related |= load({new for _asset, new in wanted.values() if new})

    def brief(entry_id: int | None) -> dict[str, Any] | None:
        row = related.get(entry_id)
        if row is None:
            return None
        return {
            "id": row.id,
            "posting_number": row.posting_number,
            "entry_date": row.entry_date.isoformat(),
            "amount": str(sum((line.debit_amount for line in row.lines), ZERO)),
        }

    items = []
    for booking in reversals:
        asset_id, new_id = wanted[booking.row.id]
        item = {"reversal": booking.brief(), "original": brief(booking.row.reversal_of_id)}
        if asset_id in assets:
            asset = assets[asset_id]
            item["asset"] = {"id": asset.id, "number": asset.asset_number, "name": asset.name}
            item["rebooking"] = brief(new_id)
        items.append(item)
    return items


# --- Ergebnis ------------------------------------------------------------------------------


def review_period(
    date_from: date | None, date_to: date | None, *, today: date | None = None
) -> tuple[date, date]:
    """Zeitraum der Prüfung, ohne Angabe die letzten 60 Tage bis heute."""
    date_to = date_to or today or date.today()
    date_from = date_from or date_to - timedelta(days=DEFAULT_DAYS)
    if date_from > date_to:
        raise BookingReviewError("Der Beginn des Zeitraums liegt nach seinem Ende.")
    if (date_to - date_from).days > MAX_DAYS:
        raise BookingReviewError(f"Der Zeitraum darf höchstens {MAX_DAYS} Tage umfassen.")
    return date_from, date_to


def booking_review(
    session: Session,
    company: Company,
    *,
    date_from: date | None = None,
    date_to: date | None = None,
) -> dict[str, Any]:
    """Prüft alle Buchungen des Zeitraums. ``groups`` enthält je Prüfung alle Einträge."""
    date_from, date_to = review_period(date_from, date_to)
    books = _books(session, company.id)
    loaded = _load(session, company.id, date_from, date_to, books)
    current = [booking for booking in loaded if booking.row.entry_date >= date_from]
    duplicates, told_apart = _duplicates(loaded, date_from)
    foreign, fine = _foreign_partners(
        current, books, small_business=bool(company.is_small_business)
    )
    undocumented = [booking for booking in reversed(current) if not booking.documents]
    groups: dict[str, list[dict[str, Any]]] = {
        "duplicates": duplicates,
        "missing_documents": [
            booking.brief() for booking in undocumented if booking.kind == KIND_BOOKING
        ],
        "foreign_partners": foreign,
        "reversals": _reversals(session, company.id, current, books),
    }
    for group, kind in WITHOUT_DOCUMENT.items():
        groups[group] = [booking.brief() for booking in undocumented if booking.kind == kind]

    notes = [
        f"Doppelbuchungen: gleicher Betrag, höchstens {DUPLICATE_DAYS} Tage Abstand oder gleiche "
        f"Rechnungsnummer in den {REFERENCE_LOOKBACK_DAYS} Tagen vor dem Zeitraum. Stornierte "
        "Buchungen zählen nicht.",
        "Zahlungen belegt der Kontoauszug; zu Umbuchungen, Abschreibungen, Stornos und "
        "automatischen Buchungen ist kein eigener Beleg nötig.",
    ]
    if told_apart:
        notes.append(
            f"Nicht aufgeführt, weil die Rechnungsnummern verschieden sind: {told_apart} "
            f"{'Paar' if told_apart == 1 else 'Paare'} mit gleichem Betrag und nahem Datum."
        )
    without_partner = sum(
        1 for booking in current if booking.kind == KIND_BOOKING and booking.partner is None
    )
    if without_partner:
        notes.append(
            f"{without_partner} {'Buchung' if without_partner == 1 else 'Buchungen'} ohne "
            "eindeutigen Geschäftspartner: Sitz im Ausland nicht prüfbar, Doppelbuchungen nur bei "
            "gleichen Konten oder gleicher Rechnungsnummer erkennbar."
        )
    if books.chart is None:
        notes.append(
            "Kontenrahmen nicht erkannt: Erlöskonten ohne UStVA-Kennzahl und Käufe von "
            "Anlagegütern lassen sich nicht sicher erkennen."
        )
    return {
        "company_id": company.id,
        "currency_code": company.currency_code,
        "period": {"date_from": date_from.isoformat(), "date_to": date_to.isoformat()},
        "entries_checked": len(current),
        "foreign_partners_fine": fine,
        "groups": groups,
        "notes": notes,
    }


def review_page(
    review: dict[str, Any], *, group: str | None = None, limit: int = 50, offset: int = 0
) -> dict[str, Any]:
    """Das Ergebnis für REST und MCP, so groß, dass ein Sprachmodell es ungekürzt bekommt.

    Ohne ``group`` die Übersicht: die Zahl je Prüfung und die ersten Einträge der wichtigen
    Listen. Mit ``group`` eine Seite genau dieser Liste.
    """
    groups = review["groups"]
    frame = {key: value for key, value in review.items() if key != "groups"}
    frame["totals"] = {name: len(groups[name]) for name in GROUPS}
    if group is not None:
        if group not in GROUPS:
            raise BookingReviewError(f"group muss eine dieser Listen sein: {', '.join(GROUPS)}.")
        rows = groups[group]
        items = fitting(rows[offset : offset + limit])
        return {
            **frame,
            "group": group,
            "total": len(rows),
            "offset": offset,
            "next_offset": next_offset(offset, len(items), len(rows)),
            "items": items,
        }
    for count in (limit, 30, 20, 12, 6, 3, 1, 0):
        shown = {name: groups[name][: min(count, limit)] for name in MAIN_GROUPS}
        if json_chars(shown) <= RESULT_PAGE_CHARS:
            break
    frame["more"] = [name for name in MAIN_GROUPS if len(shown[name]) < len(groups[name])]
    return {**frame, **shown}
