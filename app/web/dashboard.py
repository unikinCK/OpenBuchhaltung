"""Dashboard-Startseite mit Kennzahlen und offenen Aufgaben."""

from __future__ import annotations

from decimal import Decimal

from flask import render_template

from app.services.dashboard import count_rows as _count
from app.services.dashboard import dashboard_summary
from app.services.reports import balance_sheet_for_company
from app.services.scoping import scoped_select
from app.web.blueprint import main_bp
from app.web.helpers import company_context, get_session_factory
from app.web.journal import entry_overview
from domain.models import Account, Document, JournalEntry

MONTH_NAMES = ("Jan", "Feb", "Mär", "Apr", "Mai", "Jun", "Jul", "Aug", "Sep", "Okt", "Nov", "Dez")
CHART_HEIGHT = 100
# (Schlüssel der Aufgabenzählung, Bezeichnung, Endpunkt, Parameter, Anker, dringend)
TASKS = (
    ("open_bank_transactions", "Unverbuchte Bankumsätze", "main.bank_page", {"status": "open"},
     None, False),
    ("unlinked_documents", "Unverknüpfte Belege", "main.documents_page", {"unlinked": 1},
     None, False),
    ("overdue_open_items", "Überfällige offene Posten", "main.open_items_page", {"overdue": 1},
     None, True),
    ("pending_match_suggestions", "Offene Belegabgleich-Vorschläge",
     "main.receipt_matching_page", {}, None, False),
    ("due_templates", "Fällige Buchungsvorlagen", "main.journal_page", {}, "vorlagen", False),
    ("agent_proposals", "Vorschläge der Agenten", "main.agents_page", {}, None, False),
    ("elster_new_documents", "Neue Dokumente im ELSTER-Postfach", "main.elster_postbox_page",
     {}, None, False),
)
DEADLINE_PAGES = {
    "ustva": "main.vat_returns_page",
    "zm": "main.vat_returns_page",
    "lsta": "main.payroll_page",
}


def _change(current: Decimal, previous: Decimal) -> Decimal | None:
    """Veränderung zum Vorjahr in Prozent; ``None`` ohne sinnvolle Basis."""
    if previous <= 0:
        return None
    return ((current - previous) / previous * 100).quantize(Decimal("1"))


def _comparison(summary: dict) -> dict[str, Decimal | None]:
    previous = summary["previous_income_statement"]
    if not previous:
        return {}
    current = summary["income_statement"]
    return {
        key: _change(current[key], previous[key])
        for key in ("total_revenue", "total_expense", "net_income")
    }


def _chart(monthly: list[dict]) -> list[dict]:
    """Balkenhöhen des Monatsverlaufs; negative Monatswerte (Korrekturen) zeigen keinen Balken."""
    top = max((max(row["revenue"], row["expense"]) for row in monthly), default=Decimal(0))
    if top <= 0:
        return []

    def height(value: Decimal) -> int:
        return max(int(value / top * CHART_HEIGHT), 0)

    return [
        {
            "label": MONTH_NAMES[int(row["month"][5:]) - 1],
            "month": row["month"],
            "revenue": row["revenue"],
            "expense": row["expense"],
            "revenue_height": height(row["revenue"]),
            "expense_height": height(row["expense"]),
        }
        for row in monthly
    ]


@main_bp.get("/")
def index():
    session_factory = get_session_factory()
    with session_factory() as session:
        companies, selected_company_id = company_context(session)

        stats = {"accounts": 0, "journal_entries": 0, "documents": 0}
        summary = None
        balance_totals = None
        recent_entries = []
        recent_overview: dict[int, dict] = {}
        if selected_company_id:
            stats["accounts"] = _count(
                session, scoped_select(Account, company_id=selected_company_id)
            )
            stats["documents"] = _count(
                session, scoped_select(Document, company_id=selected_company_id)
            )
            stats["journal_entries"] = _count(
                session, scoped_select(JournalEntry, company_id=selected_company_id)
            )
            recent_entries = (
                session.execute(
                    scoped_select(JournalEntry, company_id=selected_company_id)
                    .order_by(JournalEntry.entry_date.desc(), JournalEntry.id.desc())
                    .limit(8)
                )
                .scalars()
                .all()
            )
            recent_overview = entry_overview(
                session, selected_company_id, [entry.id for entry in recent_entries]
            )
            summary = dashboard_summary(session=session, company_id=selected_company_id)
            balance_totals = balance_sheet_for_company(
                session=session, company_id=selected_company_id
            )["totals"]

    return render_template(
        "dashboard.html",
        companies=companies,
        selected_company_id=selected_company_id,
        stats=stats,
        summary=summary,
        totals=summary["income_statement"] if summary else None,
        comparison=_comparison(summary) if summary else {},
        chart=_chart(summary["monthly"]) if summary else [],
        chart_height=CHART_HEIGHT,
        task_rows=TASKS,
        deadline_pages=DEADLINE_PAGES,
        balance_totals=balance_totals,
        recent_entries=recent_entries,
        recent_overview=recent_overview,
        tasks=summary["tasks"] if summary else None,
    )
