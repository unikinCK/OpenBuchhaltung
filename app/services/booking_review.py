"""Buchungsprüfung: Auffälligkeiten eines Zeitraums, vom Programm gerechnet.

Alles, was sich aus den Daten nachrechnen lässt, prüft das Programm für **alle** Buchungen des
Zeitraums. Der Agent „Buchungsprüfung“ (ADR-017) bekommt die Ergebnisse als Fakten und beurteilt
sie, statt Doppelbuchungen in einer langen Liste selbst zu suchen.

* **Mögliche Doppelbuchungen:** gleicher Betrag und gleiche Richtung, dazu dieselbe
  Rechnungsnummer oder ein nahes Datum mit gleichen Konten oder gleichem Partner.
* **Buchungen ohne Beleg:** getrennt danach, ob ein Beleg zu erwarten ist. Zahlungen belegt der
  Kontoauszug; Umbuchungen, AfA, Stornos und automatische Buchungen stehen für sich. Zu den
  Umbuchungen zählt auch die zwischen Anlagekonten, wenn ihr Text die Zugangsbuchung mit Beleg
  nennt, und die Buchung, die § 13b nur nachholt, wenn alle genannten Einkäufe Belege haben.
* **Partner im Ausland:** Eingangsleistungen brauchen die Steuer nach § 13b UStG oder den
  innergemeinschaftlichen Erwerb. Ausgangsleistungen brauchen keinen Steuercode, sondern ein
  Erlöskonto mit der passenden UStVA-Kennzahl (etwa 8336/4336 mit Kz 21). Holt eine spätere
  Buchung § 13b nach und nennt sie die Nummer des Einkaufs, steht er getrennt als nachgeholt.
* **Stornos:** mit der stornierten Buchung und, bei Anlagegütern, der Buchung, die folgte, auch
  wenn das Anlagegut unter neuer Nummer angelegt wurde.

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
from app.services.datev_account_functions import datev_account_function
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
HALF_CENT = Decimal("0.005")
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
MAIN_GROUPS = (
    "duplicates",
    "missing_documents",
    "foreign_partners",
    "foreign_partners_caught_up",
    "reversals",
)
GROUPS = (*MAIN_GROUPS, *WITHOUT_DOCUMENT)
GROUP_LABELS = {
    "duplicates": "Mögliche Doppelbuchungen",
    "missing_documents": "Ohne Beleg, Beleg zu erwarten",
    "foreign_partners": "Partner im Ausland, Steuer prüfen",
    "foreign_partners_caught_up": "Partner im Ausland, § 13b nachgeholt",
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
# Bemessungsgrundlage für Leistungen nach § 13b UStG, etwa 3123/5923 und 3125/5925
_REVERSE_CHARGE_KENNZAHLEN = frozenset({"46", "84"})
_REVERSE_CHARGE = "reverse_charge"
# § 13b-Konten ohne Satz in der Bezeichnung (1785/3835) führen den ermäßigten.
_REDUCED_RATE = Decimal("7")

_PROBLEM_NO_TAX = (
    "Keine Steuer nach § 13b UStG und kein innergemeinschaftlicher Erwerb gebucht. Ausnahmen "
    "sind steuerfreie Leistungen, etwa Versicherung und Zahlungsverkehr."
)
# § 15 Abs. 1 Satz 1 Nr. 1 UStG, Abschnitt 15.2 Abs. 1 UStAE: Abziehbar ist nur die gesetzlich
# geschuldete Steuer. Erwerber nach § 3c Abs. 1 Satz 3 UStG sind Nichtunternehmer und die Fälle
# des § 1a Abs. 3 Nr. 1, nicht der Unternehmer mit vollem Vorsteuerabzug. Lag die Ware schon im
# Inland, kann die Steuer trotzdem stimmen. Deshalb nur ein Hinweis, kein Abzugsverbot.
_PROBLEM_GERMAN_INPUT_TAX = (
    "Deutsche Vorsteuer gebucht. Das stimmt nur, wenn die Rechnung deutsche Umsatzsteuer "
    "ausweist und der Anbieter sie gesetzlich schuldet (§ 15 Abs. 1 Satz 1 Nr. 1 UStG); sonst "
    "schuldet meist der Empfänger die Steuer (§ 13b UStG, bei Waren innergemeinschaftlicher "
    "Erwerb). Bitte prüfen, ob die eigene USt-IdNr. auf der Rechnung steht. Fehlt sie, kann der "
    "Anbieter oder Marktplatz wie an Privatkunden abgerechnet haben (§ 3c UStG, One-Stop-Shop). "
    "Dann ist der Abzug unsicher, bis geklärt ist, ob die Steuer geschuldet war."
)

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
# Buchungsnummer „2026-0012“, „2026/2027-0012“ oder „2026-Rumpf-0012“; nicht „RE-2026-0012“
_POSTING_NUMBER = re.compile(
    r"(?<![\w-])[0-9A-Za-z]+(?:/[0-9A-Za-z]+|-[A-Za-z]+)*-\d{4,}(?!\w|-\w)"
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


def posting_numbers(*texts: str | None) -> set[str]:
    """Buchungsnummern, die in Buchungs- oder Zeilentexten stehen."""
    return {number for text in texts for number in _POSTING_NUMBER.findall(text or "")}


def _named_entries(row: JournalEntry) -> set[str]:
    return posting_numbers(row.description, *(line.description for line in row.lines))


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
    # Umbuchung: die genannten Buchungen, an denen die Belege hängen
    document_entries: list[JournalEntry] = field(default_factory=list)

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
        if self.document_entries:
            values["document_entries"] = [
                {"id": row.id, "posting_number": row.posting_number}
                for row in self.document_entries
            ]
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

    def costs(self, row: JournalEntry) -> dict[int, Decimal]:
        """Aufwand und Anschaffungen einer Buchung je Konto."""
        found: dict[int, Decimal] = defaultdict(lambda: ZERO)
        for line in row.lines:
            if line.account.account_type == "expense" or self.is_fixed_asset(line.account):
                found[line.account_id] += line.debit_amount - line.credit_amount
        return {account_id: amount for account_id, amount in found.items() if amount}

    def is_reverse_charge_cost(self, account: Account) -> bool:
        return (
            account.account_type == "expense"
            and datev_account_function(self.chart, account.code).kennzahl
            in _REVERSE_CHARGE_KENNZAHLEN
        )

    def reverse_charge_accounts(self, kind: str) -> dict[int, Any]:
        return {
            account_id: account
            for account_id, account in self.special_tax_accounts.items()
            if account.category == _REVERSE_CHARGE and account.kind == kind
        }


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


def _not_reversed():
    """Bedingung: weder Storno noch storniert."""
    return (
        JournalEntry.reversal_of_id.is_(None),
        JournalEntry.id.not_in(
            select(JournalEntry.reversal_of_id).where(JournalEntry.reversal_of_id.is_not(None))
        ),
    )


def _entries_by_number(
    session: Session, company_id: int, numbers: set[str], *conditions
) -> dict[str, JournalEntry]:
    """Nicht stornierte Buchungen der Gesellschaft zu diesen Nummern."""
    if not numbers:
        return {}
    rows = session.execute(
        select(JournalEntry)
        .where(
            JournalEntry.company_id == company_id,
            JournalEntry.posting_number.in_(numbers),
            *_not_reversed(),
            *conditions,
        )
        .options(selectinload(JournalEntry.lines).selectinload(JournalEntryLine.account))
    ).scalars()
    return {row.posting_number: row for row in rows}


def _with_document(company_id: int):
    """Unterabfrage: Buchungen mit aktuellem Beleg."""
    return select(Document.journal_entry_id).where(
        Document.company_id == company_id,
        Document.is_current.is_(True),
        Document.journal_entry_id.is_not(None),
    )


def _mark_asset_transfers(
    session: Session, company_id: int, bookings: list[_Booking], books: _Books
) -> None:
    """Umbuchungen zwischen Anlagekonten, deren Text die Zugangsbuchung mit Beleg nennt.

    Die Zugangsbuchung muss das abgebende Konto mindestens in dieser Höhe im Soll haben. Ohne
    diesen Bezug bleibt die Umbuchung unter den fehlenden Belegen.
    """
    transfers = {
        booking.row.id: _named_entries(booking.row)
        for booking in bookings
        if booking.kind == KIND_BOOKING
        and all(books.is_fixed_asset(line.account) for line in booking.row.lines)
        and _net(booking.row.lines) == ZERO
    }
    sources = _entries_by_number(
        session,
        company_id,
        set().union(*transfers.values()),
        JournalEntry.id.in_(_with_document(company_id)),
    )
    for booking in bookings:
        named = [
            sources[number]
            for number in sorted(transfers.get(booking.row.id, ()))
            if number in sources and sources[number].id < booking.row.id
        ]
        taken = {key: -net for key, net in books.costs(booking.row).items() if net < 0}
        acquired = [(row, books.costs(row)) for row in named]
        if taken and all(
            sum((costs.get(account_id, ZERO) for _row, costs in acquired), ZERO) >= amount
            for account_id, amount in taken.items()
        ):
            booking.kind = KIND_TRANSFER
            booking.document_entries = [row for row, costs in acquired if costs.keys() & taken]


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


def _row_brief(row: JournalEntry) -> dict[str, Any]:
    return {
        "id": row.id,
        "posting_number": row.posting_number,
        "entry_date": row.entry_date.isoformat(),
        "amount": str(sum((line.debit_amount for line in row.lines), ZERO)),
    }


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
        return _PROBLEM_GERMAN_INPUT_TAX
    return _PROBLEM_NO_TAX


def _is_rebooked(
    entry: JournalEntry,
    purchase: JournalEntry,
    account_id: int,
    costs: dict[str, dict[int, Decimal]],
) -> bool:
    """Nimmt ``entry`` den Aufwand des Einkaufs genau in seiner Höhe von diesem Konto?"""

    def cost(numbers: Iterable[str]) -> Decimal:
        return sum((costs[number].get(account_id, ZERO) for number in numbers), ZERO)

    lines = [line for line in entry.lines if line.account_id == account_id]
    names = {line.id: posting_numbers(line.description) & costs.keys() for line in lines}
    own = [line for line in lines if purchase.posting_number in names[line.id]]
    if own:
        return -_net(own) == cost(set().union(*(names[line.id] for line in own)))
    if -_net(lines) == cost(costs):
        return True
    # Je Einkauf eine Zeile ohne eigene Nummer, daneben anderes auf demselben Konto
    amount = cost([purchase.posting_number])
    same = sum(1 for values in costs.values() if values.get(account_id) == amount)
    return same <= sum(1 for line in lines if not names[line.id] and -_net([line]) == amount)


def _caught_up(
    entry: JournalEntry, purchases: dict[str, JournalEntry], books: _Books
) -> set[int]:
    """Einkäufe, deren Steuer nach § 13b UStG diese Buchung nachholt.

    ``purchases`` sind die in ihrem Text genannten Buchungen. Der Aufwand muss genau in Höhe des
    Einkaufs auf ein § 13b-Konto umgebucht sein oder dort stehen bleiben, wo er war. Die
    Umsatzsteuer der Buchung muss zur Summe passen. Passt etwas nicht, gilt nichts als nachgeholt.
    """
    costs = {number: books.costs(row) for number, row in purchases.items()}
    accounts = {line.account_id: line.account for line in entry.lines}
    base = _net(line for line in entry.lines if books.is_reverse_charge_cost(line.account))
    covered = set()
    for number, purchase in purchases.items():
        complete = bool(costs[number])
        for account_id, amount in costs[number].items():
            account = accounts.get(account_id)
            if account is None or books.is_reverse_charge_cost(account):
                base += amount
            else:
                complete &= _is_rebooked(entry, purchase, account_id, costs)
        if complete:
            covered.add(purchase.id)

    def tax(kind: str) -> dict[int, tuple[Decimal, Decimal]]:
        return {
            account_id: (
                _net(line for line in entry.lines if line.account_id == account_id),
                (account.rate or _REDUCED_RATE) / 100,
            )
            for account_id, account in books.reverse_charge_accounts(kind).items()
            if account_id in accounts
        }

    output, deducted = tax(TAX_KIND_OUTPUT), tax(TAX_KIND_INPUT)
    owed = -sum((amount for amount, _rate in output.values()), ZERO)
    input_tax = sum((amount for amount, _rate in deducted.values()), ZERO)
    if not output or owed <= 0 or not ZERO <= input_tax <= owed:
        return set()
    taxed = -sum((amount / rate for amount, rate in output.values()), ZERO)
    # Jeder Einkauf kann für sich gerundet sein.
    tolerance = HALF_CENT * (len(purchases) + 1) / min(rate for _amount, rate in output.values())
    return covered if abs(taxed - base) <= tolerance else set()


@dataclass(slots=True)
class _CatchUp:
    """Buchung, die § 13b für genannte Einkäufe nachholt."""

    row: JournalEntry
    purchases: list[JournalEntry]
    # Sie enthält nichts außer diesen Einkäufen.
    nothing_else: bool


def _nothing_else(entry: JournalEntry, purchases: list[JournalEntry], books: _Books) -> bool:
    """Besteht die Buchung nur aus § 13b-Steuer und dem umgebuchten Aufwand der Einkäufe?"""
    tax_accounts = {
        *books.reverse_charge_accounts(TAX_KIND_INPUT),
        *books.reverse_charge_accounts(TAX_KIND_OUTPUT),
    }
    costs: dict[int, Decimal] = defaultdict(lambda: ZERO)
    for purchase in purchases:
        for account_id, amount in books.costs(purchase).items():
            costs[account_id] += amount
    rest: dict[int, Decimal] = defaultdict(lambda: ZERO)
    for line in entry.lines:
        if line.account_id not in tax_accounts and not books.is_reverse_charge_cost(line.account):
            rest[line.account_id] += line.credit_amount - line.debit_amount
    return all(costs.get(account_id) == amount for account_id, amount in rest.items())


def _catch_ups(
    session: Session, company_id: int, bookings: list[_Booking], books: _Books
) -> list[_CatchUp]:
    """Buchungen, die § 13b für Einkäufe nachholen und deren Nummern nennen.

    Gesucht wird bis heute, nicht nur bis zum Ende des Zeitraums: Die Sammelbuchung folgt oft erst
    am Ende des Quartals.
    """
    tax_accounts = books.reverse_charge_accounts(TAX_KIND_OUTPUT)
    if not bookings or not tax_accounts:
        return []
    rows = list(
        session.execute(
            select(JournalEntry)
            .where(
                JournalEntry.company_id == company_id,
                JournalEntry.id >= min(booking.row.id for booking in bookings),
                JournalEntry.id.in_(
                    select(JournalEntryLine.journal_entry_id).where(
                        JournalEntryLine.account_id.in_(tax_accounts)
                    )
                ),
                *_not_reversed(),
            )
            .options(selectinload(JournalEntry.lines).selectinload(JournalEntryLine.account))
            .order_by(JournalEntry.id)
        ).scalars()
    )
    named = {row.id: _named_entries(row) for row in rows}
    entries = _entries_by_number(session, company_id, set().union(*named.values()))
    found = []
    for row in rows:
        purchases = {
            number: entries[number]
            for number in named[row.id]
            if number in entries
            and entries[number].id < row.id
            and not any(line.account_id in tax_accounts for line in entries[number].lines)
        }
        covered = _caught_up(row, purchases, books)
        if covered:
            caught_up = [
                purchase for _number, purchase in sorted(purchases.items())
                if purchase.id in covered
            ]
            complete = len(caught_up) == len(purchases)
            found.append(
                _CatchUp(row, caught_up, complete and _nothing_else(row, caught_up, books))
            )
    return found


def _rows_by_purchase(catch_ups: list[_CatchUp]) -> dict[int, list[JournalEntry]]:
    found: dict[int, list[JournalEntry]] = defaultdict(list)
    for catch_up in catch_ups:
        for purchase in catch_up.purchases:
            found[purchase.id].append(catch_up.row)
    return found


def _mark_catch_up_transfers(
    session: Session, company_id: int, bookings: list[_Booking], catch_ups: list[_CatchUp]
) -> None:
    """Nachholbuchungen, deren Belege an den Einkäufen hängen, sind Umbuchungen.

    Fehlt ein Beleg, enthält die Buchung noch anderes oder holt eine zweite dasselbe nach, bleibt
    sie unter den fehlenden Belegen.
    """
    rows = _rows_by_purchase(catch_ups)
    documented = set(
        session.execute(
            _with_document(company_id).where(Document.journal_entry_id.in_(list(rows)))
        ).scalars()
    )
    settled = {
        catch_up.row.id: catch_up.purchases
        for catch_up in catch_ups
        if catch_up.nothing_else
        and all(
            purchase.id in documented and len(rows[purchase.id]) == 1
            for purchase in catch_up.purchases
        )
    }
    for booking in bookings:
        if booking.kind == KIND_BOOKING and booking.row.id in settled:
            booking.kind = KIND_TRANSFER
            booking.document_entries = settled[booking.row.id]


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
    company: Company, bookings: list[_Booking], books: _Books, catch_ups: list[_CatchUp]
) -> tuple[list[dict[str, Any]], list[dict[str, Any]], dict[str, int]]:
    """Offene Treffer, nachgeholte Einkäufe und die Zahl der unauffälligen Buchungen."""
    small_business = bool(company.is_small_business)
    items: list[dict[str, Any]] = []
    without_tax: set[int] = set()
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
        if problem == _PROBLEM_NO_TAX:
            without_tax.add(booking.row.id)
        items.append(
            {
                "direction": direction,
                "country": country,
                "sign": sign,
                "problem": problem,
                "entry": booking.brief(),
            }
        )
    found = _rows_by_purchase(catch_ups)
    still_open, caught_up = [], []
    for item in items:
        entry_id = item["entry"]["id"]
        rows = found.get(entry_id, []) if entry_id in without_tax else []
        if len(rows) != 1:
            if rows:
                listed = ", ".join(row.posting_number for row in rows)
                item["problem"] = (
                    f"Mehrere Buchungen holen die Steuer nach § 13b UStG nach: {listed}. Bitte "
                    "prüfen, ob sie doppelt gebucht ist."
                )
            still_open.append(item)
            continue
        (row,) = rows
        del item["problem"]
        item["note"] = f"durch {row.posting_number} nachgeholt"
        item["caught_up_by"] = _row_brief(row)
        caught_up.append(item)
    return still_open, caught_up, fine


def _successors(assets: Iterable[FixedAsset]) -> dict[int, FixedAsset]:
    """Storniertes Anlagegut → das eine, das unter neuer Nummer an seine Stelle trat.

    Bezeichnung, Anschaffungskosten und Anschaffungsdatum müssen übereinstimmen. Gibt es mehrere
    gleiche, etwa zwei gleiche Stühle, bleibt die Zuordnung offen.
    """
    alike: dict[tuple, list[FixedAsset]] = defaultdict(list)
    for asset in assets:
        name = " ".join(asset.name.split()).casefold()
        alike[(name, asset.acquisition_cost, asset.acquisition_date)].append(asset)
    found = {}
    for group in alike.values():
        if len(group) == 2:
            old, new = sorted(group, key=lambda asset: asset.id)
            if old.status == "cancelled" and new.status != "cancelled":
                found[old.id] = new
    return found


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
    successors = _successors(assets.values())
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
        successor = successors.get(asset_id)
        later = [
            entry_id
            for entry_id, day in entries_by_asset.get(successor.id if successor else asset_id, [])
            if entry_id > booking.row.id
            and original is not None
            and abs((day - original.entry_date).days) <= SAME_YEAR_DAYS
        ]
        wanted[booking.row.id] = (asset_id, min(later, default=None))
    related |= load({new for _asset, new in wanted.values() if new})

    def brief(entry_id: int | None) -> dict[str, Any] | None:
        row = related.get(entry_id)
        return None if row is None else _row_brief(row)

    def asset_brief(asset: FixedAsset) -> dict[str, Any]:
        return {"id": asset.id, "number": asset.asset_number, "name": asset.name}

    items = []
    for booking in reversals:
        asset_id, new_id = wanted[booking.row.id]
        item = {"reversal": booking.brief(), "original": brief(booking.row.reversal_of_id)}
        if asset_id in assets:
            successor = successors.get(asset_id)
            item["asset"] = asset_brief(assets[asset_id])
            # ``rebooking`` gehört immer zu ``asset``, die AfA des Nachfolgers steht bei ihm.
            item["rebooking"] = None if successor else brief(new_id)
            item["successor_asset"] = (
                {**asset_brief(successor), "rebooking": brief(new_id)} if successor else None
            )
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
    _mark_asset_transfers(session, company.id, loaded, books)
    catch_ups = _catch_ups(session, company.id, loaded, books)
    _mark_catch_up_transfers(session, company.id, loaded, catch_ups)
    current = [booking for booking in loaded if booking.row.entry_date >= date_from]
    duplicates, told_apart = _duplicates(loaded, date_from)
    foreign, caught_up, fine = _foreign_partners(company, current, books, catch_ups)
    undocumented = [booking for booking in reversed(current) if not booking.documents]
    groups: dict[str, list[dict[str, Any]]] = {
        "duplicates": duplicates,
        "missing_documents": [
            booking.brief() for booking in undocumented if booking.kind == KIND_BOOKING
        ],
        "foreign_partners": foreign,
        "foreign_partners_caught_up": caught_up,
        "reversals": _reversals(session, company.id, current, books),
    }
    for group, kind in WITHOUT_DOCUMENT.items():
        groups[group] = [booking.brief() for booking in undocumented if booking.kind == kind]

    notes = [
        f"Doppelbuchungen: gleicher Betrag, höchstens {DUPLICATE_DAYS} Tage Abstand oder gleiche "
        f"Rechnungsnummer in den {REFERENCE_LOOKBACK_DAYS} Tagen vor dem Zeitraum. Stornierte "
        "Buchungen zählen nicht.",
        "Zahlungen belegt der Kontoauszug; zu Umbuchungen, Abschreibungen, Stornos und "
        "automatischen Buchungen ist kein eigener Beleg nötig. Umbuchungen zwischen Anlagekonten "
        "zählen dazu, wenn ihr Text die Nummer der Zugangsbuchung mit Beleg nennt, ebenso eine "
        "Buchung, die nur § 13b nachholt, wenn alle genannten Einkäufe Belege haben.",
    ]
    if caught_up:
        notes.append(
            "§ 13b nachgeholt: Die spätere Buchung nennt die Nummer des Einkaufs, Aufwand und "
            "Umsatzsteuer passen. Ob sie im richtigen Voranmeldungszeitraum liegt, ist nicht "
            "geprüft."
        )
    if any(item.get("successor_asset") for item in groups["reversals"]):
        notes.append(
            "Nachfolger eines stornierten Anlageguts: das einzige mit gleicher Bezeichnung, "
            "gleichen Anschaffungskosten und gleichem Anschaffungsdatum."
        )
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
