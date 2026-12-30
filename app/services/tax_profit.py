"""Steuerlicher Gewinn einer Kapitalgesellschaft aus dem Jahresergebnis.

Gemeinsame Grundlage der Jahreserklärungen: Die Gewerbesteuer beginnt mit dem Gewinn nach dem
Körperschaftsteuergesetz (§ 7 GewStG), und zwar vor dem Abzug von Spenden (R 7.1 KStR,
„steuerlicher Gewinn“). Steuern vom Einkommen, Gewerbesteuer und Spenden haben das Jahresergebnis
gemindert und werden deshalb wieder hinzugerechnet.

Die Beträge gibt der Benutzer an. Aus Kontennamen leitet OpenBuchhaltung nichts ab.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from decimal import ROUND_CEILING, ROUND_FLOOR, Decimal, InvalidOperation

from app.services.income_taxes import IncomeTaxError

ZERO = Decimal("0.00")
_CENT = Decimal("0.01")
_ONE = Decimal(1)
MAX_AMOUNT = Decimal("1e12")
MAX_RECIPIENT_LENGTH = 999
MAX_DONATIONS = 200


def euro_amount(
    values: Mapping[str, object],
    key: str,
    label: str,
    *,
    required: bool = False,
    signed: bool = False,
) -> Decimal:
    """Liest einen Betrag in Euro und Cent; ein fehlender Pflichtbetrag ist kein Nullbetrag."""
    raw = values.get(key)
    if raw is None or str(raw).strip() == "":
        if required:
            raise IncomeTaxError(f"{label}: Bitte einen Betrag angeben, 0 wenn es keinen gab.")
        return ZERO
    try:
        amount = Decimal(str(raw).strip())
        valid = (
            not isinstance(raw, bool)
            and amount.is_finite()
            and abs(amount) < MAX_AMOUNT
            and amount == amount.quantize(_CENT)
        )
    except InvalidOperation:
        valid = False
    if not valid:
        raise IncomeTaxError(f"{label}: Bitte einen Betrag in Euro und Cent angeben.")
    if amount < 0 and not signed:
        raise IncomeTaxError(f"{label}: Der Betrag darf nicht negativ sein.")
    return amount.quantize(_CENT) + ZERO


def euro_floor(amount: Decimal) -> Decimal:
    """Volle Euro, abgerundet: Gewinn und Hinzurechnungen."""
    return amount.quantize(_ONE, rounding=ROUND_FLOOR) + 0


def euro_ceil(amount: Decimal) -> Decimal:
    """Volle Euro, aufgerundet: Kürzungen (so rechnet ERiC auch die Summe der Spenden)."""
    return amount.quantize(_ONE, rounding=ROUND_CEILING) + 0


@dataclass(frozen=True, slots=True)
class Donation:
    """Zuwendung für steuerbegünstigte Zwecke laut Zuwendungsbestätigung."""

    recipient: str
    amount: Decimal
    # Empfänger im EU-/EWR-Ausland statt im Inland.
    abroad: bool = False

    def as_json(self) -> dict[str, object]:
        return {"recipient": self.recipient, "amount": str(self.amount), "abroad": self.abroad}


def parse_donations(raw: object) -> tuple[Donation, ...]:
    if raw in (None, ""):
        return ()
    if not isinstance(raw, list) or not all(isinstance(item, Mapping) for item in raw):
        raise IncomeTaxError("Spenden: Bitte eine Liste mit recipient, amount und abroad angeben.")
    if len(raw) > MAX_DONATIONS:
        raise IncomeTaxError(f"Spenden: Es sind höchstens {MAX_DONATIONS} Einträge möglich.")
    donations = []
    for item in raw:
        recipient = " ".join(str(item.get("recipient") or "").split())
        amount = euro_amount(item, "amount", f"Spende an {recipient or '…'}", required=True)
        if not recipient or len(recipient) > MAX_RECIPIENT_LENGTH:
            raise IncomeTaxError("Spenden: Bitte zu jeder Spende den Empfänger angeben.")
        if amount == 0:
            raise IncomeTaxError(f"Spende an {recipient}: Der Betrag fehlt.")
        abroad = item.get("abroad", False)
        if not isinstance(abroad, bool):
            raise IncomeTaxError("Spenden: abroad muss true oder false sein.")
        donations.append(Donation(recipient, amount, abroad))
    return tuple(donations)


@dataclass(frozen=True, slots=True)
class TaxProfit:
    """Überleitung vom Jahresergebnis zum steuerlichen Gewinn vor Spendenabzug."""

    # Jahresüberschuss (+) oder Jahresfehlbetrag (−) nach allen Steuern.
    net_income: Decimal
    # Als Aufwand gebucht; eine Erstattung ist negativ.
    income_tax_expense: Decimal
    trade_tax_expense: Decimal
    # Weitere nicht abziehbare Aufwendungen (§ 10 KStG, § 4 Abs. 5 EStG), auch verdeckte
    # Gewinnausschüttungen.
    other_non_deductible: Decimal = ZERO
    # Steuerfreie Erträge und andere Abzüge.
    tax_free_income: Decimal = ZERO
    # Investitionsabzugsbetrag und seine Hinzurechnung (§ 7g Abs. 1 und 2 Satz 1 EStG).
    investment_deduction: Decimal = ZERO
    investment_deduction_reversal: Decimal = ZERO

    @classmethod
    def parse(cls, values: Mapping[str, object]) -> TaxProfit:
        return cls(
            net_income=euro_amount(
                values, "net_income", "Jahresergebnis", required=True, signed=True
            ),
            income_tax_expense=euro_amount(
                values,
                "income_tax_expense",
                "Körperschaftsteuer und Solidaritätszuschlag im Aufwand",
                required=True,
                signed=True,
            ),
            trade_tax_expense=euro_amount(
                values,
                "trade_tax_expense",
                "Gewerbesteuer im Aufwand",
                required=True,
                signed=True,
            ),
            other_non_deductible=euro_amount(
                values, "other_non_deductible", "Weitere nicht abziehbare Aufwendungen"
            ),
            tax_free_income=euro_amount(values, "tax_free_income", "Steuerfreie Erträge"),
            investment_deduction=euro_amount(
                values, "investment_deduction", "Investitionsabzugsbetrag dieses Jahres"
            ),
            investment_deduction_reversal=euro_amount(
                values,
                "investment_deduction_reversal",
                "Hinzurechnung von Investitionsabzugsbeträgen",
            ),
        )

    def as_json(self) -> dict[str, str]:
        return {
            "net_income": str(self.net_income),
            "income_tax_expense": str(self.income_tax_expense),
            "trade_tax_expense": str(self.trade_tax_expense),
            "other_non_deductible": str(self.other_non_deductible),
            "tax_free_income": str(self.tax_free_income),
            # Erst seit ADR-016 eigene Angaben; ohne sie bleibt der Stand wie zuvor.
            **{
                key: str(amount)
                for key in ("investment_deduction", "investment_deduction_reversal")
                if (amount := getattr(self, key))
            },
        }

    def before_donations(self, donations: Decimal) -> Decimal:
        return (
            self.net_income
            + self.income_tax_expense
            + self.trade_tax_expense
            + self.other_non_deductible
            + self.investment_deduction_reversal
            + donations
            - self.tax_free_income
            - self.investment_deduction
        )


def donation_limit(profit: Decimal, revenue_and_wages: Decimal) -> Decimal:
    """Höchstbetrag abziehbarer Spenden: 20 % des Gewinns oder 4 ‰ der Umsätze und Löhne.

    Gleich geregelt in § 9 Nr. 5 GewStG und § 9 Abs. 1 Nr. 2 KStG.
    """
    by_profit = max(profit, ZERO) * Decimal("0.20")
    by_revenue = revenue_and_wages * Decimal("0.004")
    return max(by_profit, by_revenue).quantize(_CENT)
