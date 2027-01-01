"""Dashboard-Kennzahlen: offene Aufgaben, Bankstände und Ergebnis einer Gesellschaft.

Gemeinsame Grundlage für die Dashboard-Seite, ``GET /api/v1/dashboard`` und das
MCP-Tool ``get_dashboard`` (u. a. Startbildschirm und Widgets der iOS-App).
"""

from __future__ import annotations

from datetime import date
from decimal import Decimal
from typing import Any

from sqlalchemy import case, func, or_, select
from sqlalchemy.orm import Session

from app.services.account_chart_check import detect_company_chart
from app.services.document_mailbox import mailbox_failing
from app.services.elster_postbox import unseen_postbox_count
from app.services.elster_postbox_auto import auto_fetch_failing
from app.services.journal_entries import SOURCE_CARRYFORWARD
from app.services.journal_templates import due_templates
from app.services.reports import (
    REVENUE_ACCOUNT_TYPES,
    balance_sheet_for_company,
    fiscal_year_for_date,
    income_statement_conditions,
    income_statement_for_company,
)
from app.services.scoping import scoped_select
from domain.models import (
    Account,
    AgentProposal,
    BankTransaction,
    Company,
    Document,
    FinTSConnection,
    JournalEntry,
    JournalEntryLine,
    OpenBankingConnection,
    OpenItem,
    Period,
    ReceiptMatchSuggestion,
)

ZERO = Decimal("0.00")
# So viele offene Fristen zeigt das Dashboard.
DEADLINE_LIMIT = 4

# Geldkonten (Kasse, Postbank, Bank) je Kontenrahmen. Geldtransit (SKR03 1360,
# SKR04 1460) liegt außerhalb: ein Verrechnungskonto, kein Bankkonto.
MONEY_ACCOUNT_RANGES = {"skr03": (1000, 1299), "skr04": (1600, 1899)}


def count_rows(session: Session, stmt) -> int:
    return session.execute(select(func.count()).select_from(stmt.subquery())).scalar_one()


def open_task_counts(session: Session, company_id: int) -> dict[str, int]:
    """Offene Aufgaben einer Gesellschaft (Dashboard-Kacheln, App-Inbox)."""
    return {
        "open_bank_transactions": count_rows(
            session,
            scoped_select(BankTransaction, company_id=company_id).where(
                BankTransaction.status == "open"
            ),
        ),
        # Nur aktuelle Fassungen: Eine ersetzte Version bleibt sonst für immer
        # „ohne Buchung“, auch wenn ihre Nachfolgerin längst verknüpft ist.
        "unlinked_documents": count_rows(
            session,
            scoped_select(Document, company_id=company_id).where(
                Document.journal_entry_id.is_(None),
                Document.is_current.is_(True),
            ),
        ),
        "overdue_open_items": count_rows(
            session,
            scoped_select(OpenItem, company_id=company_id).where(
                OpenItem.status == "open",
                OpenItem.due_date.is_not(None),
                OpenItem.due_date < date.today(),
            ),
        ),
        "pending_match_suggestions": count_rows(
            session,
            scoped_select(ReceiptMatchSuggestion, company_id=company_id).where(
                ReceiptMatchSuggestion.status == "offen"
            ),
        ),
        "agent_proposals": count_rows(
            session,
            scoped_select(AgentProposal, company_id=company_id).where(
                AgentProposal.status == "open"
            ),
        ),
        "due_templates": len(due_templates(session=session, company_id=company_id)),
        # Dokumente aus dem ELSTER-Postfach, die noch niemand als gelesen markiert hat.
        "elster_new_documents": unseen_postbox_count(session, company_id),
        # 1: Der tägliche Abruf des ELSTER-Postfachs ist eingeschaltet, läuft aber nicht.
        "elster_auto_fetch_failing": int(auto_fetch_failing(session, company_id)),
        # 1: Der automatische Abruf des Belegpostfachs ist eingeschaltet, läuft aber nicht.
        "document_mailbox_failing": int(mailbox_failing(session, company_id)),
    }


def _in_money_range(code: str, chart: str) -> bool:
    low, high = MONEY_ACCOUNT_RANGES[chart]
    return len(code) == 4 and code.isascii() and code.isdigit() and low <= int(code) <= high


def money_account_ids(session: Session, company_id: int) -> set[int]:
    """Konten, die als Bankkonten im Dashboard stehen.

    Das sind Konten mit importierten Umsätzen oder aktiver Bankverbindung (FinTS,
    Open Banking) und – bei erkennbarem Kontenrahmen – bebuchte, aktive Aktivkonten
    im Bereich der Geldkonten (SKR03 1000–1299, SKR04 1600–1899), etwa Tages- und
    Festgeld ohne Kontoauszugsimport. Ohne erkennbaren Kontenrahmen beweist die
    Nummer nichts (SKR04 1200 sind Forderungen); dann zählen nur die ersten beiden.
    """
    ids = set(
        session.execute(
            select(BankTransaction.bank_account_id)
            .where(BankTransaction.company_id == company_id)
            .distinct()
        ).scalars()
    )
    for connection in (FinTSConnection, OpenBankingConnection):
        ids.update(
            session.execute(
                select(connection.bank_account_id).where(
                    connection.company_id == company_id, connection.is_active.is_(True)
                )
            ).scalars()
        )
    chart = detect_company_chart(session=session, company_id=company_id)
    if chart in MONEY_ACCOUNT_RANGES:
        posted = (
            select(JournalEntryLine.account_id)
            .join(JournalEntry, JournalEntry.id == JournalEntryLine.journal_entry_id)
            .where(JournalEntry.company_id == company_id)
        )
        candidates = session.execute(
            select(Account).where(
                Account.company_id == company_id,
                Account.is_active.is_(True),
                Account.account_type == "asset",
                Account.subledger.is_(None),
                Account.id.in_(posted),
            )
        ).scalars()
        ids.update(account.id for account in candidates if _in_money_range(account.code, chart))
    return ids


def bank_account_rows(session: Session, company_id: int) -> list[dict[str, object]]:
    """Je Geldkonto: Buchsaldo, Summe der importierten Umsätze und letzte Bewegungen.

    Der Buchsaldo ist Soll − Haben aller Buchungen ohne Saldovorträge (die
    wiederholen nur die Vorjahre, deren Buchungen ohnehin mitzählen).
    """
    account_ids = money_account_ids(session, company_id)
    if not account_ids:
        return []
    book = {
        account_id: (Decimal(debit) - Decimal(credit), latest)
        for account_id, debit, credit, latest in session.execute(
            select(
                JournalEntryLine.account_id,
                func.coalesce(func.sum(JournalEntryLine.debit_amount), 0),
                func.coalesce(func.sum(JournalEntryLine.credit_amount), 0),
                func.max(JournalEntry.entry_date),
            )
            .join(JournalEntry, JournalEntry.id == JournalEntryLine.journal_entry_id)
            .where(
                JournalEntry.company_id == company_id,
                JournalEntry.source != SOURCE_CARRYFORWARD,
                JournalEntryLine.account_id.in_(account_ids),
            )
            .group_by(JournalEntryLine.account_id)
        ).all()
    }
    # Die Summe der Auszüge nur in Firmenwährung: Währungen lassen sich nicht addieren.
    company_currency = session.get(Company, company_id).currency_code
    statements = {
        row[0]: row[1:]
        for row in session.execute(
            select(
                BankTransaction.bank_account_id,
                func.count(),
                func.coalesce(
                    func.sum(
                        case(
                            (
                                or_(
                                    BankTransaction.currency_code.is_(None),
                                    BankTransaction.currency_code == company_currency,
                                ),
                                BankTransaction.amount,
                            ),
                            else_=0,
                        )
                    ),
                    0,
                ),
                func.sum(case((BankTransaction.status == "open", 1), else_=0)),
                func.max(BankTransaction.booking_date),
            )
            .where(
                BankTransaction.company_id == company_id,
                BankTransaction.bank_account_id.in_(account_ids),
            )
            .group_by(BankTransaction.bank_account_id)
        ).all()
    }
    accounts = session.execute(
        select(Account).where(Account.id.in_(account_ids)).order_by(Account.code)
    ).scalars()
    rows = []
    for account in accounts:
        book_balance, latest_entry = book.get(account.id, (ZERO, None))
        count, total, open_count, latest_booking = statements.get(account.id, (0, 0, 0, None))
        rows.append(
            {
                "account_id": account.id,
                "account_code": account.code,
                "account_name": account.name,
                "book_balance": Decimal(book_balance).quantize(ZERO),
                "statement_total": Decimal(total).quantize(ZERO),
                "transaction_count": int(count),
                "open_transactions": int(open_count or 0),
                "latest_booking_date": latest_booking,
                "latest_entry_date": latest_entry,
            }
        )
    return rows


def _same_day_last_year(day: date) -> date:
    try:
        return day.replace(year=day.year - 1)
    except ValueError:  # 29. Februar
        return day.replace(year=day.year - 1, day=28)


def _months(start: date, end: date) -> list[str]:
    """Kalendermonate ``JJJJ-MM`` von ``start`` bis ``end``."""
    result = []
    year, month = start.year, start.month
    while (year, month) <= (end.year, end.month):
        result.append(f"{year:04d}-{month:02d}")
        year, month = (year + 1, 1) if month == 12 else (year, month + 1)
    return result


def monthly_income(
    session: Session, company_id: int, date_from: date, date_to: date
) -> list[dict[str, Any]]:
    """Erträge und Aufwendungen je Kalendermonat, ohne Abschluss- und Vortragsbuchungen."""
    stmt = (
        select(
            JournalEntry.entry_date,
            Account.account_type,
            func.sum(JournalEntryLine.debit_amount),
            func.sum(JournalEntryLine.credit_amount),
        )
        .join(JournalEntryLine, JournalEntryLine.journal_entry_id == JournalEntry.id)
        .join(Account, Account.id == JournalEntryLine.account_id)
        .join(Period, Period.id == JournalEntry.period_id)
        .where(
            JournalEntry.company_id == company_id,
            JournalEntry.entry_date >= date_from,
            JournalEntry.entry_date <= date_to,
            Account.account_type.in_({*REVENUE_ACCOUNT_TYPES, "expense"}),
            *income_statement_conditions(include_closing_entries=False),
        )
        .group_by(JournalEntry.entry_date, Account.account_type)
    )
    months = {
        month: {"month": month, "revenue": ZERO, "expense": ZERO}
        for month in _months(date_from, date_to)
    }
    for day, account_type, debit, credit in session.execute(stmt):
        debit, credit = Decimal(debit or 0), Decimal(credit or 0)
        row = months[f"{day:%Y-%m}"]
        if account_type == "expense":
            row["expense"] += debit - credit
        else:
            row["revenue"] += credit - debit
    return list(months.values())


def upcoming_deadlines(session: Session, company_id: int, as_of: date) -> list[dict[str, Any]]:
    """Die nächsten noch nicht übermittelten Steueranmeldungen, überfällige zuerst."""
    # Erst hier: Die Fristen rechnen mit Diensten, die ihrerseits Berichte brauchen.
    from app.services.tax_deadlines import STATUS_FILED, tax_deadlines

    company = session.get(Company, company_id)
    pending = [
        item
        for item in tax_deadlines(session, company, as_of=as_of)["deadlines"]
        if item.status != STATUS_FILED
    ]
    return [
        {
            "kind": item.kind,
            "title": item.title,
            "period": item.period,
            "due_date": item.due_date,
            "days_left": item.days_left,
            "overdue": item.overdue,
            "status": item.status,
            "amount": item.amount,
        }
        for item in pending[:DEADLINE_LIMIT]
    ]


def dashboard_summary(
    *, session: Session, company_id: int, as_of: date | None = None
) -> dict[str, object]:
    """Kompakte Übersicht für die Startseite und mobile Clients.

    Das Ergebnis läuft vom Beginn des Geschäftsjahres, das ``as_of`` enthält, bis
    ``as_of`` (ohne Geschäftsjahr: alle Buchungen bis ``as_of``). Dazu kommen derselbe
    Abschnitt des Vorjahres, die Monate des Geschäftsjahres, die nächsten Fristen und die
    Summe der Geldkonten. Bankstände sind
    die Buchsalden der Geldkonten (siehe :func:`money_account_ids`), daneben die
    Summe der Kontoauszugszeilen.
    """
    as_of = as_of or date.today()
    fiscal_year = fiscal_year_for_date(session, company_id, as_of)
    income = income_statement_for_company(
        session=session,
        company_id=company_id,
        date_from=fiscal_year.start_date if fiscal_year else None,
        date_to=as_of,
    )["totals"]
    balance = balance_sheet_for_company(session=session, company_id=company_id, date_to=as_of)[
        "totals"
    ]
    # Vorjahr im selben Abschnitt des Geschäftsjahres; ohne Buchungen dort kein Vergleich.
    previous = None
    monthly: list[dict[str, Any]] = []
    if fiscal_year is not None:
        totals = income_statement_for_company(
            session=session,
            company_id=company_id,
            date_from=_same_day_last_year(fiscal_year.start_date),
            date_to=_same_day_last_year(as_of),
        )["totals"]
        if totals["total_revenue"] or totals["total_expense"]:
            previous = totals
        monthly = monthly_income(
            session, company_id, fiscal_year.start_date, fiscal_year.end_date
        )
    bank_accounts = bank_account_rows(session, company_id)
    return {
        "as_of": as_of,
        "fiscal_year": fiscal_year.label if fiscal_year else None,
        "tasks": open_task_counts(session, company_id),
        "bank_accounts": bank_accounts,
        "liquid_funds": sum((row["book_balance"] for row in bank_accounts), ZERO),
        "income_statement": income,
        "previous_income_statement": previous,
        "monthly": monthly,
        "deadlines": upcoming_deadlines(session, company_id, as_of),
        "balance_sheet": {
            "total_assets": balance["total_assets"],
            "total_liabilities_and_equity": balance["total_liabilities_and_equity"],
        },
    }
