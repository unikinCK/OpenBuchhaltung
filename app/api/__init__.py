"""REST-API-Blueprint "api", aufgeteilt in fachliche Routenmodule.

Die Modul-Importe registrieren die Routen am Blueprint (Import-Seiteneffekt).
"""

from __future__ import annotations

from app.api import (  # noqa: F401
    account_chart,
    accounts,
    agents,
    audit_log,
    bank,
    bank_auto_sync,
    cash_book,
    chat,
    company_knowledge,
    company_master_data,
    consolidation,
    controlling,
    dashboard,
    document_signatures,
    documents,
    downloads,
    e_balance,
    einvoice,
    elster,
    exchange_rates,
    exports,
    fints,
    fixed_assets,
    income_taxes,
    journal,
    journal_templates,
    knowledge,
    mcp,
    mcp_bank_sync,
    mcp_servers,
    oauth_grants,
    open_banking,
    open_items,
    partners,
    payment_advices,
    payment_runs,
    payroll,
    periods,
    planning,
    push,
    receipt_matching,
    receipt_ocr,
    reports,
    sales_invoices,
    system,
    tax_codes,
    tax_ledger,
    tax_office_messages,
    tenants,
    two_factor,
    users,
    vat_returns,
)
from app.api.blueprint import api_bp

__all__ = ["api_bp"]
