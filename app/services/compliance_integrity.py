"""Cryptographic integrity checks for finalized accounting records and documents."""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass
from datetime import datetime, timezone
from decimal import Decimal
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session, selectinload

from app.services.asset_tax_rules import (
    asset_tax_valuations,
    commercial_depreciation,
    valuation_issues,
)
from app.services.audit_log import AuditIntegrityResult, verify_audit_log_integrity
from app.services.documents import verify_document_file
from app.services.tax_ledger_rules import (
    ASSET_KIND,
    BALANCE_TYPES,
    OPENING_KIND,
    ledger_spans,
)
from domain.models import (
    AssetTaxValuation,
    Company,
    Document,
    FiscalYear,
    JournalEntry,
    TaxAdjustment,
    TaxAdjustmentAsset,
    TaxAdjustmentLine,
)

# Version 3 nimmt den Geschäftspartner je Zeile auf, Version 4 das Leistungsdatum
# der Buchung, Version 5 Fremdwährung, Fremdbetrag und Kurs je Zeile. Siegel älterer
# Versionen bleiben unverändert gültig und prüfbar.
JOURNAL_CONTENT_HASH_VERSION = 5
SUPPORTED_JOURNAL_CONTENT_HASH_VERSIONS = (2, 3, 4, 5)


@dataclass(frozen=True, slots=True)
class ComplianceIntegrityIssue:
    area: str
    code: str
    message: str
    entity_id: int | None = None

    def as_dict(self) -> dict[str, Any]:
        return {
            "area": self.area,
            "code": self.code,
            "message": self.message,
            "entity_id": self.entity_id,
        }


@dataclass(frozen=True, slots=True)
class ComplianceIntegrityResult:
    valid: bool
    tenant_id: int | None
    company_id: int | None
    finalized_entries_checked: int
    documents_checked: int
    audit: AuditIntegrityResult
    issues: tuple[ComplianceIntegrityIssue, ...]

    def as_dict(self) -> dict[str, Any]:
        return {
            "valid": self.valid,
            "scope": {
                "tenant_id": self.tenant_id,
                "company_id": self.company_id,
                "audit_scope": "tenant" if self.tenant_id is not None else "all_tenants",
            },
            "finalized_entries_checked": self.finalized_entries_checked,
            "documents_checked": self.documents_checked,
            "audit": self.audit.as_dict(),
            "issues": [issue.as_dict() for issue in self.issues],
        }


def _canonical_timestamp(value: datetime) -> str:
    if value.tzinfo is None:
        value = value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc).isoformat(timespec="microseconds").replace("+00:00", "Z")


def _amount(value: Decimal) -> str:
    return f"{value.quantize(Decimal('0.01')):.2f}"


def calculate_journal_entry_content_hash(entry: JournalEntry) -> str:
    if not entry.is_finalized or entry.finalized_at is None or not entry.finalized_by:
        raise ValueError("Only completely finalized journal entries can be hashed.")
    version = entry.content_hash_version
    if version not in SUPPORTED_JOURNAL_CONTENT_HASH_VERSIONS:
        raise ValueError(f"Unsupported journal content hash version: {version}")

    canonical_lines = []
    for line in sorted(entry.lines, key=lambda item: (item.line_number, item.id)):
        canonical_line = {
            "account_id": line.account_id,
            "credit_amount": _amount(line.credit_amount),
            "cost_center_id": line.cost_center_id,
            "currency_code": line.currency_code,
            "debit_amount": _amount(line.debit_amount),
            "description": line.description,
            "id": line.id,
            "line_number": line.line_number,
            "profit_center_id": line.profit_center_id,
            "tax_code_id": line.tax_code_id,
            "tenant_id": line.tenant_id,
        }
        if version >= 3:
            canonical_line["partner_id"] = line.partner_id
        if version >= 5:
            canonical_line["foreign_currency_code"] = line.foreign_currency_code
            canonical_line["foreign_amount"] = (
                _amount(line.foreign_amount) if line.foreign_amount is not None else None
            )
            canonical_line["exchange_rate"] = (
                f"{Decimal(line.exchange_rate).quantize(Decimal('0.000001')):.6f}"
                if line.exchange_rate is not None
                else None
            )
        canonical_lines.append(canonical_line)

    canonical = {
        "company_id": entry.company_id,
        "content_hash_version": version,
        "created_at": _canonical_timestamp(entry.created_at),
        "description": entry.description,
        "entry_date": entry.entry_date.isoformat(),
        "finalized_at": _canonical_timestamp(entry.finalized_at),
        "finalized_by": entry.finalized_by,
        "fiscal_year_id": entry.fiscal_year_id,
        "id": entry.id,
        "lines": canonical_lines,
        "period_id": entry.period_id,
        "posting_number": entry.posting_number,
        "reversal_of_id": entry.reversal_of_id,
        "source": entry.source,
        "tenant_id": entry.tenant_id,
    }
    if version >= 4:
        canonical["service_date"] = (
            entry.service_date.isoformat() if entry.service_date is not None else None
        )
    encoded = json.dumps(
        canonical,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
        allow_nan=False,
    ).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def seal_journal_entry(entry: JournalEntry, *, finalized_at: datetime, finalized_by: str) -> None:
    # Load lines while the entry is still in its valid, open state. A lazy load
    # after changing the finalization fields could otherwise trigger an
    # autoflush before the required content hash has been assigned.
    list(entry.lines)
    entry.is_finalized = True
    entry.finalized_at = finalized_at
    entry.finalized_by = finalized_by
    entry.content_hash_version = JOURNAL_CONTENT_HASH_VERSION
    entry.content_hash = calculate_journal_entry_content_hash(entry)


def _tax_adjustment_problem(session: Session, item: TaxAdjustment) -> tuple[str, str] | None:
    """Code und Meldung, wenn ein Satz im Steuerbuch die Steuerbilanz verfälschen würde."""
    accounts = [line.account for line in item.lines]
    if item.fiscal_year.company_id != item.company_id or any(
        account.company_id != item.company_id for account in accounts
    ):
        return "foreign_reference", "Tax adjustment refers to another company."
    balance = sum((line.debit_amount - line.credit_amount for line in item.lines), Decimal(0))
    if item.kind == OPENING_KIND:
        if any(account.account_type not in BALANCE_TYPES for account in accounts):
            return "invalid_opening", "Opening tax difference uses an income or equity account."
    elif balance != 0:
        return "unbalanced", "Tax adjustment debits do not equal credits."
    if any(account.account_type == "equity" for account in accounts):
        return "equity_account", "Tax adjustment uses an equity account."
    day = item.fiscal_year.start_date
    if not any(span.overlaps(day, day) for span in ledger_spans(session, item.company_id)):
        return "ledger_disabled", "Tax adjustment lies outside the years with a tax ledger."
    if (item.kind == ASSET_KIND) != bool(item.asset_movements):
        return "asset_mismatch", "Generated tax adjustment does not match its fixed asset values."
    return None


def _asset_tax_issues(session: Session, company_id: int) -> list[ComplianceIntegrityIssue]:
    """Doppelt erfasste, fehlende oder veraltete Unterschiede bei Anlagegütern."""
    valuations = asset_tax_valuations(session, company_id)
    if not valuations:
        return []
    manual = set(
        session.scalars(
            select(TaxAdjustmentAsset.fixed_asset_id).where(
                TaxAdjustmentAsset.fixed_asset_id.in_([item.fixed_asset_id for item in valuations])
            )
        )
    )
    commercial = commercial_depreciation(session, [item.fixed_asset_id for item in valuations])
    fiscal_years = {
        item.start_date.year: item
        for item in session.scalars(select(FiscalYear).where(FiscalYear.company_id == company_id))
    }
    found = []
    for item in valuations:
        booked = commercial.get(item.fixed_asset_id, {})
        years = [*booked, *(row.fiscal_year.start_date.year for row in item.movements)]
        fiscal_year = fiscal_years.get(max(years, default=0))
        if item.fixed_asset_id in manual:
            found.append(("counted_twice", "Fixed asset also has a manual tax adjustment.", item))
        if fiscal_year and valuation_issues(item, booked, fiscal_year).blocking:
            found.append(
                ("outdated", "Tax depreciation of a fixed asset is missing or outdated.", item)
            )
    return [
        ComplianceIntegrityIssue(
            area="asset_tax_valuation", code=code, message=message, entity_id=item.id
        )
        for code, message, item in found
    ]


def verify_compliance_integrity(
    *,
    session: Session,
    tenant_id: int | None = None,
    company_id: int | None = None,
) -> ComplianceIntegrityResult:
    if company_id is not None:
        company = session.get(Company, company_id)
        if company is None:
            raise ValueError("Company not found.")
        if tenant_id is not None and company.tenant_id != tenant_id:
            raise ValueError("Company does not belong to tenant scope.")
        effective_tenant_id = company.tenant_id
    else:
        effective_tenant_id = tenant_id

    entry_stmt = (
        select(JournalEntry)
        .where(JournalEntry.is_finalized.is_(True))
        .options(selectinload(JournalEntry.lines))
        .order_by(JournalEntry.tenant_id, JournalEntry.id)
    )
    document_stmt = select(Document).order_by(Document.tenant_id, Document.id)
    if effective_tenant_id is not None:
        entry_stmt = entry_stmt.where(JournalEntry.tenant_id == effective_tenant_id)
        document_stmt = document_stmt.where(Document.tenant_id == effective_tenant_id)
    if company_id is not None:
        entry_stmt = entry_stmt.where(JournalEntry.company_id == company_id)
        document_stmt = document_stmt.where(Document.company_id == company_id)

    tax_stmt = (
        select(TaxAdjustment)
        .options(selectinload(TaxAdjustment.lines).selectinload(TaxAdjustmentLine.account))
        .order_by(TaxAdjustment.tenant_id, TaxAdjustment.id)
    )
    if effective_tenant_id is not None:
        tax_stmt = tax_stmt.where(TaxAdjustment.tenant_id == effective_tenant_id)
    if company_id is not None:
        tax_stmt = tax_stmt.where(TaxAdjustment.company_id == company_id)

    entries = session.execute(entry_stmt).scalars().all()
    documents = session.execute(document_stmt).scalars().all()
    issues: list[ComplianceIntegrityIssue] = []

    for entry in entries:
        try:
            calculated_hash = calculate_journal_entry_content_hash(entry)
        except ValueError as exc:
            issues.append(
                ComplianceIntegrityIssue(
                    area="journal_entry",
                    code="unsupported_or_incomplete_hash",
                    message=str(exc),
                    entity_id=entry.id,
                )
            )
        else:
            if calculated_hash != entry.content_hash:
                issues.append(
                    ComplianceIntegrityIssue(
                        area="journal_entry",
                        code="content_hash_mismatch",
                        message="Finalized journal content does not match its stored hash.",
                        entity_id=entry.id,
                    )
                )

    for document in documents:
        file_result = verify_document_file(document)
        if not file_result["exists"]:
            issues.append(
                ComplianceIntegrityIssue(
                    area="document",
                    code="file_missing",
                    message="Archived document file is missing.",
                    entity_id=document.id,
                )
            )
        elif not file_result["matches"]:
            issues.append(
                ComplianceIntegrityIssue(
                    area="document",
                    code="file_hash_mismatch",
                    message="Archived document file does not match its stored hash and size.",
                    entity_id=document.id,
                )
            )

    for item in session.scalars(tax_stmt):
        if problem := _tax_adjustment_problem(session, item):
            code, message = problem
            issues.append(
                ComplianceIntegrityIssue(
                    area="tax_adjustment", code=code, message=message, entity_id=item.id
                )
            )

    asset_companies = select(AssetTaxValuation.company_id).distinct()
    if effective_tenant_id is not None:
        asset_companies = asset_companies.where(
            AssetTaxValuation.tenant_id == effective_tenant_id
        )
    if company_id is not None:
        asset_companies = asset_companies.where(AssetTaxValuation.company_id == company_id)
    for asset_company_id in sorted(session.scalars(asset_companies)):
        issues += _asset_tax_issues(session, asset_company_id)

    audit_result = verify_audit_log_integrity(
        session=session,
        tenant_id=effective_tenant_id,
    )
    return ComplianceIntegrityResult(
        valid=audit_result.valid and not issues,
        tenant_id=effective_tenant_id,
        company_id=company_id,
        finalized_entries_checked=len(entries),
        documents_checked=len(documents),
        audit=audit_result,
        issues=tuple(issues),
    )
