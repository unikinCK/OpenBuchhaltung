"""Offene Posten: Übersicht, Anlage und Ausgleich."""

from __future__ import annotations

from datetime import date

from flask import abort, flash, redirect, render_template, request, url_for
from sqlalchemy import select

from app.services.journal_entries import parse_decimal
from app.services.open_items import (
    OpenItemError,
    OpenItemInput,
    create_open_item,
    is_overdue,
    list_open_items,
    open_item_matches_query,
    set_open_item_partner,
    settle_open_item,
)
from app.services.scoping import scoped_select
from app.web.blueprint import main_bp
from app.web.formatting import format_amount
from app.web.helpers import (
    changed_by,
    company_context,
    filter_url_args,
    get_session_factory,
    pagination_args,
    parse_form_amount,
    require_company_access,
    search_args,
    sort_args,
)
from domain.models import Account, BankTransaction, BusinessPartner, JournalEntry, OpenItem

# Obergrenze für Verknüpfungs-Dropdowns (jüngste Einträge).
LINK_SELECT_LIMIT = 200


OPEN_ITEM_SORT_COLUMNS = (
    "reference",
    "type",
    "counterparty",
    "account",
    "due",
    "original",
    "open",
    "status",
)


def _open_item_sort_key(key: str, today: date):
    def text(value: str | None) -> str | None:
        return (value or "").strip().lower() or None

    if key == "reference":
        return lambda item: text(item.reference)
    if key == "type":
        return lambda item: 0 if item.item_type == "receivable" else 1  # Debitor, Kreditor
    if key == "counterparty":
        return lambda item: text(item.counterparty)
    if key == "account":
        return lambda item: item.account.code
    if key == "due":
        return lambda item: item.due_date
    if key == "original":
        return lambda item: item.original_amount
    if key == "open":
        return lambda item: item.open_amount

    # Status wie angezeigt: überfällig, offen, ausgeglichen; darin nach Fälligkeit.
    def status(item):
        if item.status != "open":
            rank = 2
        elif item.due_date and item.due_date < today:
            rank = 0
        else:
            rank = 1
        return (rank, item.due_date or date.max)

    return status


@main_bp.get("/offene-posten")
def open_items_page():
    limit, offset = pagination_args()
    sort = sort_args(OPEN_ITEM_SORT_COLUMNS, "status")
    query, date_from, date_to = search_args()
    session_factory = get_session_factory()
    with session_factory() as session:
        companies, selected_company_id = company_context(session)

        accounts = []
        journal_entries = []
        bank_transactions = []
        open_items = []
        partners = []
        filter_partner = None
        partner_id = request.args.get("partner_id", type=int)
        include_settled = request.args.get("include_settled") == "1"
        overdue_only = request.args.get("overdue") == "1"
        totals = {"receivable": parse_decimal("0.00"), "payable": parse_decimal("0.00")}
        if selected_company_id:
            accounts = (
                session.execute(
                    scoped_select(Account, company_id=selected_company_id)
                    .where(Account.is_active.is_(True))
                    .order_by(Account.code)
                )
                .scalars()
                .all()
            )
            # Auswahllisten für Verknüpfung/Ausgleich: die jüngsten Einträge
            # genügen — sonst wächst die Seite quadratisch (Zeilen × Optionen).
            journal_entries = (
                session.execute(
                    scoped_select(JournalEntry, company_id=selected_company_id)
                    # Stornierte Buchungen und Stornos gleichen nichts aus.
                    .where(
                        JournalEntry.reversal_of_id.is_(None),
                        JournalEntry.id.not_in(
                            select(JournalEntry.reversal_of_id).where(
                                JournalEntry.reversal_of_id.is_not(None)
                            )
                        ),
                    )
                    .order_by(JournalEntry.entry_date.desc(), JournalEntry.id.desc())
                    .limit(LINK_SELECT_LIMIT)
                )
                .scalars()
                .all()
            )
            bank_transactions = (
                session.execute(
                    scoped_select(BankTransaction, company_id=selected_company_id)
                    .order_by(BankTransaction.booking_date.desc(), BankTransaction.id.desc())
                    .limit(LINK_SELECT_LIMIT)
                )
                .scalars()
                .all()
            )
            partners = (
                session.execute(
                    scoped_select(BusinessPartner, company_id=selected_company_id)
                    .where(BusinessPartner.is_active.is_(True))
                    .order_by(BusinessPartner.name)
                )
                .scalars()
                .all()
            )
            if partner_id:
                filter_partner = session.get(BusinessPartner, partner_id)
                if filter_partner is None or filter_partner.company_id != selected_company_id:
                    filter_partner = None
                    partner_id = None
            open_items = list_open_items(
                session=session,
                company_id=selected_company_id,
                include_settled=include_settled,
                partner_id=partner_id,
            )
            for item in open_items:
                if item.status == "open":
                    totals[item.item_type] += item.open_amount

    if query:
        open_items = [item for item in open_items if open_item_matches_query(item, query)]
    if overdue_only:
        open_items = [item for item in open_items if is_overdue(item)]
    if date_from:
        open_items = [item for item in open_items if item.entry_date >= date_from]
    if date_to:
        open_items = [item for item in open_items if item.entry_date <= date_to]

    if sort.explicit:
        open_items = sort.sort_list(open_items, _open_item_sort_key(sort.key, date.today()))
    open_items_total = len(open_items)
    open_items = open_items[offset : offset + limit]

    return render_template(
        "offene_posten.html",
        companies=companies,
        selected_company_id=selected_company_id,
        accounts=accounts,
        partners=partners,
        filter_partner=filter_partner,
        journal_entries=journal_entries,
        bank_transactions=bank_transactions,
        open_items=open_items,
        open_items_total=open_items_total,
        limit=limit,
        offset=offset,
        q=query,
        date_from=date_from,
        date_to=date_to,
        filter_args=filter_url_args(
            query,
            date_from,
            date_to,
            include_settled=1 if include_settled else None,
            overdue=1 if overdue_only else None,
            partner_id=partner_id,
        ),
        include_settled=include_settled,
        overdue_only=overdue_only,
        sort=sort,
        totals=totals,
        today=date.today().isoformat(),
    )


@main_bp.post("/offene-posten")
def create_open_item_action():
    company_id = request.form.get("company_id", type=int)
    account_id = request.form.get("account_id", type=int)
    journal_entry_id = request.form.get("journal_entry_id", type=int)
    partner_id = request.form.get("partner_id", type=int)
    item_type = request.form.get("item_type", "").strip()
    reference = request.form.get("reference", "").strip()
    counterparty = request.form.get("counterparty", "").strip() or None
    counterparty_iban = request.form.get("counterparty_iban", "").strip() or None
    counterparty_bic = request.form.get("counterparty_bic", "").strip() or None
    entry_date_raw = request.form.get("entry_date", "").strip()
    due_date_raw = request.form.get("due_date", "").strip()
    amount_raw = request.form.get("amount", "").strip()
    foreign_currency_code = request.form.get("foreign_currency_code", "").strip() or None
    foreign_amount_raw = request.form.get("foreign_amount", "").strip()
    exchange_rate_raw = request.form.get("exchange_rate", "").strip().replace(",", ".")

    if (
        not company_id
        or not account_id
        or not item_type
        or not reference
        or not (amount_raw or foreign_amount_raw)
    ):
        flash("Gesellschaft, Konto, Typ, Referenz und Betrag sind Pflichtfelder.", "error")
        return redirect(url_for("main.open_items_page", company_id=company_id))

    try:
        entry_date = date.fromisoformat(entry_date_raw) if entry_date_raw else date.today()
        due_date = date.fromisoformat(due_date_raw) if due_date_raw else None
        # Mit Fremdbetrag ergibt sich der Betrag in Firmenwährung aus dem Kurs.
        amount = parse_form_amount(amount_raw) if amount_raw else parse_decimal("0.00")
        foreign_amount = parse_form_amount(foreign_amount_raw) if foreign_amount_raw else None
        exchange_rate = parse_decimal(exchange_rate_raw, places=None) if exchange_rate_raw else None
    except ValueError:
        flash("Datum oder Betrag ist ungültig.", "error")
        return redirect(url_for("main.open_items_page", company_id=company_id))

    session_factory = get_session_factory()
    with session_factory() as session:
        require_company_access(session, company_id)
        try:
            item = create_open_item(
                session=session,
                payload=OpenItemInput(
                    company_id=company_id,
                    account_id=account_id,
                    journal_entry_id=journal_entry_id,
                    partner_id=partner_id,
                    item_type=item_type,
                    reference=reference,
                    counterparty=counterparty,
                    counterparty_iban=counterparty_iban,
                    counterparty_bic=counterparty_bic,
                    entry_date=entry_date,
                    due_date=due_date,
                    amount=amount,
                    changed_by=changed_by(),
                    foreign_currency_code=foreign_currency_code,
                    foreign_amount=foreign_amount,
                    exchange_rate=exchange_rate,
                ),
            )
        except OpenItemError as exc:
            flash(str(exc), "error")
            return redirect(url_for("main.open_items_page", company_id=company_id))

    flash(f"Offener Posten {item.reference} wurde angelegt.", "success")
    return redirect(url_for("main.open_items_page", company_id=company_id))


@main_bp.post("/offene-posten/<int:open_item_id>/partner")
def set_open_item_partner_action(open_item_id: int):
    partner_id = request.form.get("partner_id", type=int)
    session_factory = get_session_factory()
    with session_factory() as session:
        item = session.get(OpenItem, open_item_id)
        if item is None:
            abort(404)
        require_company_access(session, item.company_id)
        company_id = item.company_id
        try:
            item = set_open_item_partner(
                session=session,
                open_item_id=open_item_id,
                partner_id=partner_id,
                changed_by=changed_by(),
            )
        except OpenItemError as exc:
            flash(str(exc), "error")
            return redirect(url_for("main.open_items_page", company_id=company_id))
        message = (
            f"Posten {item.reference} ist {item.partner.name} zugeordnet."
            if item.partner
            else f"Partner von Posten {item.reference} wurde entfernt."
        )
    flash(message, "success")
    return redirect(url_for("main.open_items_page", company_id=company_id))


@main_bp.post("/offene-posten/<int:open_item_id>/ausgleichen")
def settle_open_item_action(open_item_id: int):
    company_id = request.form.get("company_id", type=int)
    amount_raw = request.form.get("amount", "").strip()
    bank_transaction_id = request.form.get("bank_transaction_id", type=int)
    journal_entry_id = request.form.get("journal_entry_id", type=int)
    foreign_amount_raw = request.form.get("foreign_amount", "").strip()
    exchange_rate_raw = request.form.get("exchange_rate", "").strip().replace(",", ".")

    try:
        amount = parse_form_amount(amount_raw) if amount_raw else None
        foreign_amount = parse_form_amount(foreign_amount_raw) if foreign_amount_raw else None
        exchange_rate = parse_decimal(exchange_rate_raw, places=None) if exchange_rate_raw else None
    except ValueError:
        flash("Ausgleichsbetrag ist ungültig.", "error")
        return redirect(url_for("main.open_items_page", company_id=company_id))

    session_factory = get_session_factory()
    with session_factory() as session:
        item = session.get(OpenItem, open_item_id)
        if item is None:
            abort(404)
        require_company_access(session, item.company_id)
        company_id = item.company_id
        try:
            item = settle_open_item(
                session=session,
                open_item_id=open_item_id,
                amount=amount,
                bank_transaction_id=bank_transaction_id,
                journal_entry_id=journal_entry_id,
                changed_by=changed_by(),
                foreign_amount=foreign_amount,
                exchange_rate=exchange_rate,
            )
        except OpenItemError as exc:
            flash(str(exc), "error")
            return redirect(url_for("main.open_items_page", company_id=company_id))

    if item.status == "settled":
        flash(f"Offener Posten {item.reference} wurde ausgeglichen.", "success")
    elif item.foreign_currency_code:
        flash(
            f"Teilzahlung erfasst. Offen: {format_amount(item.foreign_open_amount)} "
            f"{item.foreign_currency_code}.",
            "success",
        )
    else:
        flash(f"Teilzahlung erfasst. Offen: {format_amount(item.open_amount)}.", "success")
    return redirect(url_for("main.open_items_page", company_id=company_id))
