"""Liquiditätsvorschau: voraussichtlicher Kontostand je Woche, vom Programm gerechnet.

Ausgangspunkt ist der Buchsaldo der Geldkonten zuzüglich der Bankumsätze, die noch nicht gebucht
sind. Dazu kommen nach Fälligkeit offene Posten, Löhne samt Abgaben, Umsatzsteuer und Zahlungen,
die bisher monatlich wiederkehrten.

Die Vorschau rechnet vorsichtig: Überfällige Forderungen, Steuererstattungen und regelmäßige
Eingänge stehen gesondert (``uncertain``) und nicht im Verlauf. Jede Zahlung nennt ihre Grundlage:
``gebucht`` (steht in den Büchern) oder ``geschaetzt`` (aus der Vergangenheit fortgeschrieben).
"""

from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass
from datetime import date, timedelta
from decimal import Decimal
from typing import Any

from sqlalchemy import func, or_, select
from sqlalchemy.orm import Session, selectinload

from app.services.bank_proposals import open_item_suggestions, partner_matches
from app.services.dashboard import bank_account_rows
from app.services.tax_deadlines import (
    KIND_VAT,
    STATUS_OPEN,
    STATUS_RUNNING,
    tax_deadlines,
)
from app.services.wage_tax_returns import wage_tax_due_date
from app.services.workdays import add_months, month_end, social_security_due_date
from domain.formatting import format_amount
from domain.models import (
    SUBLEDGER_CREDITOR,
    Account,
    BankTransaction,
    Company,
    JournalEntry,
    JournalEntryLine,
    OpenItem,
    PayrollRun,
    PayrollRunLine,
)

ZERO = Decimal("0.00")
DEFAULT_WEEKS = 8
MAX_WEEKS = 26
BOOKED, ESTIMATED = "gebucht", "geschaetzt"
STALE_BANK_DAYS = 7
SAME_PAYMENT_DAYS = 5
RECURRING_LOOKBACK_DAYS = 120
RECURRING_GAP = range(25, 37)
RECURRING_TOLERANCE = Decimal("0.20")


class LiquidityError(ValueError):
    """Die Vorschau lässt sich so nicht rechnen."""


@dataclass(frozen=True, slots=True)
class Flow:
    due_date: date
    # positiv = Einzahlung, negativ = Auszahlung
    amount: Decimal
    text: str
    kind: str
    basis: str

    def as_dict(self) -> dict[str, Any]:
        return {
            "due_date": self.due_date.isoformat(),
            "amount": str(self.amount),
            "text": self.text,
            "kind": self.kind,
            "basis": self.basis,
        }


def _open_transactions(session: Session, company: Company) -> list[BankTransaction]:
    return list(
        session.scalars(
            select(BankTransaction)
            .where(
                BankTransaction.company_id == company.id,
                BankTransaction.status == "open",
                or_(
                    BankTransaction.currency_code.is_(None),
                    BankTransaction.currency_code == company.currency_code,
                ),
            )
            .order_by(BankTransaction.booking_date, BankTransaction.id)
        )
    )


def _not_yet_in_books(
    session: Session, company_id: int, transactions: list[BankTransaction]
) -> list[BankTransaction]:
    """Offene Umsätze ohne die, deren Zahlung schon gebucht, aber nicht zugeordnet ist.

    Sonst zählte dieselbe Zahlung im Buchsaldo und als offener Umsatz.
    """
    if not transactions:
        return []
    window = timedelta(days=SAME_PAYMENT_DAYS)
    linked = select(BankTransaction.journal_entry_id).where(
        BankTransaction.company_id == company_id, BankTransaction.journal_entry_id.is_not(None)
    )
    reversed_ids = select(JournalEntry.reversal_of_id).where(
        JournalEntry.company_id == company_id, JournalEntry.reversal_of_id.is_not(None)
    )
    booked = [
        [entry_id, account_id, day, Decimal(debit) - Decimal(credit)]
        for entry_id, account_id, day, debit, credit in session.execute(
            select(
                JournalEntry.id,
                JournalEntryLine.account_id,
                JournalEntry.entry_date,
                func.sum(JournalEntryLine.debit_amount),
                func.sum(JournalEntryLine.credit_amount),
            )
            .join(JournalEntry, JournalEntry.id == JournalEntryLine.journal_entry_id)
            .where(
                JournalEntry.company_id == company_id,
                JournalEntry.entry_date >= transactions[0].booking_date - window,
                JournalEntryLine.account_id.in_({row.bank_account_id for row in transactions}),
                JournalEntry.id.not_in(linked),
                JournalEntry.id.not_in(reversed_ids),
                JournalEntry.reversal_of_id.is_(None),
            )
            .group_by(JournalEntry.id, JournalEntryLine.account_id, JournalEntry.entry_date)
        )
    ]
    rest = []
    for row in transactions:
        twin = next(
            (
                item
                for item in booked
                if item[1] == row.bank_account_id
                and item[3] == row.amount
                and abs(item[2] - row.booking_date) <= window
            ),
            None,
        )
        if twin is None:
            rest.append(row)
        else:
            booked.remove(twin)
    return rest


def _paid_open_items(session: Session, transactions: list[BankTransaction]) -> set[int]:
    """Offene Posten, deren Zahlung als offener Umsatz schon auf dem Konto ist."""
    if not transactions:
        return set()
    matches = partner_matches(session=session, transactions=transactions)
    suggestions = open_item_suggestions(
        session=session, transactions=transactions, matches=matches
    )
    paid: set[int] = set()
    for row in transactions:
        for suggestion in suggestions.get(row.id, []):
            if suggestion.item.id not in paid:
                paid.add(suggestion.item.id)
                break
    return paid


def _account_credit(session: Session, account_ids: set[int]) -> dict[int, Decimal]:
    """Haben-Saldo je Verbindlichkeitskonto."""
    if not account_ids:
        return {}
    return {
        account_id: Decimal(credit) - Decimal(debit)
        for account_id, debit, credit in session.execute(
            select(
                JournalEntryLine.account_id,
                func.coalesce(func.sum(JournalEntryLine.debit_amount), 0),
                func.coalesce(func.sum(JournalEntryLine.credit_amount), 0),
            )
            .where(JournalEntryLine.account_id.in_(account_ids))
            .group_by(JournalEntryLine.account_id)
        )
    }


def _unscheduled_payables(session: Session, company_id: int) -> Decimal:
    """Gebuchte Lieferantenschulden ohne offenen Posten; ihre Fälligkeit ist unbekannt."""
    accounts = set(
        session.scalars(
            select(Account.id).where(
                Account.company_id == company_id, Account.subledger == SUBLEDGER_CREDITOR
            )
        )
    )
    booked = sum(_account_credit(session, accounts).values(), ZERO)
    listed = session.scalar(
        select(func.coalesce(func.sum(OpenItem.open_amount), 0)).where(
            OpenItem.company_id == company_id,
            OpenItem.status == "open",
            OpenItem.item_type == "payable",
        )
    )
    return max(booked - Decimal(listed), ZERO).quantize(ZERO)


def _name_key(text: str | None) -> str:
    return " ".join((text or "").casefold().split())


def _payroll_flows(
    session: Session,
    company: Company,
    as_of: date,
    end: date,
    transactions: list[BankTransaction],
) -> tuple[list[Flow], set[str], list[str]]:
    """Löhne, Lohnsteuer und Sozialabgaben: offene Beträge und Fortschreibung des letzten Laufs."""
    runs = list(
        session.scalars(
            select(PayrollRun)
            .where(PayrollRun.company_id == company.id)
            .options(selectinload(PayrollRun.lines).selectinload(PayrollRunLine.employee))
            .order_by(PayrollRun.payment_date, PayrollRun.id)
        )
    )
    if not runs:
        return [], set(), []
    employees = {line.employee for run in runs for line in run.lines}
    names = {
        _name_key(name)
        for person in employees
        for name in (
            f"{person.first_name} {person.last_name}",
            f"{person.last_name} {person.first_name}",
            f"{person.last_name}, {person.first_name}",
        )
    }

    def parts(run: PayrollRun) -> dict[str, Decimal]:
        return {
            "net": Decimal(run.net_total),
            "tax": Decimal(run.wage_tax_total)
            + Decimal(run.church_tax_total)
            + Decimal(run.solidarity_surcharge_total),
            "social": Decimal(run.employee_social_security_total)
            + Decimal(run.employer_social_security_total),
        }

    def due(part: str, run_date: date) -> date:
        if part == "tax":
            return wage_tax_due_date(month_end(run_date))
        if part == "social":
            return social_security_due_date(run_date)
        return run_date

    labels = {"net": "Nettolohn", "tax": "Lohnsteuer", "social": "Sozialversicherung"}
    accounts = {
        "net": {p.payroll_liability_account_id for p in employees},
        "tax": {p.wage_tax_liability_account_id for p in employees},
        "social": {p.social_security_liability_account_id for p in employees},
    }
    balances = _account_credit(session, set().union(*accounts.values()))
    outgoing = [row for row in transactions if row.amount < 0]
    flows: list[Flow] = []
    posted = [run for run in runs if run.status == "posted"]
    for part in labels:
        remaining = sum((balances.get(key, ZERO) for key in accounts[part]), ZERO)
        if part == "net":
            # Schon überwiesen, nur noch nicht gebucht.
            remaining += sum(
                (row.amount for row in outgoing if _name_key(row.counterparty) in names), ZERO
            )
        # Offen sind die jüngsten Läufe; ältere wurden zuerst bezahlt.
        for run in reversed(posted):
            amount = min(parts(run)[part], remaining)
            if amount <= ZERO:
                break
            remaining -= amount
            if part != "net" and any(-row.amount == amount for row in outgoing):
                continue
            day = due(part, run.payment_date)
            late = " (überfällig)" if day < as_of else ""
            flows.append(
                Flow(
                    max(day, as_of),
                    -amount,
                    f"{labels[part]} {run.period_label}{late}",
                    "lohn",
                    BOOKED,
                )
            )
    drafts = [run for run in runs if run.status != "posted"]
    for run in drafts:
        for part, amount in parts(run).items():
            if amount > ZERO:
                day = max(due(part, run.payment_date), as_of)
                flows.append(
                    Flow(
                        day,
                        -amount,
                        f"{labels[part]} {run.period_label} (Entwurf)",
                        "lohn",
                        ESTIMATED,
                    )
                )
    last = runs[-1]
    notes = []
    # Ein lange zurückliegender letzter Lauf heißt: Es wird kein Lohn mehr gezahlt.
    if (as_of - last.payment_date).days <= 62:
        step = 1
        at_month_end = last.payment_date == month_end(last.payment_date)
        while True:
            day = add_months(last.payment_date.replace(day=1), step)
            day = month_end(day) if at_month_end else add_months(last.payment_date, step)
            if day.replace(day=1) > end:
                break
            for part, amount in parts(last).items():
                target = due(part, day)
                if amount > ZERO and as_of <= target <= end:
                    flows.append(
                        Flow(target, -amount, f"{labels[part]} {day:%m/%Y}", "lohn", ESTIMATED)
                    )
            step += 1
        notes.append(f"Löhne sind in Höhe des Laufs {last.period_label} fortgeschrieben.")
    return flows, names, notes


def _payroll_transactions(session: Session, company_id: int) -> set[int]:
    """Umsätze, die gegen Lohnverbindlichkeiten gebucht sind; Löhne stehen schon im Verlauf."""
    accounts = (
        select(JournalEntryLine.account_id)
        .join(PayrollRun, PayrollRun.journal_entry_id == JournalEntryLine.journal_entry_id)
        .where(PayrollRun.company_id == company_id, JournalEntryLine.credit_amount > 0)
    )
    return set(
        session.scalars(
            select(BankTransaction.id)
            .join(
                JournalEntryLine,
                JournalEntryLine.journal_entry_id == BankTransaction.journal_entry_id,
            )
            .where(
                BankTransaction.company_id == company_id,
                JournalEntryLine.account_id.in_(accounts),
            )
        )
    )


def _recurring(
    session: Session, company: Company, as_of: date, end: date, *, skip_names: set[str]
) -> tuple[list[Flow], list[Flow]]:
    """Monatlich wiederkehrende Zahlungen: (Auszahlungen, Einzahlungen).

    Als monatlich gilt, was von derselben Gegenseite mindestens zweimal im Abstand von rund einem
    Monat mit ähnlichem Betrag kam. Fortgeschrieben wird der letzte Betrag.
    """
    skip_ids = _payroll_transactions(session, company.id)
    groups: dict[tuple[str, bool], list[BankTransaction]] = defaultdict(list)
    for row in session.scalars(
        select(BankTransaction)
        .where(
            BankTransaction.company_id == company.id,
            BankTransaction.booking_date >= as_of - timedelta(days=RECURRING_LOOKBACK_DAYS),
            BankTransaction.booking_date <= as_of,
            or_(
                BankTransaction.currency_code.is_(None),
                BankTransaction.currency_code == company.currency_code,
            ),
        )
        .order_by(BankTransaction.booking_date, BankTransaction.id)
    ):
        name = _name_key(row.counterparty)
        # Steuern stehen als Anmeldung im Verlauf, nicht noch einmal als Gewohnheit.
        if not name or name in skip_names or row.id in skip_ids or "finanzamt" in name:
            continue
        groups[name, row.amount > 0].append(row)
    waiting = {
        _name_key(item.partner.name if item.partner else item.counterparty)
        for item in session.scalars(
            select(OpenItem).where(OpenItem.company_id == company.id, OpenItem.status == "open")
        )
    }
    outgoing: list[Flow] = []
    incoming: list[Flow] = []
    for (name, is_incoming), rows in groups.items():
        last = rows[-1]
        monthly = any(
            (last.booking_date - row.booking_date).days in RECURRING_GAP
            and abs(row.amount - last.amount) <= abs(last.amount) * RECURRING_TOLERANCE
            for row in rows[:-1]
        )
        if not monthly or (as_of - last.booking_date).days > max(RECURRING_GAP):
            continue
        # Die nächste Rechnung steht schon als offener Posten im Verlauf.
        step = 2 if name in waiting else 1
        while (day := add_months(last.booking_date, step)) <= end:
            flow = Flow(
                max(day, as_of),
                last.amount,
                f"{last.counterparty} (monatlich)",
                "regelmaessig",
                ESTIMATED,
            )
            (incoming if is_incoming else outgoing).append(flow)
            step += 1
    return outgoing, incoming


def liquidity_forecast(
    session: Session, company: Company, *, weeks: int = DEFAULT_WEEKS, as_of: date | None = None
) -> dict[str, Any]:
    if not 1 <= weeks <= MAX_WEEKS:
        raise LiquidityError(f"weeks muss zwischen 1 und {MAX_WEEKS} liegen.")
    as_of = as_of or date.today()
    end = as_of + timedelta(days=7 * weeks - 1)
    accounts = bank_account_rows(session, company.id)
    book_balance = sum((row["book_balance"] for row in accounts), ZERO)
    transactions = _open_transactions(session, company)
    pending = _not_yet_in_books(session, company.id, transactions)
    pending_total = sum((row.amount for row in pending), ZERO)

    notes: list[str] = []
    latest = max(
        (row["latest_booking_date"] for row in accounts if row["latest_booking_date"]),
        default=None,
    )
    if latest is None:
        notes.append("Es sind keine Kontoumsätze eingelesen; der Startwert ist der Buchsaldo.")
    elif (as_of - latest).days > STALE_BANK_DAYS:
        notes.append(
            f"Der letzte Kontoumsatz ist vom {latest:%d.%m.%Y}. Neuere Zahlungen fehlen im "
            "Startwert."
        )

    flows: list[Flow] = []
    uncertain: list[Flow] = []
    paid = _paid_open_items(session, transactions)
    for item in session.scalars(
        select(OpenItem)
        .where(OpenItem.company_id == company.id, OpenItem.status == "open")
        .options(selectinload(OpenItem.partner))
        .order_by(OpenItem.due_date, OpenItem.id)
    ):
        if item.id in paid:
            continue
        name = item.partner.name if item.partner else item.counterparty
        text = " ".join(part for part in (item.reference, name) if part)
        due = item.due_date or as_of
        if item.item_type == "receivable":
            if due < as_of:
                uncertain.append(
                    Flow(due, item.open_amount, f"{text} (überfällig)", "forderung", BOOKED)
                )
            else:
                flows.append(Flow(due, item.open_amount, text, "forderung", BOOKED))
        else:
            late = " (überfällig)" if due < as_of else ""
            flows.append(
                Flow(max(due, as_of), -item.open_amount, text + late, "verbindlichkeit", BOOKED)
            )

    payroll, names, payroll_notes = _payroll_flows(session, company, as_of, end, transactions)
    flows += payroll
    notes += payroll_notes

    saved_late = False
    for deadline in tax_deadlines(session, company, as_of=as_of)["deadlines"]:
        if deadline.kind != KIND_VAT or not deadline.amount:
            continue
        text = f"Umsatzsteuer {deadline.period}"
        if deadline.amount < ZERO:
            if deadline.status in (STATUS_OPEN, STATUS_RUNNING):
                uncertain.append(
                    Flow(
                        deadline.due_date,
                        -deadline.amount,
                        f"{text} (Erstattung)",
                        "steuer",
                        ESTIMATED,
                    )
                )
            continue
        if deadline.days_left < 0:
            if deadline.status != STATUS_OPEN:
                saved_late = True
                continue
            text += " (überfällig)"
        flows.append(
            Flow(
                max(deadline.due_date, as_of),
                -deadline.amount,
                text,
                "steuer",
                ESTIMATED if deadline.status == STATUS_RUNNING else BOOKED,
            )
        )
    if saved_late:
        notes.append(
            "Umsatzsteuer für bereits festgehaltene Zeiträume mit abgelaufener Frist gilt als "
            "bezahlt."
        )

    recurring, recurring_in = _recurring(session, company, as_of, end, skip_names=names)
    flows += recurring
    uncertain += recurring_in
    notes.append(
        "Nicht enthalten: neue Aufträge und Einkäufe, Ertragsteuer-Vorauszahlungen, Darlehen, "
        "Privatentnahmen und Zahlungen, die nicht monatlich wiederkehren."
    )

    flows = sorted(
        (flow for flow in flows if flow.due_date <= end),
        key=lambda flow: (flow.due_date, flow.amount, flow.text),
    )
    start_balance = (book_balance + pending_total).quantize(ZERO)
    rows = []
    balance = start_balance
    for index in range(weeks):
        first = as_of + timedelta(days=7 * index)
        last = first + timedelta(days=6)
        week = [flow for flow in flows if first <= flow.due_date <= last]
        receipts = sum((flow.amount for flow in week if flow.amount > 0), ZERO)
        payments = -sum((flow.amount for flow in week if flow.amount < 0), ZERO)
        rows.append(
            {
                "week": index + 1,
                "date_from": first.isoformat(),
                "date_to": last.isoformat(),
                "opening_balance": str(balance),
                "receipts": str(receipts),
                "payments": str(payments),
                "closing_balance": str(balance + receipts - payments),
                "flows": [flow.as_dict() for flow in week],
            }
        )
        balance += receipts - payments
    lowest = min(rows, key=lambda row: Decimal(row["closing_balance"]))
    unscheduled = _unscheduled_payables(session, company.id)
    lowest_with_unscheduled = Decimal(lowest["closing_balance"]) - unscheduled
    if unscheduled:
        notes.append(
            f"Auf den Lieferantenkonten stehen {format_amount(unscheduled)} "
            f"{company.currency_code} ohne offenen Posten. Ohne Fälligkeit sind sie nicht "
            "eingerechnet. Würden sie bis zum niedrigsten Stand bezahlt, läge er bei "
            f"{format_amount(lowest_with_unscheduled)} {company.currency_code}."
        )
    return {
        "company_id": company.id,
        "currency_code": company.currency_code,
        "as_of": as_of.isoformat(),
        "date_to": end.isoformat(),
        "latest_bank_date": latest.isoformat() if latest else None,
        "book_balance": str(book_balance.quantize(ZERO)),
        "unbooked_transactions": {"count": len(pending), "total": str(pending_total)},
        "start_balance": str(start_balance),
        "weeks": rows,
        "end_balance": str(balance),
        "lowest": {"week": lowest["week"], "balance": lowest["closing_balance"]},
        "unscheduled_payables": str(unscheduled),
        "lowest_with_unscheduled": str(lowest_with_unscheduled),
        "uncertain": [flow.as_dict() for flow in sorted(uncertain, key=lambda f: f.due_date)],
        "notes": notes,
    }
