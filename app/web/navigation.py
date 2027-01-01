"""Hauptnavigation und Schnellsuche (⌘K) über Seiten, Konten, Partner und Buchungen."""

from __future__ import annotations

from flask import current_app, jsonify, request, url_for
from sqlalchemy import or_

from app.services.documenso import signing_enabled
from app.services.scoping import scoped_select
from app.web.blueprint import main_bp
from app.web.helpers import company_context, get_session_factory
from domain.models import Account, BusinessPartner, JournalEntry

# Gruppen der Kopfzeile: (Bezeichnung, [(Endpunkt, Bezeichnung), …]).
NAV_GROUPS: tuple[tuple[str, tuple[tuple[str, str], ...]], ...] = (
    (
        "Buchen",
        (
            ("main.journal_page", "Buchungen"),
            ("main.accounts_page", "Konten"),
            ("main.partners_page", "Partner"),
            ("main.controlling_page", "Controlling"),
            ("main.periods_page", "Perioden"),
            ("main.opening_balance_page", "Eröffnungsbilanz"),
        ),
    ),
    (
        "Belege",
        (
            ("main.documents_page", "Belege"),
            ("main.document_mailbox_page", "Belegpostfach"),
            ("main.sales_invoices_page", "Rechnungen"),
            ("main.receipt_ocr_page", "Beleg-OCR"),
            ("main.receipt_matching_page", "Belegabgleich"),
            ("main.einvoice_page", "E-Rechnung"),
            ("main.document_signatures_page", "Unterschriften"),
        ),
    ),
    (
        "Zahlungen",
        (
            ("main.bank_page", "Bank"),
            ("main.cash_book_page", "Kassenbuch"),
            ("main.open_items_page", "Offene Posten"),
            ("main.payment_advices_page", "Zahlungsavise"),
            ("main.dunning_page", "Mahnwesen"),
            ("main.payment_run_page", "Zahllauf"),
            ("main.liquidity_page", "Liquidität"),
            ("main.exchange_rates_page", "Fremdwährung"),
        ),
    ),
    (
        "Anlagen & Lohn",
        (
            ("main.fixed_assets_page", "Anlagen"),
            ("main.payroll_page", "Lohn"),
        ),
    ),
    (
        "Abschluss",
        (
            ("main.reports_page", "Berichte"),
            ("main.year_end_page", "Jahresabschluss"),
            ("main.tax_ledger_page", "Steuerbilanz"),
            ("main.e_balance_page", "E-Bilanz"),
            ("main.consolidation_page", "Konsolidierung"),
        ),
    ),
    (
        "Steuern",
        (
            ("main.vat_returns_page", "UStVA"),
            ("main.income_taxes_page", "Ertragsteuern"),
            ("main.tax_deadlines_page", "Fristen"),
            ("main.elster_postbox_page", "ELSTER-Postfach"),
            ("main.elster_tax_account_page", "Steuerkonto"),
            ("main.tax_office_messages_page", "Finanzamt schreiben"),
        ),
    ),
    (
        "KI",
        (
            ("main.chat_page", "KI-Chat"),
            ("main.agents_page", "Agenten"),
            ("main.knowledge_page", "Wissen"),
            ("main.company_knowledge_page", "Firmenwissen"),
        ),
    ),
)
ADMIN_ITEMS: tuple[tuple[str, str], ...] = (
    ("main.admin_page", "Verwaltung"),
    ("main.company_master_data_page", "Firmendaten"),
    ("main.mcp_servers_page", "MCP-Server"),
    ("main.audit_log_page", "Audit"),
)
# Seiten ohne Gesellschaft in der Adresse.
_GLOBAL_PAGES = frozenset({"main.audit_log_page"})
_OPTIONAL_PAGES = {"main.document_signatures_page": signing_enabled}

MIN_QUERY = 2
MAX_PER_KIND = 6


def nav_groups() -> list[tuple[str, list[tuple[str, str]]]]:
    """Die Gruppen ohne Seiten, die in dieser Installation ausgeschaltet sind."""
    config = current_app.config
    return [
        (
            label,
            [
                item
                for item in items
                if item[0] not in _OPTIONAL_PAGES or _OPTIONAL_PAGES[item[0]](config)
            ],
        )
        for label, items in NAV_GROUPS
    ]


@main_bp.app_context_processor
def _inject_navigation():
    return {"nav_groups": nav_groups(), "admin_items": list(ADMIN_ITEMS)}


def _page_url(endpoint: str, company_id: int | None) -> str:
    if endpoint in _GLOBAL_PAGES:
        return url_for(endpoint)
    return url_for(endpoint, company_id=company_id)


def _pages(query: str, company_id: int | None) -> list[dict[str, str]]:
    groups = [("", [("main.index", "Dashboard")]), *nav_groups(), ("Verwaltung", ADMIN_ITEMS)]
    needle = query.casefold()
    return [
        {"kind": "Seite", "label": label, "detail": group, "url": _page_url(endpoint, company_id)}
        for group, items in groups
        for endpoint, label in items
        if needle in label.casefold() or (group and needle in group.casefold())
    ]


def _like(query: str) -> str:
    escaped = query.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
    return f"%{escaped}%"


def _records(session, company_id: int, query: str) -> list[dict[str, str]]:
    pattern = _like(query)
    accounts = session.scalars(
        scoped_select(Account, company_id=company_id)
        .where(
            or_(
                Account.code.like(f"{pattern[1:]}", escape="\\"),
                Account.name.ilike(pattern, escape="\\"),
            )
        )
        .order_by(Account.code)
        .limit(MAX_PER_KIND)
    )
    partners = session.scalars(
        scoped_select(BusinessPartner, company_id=company_id)
        .where(
            or_(
                BusinessPartner.name.ilike(pattern, escape="\\"),
                BusinessPartner.debtor_number.ilike(pattern, escape="\\"),
                BusinessPartner.creditor_number.ilike(pattern, escape="\\"),
            )
        )
        .order_by(BusinessPartner.name)
        .limit(MAX_PER_KIND)
    )
    entries = session.scalars(
        scoped_select(JournalEntry, company_id=company_id)
        .where(
            or_(
                JournalEntry.posting_number.ilike(pattern, escape="\\"),
                JournalEntry.description.ilike(pattern, escape="\\"),
            )
        )
        .order_by(JournalEntry.entry_date.desc(), JournalEntry.id.desc())
        .limit(MAX_PER_KIND)
    )
    return [
        *(
            {
                "kind": "Konto",
                "label": f"{account.code} {account.name}",
                "detail": "",
                "url": url_for("main.account_detail_page", account_id=account.id),
            }
            for account in accounts
        ),
        *(
            {
                "kind": "Partner",
                "label": partner.name,
                "detail": " · ".join(
                    number for number in (partner.debtor_number, partner.creditor_number) if number
                ),
                "url": url_for("main.partner_detail_page", partner_id=partner.id),
            }
            for partner in partners
        ),
        *(
            {
                "kind": "Buchung",
                "label": f"{entry.posting_number} {entry.description}",
                "detail": entry.entry_date.strftime("%d.%m.%Y"),
                "url": url_for("main.journal_entry_detail_page", journal_entry_id=entry.id),
            }
            for entry in entries
        ),
    ]


@main_bp.get("/suche")
def quick_search():
    """Treffer der Schnellsuche als JSON: Seiten zuerst, dann Konten, Partner und Buchungen.

    Durchsucht wird die angezeigte Gesellschaft; ``company_context`` lässt nur Gesellschaften
    des eigenen Mandanten zu.
    """
    query = (request.args.get("q") or "").strip()[:80]
    with get_session_factory()() as session:
        _, company_id = company_context(session)
        results = _pages(query, company_id) if query else []
        if company_id and len(query) >= MIN_QUERY:
            results += _records(session, company_id, query)
    return jsonify({"query": query, "results": results})
