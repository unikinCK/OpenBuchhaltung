"""Datensatz-IDs in Werkzeugargumenten als lesbare Bezeichnung.

Wer einen Vorschlag eines Agenten freigibt, muss sehen, *welcher* Bankumsatz auf *welches*
Konto gebucht wird; ``transaction_id 812`` sagt nichts. Aufgelöst wird nur innerhalb der
Gesellschaft: Eine ID, die es dort nicht gibt, gilt als unbekannt.
"""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

from sqlalchemy.orm import Session

from app.services.chat_display import action_summary
from domain.formatting import format_amount
from domain.models import (
    Account,
    BankBookingRule,
    BankTransaction,
    BusinessPartner,
    ControllingUnit,
    Document,
    DocumentCategory,
    FiscalYear,
    FixedAsset,
    JournalEntry,
    JournalTemplate,
    OpenItem,
    PaymentAdvice,
    PayrollBenefit,
    PayrollEmployee,
    PayrollRun,
    ReceiptMatchSuggestion,
    SalesInvoice,
    TaxCode,
)


def _join(*parts: Any) -> str:
    return ", ".join(str(part) for part in parts if part not in (None, ""))


def _money(value: Any, currency: str | None) -> str | None:
    if value is None:
        return None
    return f"{format_amount(value)} {'€' if currency in (None, 'EUR') else currency}"


def _short(text: str | None, limit: int = 80) -> str | None:
    text = " ".join((text or "").split())
    return text if len(text) <= limit else text[: limit - 1] + "…"


def _transaction(row: BankTransaction) -> str:
    return _join(
        f"{row.booking_date:%d.%m.%Y}",
        _money(row.amount, row.currency_code),
        row.counterparty,
        _short(row.purpose),
    )


def _suggestion(row: ReceiptMatchSuggestion) -> str:
    return _join(row.supplier, row.invoice_number, _money(row.gross_amount, row.currency_code))


_LABELS: dict[type, Callable[[Any], str]] = {
    Account: lambda row: f"{row.code} {row.name}",
    BankBookingRule: lambda row: row.pattern,
    BankTransaction: _transaction,
    BusinessPartner: lambda row: row.name,
    ControllingUnit: lambda row: f"{row.code} {row.name}",
    Document: lambda row: row.file_name,
    DocumentCategory: lambda row: row.name,
    FiscalYear: lambda row: row.label,
    FixedAsset: lambda row: f"{row.asset_number} {row.name}",
    JournalEntry: lambda row: _join(
        row.posting_number, f"{row.entry_date:%d.%m.%Y}", _short(row.description)
    ),
    JournalTemplate: lambda row: row.name,
    OpenItem: lambda row: _join(
        row.reference, row.counterparty, f"offen {_money(row.open_amount, row.currency_code)}"
    ),
    PaymentAdvice: lambda row: _join(row.payer, _money(row.total_amount, row.currency_code)),
    PayrollBenefit: lambda row: row.description,
    PayrollEmployee: lambda row: f"{row.first_name} {row.last_name}",
    PayrollRun: lambda row: _join(row.period_label, f"netto {_money(row.net_total, None)}"),
    ReceiptMatchSuggestion: _suggestion,
    SalesInvoice: lambda row: f"Rechnung {row.invoice_number or 'Entwurf'}",
    TaxCode: lambda row: _join(row.code, row.description),
}



def record_label(row: Any) -> str:
    """Datensatz in Worten, z. B. Datum, Betrag, Gegenseite und Zweck eines Bankumsatzes."""
    return _LABELS[type(row)](row) or str(row.id)


_MODELS: dict[str, type] = {
    "account_id": Account,
    "advice_id": PaymentAdvice,
    "asset_id": FixedAsset,
    "bank_transaction_id": BankTransaction,
    "benefit_id": PayrollBenefit,
    "category_id": DocumentCategory,
    "cost_center_id": ControllingUnit,
    "document_id": Document,
    "employee_id": PayrollEmployee,
    "fiscal_year_id": FiscalYear,
    "fixed_asset_id": FixedAsset,
    "journal_entry_id": JournalEntry,
    "open_item_id": OpenItem,
    "partner_id": BusinessPartner,
    "payroll_run_id": PayrollRun,
    "profit_center_id": ControllingUnit,
    "rule_id": BankBookingRule,
    "suggestion_id": ReceiptMatchSuggestion,
    "tax_code_id": TaxCode,
    "template_id": JournalTemplate,
    "transaction_id": BankTransaction,
}
_SUFFIXES = (
    ("_account_id", Account),
    ("_tax_code_id", TaxCode),
    ("_partner_id", BusinessPartner),
    ("_document_id", Document),
)


def _model_for(key: str) -> type | None:
    key = key.removesuffix("s") if key.endswith("_ids") else key
    model = _MODELS.get(key)
    if model is not None:
        return model
    return next((model for suffix, model in _SUFFIXES if key.endswith(suffix)), None)


def _as_id(value: Any) -> int | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    if isinstance(value, str) and value.isascii() and value.isdigit():
        return int(value)
    return None


def _resolve(session: Session, company_id: int, value: Any, missing: list[str], key: str = ""):
    if isinstance(value, dict):
        return {
            sub: _resolve(session, company_id, item, missing, sub) for sub, item in value.items()
        }
    if isinstance(value, list):
        return [_resolve(session, company_id, item, missing, key) for item in value]
    model = _model_for(key)
    record_id = _as_id(value)
    if model is None or record_id is None:
        return value
    row = session.get(model, record_id)
    if row is None or row.company_id != company_id:
        missing.append(f"{key}={record_id}")
        return f"{record_id} (nicht vorhanden)"
    return record_label(row)


def unknown_references(
    session: Session, company_id: int, arguments: dict[str, Any]
) -> list[str]:
    """IDs, zu denen es in der Gesellschaft keinen Datensatz gibt (``schlüssel=id``)."""
    missing: list[str] = []
    _resolve(session, company_id, arguments, missing)
    return missing


def readable_summary(
    session: Session, company_id: int, arguments: dict[str, Any]
) -> dict[str, Any]:
    """Wie :func:`~app.services.chat_display.action_summary`, IDs aber als Bezeichnung."""
    summary = action_summary(_resolve(session, company_id, arguments, []))

    def plain(label: str) -> str:
        return label.removesuffix(" (ID)").removesuffix(" (IDs)")

    summary["fields"] = [[plain(label), value] for label, value in summary["fields"]]
    for table in summary["tables"]:
        table["columns"] = [plain(column) for column in table["columns"]]
    return summary
