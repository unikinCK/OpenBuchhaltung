"""Steuerliches Ergebnis eines Wirtschaftsjahres mit Steuerbuch (ADR-016).

Die eine Quelle für Körperschaftsteuer, Gewerbesteuer und Schätzung: Niemand rechnet den
Unterschied zur Handelsbilanz selbst. Ohne Steuerbuch gilt weiter das Ergebnis der GuV.
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import date, timedelta
from decimal import Decimal
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.services.reports import balance_sheet_for_company
from app.services.tax_ledger import TaxLedgerError, json_ready, tax_reconciliation
from app.services.tax_ledger_rules import span_for
from domain.models import AssetTaxMovement

ZERO = Decimal("0.00")


@dataclass(frozen=True, slots=True)
class TaxResult:
    """Werte aus Hauptbuch und Steuerbuch, auf denen eine Steuermeldung beruht."""

    commercial_net_income: Decimal
    difference: Decimal
    # Jahresergebnis laut Steuerbilanz.
    net_income: Decimal
    # Eigenkapital laut Steuerbilanz zum Vorjahresende; ``None`` ohne Buchungen vor dem Jahr.
    previous_equity: Decimal | None
    # Kürzungen der Anschaffungskosten nach § 7g Abs. 2 Satz 3 EStG in diesem Jahr.
    cost_reductions: Decimal
    # Prüfsumme über die Salden des Hauptbuchs und die Sätze im Steuerbuch.
    fingerprint: str

    def as_json(self) -> dict[str, str | None]:
        return {
            key: json_ready(getattr(self, key))
            for key in (
                "commercial_net_income",
                "difference",
                "net_income",
                "previous_equity",
                "cost_reductions",
                "fingerprint",
            )
        }


def tax_result(
    session: Session,
    company_id: int,
    *,
    fiscal_year_id: int | None,
    date_from: date,
    date_to: date,
) -> TaxResult | None:
    """Steuerliches Ergebnis des Zeitraums oder ``None``, wenn er kein Steuerbuch hat.

    ``TaxLedgerError``, wenn es sich nicht verlässlich angeben lässt, etwa weil steuerliche
    Abschreibungen fehlen.
    """
    found = tax_result_with_report(
        session, company_id, fiscal_year_id=fiscal_year_id, date_from=date_from, date_to=date_to
    )
    return found[0] if found else None


def tax_result_with_report(
    session: Session,
    company_id: int,
    *,
    fiscal_year_id: int | None,
    date_from: date,
    date_to: date,
) -> tuple[TaxResult, dict[str, Any]] | None:
    """Wie ``tax_result``, dazu die Überleitung, aus der das Ergebnis stammt."""
    span = span_for(session, company_id, date_from, date_to)
    if span is None:
        return None
    if fiscal_year_id is None:
        raise TaxLedgerError(
            f"Diese Gesellschaft führt ab {span.start.label} ein Steuerbuch. Bitte zuerst das "
            f"Wirtschaftsjahr {date_to.year} anlegen."
        )
    report = tax_reconciliation(session, company_id, fiscal_year_id)
    if report["mismatches"]:
        raise TaxLedgerError(" ".join(report["mismatches"]))
    previous_equity = _previous_equity(session, company_id, date_from, report)
    cost_reductions = session.scalar(
        select(func.sum(AssetTaxMovement.amount)).where(
            AssetTaxMovement.company_id == company_id,
            AssetTaxMovement.fiscal_year_id == fiscal_year_id,
            AssetTaxMovement.kind == "cost_reduction",
        )
    )
    values = {
        "commercial_net_income": report["result"]["commercial_net_income"],
        "difference": report["result"]["difference"],
        "net_income": report["result"]["tax_net_income"],
        "previous_equity": previous_equity,
        "cost_reductions": (cost_reductions or ZERO).quantize(ZERO),
    }
    return TaxResult(**values, fingerprint=_fingerprint(report, values)), report


def _previous_equity(
    session: Session, company_id: int, date_from: date, report: Mapping[str, Any]
) -> Decimal | None:
    """Eigenkapital der Handelsbilanz zum Vorjahresende plus Ausgleichsposten zu Jahresbeginn.

    Der Eröffnungsunterschied des ersten Jahres mit Steuerbuch zählt mit: Er bestand schon am
    Ende des Vorjahres.
    """
    sheet = balance_sheet_for_company(
        session=session,
        company_id=company_id,
        date_to=date_from - timedelta(days=1),
        include_closing_entries=True,
    )
    if not sheet["assets"] and not sheet["liabilities_and_equity"]:
        return None
    equity = sum(
        (
            row["amount"]
            for row in sheet["liabilities_and_equity"]
            if row["account_type"] == "equity"
        ),
        ZERO,
    )
    return equity + report["balancing_item"]["previous"]


def _fingerprint(report: Mapping[str, Any], values: Mapping[str, Decimal | None]) -> str:
    """Prüfsumme; Eigenkapitalkonten zählen als Summe.

    Der Jahresabschluss verschiebt das Ergebnis zwischen ihnen, ohne einen Wert der Meldung zu
    ändern. Bezeichnungen zählen nicht mit.
    """
    sheet, statement = report["balance_sheet"], report["income_statement"]
    content = {
        "values": values,
        "equity": sheet["totals"]["tax"]["equity"],
        "balances": sorted(
            (row["account_id"], row["commercial"], row["previous_difference"], row["tax"])
            for rows in (
                sheet["assets"],
                sheet["liabilities"],
                statement["revenues"],
                statement["expenses"],
            )
            for row in rows
            if row["commercial"] or row["previous_difference"] or row["current_difference"]
        ),
        "tax_ledger": sorted(
            (item["kind"], line["account_code"], line["debit_amount"], line["credit_amount"])
            for item in report["adjustments"]
            for line in item["lines"]
        ),
    }
    return hashlib.sha256(
        json.dumps(json_ready(content), sort_keys=True).encode("utf-8")
    ).hexdigest()
