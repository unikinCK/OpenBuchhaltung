"""UI-Blueprint "main", aufgeteilt in fachliche Routenmodule.

Die Modul-Importe registrieren die Routen am Blueprint (Import-Seiteneffekt).
"""

from __future__ import annotations

from app.web import (  # noqa: F401
    accounts,
    admin,
    agents,
    asset_conversion,
    asset_tax,
    audit_log,
    bank,
    bank_auto_sync,
    cash_book,
    chat,
    company_knowledge,
    company_master_data,
    consolidation,
    controlling,
    corporate_tax,
    dashboard,
    document_signatures,
    documents,
    dunning,
    e_balance,
    einvoice,
    elster_postbox,
    elster_tax_account,
    exchange_rates,
    fixed_assets,
    formatting,
    income_taxes,
    journal,
    knowledge,
    mcp_bank_sync,
    mcp_servers,
    navigation,
    open_banking,
    open_items,
    opening_balance,
    partners,
    payment_advices,
    payment_run,
    payroll,
    periods,
    planning,
    receipt_matching,
    receipt_ocr,
    reports,
    sales_invoices,
    tax_ledger,
    tax_office_messages,
    trade_tax,
    vat_returns,
    wage_tax_returns,
    year_end,
    zm,
)
from app.web.blueprint import main_bp

__all__ = ["main_bp"]
