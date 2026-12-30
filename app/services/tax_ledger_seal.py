"""Siegel des Steuerbuchs: festgeschriebene Sätze und Jahre erkennen und prüfen (ADR-016).

Greift nur auf die Modelle zu, damit Steuerbuch, Anlagenwerte, Steuermeldungen und
Integritätsprüfung dieselbe Sperre ohne Ringimport benutzen können. Festgeschrieben und wieder
geöffnet wird in ``tax_ledger_closing``.
"""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass
from datetime import datetime
from typing import Any

from sqlalchemy import ColumnElement, and_, select
from sqlalchemy.orm import Session, selectinload

from app.services.content_hash import canonical_amount, canonical_hash, canonical_timestamp
from app.services.tax_ledger_rules import TaxLedgerError
from domain.models import (
    AssetTaxMovement,
    AssetTaxValuation,
    Document,
    FiscalYear,
    TaxAdjustment,
    TaxLedgerClosing,
)

SEAL_VERSION = 1


class TaxLedgerClosed(TaxLedgerError):
    """Das Jahr ist festgeschrieben."""

    def __init__(self, label: str) -> None:
        super().__init__(
            f"Das Steuerbuch {label} ist festgeschrieben. Korrigieren lässt es sich nur nach dem "
            "Wiederöffnen, und das geht nur vor der verbindlichen Abgabe der Steuermeldungen."
        )


# --- Siegel je Satz -----------------------------------------------------------------------------


def tax_adjustment_hash(item: TaxAdjustment) -> str:
    """Prüfsumme über den ganzen Satz samt Zeilen, Anlagegut und Vermerk des Festschreibens."""
    if item.sealed_at is None or not item.sealed_by:
        raise ValueError("Only sealed tax adjustments can be hashed.")
    if item.content_hash_version != SEAL_VERSION:
        raise ValueError(f"Unsupported tax adjustment hash version: {item.content_hash_version}")
    link = item.asset_link
    return canonical_hash(
        {
            "asset_link": {"fixed_asset_id": link.fixed_asset_id} if link else None,
            "company_id": item.company_id,
            "content_hash_version": item.content_hash_version,
            "created_at": canonical_timestamp(item.created_at),
            "created_by": item.created_by,
            "description": item.description,
            "fiscal_year_id": item.fiscal_year_id,
            "id": item.id,
            "kind": item.kind,
            "legal_basis": item.legal_basis,
            "lines": [
                {
                    "account_id": line.account_id,
                    "credit_amount": canonical_amount(line.credit_amount),
                    "debit_amount": canonical_amount(line.debit_amount),
                    "id": line.id,
                    "line_number": line.line_number,
                }
                for line in sorted(item.lines, key=lambda line: (line.line_number, line.id))
            ],
            "reason": item.reason,
            "reversal_of_id": item.reversal_of_id,
            "sealed_at": canonical_timestamp(item.sealed_at),
            "sealed_by": item.sealed_by,
            "tenant_id": item.tenant_id,
            "updated_at": canonical_timestamp(item.updated_at),
            "updated_by": item.updated_by,
        }
    )


def seal_tax_adjustment(item: TaxAdjustment, *, sealed_at: datetime, sealed_by: str) -> None:
    # Vorher laden: Ein Autoflush zwischen Vermerk und Prüfsumme würde die Datenbank verletzen.
    list(item.lines), item.asset_link
    item.sealed_at, item.sealed_by = sealed_at, sealed_by
    item.content_hash_version = SEAL_VERSION
    item.content_hash = tax_adjustment_hash(item)


def in_effect() -> ColumnElement[bool]:
    """Sätze, die weder storniert noch selbst ein Storno sind."""
    return and_(TaxAdjustment.reversal_of_id.is_(None), ~TaxAdjustment.reversed_by.has())


# --- Festgeschriebene Jahre ---------------------------------------------------------------------


def active_closing(session: Session, fiscal_year_id: int) -> TaxLedgerClosing | None:
    return session.scalar(
        select(TaxLedgerClosing).where(
            TaxLedgerClosing.fiscal_year_id == fiscal_year_id,
            TaxLedgerClosing.reopened_at.is_(None),
        )
    )


def closed_fiscal_years(session: Session, company_id: int) -> list[FiscalYear]:
    """Wirtschaftsjahre mit festgeschriebenem Steuerbuch, zeitlich geordnet."""
    return list(
        session.scalars(
            select(FiscalYear)
            .join(TaxLedgerClosing, TaxLedgerClosing.fiscal_year_id == FiscalYear.id)
            .where(
                TaxLedgerClosing.company_id == company_id,
                TaxLedgerClosing.reopened_at.is_(None),
            )
            .order_by(FiscalYear.start_date)
        )
    )


def check_year_open(session: Session, fiscal_year: FiscalYear) -> None:
    if active_closing(session, fiscal_year.id) is not None:
        raise TaxLedgerClosed(fiscal_year.label)


# --- Siegel je Jahr -----------------------------------------------------------------------------


def _year_adjustments(session: Session, closing_or_year: Any) -> list[TaxAdjustment]:
    return list(
        session.scalars(
            select(TaxAdjustment)
            .where(
                TaxAdjustment.company_id == closing_or_year.company_id,
                TaxAdjustment.fiscal_year_id == closing_or_year.fiscal_year_id,
            )
            .options(selectinload(TaxAdjustment.lines), selectinload(TaxAdjustment.asset_link))
            .order_by(TaxAdjustment.id)
            .execution_options(populate_existing=True)
        )
    )


def record_list(items: Iterable[TaxAdjustment]) -> list[dict[str, object]]:
    return [{"id": item.id, "content_hash": item.content_hash} for item in items]


def movement_list(session: Session, company_id: int, fiscal_year_id: int) -> list[dict[str, Any]]:
    """Steuerliche Bewegungen der Anlagegüter im Jahr, auch die ohne eigenen Satz."""
    return [
        {
            "id": item_id,
            "fixed_asset_id": asset_id,
            "kind": kind,
            "amount": canonical_amount(amount),
            "tax_adjustment_id": adjustment_id,
        }
        for item_id, asset_id, kind, amount, adjustment_id in session.execute(
            select(
                AssetTaxMovement.id,
                AssetTaxValuation.fixed_asset_id,
                AssetTaxMovement.kind,
                AssetTaxMovement.amount,
                AssetTaxMovement.tax_adjustment_id,
            )
            .join(AssetTaxValuation, AssetTaxValuation.id == AssetTaxMovement.valuation_id)
            .where(
                AssetTaxMovement.company_id == company_id,
                AssetTaxMovement.fiscal_year_id == fiscal_year_id,
            )
            .order_by(AssetTaxMovement.id)
        )
    ]


def closing_hash(closing: TaxLedgerClosing) -> str:
    """Prüfsumme über alles außer dem Wiederöffnen, das erst später dazukommt."""
    if closing.content_hash_version != SEAL_VERSION:
        raise ValueError(f"Unsupported tax ledger hash version: {closing.content_hash_version}")
    return canonical_hash(
        {
            "closed_at": canonical_timestamp(closing.closed_at),
            "closed_by": closing.closed_by,
            "company_id": closing.company_id,
            "content": closing.content,
            "content_hash_version": closing.content_hash_version,
            "fiscal_year_id": closing.fiscal_year_id,
            "tenant_id": closing.tenant_id,
            "version": closing.version,
        }
    )


@dataclass(frozen=True, slots=True)
class SealProblem:
    """Abweichung vom Siegel; ``adjustment_id`` nur, wenn sie einen einzelnen Satz betrifft."""

    code: str
    message: str
    adjustment_id: int | None = None


def closing_problems(session: Session, closing: TaxLedgerClosing) -> list[SealProblem]:
    """Ob Jahr und Sätze noch genau so da sind, wie sie festgeschrieben wurden.

    Ein wieder geöffnetes Jahr darf neue Sätze haben, die festgeschriebenen bleiben unverändert.
    """
    problems = []
    try:
        intact = closing_hash(closing) == closing.content_hash
    except ValueError:
        intact = False
    if not intact:
        problems.append(
            SealProblem("closing_hash_mismatch", "Tax ledger closing does not match its hash.")
        )
    stored = {row["id"]: row["content_hash"] for row in closing.content.get("records", [])}
    current = {item.id: item for item in _year_adjustments(session, closing)}
    for adjustment_id, content_hash in stored.items():
        item = current.get(adjustment_id)
        if item is None:
            problems.append(
                SealProblem("record_missing", "Sealed tax adjustment is missing.", adjustment_id)
            )
        elif item.content_hash != content_hash:
            problems.append(
                SealProblem(
                    "record_changed",
                    "Tax adjustment does not carry the seal of the tax ledger closing.",
                    adjustment_id,
                )
            )
    problems += [
        SealProblem("content_hash_mismatch", "Sealed tax adjustment was changed.", item.id)
        for item in current.values()
        if not adjustment_is_intact(item)
    ]
    documents = {item["id"]: item["file_sha256"] for item in closing.content.get("documents", [])}
    stored_documents = session.execute(
        select(Document.id, Document.file_sha256).where(Document.id.in_(documents))
    )
    if documents != {item_id: file_sha256 for item_id, file_sha256 in stored_documents}:
        problems.append(
            SealProblem("documents_changed", "Reports stored with the tax ledger were changed.")
        )
    if closing.reopened_at is not None:
        return problems
    problems += [
        SealProblem("record_added", "Tax adjustment was added to a sealed year.", adjustment_id)
        for adjustment_id in current
        if adjustment_id not in stored
    ]
    sealed_movements = closing.content.get("movements") or []
    known = {item["id"] for item in sealed_movements}
    # Ohne Satz ändert eine Bewegung die Steuerbilanz nicht: Sie entsteht, wenn ein Gut erst später
    # eigene steuerliche Werte bekommt, die in diesem Jahr noch gleich waren.
    movements = [
        item
        for item in movement_list(session, closing.company_id, closing.fiscal_year_id)
        if item["id"] in known or item["tax_adjustment_id"] is not None
    ]
    if movements != sealed_movements:
        problems.append(
            SealProblem("movements_changed", "Tax depreciation of a sealed year was changed.")
        )
    return problems


def adjustment_is_intact(item: TaxAdjustment) -> bool:
    """Ob ein festgeschriebener Satz zu seinem Siegel passt; offene Sätze haben keines."""
    if item.content_hash is None:
        return item.sealed_at is None
    try:
        return tax_adjustment_hash(item) == item.content_hash
    except ValueError:
        return False


# --- Freigabe der Steuermeldungen ---------------------------------------------------------------


def release_problem(session: Session, fiscal_year_id: int | None, fingerprint: str) -> str | None:
    """Warum Meldungen eines Jahres mit Steuerbuch nicht geprüft und gesendet werden dürfen.

    ``fingerprint`` ist die heutige Prüfsumme über Hauptbuch und Steuerbuch (``tax_result``).
    """
    fiscal_year = session.get(FiscalYear, fiscal_year_id) if fiscal_year_id else None
    closing = active_closing(session, fiscal_year.id) if fiscal_year else None
    if closing is None:
        label = f" {fiscal_year.label}" if fiscal_year else ""
        return (
            f"Gesperrt: Das Steuerbuch{label} ist noch nicht festgeschrieben. Prüfen mit ERiC und "
            "Senden gehen erst danach (Steuern & Berichte → Jahresabschluss)."
        )
    broken = [
        item.fiscal_year.label
        for item in session.scalars(
            select(TaxLedgerClosing)
            .join(FiscalYear, FiscalYear.id == TaxLedgerClosing.fiscal_year_id)
            .where(
                TaxLedgerClosing.company_id == closing.company_id,
                TaxLedgerClosing.reopened_at.is_(None),
                FiscalYear.start_date <= fiscal_year.start_date,
            )
            .order_by(FiscalYear.start_date)
        )
        if closing_problems(session, item)
    ]
    if broken:
        return (
            f"Gesperrt: Das festgeschriebene Steuerbuch {', '.join(broken)} passt nicht mehr zu "
            "seinem Siegel. Bitte die Integritätsprüfung ausführen und nichts senden."
        )
    if closing.content.get("fingerprint") != fingerprint:
        return (
            f"Gesperrt: Hauptbuch und Steuerbuch {fiscal_year.label} passen nicht mehr zu dem "
            "Stand, der festgeschrieben wurde. Bitte die Integritätsprüfung ausführen."
        )
    return None
