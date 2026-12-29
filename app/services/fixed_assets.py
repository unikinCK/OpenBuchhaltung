"""Anlagenbuchhaltung: Anlagegüter anlegen, Abschreibungspläne rechnen und
planmäßige/außerplanmäßige AfA sowie Abgänge verbuchen.

Die Abschreibung wird direkt gebucht (Direktabschreibung):
``Soll Abschreibungsaufwand  an  Haben Anlagekonto``. Der Buchwert eines
Anlageguts ergibt sich aus den Anschaffungskosten abzüglich aller verbuchten
Abschreibungszeilen (planmäßig, außerplanmäßig, Abgang).
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date
from decimal import Decimal

from sqlalchemy import func, select
from sqlalchemy.orm import Session, object_session, selectinload

from app.services.asset_tax_rules import disposal_block, reversal_block
from app.services.audit_log import log_audit_event
from app.services.controlling import ControllingError, validate_controlling_assignment
from app.services.journal_entries import (
    JournalEntryInput,
    JournalLineInput,
    create_journal_entry,
)
from domain.models import Account, Company, DepreciationEntry, FixedAsset
from domain.services import depreciation as afa

CENT = Decimal("0.01")
NOTES_MAX_LENGTH = 255  # Spaltenlänge fixed_asset.notes (String(255))


class FixedAssetError(ValueError):
    """Ungültige Anlagen-/Abschreibungsaktion."""


@dataclass(slots=True)
class FixedAssetInput:
    company_id: int
    asset_number: str
    name: str
    acquisition_date: date
    acquisition_cost: Decimal
    method: str
    changed_by: str = "system"
    in_service_date: date | None = None  # Standard: Anschaffungsdatum
    useful_life_months: int | None = None
    degressive_rate: Decimal | None = None
    total_units: Decimal | None = None
    residual_value: Decimal = Decimal("0.00")
    keep_memo_value: bool = False
    notes: str | None = None
    # Konten per interner ID ODER Kontonummer.
    asset_account_id: int | None = None
    asset_account_code: str | None = None
    depreciation_account_id: int | None = None
    depreciation_account_code: str | None = None
    cost_center_id: int | None = None
    profit_center_id: int | None = None


def _resolve_account(
    *, session: Session, company: Company, account_id: int | None, code: str | None, label: str
) -> Account:
    account: Account | None = None
    if account_id is not None:
        account = session.get(Account, account_id)
    elif code and code.strip():
        account = session.execute(
            select(Account).where(
                Account.company_id == company.id, Account.code == code.strip()
            )
        ).scalar_one_or_none()
    if account is None or account.company_id != company.id:
        raise FixedAssetError(f"{label} nicht gefunden.")
    if not account.is_active:
        raise FixedAssetError(f"{label} ist inaktiv.")
    return account


def _extraordinary_per_year(asset: FixedAsset) -> dict[int, Decimal]:
    """Gebuchte Sonder-/außerplanmäßige Abschreibungen je Wirtschaftsjahr."""
    session = object_session(asset)
    if session is None or asset.id is None:
        return {}
    rows = session.execute(
        select(DepreciationEntry.fiscal_year, func.sum(DepreciationEntry.amount))
        .where(
            DepreciationEntry.fixed_asset_id == asset.id,
            DepreciationEntry.kind == "ausserplanmaessig",
        )
        .group_by(DepreciationEntry.fiscal_year)
    )
    return {year: Decimal(amount).quantize(CENT) for year, amount in rows}


def _asset_params(
    asset: FixedAsset,
    units_per_year: dict[int, Decimal] | None = None,
    extraordinary_per_year: dict[int, Decimal] | None = None,
) -> afa.AssetParams:
    return afa.AssetParams(
        method=asset.method,
        acquisition_cost=asset.acquisition_cost,
        in_service_date=asset.in_service_date,
        useful_life_months=asset.useful_life_months,
        degressive_rate=asset.degressive_rate,
        residual_value=asset.residual_value,
        keep_memo_value=asset.keep_memo_value,
        total_units=asset.total_units,
        units_per_year=units_per_year or {},
        extraordinary_per_year=extraordinary_per_year or {},
    )


def create_fixed_asset(*, session: Session, payload: FixedAssetInput) -> FixedAsset:
    company = session.get(Company, payload.company_id)
    if company is None:
        raise FixedAssetError("Gesellschaft nicht gefunden.")

    method = payload.method.strip()
    if method not in afa.METHODS:
        raise FixedAssetError(
            "Unbekanntes AfA-Verfahren. Erlaubt: " + ", ".join(sorted(afa.METHODS))
        )

    asset_number = payload.asset_number.strip()
    name = payload.name.strip()
    if not asset_number or not name:
        raise FixedAssetError("Inventarnummer und Bezeichnung sind Pflichtfelder.")
    if payload.notes and len(payload.notes.strip()) > NOTES_MAX_LENGTH:
        raise FixedAssetError(
            f"Notizen dürfen höchstens {NOTES_MAX_LENGTH} Zeichen lang sein."
        )
    if payload.acquisition_cost <= Decimal("0.00"):
        raise FixedAssetError("Anschaffungskosten müssen größer 0 sein.")

    asset_account = _resolve_account(
        session=session,
        company=company,
        account_id=payload.asset_account_id,
        code=payload.asset_account_code,
        label="Anlagekonto",
    )
    depreciation_account = _resolve_account(
        session=session,
        company=company,
        account_id=payload.depreciation_account_id,
        code=payload.depreciation_account_code,
        label="Abschreibungskonto",
    )

    in_service = payload.in_service_date or payload.acquisition_date
    assignment_date = max(in_service, date.today())
    try:
        validate_controlling_assignment(
            session=session,
            company_id=company.id,
            entry_date=assignment_date,
            unit_id=payload.cost_center_id,
            expected_type="cost_center",
        )
        validate_controlling_assignment(
            session=session,
            company_id=company.id,
            entry_date=assignment_date,
            unit_id=payload.profit_center_id,
            expected_type="profit_center",
        )
    except ControllingError as exc:
        raise FixedAssetError(str(exc)) from exc
    asset = FixedAsset(
        tenant_id=company.tenant_id,
        company_id=company.id,
        asset_number=asset_number,
        name=name,
        acquisition_date=payload.acquisition_date,
        in_service_date=in_service,
        acquisition_cost=payload.acquisition_cost.quantize(CENT),
        method=method,
        useful_life_months=payload.useful_life_months,
        degressive_rate=payload.degressive_rate,
        total_units=payload.total_units,
        residual_value=(payload.residual_value or Decimal("0.00")).quantize(CENT),
        keep_memo_value=payload.keep_memo_value,
        asset_account_id=asset_account.id,
        depreciation_account_id=depreciation_account.id,
        cost_center_id=payload.cost_center_id,
        profit_center_id=payload.profit_center_id,
        status="active",
        notes=(payload.notes or "").strip() or None,
    )

    # Parameter des Verfahrens früh validieren (z. B. fehlende Nutzungsdauer),
    # außer bei rein nutzungsabhängiger/manueller Buchung.
    if method not in {afa.LEISTUNG, afa.MANUELL}:
        afa.compute_schedule(_asset_params(asset))

    session.add(asset)
    session.flush()

    log_audit_event(
        session=session,
        tenant_id=company.tenant_id,
        company_id=company.id,
        entity_type="fixed_asset",
        entity_id=str(asset.id),
        action="created",
        changed_by=payload.changed_by,
        payload={
            "asset_number": asset.asset_number,
            "name": asset.name,
            "method": asset.method,
            "acquisition_cost": str(asset.acquisition_cost),
            "cost_center_id": asset.cost_center_id,
            "profit_center_id": asset.profit_center_id,
        },
    )
    session.commit()
    session.refresh(asset)
    return asset


def list_fixed_assets(
    *, session: Session, company_id: int, include_disposed: bool = True
) -> list[FixedAsset]:
    stmt = (
        select(FixedAsset)
        .options(
            selectinload(FixedAsset.asset_account),
            selectinload(FixedAsset.depreciation_account),
            selectinload(FixedAsset.depreciation_entries),
        )
        .where(FixedAsset.company_id == company_id)
        .order_by(FixedAsset.asset_number, FixedAsset.id)
    )
    if not include_disposed:
        stmt = stmt.where(FixedAsset.status.not_in(["disposed", "cancelled"]))
    return session.execute(stmt).scalars().all()


def _has_depreciation_entries(session: Session, fixed_asset_id: int) -> bool:
    return (
        session.execute(
            select(DepreciationEntry.id).where(
                DepreciationEntry.fixed_asset_id == fixed_asset_id
            )
        ).first()
        is not None
    )


def update_fixed_asset(
    *,
    session: Session,
    fixed_asset_id: int,
    changed_by: str,
    name: str | None = None,
    acquisition_cost: Decimal | None = None,
    method: str | None = None,
    useful_life_months: int | None = None,
    degressive_rate: Decimal | None = None,
    total_units: Decimal | None = None,
    in_service_date: date | None = None,
    notes: str | None = None,
) -> FixedAsset:
    """Korrigiert Stammdaten eines Anlageguts (z. B. falsche Bezeichnung oder AK).

    Anschaffungskosten, AfA-Verfahren, Nutzungsdauer, degressiver Prozentsatz,
    Gesamtleistung und Inbetriebnahmedatum sind nur änderbar, solange noch
    keine Abschreibungen gebucht wurden (z. B. nachträgliche AK-Minderung
    durch Rechnungskorrektur oder Umstellung auf die degressive bzw. digitale
    Sofort-AfA); die zugehörige Hauptbuch-Korrektur erfolgt separat als
    reguläre Buchung.
    """
    asset = session.get(FixedAsset, fixed_asset_id)
    if asset is None:
        raise FixedAssetError("Anlagegut nicht gefunden.")
    _guard_active(asset)

    changes: dict[str, dict[str, str | None]] = {}

    def _guard_plan_change(label: str) -> None:
        if _has_depreciation_entries(session, asset.id):
            raise FixedAssetError(
                f"{label} nicht mehr änderbar, sobald Abschreibungen gebucht wurden."
            )

    if name is not None:
        new_name = name.strip()
        if not new_name:
            raise FixedAssetError("Die Bezeichnung darf nicht leer sein.")
        if new_name != asset.name:
            changes["name"] = {"old": asset.name, "new": new_name}
            asset.name = new_name

    if acquisition_cost is not None:
        new_cost = acquisition_cost.quantize(CENT)
        if new_cost <= Decimal("0.00"):
            raise FixedAssetError("Anschaffungskosten müssen größer 0 sein.")
        if new_cost != asset.acquisition_cost:
            _guard_plan_change("Anschaffungskosten sind")
            changes["acquisition_cost"] = {
                "old": str(asset.acquisition_cost),
                "new": str(new_cost),
            }
            asset.acquisition_cost = new_cost

    if method is not None:
        new_method = method.strip()
        if new_method not in afa.METHODS:
            raise FixedAssetError(
                "Unbekanntes AfA-Verfahren. Erlaubt: " + ", ".join(sorted(afa.METHODS))
            )
        if new_method != asset.method:
            _guard_plan_change("Das AfA-Verfahren ist")
            changes["method"] = {"old": asset.method, "new": new_method}
            asset.method = new_method

    if useful_life_months is not None:
        if useful_life_months <= 0:
            raise FixedAssetError("Nutzungsdauer (Monate) muss größer 0 sein.")
        if useful_life_months != asset.useful_life_months:
            _guard_plan_change("Die Nutzungsdauer ist")
            changes["useful_life_months"] = {
                "old": str(asset.useful_life_months) if asset.useful_life_months else None,
                "new": str(useful_life_months),
            }
            asset.useful_life_months = useful_life_months

    if degressive_rate is not None:
        if degressive_rate <= Decimal("0.00"):
            raise FixedAssetError("Der degressive Prozentsatz muss größer 0 sein.")
        if degressive_rate != asset.degressive_rate:
            _guard_plan_change("Der degressive Prozentsatz ist")
            changes["degressive_rate"] = {
                "old": str(asset.degressive_rate) if asset.degressive_rate else None,
                "new": str(degressive_rate),
            }
            asset.degressive_rate = degressive_rate

    if total_units is not None:
        if total_units <= Decimal("0.00"):
            raise FixedAssetError("Die Gesamtleistung muss größer 0 sein.")
        if total_units != asset.total_units:
            _guard_plan_change("Die Gesamtleistung ist")
            changes["total_units"] = {
                "old": str(asset.total_units) if asset.total_units else None,
                "new": str(total_units),
            }
            asset.total_units = total_units

    if in_service_date is not None and in_service_date != asset.in_service_date:
        _guard_plan_change("Das Inbetriebnahmedatum ist")
        changes["in_service_date"] = {
            "old": asset.in_service_date.isoformat(),
            "new": in_service_date.isoformat(),
        }
        asset.in_service_date = in_service_date

    if changes.keys() & {
        "acquisition_cost",
        "method",
        "useful_life_months",
        "degressive_rate",
        "total_units",
        "in_service_date",
    }:
        # Geänderte Plan-Parameter früh validieren (z. B. fehlende Nutzungsdauer).
        if asset.method not in {afa.LEISTUNG, afa.MANUELL}:
            try:
                afa.compute_schedule(_asset_params(asset))
            except afa.DepreciationError as exc:
                raise FixedAssetError(str(exc)) from exc

    if notes is not None:
        new_notes = notes.strip() or None
        if new_notes and len(new_notes) > NOTES_MAX_LENGTH:
            raise FixedAssetError(
                f"Notizen dürfen höchstens {NOTES_MAX_LENGTH} Zeichen lang sein."
            )
        if new_notes != asset.notes:
            changes["notes"] = {"old": asset.notes, "new": new_notes}
            asset.notes = new_notes

    if not changes:
        raise FixedAssetError("Keine Änderungen angegeben.")

    log_audit_event(
        session=session,
        tenant_id=asset.tenant_id,
        company_id=asset.company_id,
        entity_type="fixed_asset",
        entity_id=str(asset.id),
        action="updated",
        changed_by=changed_by,
        payload={"asset_number": asset.asset_number, "changes": changes},
    )
    session.commit()
    session.refresh(asset)
    return asset


def cancel_fixed_asset(
    *,
    session: Session,
    fixed_asset_id: int,
    changed_by: str,
    reason: str | None = None,
) -> FixedAsset:
    """Storniert ein fälschlich angelegtes Anlagegut ohne Abgangsbuchung.

    Anders als der Anlagenabgang (:func:`dispose_fixed_asset`) wird kein
    Restbuchwert ausgebucht – der Storno ist für Güter gedacht, die nie ins
    Anlagevermögen gehörten (z. B. retournierte oder weiterverkaufte Käufe).
    Die zugehörige Hauptbuch-Korrektur erfolgt separat als reguläre Buchung.
    Nur möglich, solange keine Abschreibungen gebucht wurden.
    """
    asset = session.get(FixedAsset, fixed_asset_id)
    if asset is None:
        raise FixedAssetError("Anlagegut nicht gefunden.")
    _guard_active(asset)
    if _has_depreciation_entries(session, asset.id):
        raise FixedAssetError(
            "Für das Anlagegut wurden bereits Abschreibungen gebucht – "
            "bitte einen Anlagenabgang buchen statt zu stornieren."
        )
    if blocked := reversal_block(session, asset):
        raise FixedAssetError(blocked)

    asset.status = "cancelled"
    if reason and reason.strip():
        suffix = f"Storniert: {reason.strip()}"
        combined = f"{asset.notes}\n{suffix}" if asset.notes else suffix
        asset.notes = combined[:NOTES_MAX_LENGTH]

    log_audit_event(
        session=session,
        tenant_id=asset.tenant_id,
        company_id=asset.company_id,
        entity_type="fixed_asset",
        entity_id=str(asset.id),
        action="cancelled",
        changed_by=changed_by,
        payload={
            "asset_number": asset.asset_number,
            "name": asset.name,
            "acquisition_cost": str(asset.acquisition_cost),
            "reason": (reason or "").strip() or None,
        },
    )
    session.commit()
    session.refresh(asset)
    return asset


def posted_depreciation_total(*, session: Session, fixed_asset_id: int) -> Decimal:
    total = session.scalar(
        select(func.coalesce(func.sum(DepreciationEntry.amount), 0)).where(
            DepreciationEntry.fixed_asset_id == fixed_asset_id
        )
    )
    return Decimal(total or 0).quantize(CENT)


def current_book_value(*, session: Session, asset: FixedAsset) -> Decimal:
    return (
        asset.acquisition_cost - posted_depreciation_total(session=session, fixed_asset_id=asset.id)
    ).quantize(CENT)


def depreciation_schedule(
    asset: FixedAsset, units_per_year: dict[int, Decimal] | None = None
) -> list[afa.ScheduleRow]:
    """Abschreibungsplan einschließlich bereits gebuchter Zusatzabschreibungen."""
    return afa.compute_schedule(
        _asset_params(asset, units_per_year, _extraordinary_per_year(asset))
    )


def _planned_amount_for_year(
    asset: FixedAsset, fiscal_year: int, units: Decimal | None
) -> tuple[Decimal, str]:
    """Planmäßiger AfA-Betrag eines Jahres samt Notiz."""
    if asset.method == afa.LEISTUNG:
        if units is None or units <= Decimal("0.00"):
            raise FixedAssetError("Für die Leistungs-AfA ist die Jahresleistung anzugeben.")
        params = _asset_params(asset, {fiscal_year: units})
        rows = afa.compute_schedule(params)
        if not rows:
            return Decimal("0.00"), ""
        return rows[0].depreciation, rows[0].note

    for row in depreciation_schedule(asset):
        if row.year == fiscal_year:
            return row.depreciation, row.note
    return Decimal("0.00"), ""


def commercial_floor(asset: FixedAsset) -> Decimal:
    return afa.floor_value(_asset_params(asset))


def _book_depreciation(
    *,
    session: Session,
    asset: FixedAsset,
    fiscal_year: int,
    amount: Decimal,
    kind: str,
    depreciation_date: date,
    note: str | None,
    changed_by: str,
    commit: bool = True,
) -> DepreciationEntry:
    """Bucht eine AfA-Zeile samt Journalbuchung.

    Journalbuchung, ``DepreciationEntry`` und Statuswechsel werden in einer
    Transaktion persistiert (``commit=False`` in ``create_journal_entry``),
    damit ein Fehler nach der Buchung keine Waisenbuchung hinterlässt, die ein
    erneuter Versuch doppelt buchen würde.
    """
    book_value_before = current_book_value(session=session, asset=asset)
    book_value_after = (book_value_before - amount).quantize(CENT)

    entry = create_journal_entry(
        session=session,
        payload=JournalEntryInput(
            company_id=asset.company_id,
            entry_date=depreciation_date,
            description=f"AfA {asset.asset_number} {asset.name} ({kind}) {fiscal_year}",
            status="posted",
            changed_by=changed_by,
            post_to_closing_period=True,
            lines=[
                JournalLineInput(
                    account_id=asset.depreciation_account_id,
                    debit_amount=amount,
                    credit_amount=Decimal("0.00"),
                    description=f"Abschreibung {asset.asset_number}",
                    cost_center_id=asset.cost_center_id,
                    profit_center_id=asset.profit_center_id,
                ),
                JournalLineInput(
                    account_id=asset.asset_account_id,
                    debit_amount=Decimal("0.00"),
                    credit_amount=amount,
                    description=f"Wertminderung {asset.asset_number}",
                ),
            ],
        ),
        commit=False,
    )

    depreciation_entry = DepreciationEntry(
        tenant_id=asset.tenant_id,
        company_id=asset.company_id,
        fixed_asset_id=asset.id,
        journal_entry_id=entry.id,
        fiscal_year=fiscal_year,
        depreciation_date=depreciation_date,
        kind=kind,
        amount=amount,
        book_value_before=book_value_before,
        book_value_after=book_value_after,
        note=note,
    )
    session.add(depreciation_entry)

    if book_value_after <= commercial_floor(asset) and asset.status == "active":
        asset.status = "fully_depreciated"

    log_audit_event(
        session=session,
        tenant_id=asset.tenant_id,
        company_id=asset.company_id,
        entity_type="fixed_asset",
        entity_id=str(asset.id),
        action=f"depreciation_{kind}",
        changed_by=changed_by,
        payload={
            "fiscal_year": fiscal_year,
            "amount": str(amount),
            "book_value_after": str(book_value_after),
            "journal_entry_id": entry.id,
            "cost_center_id": asset.cost_center_id,
            "profit_center_id": asset.profit_center_id,
        },
    )
    if commit:
        session.commit()
        session.refresh(depreciation_entry)
    else:
        session.flush()
    return depreciation_entry


def _guard_active(asset: FixedAsset) -> None:
    if asset.status == "disposed":
        raise FixedAssetError("Das Anlagegut ist bereits abgegangen.")
    if asset.status == "cancelled":
        raise FixedAssetError("Das Anlagegut ist storniert.")


def _existing_kind(session: Session, asset_id: int, fiscal_year: int, kind: str) -> bool:
    return (
        session.execute(
            select(DepreciationEntry.id).where(
                DepreciationEntry.fixed_asset_id == asset_id,
                DepreciationEntry.fiscal_year == fiscal_year,
                DepreciationEntry.kind == kind,
            )
        ).first()
        is not None
    )


def post_depreciation(
    *,
    session: Session,
    fixed_asset_id: int,
    fiscal_year: int,
    changed_by: str,
    units: Decimal | None = None,
    depreciation_date: date | None = None,
) -> DepreciationEntry:
    """Verbucht die planmäßige AfA eines Wirtschaftsjahres."""
    asset = session.get(FixedAsset, fixed_asset_id)
    if asset is None:
        raise FixedAssetError("Anlagegut nicht gefunden.")
    _guard_active(asset)
    if _existing_kind(session, asset.id, fiscal_year, "planmaessig"):
        raise FixedAssetError(
            f"Für {fiscal_year} wurde bereits eine planmäßige Abschreibung gebucht."
        )

    amount, note = _planned_amount_for_year(asset, fiscal_year, units)
    amount = amount.quantize(CENT)
    if amount <= Decimal("0.00"):
        raise FixedAssetError(
            f"Für {fiscal_year} ist keine planmäßige Abschreibung vorgesehen."
        )

    book_value = current_book_value(session=session, asset=asset)
    max_amount = (book_value - commercial_floor(asset)).quantize(CENT)
    if max_amount <= Decimal("0.00"):
        raise FixedAssetError("Das Anlagegut ist bereits vollständig abgeschrieben.")
    amount = min(amount, max_amount)

    return _book_depreciation(
        session=session,
        asset=asset,
        fiscal_year=fiscal_year,
        amount=amount,
        kind="planmaessig",
        depreciation_date=depreciation_date or date(fiscal_year, 12, 31),
        note=note or None,
        changed_by=changed_by,
    )


def record_impairment(
    *,
    session: Session,
    fixed_asset_id: int,
    fiscal_year: int,
    amount: Decimal,
    changed_by: str,
    depreciation_date: date | None = None,
    note: str | None = None,
) -> DepreciationEntry:
    """Außerplanmäßige Abschreibung / AfaA (§ 253 Abs. 3 HGB, § 7 Abs. 1 S. 7 EStG)."""
    asset = session.get(FixedAsset, fixed_asset_id)
    if asset is None:
        raise FixedAssetError("Anlagegut nicht gefunden.")
    _guard_active(asset)
    if _existing_kind(session, asset.id, fiscal_year, "ausserplanmaessig"):
        raise FixedAssetError(
            f"Für {fiscal_year} wurde bereits eine außerplanmäßige Abschreibung gebucht."
        )

    amount = amount.quantize(CENT)
    if amount <= Decimal("0.00"):
        raise FixedAssetError("Der Abschreibungsbetrag muss größer 0 sein.")
    book_value = current_book_value(session=session, asset=asset)
    if amount > book_value:
        raise FixedAssetError("Der Betrag übersteigt den aktuellen Buchwert.")

    return _book_depreciation(
        session=session,
        asset=asset,
        fiscal_year=fiscal_year,
        amount=amount,
        kind="ausserplanmaessig",
        depreciation_date=depreciation_date or date(fiscal_year, 12, 31),
        note=note or "außerplanmäßige Abschreibung",
        changed_by=changed_by,
    )


def dispose_fixed_asset(
    *,
    session: Session,
    fixed_asset_id: int,
    disposal_date: date,
    changed_by: str,
    proceeds: Decimal | None = None,
    fiscal_year: int | None = None,
) -> FixedAsset:
    """Bucht den Restbuchwert aus (Anlagenabgang) und markiert das Gut als abgegangen.

    Der etwaige Veräußerungserlös wird am Anlagegut vermerkt; die Ertragsbuchung
    (Erlöse aus Anlagenabgang / Buchgewinn oder -verlust) erfolgt separat als
    reguläre Buchung.
    """
    asset = session.get(FixedAsset, fixed_asset_id)
    if asset is None:
        raise FixedAssetError("Anlagegut nicht gefunden.")
    _guard_active(asset)
    if blocked := disposal_block(session, asset):
        raise FixedAssetError(blocked)

    year = fiscal_year or disposal_date.year
    book_value = current_book_value(session=session, asset=asset)
    if book_value > Decimal("0.00") and not _existing_kind(session, asset.id, year, "abgang"):
        # Restbuchwert-Buchung und Abgangsstatus in einer Transaktion.
        _book_depreciation(
            session=session,
            asset=asset,
            fiscal_year=year,
            amount=book_value,
            kind="abgang",
            depreciation_date=disposal_date,
            note="Restbuchwert Anlagenabgang",
            changed_by=changed_by,
            commit=False,
        )

    asset.status = "disposed"
    asset.disposal_date = disposal_date
    asset.disposal_proceeds = proceeds.quantize(CENT) if proceeds is not None else None

    log_audit_event(
        session=session,
        tenant_id=asset.tenant_id,
        company_id=asset.company_id,
        entity_type="fixed_asset",
        entity_id=str(asset.id),
        action="disposed",
        changed_by=changed_by,
        payload={
            "disposal_date": disposal_date.isoformat(),
            "proceeds": str(asset.disposal_proceeds) if asset.disposal_proceeds else None,
            "residual_book_value": str(book_value),
        },
    )
    session.commit()
    session.refresh(asset)
    return asset
