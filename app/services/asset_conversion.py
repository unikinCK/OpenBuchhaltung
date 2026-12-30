"""Bestehende Anlagegüter geführt auf getrennte Handels- und Steuerbilanz umstellen (ADR-016).

Bisher galt ein Wert für beide Bilanzen, oft nach Steuerrecht gerechnet. Die Umstellung übernimmt
ihn als steuerliche Bewertung, storniert die Abschreibungen des offenen Jahres im selben Jahr und
bucht sie nach dem handelsrechtlichen Verfahren neu. Der steuerliche Buchwert muss am Ende jedes
gebuchten Jahres auf den Cent gleich bleiben, sonst bricht alles ab.

Die Vorschau führt denselben Ablauf aus und nimmt ihn zurück. Ihre Prüfsumme steht für Angaben,
Ausgangslage und Ergebnis; ausgeführt wird nur, was genau so in der Vorschau stand.
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Iterator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import date
from decimal import Decimal
from typing import Any

from sqlalchemy import exists, func, select
from sqlalchemy.orm import Session, aliased

from app.services.asset_tax import (
    _default_acquisition_date,
    _life,
    _positive,
    check_first_year,
    check_manual_adjustments,
    post_valuation_year,
    store_valuation,
    tax_valuation_detail,
)
from app.services.asset_tax_rules import (
    COMMERCIAL_METHODS,
    ZERO,
    asset_label,
    commercial_depreciation,
    has_tax_valuation,
    tax_years,
)
from app.services.audit_log import log_audit_event
from app.services.company_lock import lock_company_for_snapshot
from app.services.fixed_assets import (
    FixedAssetError,
    depreciation_schedule,
    post_planned_depreciation,
    set_commercial_plan,
    set_depreciation_account,
)
from app.services.journal_entries import (
    JournalEntryCreationError,
    lock_posting_numbers,
    reverse_journal_entry,
)
from app.services.tax_ledger import (
    TaxLedgerError,
    TaxLedgerNotFound,
    _check_year,
    _company,
    json_ready,
)
from app.services.tax_ledger_rules import ASSET_KIND
from domain.formatting import format_amount
from domain.models import (
    Account,
    Company,
    DepreciationEntry,
    FiscalYear,
    FixedAsset,
    JournalEntry,
    JournalEntryLine,
)
from domain.services.depreciation import (
    DEGRESSIVE,
    LEISTUNG,
    MANUELL,
    DepreciationError,
)

SPECIAL_KIND = "ausserplanmaessig"
# Angaben je Gut; ``commercial_…`` gibt immer der Benutzer vor.
ITEM_FIELDS = (
    "asset_id",
    "commercial_method",
    "commercial_useful_life_months",
    "commercial_degressive_rate",
    "depreciation_account_code",
    "impairment_is_special_7g",
    "profit_limit_confirmed",
    "business_use_confirmed",
    "independently_usable",
    "acquisition_date",
    "special_account_code",
    "reason",
)
ITEM_FLAGS = (
    "impairment_is_special_7g",
    "profit_limit_confirmed",
    "business_use_confirmed",
    "independently_usable",
)


@dataclass(frozen=True, slots=True)
class _Plan:
    """Handelsrechtliches Verfahren, wie es der Benutzer angibt."""

    method: str
    useful_life_months: int
    degressive_rate: Decimal | None

    def matches(self, asset: FixedAsset) -> bool:
        return self.as_dict() == _asset_plan(asset)

    def as_dict(self) -> dict[str, Any]:
        return {
            "method": self.method,
            "useful_life_months": self.useful_life_months,
            "degressive_rate": self.degressive_rate,
        }


@dataclass(slots=True)
class _Job:
    asset: FixedAsset
    plan: _Plan
    values: dict[str, Any]
    entries: list[DepreciationEntry]
    book_values: dict[int, Decimal]
    # Konto für die neu gebuchten Abschreibungen.
    account: Account


def _asset_plan(asset: FixedAsset) -> dict[str, Any]:
    return {
        "method": asset.method,
        "useful_life_months": asset.useful_life_months,
        "degressive_rate": asset.degressive_rate,
    }


@contextmanager
def _errors_for(asset: FixedAsset) -> Iterator[None]:
    """Fehler aus Anlagenbuchhaltung und Journal nennen das Gut."""
    label = asset_label(asset)
    try:
        yield
    except (TaxLedgerError, FixedAssetError, JournalEntryCreationError, DepreciationError) as exc:
        text = str(exc)
        raise TaxLedgerError(text if text.startswith(label) else f"{label}: {text}") from exc


# --- Ausgangslage -------------------------------------------------------------------------------


def _entries(session: Session, asset: FixedAsset) -> list[DepreciationEntry]:
    return list(
        session.scalars(
            select(DepreciationEntry)
            .where(DepreciationEntry.fixed_asset_id == asset.id)
            .order_by(DepreciationEntry.depreciation_date, DepreciationEntry.id)
            .execution_options(populate_existing=True)
        )
    )


def _account_name(account: Account) -> str:
    return f"{account.code} {account.name}"


def _check_not_moved(session: Session, entries: Sequence[DepreciationEntry]) -> None:
    """Bricht ab, wenn die Abschreibung von einem abgeschalteten Konto umgebucht wurde.

    Der Storno liefe dann auf das leere alte Konto und die neue Abschreibung käme zur Umbuchung
    hinzu: Beide Konten wären falsch, nur ihre Summe stimmte.
    """
    line_sum = func.sum(JournalEntryLine.debit_amount - JournalEntryLine.credit_amount)
    booked = session.execute(
        select(JournalEntryLine.account_id, JournalEntry.fiscal_year_id, line_sum)
        .join(JournalEntry, JournalEntry.id == JournalEntryLine.journal_entry_id)
        .join(Account, Account.id == JournalEntryLine.account_id)
        .where(
            JournalEntry.id.in_({entry.journal_entry_id for entry in entries}),
            Account.is_active.is_(False),
            Account.account_type == "expense",
        )
        .group_by(JournalEntryLine.account_id, JournalEntry.fiscal_year_id)
    ).all()
    for account_id, fiscal_year_id, amount in booked:
        on_account = (
            JournalEntryLine.account_id == account_id,
            JournalEntry.fiscal_year_id == fiscal_year_id,
        )
        balance = session.scalar(
            select(line_sum)
            .join(JournalEntry, JournalEntry.id == JournalEntryLine.journal_entry_id)
            .where(*on_account)
        )
        if balance >= amount:
            continue
        reversal = aliased(JournalEntry)
        moves = session.scalars(
            select(JournalEntry.posting_number)
            .join(JournalEntryLine, JournalEntryLine.journal_entry_id == JournalEntry.id)
            .where(
                *on_account,
                JournalEntryLine.credit_amount > 0,
                JournalEntry.reversal_of_id.is_(None),
                ~exists().where(reversal.reversal_of_id == JournalEntry.id),
            )
            .distinct()
            .order_by(JournalEntry.posting_number)
        ).all()
        account = session.get(Account, account_id)
        hint = f" ({', '.join(moves)})" if moves else ""
        year = session.get(FiscalYear, fiscal_year_id).label
        raise TaxLedgerError(
            f"Die Abschreibung steht nicht mehr auf dem inaktiven Konto {_account_name(account)}, "
            f"sie wurde umgebucht. Bitte zuerst die Umbuchung stornieren{hint}, mit einem "
            f"Stornodatum im Wirtschaftsjahr {year}. Der Assistent bucht die Abschreibung danach "
            "auf dem neuen Konto."
        )


def _check_convertible(
    session: Session, company: Company, asset: FixedAsset, entries: Sequence[DepreciationEntry]
) -> None:
    """Ob sich das Gut unabhängig von den Angaben des Benutzers umstellen lässt."""
    if asset.status not in ("active", "fully_depreciated"):
        raise TaxLedgerError("Das Gut ist abgegangen oder storniert.")
    if asset.method in (LEISTUNG, MANUELL):
        raise TaxLedgerError(
            "Bei Abschreibung nach Leistung oder von Hand steht der steuerliche Plan nicht am "
            "Anlagegut. Der Assistent kann ihn deshalb nicht übernehmen."
        )
    if not asset.asset_account.is_active:
        raise TaxLedgerError(
            f"Das Anlagekonto {_account_name(asset.asset_account)} ist inaktiv. Der Assistent "
            "kann darauf keine Abschreibung buchen."
        )
    check_first_year(session, company, _default_acquisition_date(asset) or asset.acquisition_date)
    check_manual_adjustments(session, asset)
    for entry in entries:
        if entry.journal_entry is None:
            raise TaxLedgerError(
                f"Zur Abschreibung {entry.fiscal_year} gibt es keine Buchung im Hauptbuch."
            )
        if entry.depreciation_date.year != entry.fiscal_year:
            raise TaxLedgerError(
                f"Die Abschreibung {entry.fiscal_year} ist erst "
                f"{entry.depreciation_date.year} gebucht."
            )
        fiscal_year = session.get(FiscalYear, entry.journal_entry.fiscal_year_id)
        if fiscal_year.is_closed:
            raise TaxLedgerError(
                f"Das Wirtschaftsjahr {fiscal_year.label} ist abgeschlossen und bleibt unberührt. "
                "Es gilt weiter derselbe Wert in beiden Bilanzen."
            )
    if not entries:
        return
    _check_not_moved(session, entries)
    last = entries[-1].fiscal_year
    planned = {entry.fiscal_year for entry in entries if entry.kind == "planmaessig"}
    for row in depreciation_schedule(asset):
        if row.depreciation and row.year <= last and row.year not in planned:
            raise TaxLedgerError(f"Bitte zuerst die Abschreibung {row.year} buchen.")


def list_conversion_candidates(session: Session, company_id: int) -> dict[str, Any]:
    """Alle vorhandenen Güter und ob sie sich umstellen lassen. Schlägt keine Werte vor."""
    company = _company(session, company_id)
    result = []
    for asset in session.scalars(
        select(FixedAsset)
        .where(
            FixedAsset.company_id == company_id,
            FixedAsset.status.in_(("active", "fully_depreciated")),
        )
        .order_by(FixedAsset.asset_number, FixedAsset.id)
    ):
        entries = _entries(session, asset)
        state, obstacle = "ready", None
        if has_tax_valuation(session, asset.id):
            state = "separate_values"
        else:
            try:
                _check_convertible(session, company, asset, entries)
            except (TaxLedgerError, DepreciationError) as exc:
                state, obstacle = "blocked", str(exc)
        result.append(
            {
                "asset_id": asset.id,
                "asset_number": asset.asset_number,
                "name": asset.name,
                "acquisition_date": asset.acquisition_date,
                "in_service_date": asset.in_service_date,
                "acquisition_cost": asset.acquisition_cost,
                "book_value": asset.acquisition_cost
                - sum((entry.amount for entry in entries), ZERO),
                "current": _asset_plan(asset),
                "asset_notes": asset.notes,
                "impairments": [
                    {"year": entry.fiscal_year, "amount": entry.amount, "note": entry.note}
                    for entry in entries
                    if entry.kind == SPECIAL_KIND
                ],
                "needs_acquisition_date": _default_acquisition_date(asset) is None,
                "depreciation_account": _account_name(asset.depreciation_account),
                "needs_depreciation_account": not asset.depreciation_account.is_active,
                "state": state,
                "obstacle": obstacle,
            }
        )
    return {"company_id": company_id, "assets": result}


# --- Angaben ------------------------------------------------------------------------------------


def _plan(item: Mapping[str, object]) -> _Plan:
    method = str(item.get("commercial_method") or "").strip()
    if method not in COMMERCIAL_METHODS:
        raise TaxLedgerError(
            "Bitte das Verfahren für die Handelsbilanz angeben: linear oder degressive."
        )
    life = _life(item.get("commercial_useful_life_months"), "Die Nutzungsdauer der Handelsbilanz")
    if life is None:
        raise TaxLedgerError(
            "Bitte die betriebliche Nutzungsdauer für die Handelsbilanz in Monaten angeben. Das "
            "Programm schlägt keine vor."
        )
    rate = None
    if method == DEGRESSIVE:
        rate = _positive(
            item.get("commercial_degressive_rate"), "Der degressive Satz der Handelsbilanz",
            "0.0001",
        )
        if rate is None or rate >= 100:
            raise TaxLedgerError(
                "Bitte für die Handelsbilanz einen degressiven Satz unter 100 % angeben."
            )
    return _Plan(method, life, rate)


def _depreciation_account(
    session: Session, asset: FixedAsset, item: Mapping[str, object]
) -> Account:
    """Das bisherige Abschreibungskonto oder das angegebene; ein inaktives reicht nicht."""
    code = str(item.get("depreciation_account_code") or "").strip()
    if not code:
        if not asset.depreciation_account.is_active:
            raise TaxLedgerError(
                f"Das Abschreibungskonto {_account_name(asset.depreciation_account)} ist inaktiv. "
                "Bitte ein aktives Aufwandskonto für die Abschreibung angeben."
            )
        return asset.depreciation_account
    account = session.scalar(
        select(Account).where(Account.company_id == asset.company_id, Account.code == code)
    )
    if account is None:
        raise TaxLedgerError(f"Das Abschreibungskonto {code} gibt es nicht.")
    if not account.is_active or account.account_type != "expense":
        raise TaxLedgerError(f"{_account_name(account)} ist kein aktives Aufwandskonto.")
    return account


def _tax_values(
    asset: FixedAsset, entries: Sequence[DepreciationEntry], item: Mapping[str, object]
) -> dict[str, Any]:
    """Bisherige Werte des Guts als Angaben für die steuerliche Bewertung."""
    special = {
        str(entry.fiscal_year): entry.amount for entry in entries if entry.kind == SPECIAL_KIND
    }
    if special and not item.get("impairment_is_special_7g"):
        raise TaxLedgerError(
            "Hier ist eine außerplanmäßige Abschreibung gebucht. Bitte bestätigen, dass sie die "
            "Sonderabschreibung nach § 7g Abs. 5 EStG ist. Eine echte Wertminderung gilt auch in "
            "der Handelsbilanz; solche Güter stellt der Assistent nicht um."
        )
    if item.get("impairment_is_special_7g") and not special:
        raise TaxLedgerError("Hier ist keine außerplanmäßige Abschreibung gebucht.")
    reason = str(item.get("reason") or "").strip() or asset.notes
    if not reason:
        raise TaxLedgerError(
            "Bitte eine Begründung für die steuerlichen Werte angeben; am Anlagegut steht keine "
            "Notiz, die sich übernehmen ließe."
        )
    values: dict[str, Any] = {
        "method": asset.method,
        "useful_life_months": asset.useful_life_months,
        "degressive_rate": asset.degressive_rate,
        "special_per_year": special,
        "reason": reason,
    }
    for key in (
        "acquisition_date",
        "special_account_code",
        "independently_usable",
        "profit_limit_confirmed",
        "business_use_confirmed",
    ):
        if item.get(key) not in (None, ""):
            values[key] = item[key]
    return values


def _checked_items(items: object) -> list[Mapping[str, object]]:
    if not isinstance(items, Sequence) or isinstance(items, str) or not items:
        raise TaxLedgerError("Bitte mindestens ein Anlagegut angeben.")
    seen: set[int] = set()
    for item in items:
        if not isinstance(item, Mapping):
            raise TaxLedgerError("Jedes Anlagegut braucht eigene Angaben.")
        if unknown := sorted(set(item) - set(ITEM_FIELDS)):
            raise TaxLedgerError(f"Unbekannte Angaben: {', '.join(map(str, unknown))}.")
        asset_id = item.get("asset_id")
        if isinstance(asset_id, bool) or not isinstance(asset_id, int):
            raise TaxLedgerError("asset_id muss eine ganze Zahl sein.")
        if asset_id in seen:
            raise TaxLedgerError(f"Das Anlagegut {asset_id} ist mehrfach angegeben.")
        seen.add(asset_id)
        for key in ITEM_FLAGS:
            if item.get(key) is not None and not isinstance(item[key], bool):
                raise TaxLedgerError(f"{key} muss true oder false sein.")
    return sorted(items, key=lambda item: item["asset_id"])


# --- Ablauf -------------------------------------------------------------------------------------


def _book_values(
    session: Session, asset: FixedAsset, first: int, last: int | None
) -> dict[int, Decimal]:
    """Buchwert laut Hauptbuch am Ende jedes Jahres."""
    booked = commercial_depreciation(session, [asset.id]).get(asset.id, {})
    return {
        year: asset.acquisition_cost
        - sum((amount for key, amount in booked.items() if key <= year), ZERO)
        for year in range(first, (last or first - 1) + 1)
    }


def _job(session: Session, company: Company, item: Mapping[str, object]) -> _Job | FixedAsset:
    """Geprüfter Auftrag, oder das Gut selbst, wenn es schon so umgestellt ist."""
    asset = session.get(FixedAsset, item["asset_id"], populate_existing=True)
    if asset is None or asset.company_id != company.id:
        raise TaxLedgerNotFound("Anlagegut nicht gefunden.")
    with _errors_for(asset):
        plan = _plan(item)
        if has_tax_valuation(session, asset.id):
            code = str(item.get("depreciation_account_code") or "").strip()
            if plan.matches(asset) and code in ("", asset.depreciation_account.code):
                return asset
            raise TaxLedgerError(
                "Es gibt schon eigene steuerliche Werte. Änderungen bitte unter Steuerrecht."
            )
        entries = _entries(session, asset)
        _check_convertible(session, company, asset, entries)
        values = _tax_values(asset, entries, item)
        account = _depreciation_account(session, asset, item)
        if plan.matches(asset) and not values["special_per_year"]:
            raise TaxLedgerError(
                "Die Angaben für die Handelsbilanz sind dieselben wie bisher. Eigene steuerliche "
                "Werte sind dann nicht nötig."
            )
        last = entries[-1].fiscal_year if entries else None
        first = asset.acquisition_date.year
        book_values = _book_values(session, asset, first, last)
        return _Job(asset, plan, values, entries, book_values, account)


def _lock_rows(session: Session, jobs: Sequence[_Job]) -> None:
    """Sperrt Buchungen und Nummernkreise, bevor der erste Audit-Eintrag entsteht.

    Gleiche Reihenfolge wie Storno und Festschreiben: Gesellschaft, Buchungen, Nummernkreis, Audit.
    """
    ids = {entry.journal_entry_id for job in jobs for entry in job.entries}
    if not ids:
        return
    session.execute(
        select(JournalEntry.id)
        .where(JournalEntry.id.in_(ids))
        .order_by(JournalEntry.entry_date, JournalEntry.id)
        .with_for_update(key_share=True)
    )
    booked = list(
        session.scalars(
            select(JournalEntry)
            .where(JournalEntry.id.in_(ids))
            .execution_options(populate_existing=True)
        )
    )
    for fiscal_year in session.scalars(
        select(FiscalYear)
        .where(FiscalYear.id.in_({entry.fiscal_year_id for entry in booked}))
        .order_by(FiscalYear.id)
    ):
        lock_posting_numbers(session, fiscal_year)


def _convert(
    session: Session, company: Company, job: _Job, changed_by: str, create_accounts: bool
) -> tuple[dict[str, Any], list[dict[str, str]]]:
    asset, before = job.asset, _asset_plan(job.asset)
    old_account = _account_name(asset.depreciation_account)
    old_entries = [
        {
            "journal_entry_id": entry.journal_entry_id,
            "posting_number": entry.journal_entry.posting_number,
            "entry_date": entry.journal_entry.entry_date,
            "kind": entry.kind,
            "amount": entry.amount,
            "is_finalized": entry.journal_entry.is_finalized,
        }
        for entry in job.entries
    ]
    booked_on = {
        entry.fiscal_year: entry.depreciation_date
        for entry in job.entries
        if entry.kind == "planmaessig"
    }
    # Zuerst das Konto: Danach richten sich auch die Konten der steuerlichen Werte.
    set_depreciation_account(session, asset, job.account, changed_by=changed_by)
    # 1. und 2.: bisherige Werte als steuerliche Bewertung, Behelfsbuchung als Sonderabschreibung.
    valuation, accounts, _ = store_valuation(
        session, company, asset, job.values, changed_by, create_accounts=create_accounts
    )
    # 3.: Abschreibungen am Tag ihrer Buchung stornieren, die letzte zuerst.
    for item in reversed(old_entries):
        reverse_journal_entry(
            session=session,
            journal_entry_id=item["journal_entry_id"],
            reversal_date=item["entry_date"],
            changed_by=changed_by,
            commit=False,
        )
    # 4.: handelsrechtliches Verfahren setzen und dieselben Jahre neu buchen.
    set_commercial_plan(session, asset, changed_by=changed_by, **job.plan.as_dict())
    last = max(job.book_values, default=None)
    bookings = []
    for row in depreciation_schedule(asset):
        if last is None or row.year > last or not row.depreciation:
            continue
        entry = post_planned_depreciation(
            session,
            asset,
            row.year,
            changed_by,
            depreciation_date=booked_on.get(row.year),
            commit=False,
        )
        bookings.append(
            {"year": row.year, "entry_date": entry.depreciation_date, "amount": entry.amount}
        )
    session.expire(asset, ["depreciation_entries", "depreciation_reversals"])
    # 5.: Sätze im Steuerbuch.
    if last is not None:
        _post_tax_years(session, company, valuation, last, changed_by)
    years = _compare(session, job, valuation, last)
    log_audit_event(
        session=session,
        tenant_id=asset.tenant_id,
        company_id=asset.company_id,
        entity_type="fixed_asset",
        entity_id=str(asset.id),
        action="converted_to_separate_balance_sheets",
        changed_by=changed_by,
        payload=json_ready(
            {
                "asset_number": asset.asset_number,
                "before": before,
                "after": _asset_plan(asset),
                "reversed_journal_entry_ids": [item["journal_entry_id"] for item in old_entries],
                "years": years,
            }
        ),
    )
    session.flush()
    detail = tax_valuation_detail(session, asset, valuation)
    if detail["problems"]:
        raise TaxLedgerError(" ".join(detail["problems"]))
    schedule = [
        {key: value for key, value in row.items() if key != "tax_adjustment_id"}
        for row in detail["schedule"]
    ]
    return {
        **_head(asset, "converted"),
        "before": before,
        "commercial": _asset_plan(asset),
        "depreciation_account_before": old_account,
        "depreciation_account": _account_name(asset.depreciation_account),
        "tax": {**detail["valuation"], "legal_basis": detail["legal_basis"]},
        "reversals": old_entries,
        "bookings": bookings,
        "years": years,
        "schedule": schedule,
    }, accounts


def _head(asset: FixedAsset, state: str) -> dict[str, Any]:
    return {
        "asset_id": asset.id,
        "asset_number": asset.asset_number,
        "name": asset.name,
        "acquisition_cost": asset.acquisition_cost,
        "state": state,
    }


def _post_tax_years(
    session: Session, company: Company, valuation: Any, last: int, changed_by: str
) -> None:
    for fiscal_year in session.scalars(
        select(FiscalYear)
        .where(
            FiscalYear.company_id == company.id,
            FiscalYear.start_date >= date(valuation.acquisition_date.year, 1, 1),
            FiscalYear.start_date <= date(last, 12, 31),
        )
        .order_by(FiscalYear.start_date)
    ).all():
        _check_year(session, company, fiscal_year, ASSET_KIND)
        post_valuation_year(session, valuation, fiscal_year, changed_by)


def _compare(
    session: Session, job: _Job, valuation: Any, last: int | None
) -> list[dict[str, Any]]:
    """Buchwerte je Jahr; bricht ab, wenn sich steuerlich auch nur ein Cent ändert."""
    if last is None:
        return []
    booked = commercial_depreciation(session, [job.asset.id]).get(job.asset.id, {})
    after = {item.year: item for item in tax_years(valuation, booked, last)}
    result = []
    for year, before in job.book_values.items():
        item = after.get(year)
        tax = item.tax_end if item else job.asset.acquisition_cost
        if tax != before:
            raise TaxLedgerError(
                f"Der steuerliche Buchwert {year} wäre nach der Umstellung {format_amount(tax)} € "
                f"statt bisher {format_amount(before)} €. Er muss gleich bleiben; es wurde nichts "
                "geändert. Bitte die gebuchten Abschreibungen und den Tag der Anschaffung prüfen."
            )
        result.append(
            {
                "year": year,
                "tax_book_value_before": before,
                "tax_book_value": tax,
                "commercial_book_value": item.commercial_end if item else tax,
            }
        )
    return result


def _checksum(report: Mapping[str, Any]) -> str:
    text = json.dumps(json_ready(report), sort_keys=True, ensure_ascii=False)
    return hashlib.sha256(text.encode()).hexdigest()


def convert_assets(
    session: Session,
    company_id: int,
    items: object,
    changed_by: str,
    *,
    preview: bool,
    checksum: str | None = None,
    create_accounts: bool = False,
) -> dict[str, Any]:
    """Stellt die Güter gemeinsam um oder zeigt mit ``preview``, was dabei herauskommt.

    Alles steht in einer Transaktion: Scheitert ein Gut, bleibt auch bei den anderen alles beim
    Alten. Schon genauso umgestellte Güter bleiben unverändert.
    """
    try:
        report = _run(
            session, company_id, items, changed_by, create_accounts=create_accounts or preview
        )
        changed = any(item["state"] == "converted" for item in report["assets"])
        report["checksum"] = _checksum(report)
        if changed and not preview:
            if not checksum:
                raise TaxLedgerError(
                    "Bitte zuerst die Vorschau rechnen und ihre Prüfsumme angeben."
                )
            if checksum != report["checksum"]:
                raise TaxLedgerError(
                    "Angaben oder Buchungen haben sich seit der Vorschau geändert. Es wurde "
                    "nichts umgestellt; bitte die Vorschau neu rechnen."
                )
    except BaseException:
        session.rollback()
        raise
    if changed and not preview:
        session.commit()
    else:
        session.rollback()
    return {**report, "preview": preview, "changed": changed and not preview}


def _run(
    session: Session, company_id: int, items: object, changed_by: str, *, create_accounts: bool
) -> dict[str, Any]:
    wanted = _checked_items(items)
    lock_company_for_snapshot(session, company_id)
    company = _company(session, company_id)
    jobs = [_job(session, company, item) for item in wanted]
    open_jobs = [job for job in jobs if isinstance(job, _Job)]
    _lock_rows(session, open_jobs)
    # Gemeinsam, denn mehrere Güter können sich den Rest auf dem alten Konto teilen.
    _check_not_moved(session, [entry for job in open_jobs for entry in job.entries])
    assets, accounts = [], []
    for job in jobs:
        if isinstance(job, FixedAsset):
            assets.append(_head(job, "unchanged"))
            continue
        with _errors_for(job.asset):
            result, created = _convert(session, company, job, changed_by, create_accounts)
        assets.append(result)
        accounts += created
    last_years = [item["years"][-1] for item in assets if item.get("years")]
    return {
        "company_id": company_id,
        "assets": assets,
        "accounts_to_create": accounts,
        "totals": {
            key: sum((row[key] for row in last_years), ZERO)
            for key in ("tax_book_value_before", "tax_book_value", "commercial_book_value")
        },
    }
