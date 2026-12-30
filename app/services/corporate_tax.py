"""Körperschaftsteuererklärung einer kleinen Kapitalgesellschaft: Angaben, Rechnung, Festhalten.

Der Vordruck verlangt anders als bei der Gewerbesteuer fertige Ergebnisse: Einkommen, Verlustabzug,
abziehbare Spenden, Steuer und Endbestand des Einlagekontos. ERiC rechnet sie nach.

* Anlage GK: Jahresergebnis und außerbilanzielle Korrekturen (§ 8 Abs. 3, § 10 KStG, § 7g EStG).
  Mit Steuerbuch ist es das Ergebnis der Steuerbilanz (ADR-016).
* Anlage Z: Spenden bis 20 % der Einkünfte oder 4 ‰ der Umsätze und Löhne (§ 9 Abs. 1 Nr. 2 KStG).
* Anlage Verluste: Vortrag bis 1 Mio. € voll, darüber zu 60 %, 2024 bis 2027 zu 70 % (§ 10d EStG).
* Anlage WA: Kapitalertragsteuer und Solidaritätszuschlag laut Steuerbescheinigung (§ 36 EStG).
* KSt 1 F: Ausschüttungen, ausschüttbarer Gewinn und steuerliches Einlagekonto (§§ 27, 28 KStG).

Beträge stehen je Zeile in vollen Euro: Hinzurechnungen werden ab-, Abzüge aufgerundet.
Was hier nicht abgebildet ist (``SPECIAL_CASES``), wird abgelehnt statt unvollständig gemeldet.
"""

from __future__ import annotations

import re
from collections.abc import Mapping
from dataclasses import asdict, dataclass
from datetime import date, timedelta
from decimal import ROUND_DOWN, Decimal, InvalidOperation

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.services.annual_declaration import (
    DeclarationKind,
    adjustment_rows,
    adjustment_total,
    amount_text,
    booked_net_income,
    check_cost_reductions,
    check_special_cases,
    company_and_period,
    declared_inputs,
    filing_problem,
    german_amount,
    latest_declaration,
    ledger_problem,
    parse_legal_form,
    period_of,
    proposal_header,
    save_declaration,
    several_fiscal_years,
    tax_basis_json,
    with_tax_result,
)
from app.services.income_taxes import (
    DECLARATION_TYPE_DECLARATION,
    SOLIDARITY_SURCHARGE_RATE,
    TAX_TYPE_CORPORATE_INCOME,
    IncomeTaxError,
    IncomeTaxPeriod,
    corporate_tax_rate,
    period_tax_result,
)
from app.services.tax_profit import (
    ZERO,
    Donation,
    donation_limit,
    euro_amount,
    euro_ceil,
    euro_floor,
    parse_donations,
)
from app.services.trade_tax import KIND as TRADE_TAX_KIND
from app.services.trade_tax import TradeTaxInputs
from domain.models import IncomeTaxReturn

CORPORATE_TAX_FORM = "KSt1"
KIND = DeclarationKind(
    TAX_TYPE_CORPORATE_INCOME, CORPORATE_TAX_FORM, "Körperschaftsteuererklärung"
)
USE_MEIN_ELSTER = KIND.use_mein_elster
# Bis 2021 ist die Verwendungsrechnung der Anlage KSt 1 F anders aufgebaut.
CORPORATE_TAX_MIN_YEAR = 2022
# Nur dieser Vordruck fragt nach erhaltenen Corona-Hilfen.
CORONA_AID_YEAR = 2022
# Ab 2028 ist die Verlustgrenze neu zu prüfen und der Vordruck unbekannt; den Steuersatz kennt
# corporate_tax_rate.
CORPORATE_TAX_MAX_YEAR = 2027

LOSS_BASE_AMOUNT = Decimal("1000000.00")
MAX_INVESTMENT_DEDUCTION = Decimal("200000.00")
MAX_PLACE_LENGTH = 24
MAX_TEXT_LENGTH = 999
MAX_SHAREHOLDERS = 99
MAX_LIST_ENTRIES = 99
CONTRIBUTION_KINDS = {"cash": "Bareinlage", "in_kind": "Sacheinlage"}

# Fälle, die weitere Zeilen oder Anlagen brauchen.
SPECIAL_CASES = {
    "tax_group": "Organschaft (Organträger oder Organgesellschaft)",
    "participation_income": (
        "Dividenden, Investmentfonds, Gewinne oder Verluste aus Anteilen an "
        "Kapitalgesellschaften (§ 8b KStG)"
    ),
    "partnership_share": "Beteiligung an einer Personengesellschaft",
    "foreign_income": (
        "Ausländische Einkünfte oder Steuern, beschränkte Steuerpflicht, Zuzug oder Wegzug"
    ),
    "hidden_distribution": (
        "Verdeckte Gewinnausschüttungen, verdeckte Einlagen oder Ausschüttungen, die von den "
        "Beteiligungen abweichen"
    ),
    "harmful_acquisition": (
        "Übertragung von mehr als 50 % der Anteile innerhalb von fünf Jahren (§§ 8c, 8d KStG)"
    ),
    "capital_change": (
        "Kapitalerhöhung aus Gesellschaftsmitteln, Kapitalherabsetzung oder eigene Anteile"
    ),
    "restructuring": "Umwandlung, Einbringung, Sanierungsertrag oder Liquidation",
    "interest_barrier": "Zinsschranke: Zinsaufwand liegt um 3 Mio. € oder mehr über den Erträgen",
    "multiple_municipalities": (
        "Zerlegung der Körperschaftsteuer: Betriebsstätten in mehreren Bundesländern und "
        "Körperschaftsteuer ab 500.000 €"
    ),
    "tax_exempt": "Steuerbefreiung, Freibetrag nach §§ 24, 25 KStG oder Betrieb gewerblicher Art",
    "supervisory_board": "Vergütungen an Aufsichtsrat, Beirat oder Verwaltungsrat",
    "other": (
        "Andere Angaben, die hier nicht vorkommen, z. B. Forschungszulage oder Steuerabzug nach "
        "§ 50a EStG"
    ),
}

# (Schlüssel, Bezeichnung) – Hinzurechnungen der Anlage GK, Erstattungen sind negativ.
EXPENSE_ITEMS = (
    ("corporate_tax_expense", "Körperschaftsteuer im Aufwand"),
    ("solidarity_surcharge_expense", "Solidaritätszuschlag im Aufwand"),
    ("capital_yields_tax_expense", "Kapitalertragsteuer auf Zinsen im Aufwand"),
    ("trade_tax_expense", "Gewerbesteuer im Aufwand"),
    ("tax_ancillary_expense", "Nebenleistungen zu diesen Steuern im Aufwand"),
    ("other_non_deductible", "Weitere nicht abziehbare Aufwendungen"),
)
_REQUIRED_EXPENSES = (
    "corporate_tax_expense",
    "solidarity_surcharge_expense",
    "trade_tax_expense",
)
_UNSIGNED_EXPENSES = ("capital_yields_tax_expense", "other_non_deductible")


def loss_share_above(year: int) -> Decimal:
    """Anteil des Einkommens über 1 Mio. €, den ein Verlustvortrag mindern darf (§ 10d Abs. 2)."""
    return Decimal("0.70") if 2024 <= year <= 2027 else Decimal("0.60")


def max_loss_carryback(year: int) -> Decimal:
    """Höchstbetrag des Verlustrücktrags (§ 10d Abs. 1, § 52 Abs. 18b EStG)."""
    return Decimal("10000000.00") if year <= 2023 else Decimal("1000000.00")


def reversal_years(year: int) -> tuple[int, ...]:
    """Jahre, deren Investitionsabzugsbeträge der Vordruck zur Hinzurechnung kennt."""
    longest = {2022: 5, 2023: 6}.get(year, 3)
    return tuple(year - offset for offset in range(longest, 0, -1))


def _line(values: Mapping[str, object], key: str, label: str, limit: int = MAX_TEXT_LENGTH) -> str:
    text = " ".join(str(values.get(key) or "").split())
    if not text or len(text) > limit:
        raise IncomeTaxError(f"{label}: Bitte angeben, höchstens {limit} Zeichen.")
    return text


def _date(values: Mapping[str, object], key: str, label: str) -> date | None:
    raw = str(values.get(key) or "").strip()
    if not raw:
        return None
    try:
        return date.fromisoformat(raw)
    except ValueError as exc:
        raise IncomeTaxError(f"{label}: Bitte ein Datum angeben (JJJJ-MM-TT).") from exc


def _required_date(values: Mapping[str, object], key: str, label: str) -> date:
    parsed = _date(values, key, label)
    if parsed is None:
        raise IncomeTaxError(f"{label}: Das Datum fehlt.")
    return parsed


def _entries(
    values: Mapping[str, object], key: str, label: str, limit: int = MAX_LIST_ENTRIES
) -> list[Mapping[str, object]]:
    raw = values.get(key)
    if raw in (None, ""):
        return []
    if not isinstance(raw, list) or not all(isinstance(item, Mapping) for item in raw):
        raise IncomeTaxError(f"{label}: Bitte eine Liste angeben ({key}).")
    if len(raw) > limit:
        raise IncomeTaxError(f"{label}: Es sind höchstens {limit} Einträge möglich.")
    return raw


def _flag(values: Mapping[str, object], key: str) -> bool:
    raw = values.get(key, False)
    if not isinstance(raw, bool):
        raise IncomeTaxError(f"{key} muss true oder false sein.")
    return raw


def _json(value: object) -> object:
    """Dataclasses, Beträge und Daten als JSON-Werte."""
    if isinstance(value, dict):
        return {key: _json(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [_json(item) for item in value]
    if isinstance(value, date):
        return value.isoformat()
    return str(value) if isinstance(value, Decimal) else value


@dataclass(frozen=True, slots=True)
class Shareholder:
    """Anteilseigner mit einer Besitzdauer im Wirtschaftsjahr."""

    name: str
    street: str
    postal_city: str
    tax_number: str
    tax_id: str
    changed: bool
    share_amount: Decimal
    share_percent: Decimal
    held_from: date
    held_until: date | None

    @classmethod
    def parse(cls, item: Mapping[str, object]) -> Shareholder:
        name = _line(item, "name", "Anteilseigner")
        label = f"Anteilseigner {name}"
        tax_number = re.sub(r"\s", "", str(item.get("tax_number") or ""))
        if tax_number and not re.fullmatch(r"[0-9]{4}0[0-9]{8}", tax_number):
            raise IncomeTaxError(
                f"{label}: Die Steuernummer bitte 13-stellig im ELSTER-Format angeben."
            )
        tax_id = re.sub(r"\s", "", str(item.get("tax_id") or ""))
        if tax_id and not re.fullmatch(r"[0-9]{11}", tax_id):
            raise IncomeTaxError(f"{label}: Die Identifikationsnummer hat elf Ziffern.")
        if not tax_number and not tax_id:
            raise IncomeTaxError(
                f"{label}: Bitte Steuernummer oder Identifikationsnummer angeben. Für "
                f"Anteilseigner ohne deutsche Nummer: {USE_MEIN_ELSTER}"
            )
        try:
            percent = Decimal(str(item.get("share_percent") or "").strip())
            valid = percent.is_finite() and percent == percent.quantize(Decimal("0.0001"))
        except InvalidOperation:
            valid = False
        if not valid or not 0 < percent <= 100:
            raise IncomeTaxError(
                f"{label}: Bitte die Beteiligung in Prozent angeben, höchstens vier "
                "Nachkommastellen."
            )
        held_from = _required_date(item, "held_from", f"{label}, beteiligt seit")
        held_until = _date(item, "held_until", f"{label}, beteiligt bis")
        if held_until and held_until < held_from:
            raise IncomeTaxError(f"{label}: Das Ende der Beteiligung liegt vor dem Beginn.")
        share_amount = euro_amount(item, "share_amount", f"{label}, Beteiligung", required=True)
        if share_amount == 0:
            raise IncomeTaxError(f"{label}: Bitte die Beteiligung in Euro angeben.")
        return cls(
            name=name,
            street=_line(item, "street", f"{label}, Straße und Hausnummer"),
            postal_city=_line(item, "postal_city", f"{label}, Postleitzahl und Ort"),
            tax_number=tax_number,
            tax_id=tax_id,
            changed=_flag(item, "changed"),
            share_amount=share_amount,
            share_percent=percent,
            held_from=held_from,
            held_until=held_until,
        )


@dataclass(frozen=True, slots=True)
class ShareholderContract:
    """Im Jahr geschlossener oder geänderter Vertrag mit Anteilseignern oder Nahestehenden."""

    kind: str
    agreed_on: date
    partner: str
    amount: Decimal

    @classmethod
    def parse(cls, item: Mapping[str, object]) -> ShareholderContract:
        kind = _line(item, "kind", "Vertrag mit Anteilseignern, Vertragsart")
        label = f"Vertrag „{kind}“"
        return cls(
            kind=kind,
            agreed_on=_required_date(item, "agreed_on", f"{label}, Abschluss oder Änderung"),
            partner=_line(item, "partner", f"{label}, Vertragspartner"),
            amount=euro_amount(item, "amount", f"{label}, Vergütung", required=True),
        )


@dataclass(frozen=True, slots=True)
class TaxFreeIncome:
    legal_basis: str
    description: str
    income: Decimal
    expenses: Decimal

    @property
    def net(self) -> Decimal:
        return self.income - self.expenses

    @classmethod
    def parse(cls, item: Mapping[str, object]) -> TaxFreeIncome:
        description = _line(item, "description", "Steuerfreie Einnahmen, Art")
        label = f"Steuerfreie Einnahmen „{description}“"
        return cls(
            legal_basis=_line(item, "legal_basis", f"{label}, Vorschrift"),
            description=description,
            income=euro_amount(item, "income", label, required=True),
            expenses=euro_amount(item, "expenses", f"{label}, Ausgaben"),
        )


@dataclass(frozen=True, slots=True)
class Distribution:
    """Offene Gewinnausschüttung, die im Wirtschaftsjahr abgeflossen ist."""

    resolved_on: date
    paid_on: date
    amount: Decimal
    # In der Steuerbescheinigung ausgewiesene Verwendung des Einlagekontos.
    certified_contribution: Decimal

    @classmethod
    def parse(cls, item: Mapping[str, object], period: IncomeTaxPeriod) -> Distribution:
        label = "Gewinnausschüttung"
        amount = euro_amount(item, "amount", label, required=True)
        certified = euro_amount(
            item, "certified_contribution", f"{label}, bescheinigte Einlagenrückgewähr"
        )
        resolved_on = _required_date(item, "resolved_on", f"{label}, Beschluss")
        paid_on = _required_date(item, "paid_on", f"{label}, Auszahlung")
        if amount == 0:
            raise IncomeTaxError(f"{label}: Bitte den Bruttobetrag angeben.")
        if not period.date_from <= paid_on <= period.date_to:
            raise IncomeTaxError(
                f"{label}: Die Auszahlung liegt nicht im Wirtschaftsjahr und gehört in ein "
                "anderes Jahr."
            )
        if resolved_on > paid_on:
            raise IncomeTaxError(f"{label}: Der Beschluss liegt nach der Auszahlung.")
        if certified > amount:
            raise IncomeTaxError(
                f"{label}: Die bescheinigte Einlagenrückgewähr ist höher als die Ausschüttung."
            )
        return cls(resolved_on, paid_on, amount, certified)


@dataclass(frozen=True, slots=True)
class Contribution:
    """Einlage außerhalb des Nennkapitals, z. B. Zuzahlung in die Kapitalrücklage."""

    shareholder: str
    paid_on: date
    kind: str
    description: str
    amount: Decimal

    @classmethod
    def parse(cls, item: Mapping[str, object], period: IncomeTaxPeriod) -> Contribution:
        shareholder = _line(item, "shareholder", "Einlage, Anteilseigner")
        label = f"Einlage von {shareholder}"
        kind = str(item.get("kind") or "cash")
        if kind not in CONTRIBUTION_KINDS:
            raise IncomeTaxError(f"{label}: Art der Einlage ist cash (bar) oder in_kind (Sache).")
        paid_on = _required_date(item, "paid_on", label)
        if not period.date_from <= paid_on <= period.date_to:
            raise IncomeTaxError(f"{label}: Das Datum liegt nicht im Wirtschaftsjahr.")
        amount = euro_amount(item, "amount", label, required=True)
        if amount == 0:
            raise IncomeTaxError(f"{label}: Der Betrag fehlt.")
        return cls(
            shareholder=shareholder,
            paid_on=paid_on,
            kind=kind,
            description=(
                _line(item, "description", f"{label}, Bezeichnung der Sache")
                if kind == "in_kind"
                else ""
            ),
            amount=amount,
        )


@dataclass(frozen=True, slots=True)
class CorporateTaxInputs:
    """Bestätigte Angaben für KSt 1 mit den Anlagen GK, ZVE, Z, Verluste, WA und KSt 1 F."""

    legal_form: str
    management_place: str
    registered_office: str
    newly_founded: bool
    net_income: Decimal
    expenses: dict[str, Decimal]
    investment_deduction: Decimal
    investment_deduction_reversals: dict[str, Decimal]
    tax_free_income: tuple[TaxFreeIncome, ...]
    donations: tuple[Donation, ...]
    donation_carryforward: Decimal
    revenue_and_wages: Decimal
    loss_carryforward: Decimal
    # Nur im Verlustjahr: Betrag für den Rücktrag in Vorjahre, 0 ist der Verzicht.
    loss_carryback: Decimal | None
    capital_yields_tax_withheld: Decimal
    solidarity_surcharge_withheld: Decimal
    prepayments: Decimal
    corona_aid: Decimal
    shareholders: tuple[Shareholder, ...]
    shareholder_contracts: tuple[ShareholderContract, ...]
    contribution_account: Decimal
    special_statement: Decimal
    equity_previous_year: Decimal
    nominal_capital_previous_year: Decimal
    distributions: tuple[Distribution, ...]
    contributions: tuple[Contribution, ...]

    @property
    def donations_total(self) -> Decimal:
        return sum((item.amount for item in self.donations), ZERO)

    @property
    def shareholders_changed(self) -> bool:
        return any(item.changed for item in self.shareholders)

    @classmethod
    def parse(cls, values: Mapping[str, object], *, period: IncomeTaxPeriod) -> CorporateTaxInputs:
        year = period.date_to.year
        if not CORPORATE_TAX_MIN_YEAR <= year <= CORPORATE_TAX_MAX_YEAR:
            raise IncomeTaxError(
                f"Die Körperschaftsteuererklärung gibt es hier für {CORPORATE_TAX_MIN_YEAR} bis "
                f"{CORPORATE_TAX_MAX_YEAR}. {USE_MEIN_ELSTER}"
            )
        check_special_cases(values, SPECIAL_CASES, KIND)
        if not isinstance(values.get("shareholder_contracts"), list):
            raise IncomeTaxError(
                "shareholder_contracts: Bitte die in diesem Jahr geschlossenen oder geänderten "
                "Verträge mit Anteilseignern angeben; eine leere Liste, wenn es keine gab."
            )
        inputs = cls(
            legal_form=parse_legal_form(values, KIND),
            management_place=_line(
                values, "management_place", "Ort der Geschäftsleitung", MAX_PLACE_LENGTH
            ),
            registered_office=_line(
                values, "registered_office", "Ort des Sitzes", MAX_PLACE_LENGTH
            ),
            newly_founded=_flag(values, "newly_founded"),
            net_income=euro_amount(
                values, "net_income", "Jahresergebnis", required=True, signed=True
            ),
            expenses={
                key: euro_amount(
                    values,
                    key,
                    label,
                    required=key in _REQUIRED_EXPENSES,
                    signed=key not in _UNSIGNED_EXPENSES,
                )
                for key, label in EXPENSE_ITEMS
            },
            investment_deduction=euro_amount(
                values, "investment_deduction", "Investitionsabzugsbetrag dieses Jahres"
            ),
            investment_deduction_reversals=_reversals(values, year),
            tax_free_income=tuple(
                TaxFreeIncome.parse(item)
                for item in _entries(values, "tax_free_income", "Steuerfreie Einnahmen")
            ),
            donations=parse_donations(values.get("donations")),
            donation_carryforward=euro_amount(
                values, "donation_carryforward", "Festgestellter Spendenvortrag des Vorjahres"
            ),
            revenue_and_wages=euro_amount(
                values, "revenue_and_wages", "Umsätze, Löhne und Gehälter"
            ),
            loss_carryforward=euro_amount(
                values, "loss_carryforward", "Festgestellter Verlustvortrag des Vorjahres"
            ),
            loss_carryback=(
                None
                if values.get("loss_carryback") in (None, "")
                else euro_amount(values, "loss_carryback", "Verlustrücktrag")
            ),
            capital_yields_tax_withheld=euro_amount(
                values, "capital_yields_tax_withheld", "Einbehaltene Kapitalertragsteuer"
            ),
            solidarity_surcharge_withheld=euro_amount(
                values,
                "solidarity_surcharge_withheld",
                "Einbehaltener Solidaritätszuschlag zur Kapitalertragsteuer",
            ),
            prepayments=euro_amount(values, "prepayments", "Vorauszahlungen"),
            corona_aid=euro_amount(
                values,
                "corona_aid",
                "Erhaltene Corona-Soforthilfen, Überbrückungshilfen und ähnliche Zuschüsse",
                required=year == CORONA_AID_YEAR,
            ),
            shareholders=tuple(
                Shareholder.parse(item)
                for item in _entries(values, "shareholders", "Anteilseigner", MAX_SHAREHOLDERS)
            ),
            shareholder_contracts=tuple(
                ShareholderContract.parse(item)
                for item in _entries(
                    values, "shareholder_contracts", "Verträge mit Anteilseignern"
                )
            ),
            contribution_account=euro_amount(
                values,
                "contribution_account",
                "Steuerliches Einlagekonto zum Ende des Vorjahres",
                required=not values.get("newly_founded"),
            ),
            special_statement=euro_amount(
                values, "special_statement", "Sonderausweis zum Ende des Vorjahres"
            ),
            equity_previous_year=euro_amount(
                values,
                "equity_previous_year",
                "Eigenkapital laut Steuerbilanz zum Ende des Vorjahres",
                required=bool(values.get("distributions")),
                signed=True,
            ),
            nominal_capital_previous_year=euro_amount(
                values,
                "nominal_capital_previous_year",
                "Nennkapital zum Ende des Vorjahres",
                required=bool(values.get("distributions")),
            ),
            distributions=tuple(
                Distribution.parse(item, period)
                for item in _entries(values, "distributions", "Gewinnausschüttungen")
            ),
            contributions=tuple(
                Contribution.parse(item, period)
                for item in _entries(values, "contributions", "Einlagen")
            ),
        )
        inputs._check(period)
        return inputs

    def _check(self, period: IncomeTaxPeriod) -> None:
        if self.investment_deduction > MAX_INVESTMENT_DEDUCTION:
            raise IncomeTaxError(
                "Investitionsabzugsbetrag: Möglich sind höchstens "
                f"{german_amount(MAX_INVESTMENT_DEDUCTION)} € (§ 7g Abs. 1 EStG)."
            )
        if self.corona_aid and period.date_to.year != CORONA_AID_YEAR:
            raise IncomeTaxError(
                f"Corona-Hilfen fragt der Vordruck nur für {CORONA_AID_YEAR} ab. Bitte das Feld "
                "leer lassen."
            )
        if self.solidarity_surcharge_withheld and not self.capital_yields_tax_withheld:
            raise IncomeTaxError(
                "Steuerbescheinigung: Zum Solidaritätszuschlag fehlt die Kapitalertragsteuer."
            )
        self._check_shareholders(period)
        names = {item.name for item in self.shareholders}
        for item in self.contributions:
            if item.shareholder not in names:
                raise IncomeTaxError(
                    f"Einlage von {item.shareholder}: Bitte den Namen genauso schreiben wie bei "
                    "den Anteilseignern."
                )
        if self.contribution_account and self.special_statement:
            raise IncomeTaxError(
                "Einlagekonto und Sonderausweis können zum Ende des Vorjahres nicht beide "
                "positiv sein (§ 28 Abs. 3 KStG). Bitte den Feststellungsbescheid prüfen."
            )
        if self.newly_founded and (
            self.contribution_account
            or self.special_statement
            or self.loss_carryforward
            or self.donation_carryforward
            or self.investment_deduction_reversals
        ):
            raise IncomeTaxError(
                "Neu gegründet: Vorträge und Bestände aus dem Vorjahr kann es nicht geben. "
                "Einlagen der Gründer außerhalb des Nennkapitals gehören zu den Einlagen."
            )
        if self.newly_founded and self.distributions:
            raise IncomeTaxError(
                f"Ausschüttungen im Gründungsjahr sind nicht abgebildet. {USE_MEIN_ELSTER}"
            )

    def _check_shareholders(self, period: IncomeTaxPeriod) -> None:
        if not self.shareholders:
            raise IncomeTaxError("Anteilseigner: Bitte alle Anteilseigner angeben.")
        for item in self.shareholders:
            if item.held_from > period.date_to or (
                item.held_until and item.held_until < period.date_from
            ):
                raise IncomeTaxError(
                    f"Anteilseigner {item.name}: Die Beteiligung liegt nicht im Wirtschaftsjahr."
                )
            joined_or_left = (
                item.held_from > period.date_from
                or (item.held_until and item.held_until < period.date_to)
            )
            if joined_or_left and not item.changed:
                raise IncomeTaxError(
                    f"Anteilseigner {item.name}: Die Beteiligung hat im Wirtschaftsjahr begonnen "
                    "oder geendet. Bitte als geändert kennzeichnen."
                )
        at_year_end = sum(
            (
                item.share_percent
                for item in self.shareholders
                if item.held_until is None or item.held_until >= period.date_to
            ),
            Decimal(0),
        )
        if not 99 <= at_year_end <= 100:
            raise IncomeTaxError(
                "Anteilseigner: Die Beteiligungen zum Ende des Wirtschaftsjahres ergeben "
                f"zusammen {german_amount(at_year_end)} %, nicht 100 %."
            )

    def as_json(self) -> dict[str, object]:
        data = {key: _json(value) for key, value in asdict(self).items()}
        expenses = data.pop("expenses")
        return {**data, **expenses, "special_cases": []}


def _reversals(values: Mapping[str, object], year: int) -> dict[str, Decimal]:
    raw = values.get("investment_deduction_reversals") or {}
    allowed = [str(item) for item in reversal_years(year)]
    if not isinstance(raw, Mapping) or any(str(key) not in allowed for key in raw):
        raise IncomeTaxError(
            "Hinzurechnung von Investitionsabzugsbeträgen: Möglich sind Beträge aus den Jahren "
            f"{', '.join(allowed)}."
        )
    amounts = {
        str(key): euro_amount(raw, key, f"Investitionsabzugsbetrag aus {key}") for key in raw
    }
    return {key: amount for key, amount in sorted(amounts.items()) if amount}


@dataclass(frozen=True, slots=True)
class CorporateTaxResult:
    """Ergebnisse je Vordruckzeile in vollen Euro."""

    # Anlage GK
    net_income: Decimal
    expenses: dict[str, Decimal]
    donations_expense: Decimal
    investment_deduction: Decimal
    investment_deduction_reversals: dict[str, Decimal]
    tax_free_income: Decimal
    profit: Decimal
    # Anlage Z
    donations: Decimal
    donation_carryforward: Decimal
    donations_deducted: Decimal
    # Anlagen ZVE und Verluste
    income_before_loss: Decimal
    loss_carryforward: Decimal
    loss_carryback: Decimal
    loss_used_base: Decimal
    loss_used_above: Decimal
    loss_carried_forward: Decimal
    corporate_tax: Decimal
    solidarity_surcharge: Decimal
    # KSt 1 F
    distributions: Decimal
    distributable_profit: Decimal
    contribution_used: Decimal
    contributions: Decimal
    contribution_account_offset: Decimal
    contribution_account_closing: Decimal
    special_statement_closing: Decimal

    @property
    def donations_available(self) -> Decimal:
        return self.donation_carryforward + self.donations

    @property
    def donations_carried_forward(self) -> Decimal:
        return self.donations_available - self.donations_deducted

    @property
    def loss_used(self) -> Decimal:
        return self.loss_used_base + self.loss_used_above

    @property
    def taxable_income(self) -> Decimal:
        """Zu versteuerndes Einkommen; bei einem Verlust negativ, wie im Vordruck."""
        return self.income_before_loss - self.loss_used

    @property
    def contribution_account_before_offset(self) -> Decimal:
        return self.contribution_account_closing + self.contribution_account_offset

    @property
    def special_statement_before_offset(self) -> Decimal:
        return self.special_statement_closing + self.contribution_account_offset


def calculate_corporate_tax(inputs: CorporateTaxInputs, year: int) -> CorporateTaxResult:
    net_income = euro_floor(inputs.net_income)
    expenses = {key: euro_floor(amount) for key, amount in inputs.expenses.items()}
    donations_expense = euro_floor(inputs.donations_total)
    deduction = euro_ceil(inputs.investment_deduction)
    reversals = {
        key: euro_floor(amount) for key, amount in inputs.investment_deduction_reversals.items()
    }
    tax_free = euro_ceil(sum((item.net for item in inputs.tax_free_income), ZERO))
    profit = (
        net_income
        + sum(expenses.values(), ZERO)
        + donations_expense
        + sum(reversals.values(), ZERO)
        - deduction
        - tax_free
    )

    donations = euro_ceil(inputs.donations_total)
    donation_carryforward = euro_floor(inputs.donation_carryforward)
    donations_deducted = min(
        donations + donation_carryforward,
        euro_ceil(donation_limit(profit, euro_floor(inputs.revenue_and_wages))),
    )
    income = profit - donations_deducted

    loss_carryforward = euro_floor(inputs.loss_carryforward)
    carryback = _loss_carryback(inputs, max(-income, ZERO), year)
    used_base = min(loss_carryforward, max(income, ZERO), LOSS_BASE_AMOUNT)
    used_above = min(
        loss_carryforward - used_base,
        euro_ceil(max(income - LOSS_BASE_AMOUNT, ZERO) * loss_share_above(year)),
    )
    taxable = max(income - used_base - used_above, ZERO)
    corporate_tax = euro_floor(taxable * corporate_tax_rate(year) / 100)
    # Bruchteile eines Cents bleiben außer Ansatz (§ 4 Satz 3 SolZG).
    surcharge = (corporate_tax * SOLIDARITY_SURCHARGE_RATE / 100).quantize(
        ZERO, rounding=ROUND_DOWN
    )

    account = euro_floor(inputs.contribution_account)
    distributions = sum((euro_floor(item.amount) for item in inputs.distributions), ZERO)
    distributable = (
        max(
            euro_floor(inputs.equity_previous_year)
            - euro_floor(inputs.nominal_capital_previous_year)
            - account,
            ZERO,
        )
        if inputs.distributions
        else ZERO
    )
    used = _contribution_used(inputs, distributions, distributable, account)
    contributions = euro_floor(sum((item.amount for item in inputs.contributions), ZERO))
    before_offset = account - used + contributions
    special_statement = euro_floor(inputs.special_statement)
    offset = min(before_offset, special_statement)
    return CorporateTaxResult(
        net_income=net_income,
        expenses=expenses,
        donations_expense=donations_expense,
        investment_deduction=deduction,
        investment_deduction_reversals=reversals,
        tax_free_income=tax_free,
        profit=profit,
        donations=donations,
        donation_carryforward=donation_carryforward,
        donations_deducted=donations_deducted,
        income_before_loss=income,
        loss_carryforward=loss_carryforward,
        loss_carryback=carryback,
        loss_used_base=used_base,
        loss_used_above=used_above,
        loss_carried_forward=(
            loss_carryforward + max(-income, ZERO) - carryback - used_base - used_above
        ),
        corporate_tax=corporate_tax,
        solidarity_surcharge=surcharge,
        distributions=distributions,
        distributable_profit=distributable,
        contribution_used=used,
        contributions=contributions,
        contribution_account_offset=offset,
        contribution_account_closing=before_offset - offset,
        special_statement_closing=special_statement - offset,
    )


def _loss_carryback(inputs: CorporateTaxInputs, loss: Decimal, year: int) -> Decimal:
    if loss == 0:
        if inputs.loss_carryback:
            raise IncomeTaxError(
                f"Verlustrücktrag: {year} ergibt sich kein Verlust. Bitte das Feld leer lassen."
            )
        return ZERO
    if inputs.loss_carryback is None:
        raise IncomeTaxError(
            f"{year} ergibt sich ein Verlust von {german_amount(loss)} €. Bitte beim "
            "Verlustrücktrag angeben, wie viel davon in den beiden Vorjahren abgezogen werden "
            "kann; 0 ist der Verzicht auf den Rücktrag."
        )
    limit = min(loss, max_loss_carryback(year))
    if euro_floor(inputs.loss_carryback) > limit:
        raise IncomeTaxError(
            f"Verlustrücktrag: Möglich sind höchstens {german_amount(limit)} €."
        )
    return euro_floor(inputs.loss_carryback)


def _contribution_used(
    inputs: CorporateTaxInputs, total: Decimal, distributable: Decimal, account: Decimal
) -> Decimal:
    """Einlagenrückgewähr: was über den ausschüttbaren Gewinn hinausgeht und bescheinigt ist."""
    certified = sum(
        (euro_floor(item.certified_contribution) for item in inputs.distributions), ZERO
    )
    available = max(min(total - distributable, account), ZERO)
    if certified == 0:
        return ZERO
    if len(inputs.distributions) > 1:
        raise IncomeTaxError(
            "Mehrere Ausschüttungen mit bescheinigter Einlagenrückgewähr sind nicht abgebildet. "
            f"{USE_MEIN_ELSTER}"
        )
    if certified > available:
        raise IncomeTaxError(
            f"Die bescheinigte Einlagenrückgewähr von {german_amount(certified)} € ist höher als "
            f"der errechnete Betrag von {german_amount(available)} € (§ 27 Abs. 1 Satz 3 KStG). "
            "Bitte die Steuerbescheinigung und die Angaben zum Vorjahresende prüfen."
        )
    return certified


def _previous_declaration(
    session: Session, company_id: int, period: IncomeTaxPeriod
) -> IncomeTaxReturn | None:
    candidates = session.scalars(
        select(IncomeTaxReturn)
        .where(
            IncomeTaxReturn.company_id == company_id,
            IncomeTaxReturn.tax_type == KIND.tax_type,
            IncomeTaxReturn.declaration_type == DECLARATION_TYPE_DECLARATION,
            IncomeTaxReturn.date_to == period.date_from - timedelta(days=1),
        )
        .order_by(IncomeTaxReturn.version.desc())
    )
    return next((item for item in candidates if declared_inputs(item, KIND) is not None), None)


def _from_previous_year(item: IncomeTaxReturn) -> dict[str, object]:
    """Stammangaben und Endbestände der Vorjahreserklärung; verbindlich sind die Bescheide."""
    inputs = declared_inputs(item, KIND) or {}
    result = item.calculation["declaration"]["result"]
    return {
        **{key: inputs[key] for key in ("legal_form", "management_place", "registered_office")},
        "shareholders": [
            {**shareholder, "changed": False}
            for shareholder in inputs["shareholders"]
            if not shareholder["held_until"]
            or shareholder["held_until"] > item.date_to.isoformat()
        ],
        "loss_carryforward": result["loss_carried_forward"],
        "donation_carryforward": result["donations_carried_forward"],
        "contribution_account": result["contribution_account_closing"],
        "special_statement": result["special_statement_closing"],
    }


def _from_trade_tax(item: IncomeTaxReturn) -> dict[str, object]:
    """Angaben, die beide Erklärungen des Jahres gleich brauchen."""
    inputs = declared_inputs(item, TRADE_TAX_KIND) or {}
    return {
        key: inputs[key]
        for key in (
            "legal_form",
            "net_income",
            "trade_tax_expense",
            "other_non_deductible",
            "donations",
            "revenue_and_wages",
        )
        if inputs.get(key) not in (None, "")
    }


def corporate_tax_declaration_proposal(
    *, session: Session, company_id: int, year: object = None, fiscal_year_id: int | None = None
) -> dict[str, object]:
    """Vorschlag: letzter Stand, sonst Vorjahr, Gewerbesteuererklärung und Jahresergebnis.

    Was OpenBuchhaltung nicht sicher kennt, bleibt leer; ``sources`` nennt die Herkunft.
    """
    company, period = company_and_period(session, company_id, year, fiscal_year_id)
    basis = period_tax_result(session, company_id, period)
    booked = booked_net_income(
        session, company_id, period.date_to.year, period.fiscal_year_id, basis
    )
    latest = latest_declaration(session, company_id, KIND, period.label)
    sources = []
    if latest:
        inputs = dict(declared_inputs(latest, KIND) or {})
    else:
        inputs = {
            "net_income": booked,
            "management_place": (company.city or "")[:MAX_PLACE_LENGTH],
            "registered_office": (company.city or "")[:MAX_PLACE_LENGTH],
        }
        if previous := _previous_declaration(session, company_id, period):
            inputs.update(_from_previous_year(previous))
            sources.append(
                f"Anteilseigner, Vorträge und Einlagekonto aus der Erklärung "
                f"{previous.date_to.year}. Maßgeblich sind die Bescheide."
            )
        if trade := latest_declaration(session, company_id, TRADE_TAX_KIND, period.label):
            inputs.update(_from_trade_tax(trade))
            sources.append(
                f"Jahresergebnis, Gewerbesteuer, nicht abziehbare Aufwendungen, Spenden und "
                f"Umsätze aus der Gewerbesteuererklärung {period.date_to.year}."
            )
    if basis is not None:
        inputs["net_income"] = amount_text(basis.net_income)
        if basis.previous_equity is not None:
            inputs["equity_previous_year"] = amount_text(basis.previous_equity)
        sources.append("Jahresergebnis und Eigenkapital des Vorjahres laut Steuerbilanz.")
    return {
        **proposal_header(session, company, period, booked, latest, basis),
        "inputs": inputs,
        "sources": sources,
        "trade_tax_deviations": (
            corporate_tax_deviations(session, latest) if latest is not None else []
        ),
        "special_cases": SPECIAL_CASES,
        "contribution_kinds": CONTRIBUTION_KINDS,
        "with_corona_aid": period.date_to.year == CORONA_AID_YEAR,
        "reversal_years": list(reversal_years(period.date_to.year)),
    }


def corporate_tax_deviations(session: Session, item: IncomeTaxReturn) -> list[str]:
    """Abweichungen eines festgehaltenen Stands von der heutigen Gewerbesteuererklärung."""
    values = declared_inputs(item, KIND)
    if values is None:
        return []
    inputs = CorporateTaxInputs.parse(values, period=period_of(item))
    return _trade_tax_deviations(session, item.company_id, item.period_label, inputs)


def _trade_tax_deviations(
    session: Session, company_id: int, period_label: str, inputs: CorporateTaxInputs
) -> list[str]:
    trade = latest_declaration(session, company_id, TRADE_TAX_KIND, period_label)
    if trade is None:
        return []
    other = TradeTaxInputs.parse(
        declared_inputs(trade, TRADE_TAX_KIND) or {}, year=trade.date_to.year
    )
    expenses = inputs.expenses
    income_taxes = (
        expenses["corporate_tax_expense"]
        + expenses["solidarity_surcharge_expense"]
        + expenses["capital_yields_tax_expense"]
    )
    profit = (
        inputs.net_income
        + sum(expenses.values(), ZERO)
        + inputs.donations_total
        + sum(inputs.investment_deduction_reversals.values(), ZERO)
        - inputs.investment_deduction
        - sum((item.net for item in inputs.tax_free_income), ZERO)
    )
    pairs = [
        ("Jahresergebnis", inputs.net_income, other.profit.net_income),
        (
            "Körperschaftsteuer, Solidaritätszuschlag und Kapitalertragsteuer im Aufwand",
            income_taxes,
            other.profit.income_tax_expense,
        ),
        (
            "Gewerbesteuer im Aufwand",
            expenses["trade_tax_expense"],
            other.profit.trade_tax_expense,
        ),
        ("Spenden", inputs.donations_total, other.donations_total),
        ("Steuerlicher Gewinn vor Spenden", profit, other.profit_before_donations),
    ]
    if inputs.donations and other.donations:
        pairs.append(
            ("Umsätze, Löhne und Gehälter", inputs.revenue_and_wages, other.revenue_and_wages)
        )
    deviations = [
        f"{label}: hier {german_amount(mine)} €, in der Gewerbesteuererklärung "
        f"{german_amount(theirs)} €"
        for label, mine, theirs in pairs
        if mine != theirs
    ]
    if inputs.legal_form != other.legal_form:
        deviations.append("Rechtsform: in der Gewerbesteuererklärung anders angegeben")
    return deviations


def compute_corporate_tax_declaration(
    *,
    session: Session,
    company_id: int,
    values: Mapping[str, object],
    year: object = None,
    fiscal_year_id: int | None = None,
) -> dict[str, object]:
    """Berechnung zu den Angaben, aufgebaut wie ``compute_income_tax_return``."""
    company, period = company_and_period(session, company_id, year, fiscal_year_id)
    assessment_year = period.date_to.year
    if problem := several_fiscal_years(session, company.id, assessment_year, KIND):
        raise IncomeTaxError(problem)
    basis = period_tax_result(session, company_id, period)
    inputs = CorporateTaxInputs.parse(
        with_tax_result(values, basis, equity=bool(values.get("distributions"))), period=period
    )
    check_cost_reductions(basis, sum(inputs.investment_deduction_reversals.values(), ZERO))
    result = calculate_corporate_tax(inputs, assessment_year)
    booked = booked_net_income(
        session, company_id, assessment_year, period.fiscal_year_id, basis
    )

    additions = [
        *((key, label, result.expenses[key]) for key, label in EXPENSE_ITEMS),
        ("donations", "Spenden im Aufwand", result.donations_expense),
        (
            "investment_deduction_reversals",
            "Hinzurechnung von Investitionsabzugsbeträgen",
            sum(result.investment_deduction_reversals.values(), ZERO),
        ),
    ]
    reductions = [
        (
            "investment_deduction",
            "Investitionsabzugsbetrag (§ 7g Abs. 1 EStG)",
            result.investment_deduction,
        ),
        ("tax_free_income", "Steuerfreie Einnahmen", result.tax_free_income),
        (
            "donations_deducted",
            "Abziehbare Spenden (§ 9 Abs. 1 Nr. 2 KStG)",
            result.donations_deducted,
        ),
    ]
    return {
        "company_id": company_id,
        "fiscal_year_id": period.fiscal_year_id,
        "tax_type": KIND.tax_type,
        "declaration_type": DECLARATION_TYPE_DECLARATION,
        "period_label": period.label,
        "date_from": period.date_from.isoformat(),
        "date_to": period.date_to.isoformat(),
        "include_closing_entries": True,
        "basis": {
            "net_income": str(inputs.net_income),
            "additions": adjustment_rows(additions),
            "additions_total": adjustment_total(additions),
            "reductions": adjustment_rows(reductions),
            "reductions_total": adjustment_total(reductions),
            "loss_carryforward": amount_text(result.loss_used),
            "taxable_income_before_floor": amount_text(result.taxable_income),
            "taxable_income": amount_text(max(result.taxable_income, ZERO)),
        },
        "calculation": _tax_rows(inputs, result, assessment_year),
        "legal_basis": {
            "summary": (
                "Berechnung zur Körperschaftsteuererklärung. Steuer, Verlustvortrag und "
                "Einlagekonto setzt das Finanzamt fest."
            ),
            "references": ["KStG §§ 8 bis 10, 23, 27, 28", "EStG §§ 7g, 10d, 36", "SolZG §§ 3, 4"],
        },
        "warnings": _warnings(inputs, result, Decimal(booked) if basis is None else None),
        "trade_tax_deviations": _trade_tax_deviations(
            session, company_id, period.label, inputs
        ),
        "declaration": {
            "form": CORPORATE_TAX_FORM,
            "assessment_year": assessment_year,
            "inputs": inputs.as_json(),
            "booked_net_income": booked,
            **tax_basis_json(basis),
            "result": {
                key: amount_text(getattr(result, key))
                for key in (
                    "profit",
                    "donations_available",
                    "donations_deducted",
                    "donations_carried_forward",
                    "income_before_loss",
                    "loss_used",
                    "loss_carryback",
                    "loss_carried_forward",
                    "taxable_income",
                    "corporate_tax",
                    "solidarity_surcharge",
                    "distributions",
                    "distributable_profit",
                    "contribution_used",
                    "contributions",
                    "contribution_account_offset",
                    "contribution_account_closing",
                    "special_statement_closing",
                )
            },
        },
    }


def _tax_rows(
    inputs: CorporateTaxInputs, result: CorporateTaxResult, year: int
) -> dict[str, object]:
    # Anrechenbare Kapitalertragsteuer wird auf volle Euro aufgerundet (§ 36 Abs. 3 EStG).
    credited = euro_ceil(inputs.capital_yields_tax_withheld)
    total = result.corporate_tax + result.solidarity_surcharge
    payable = (
        total - credited - inputs.solidarity_surcharge_withheld - inputs.prepayments
    )
    rows = [
        ("taxable_income", "Zu versteuerndes Einkommen", result.taxable_income),
        ("corporate_tax", "Körperschaftsteuer", result.corporate_tax),
        ("solidarity_surcharge", "Solidaritätszuschlag", result.solidarity_surcharge),
        ("tax_total", "Steuer gesamt", total),
        ("capital_yields_tax_credit", "Anrechnung Kapitalertragsteuer", credited),
        (
            "solidarity_surcharge_credit",
            "Anrechnung Solidaritätszuschlag zur Kapitalertragsteuer",
            inputs.solidarity_surcharge_withheld,
        ),
        ("prepayments", "Vorauszahlungen", inputs.prepayments),
        ("payable", "Zahllast / Erstattung", payable),
    ]
    return {
        "rates": {
            "corporate_tax_percent": str(corporate_tax_rate(year)),
            "solidarity_surcharge_percent": str(SOLIDARITY_SURCHARGE_RATE),
        },
        "rows": [
            {"code": code, "label": label, "amount": amount_text(amount)}
            for code, label, amount in rows
        ],
        "tax_total": amount_text(total),
        "payable": amount_text(payable),
    }


def _warnings(
    inputs: CorporateTaxInputs, result: CorporateTaxResult, booked: Decimal | None
) -> list[str]:
    """``booked`` ist das Ergebnis der GuV; mit Steuerbuch gibt es daran nichts zu vergleichen."""
    warnings = []
    if booked is not None and inputs.net_income != booked:
        warnings.append(
            f"Das Jahresergebnis weicht von der GuV ab (dort {german_amount(booked)} €)."
        )
    if inputs.capital_yields_tax_withheld and not inputs.expenses["capital_yields_tax_expense"]:
        warnings.append(
            "Es wird Kapitalertragsteuer angerechnet, aber keine ist als Aufwand hinzugerechnet. "
            "Das passt nur, wenn die Zinsen brutto als Ertrag gebucht sind und die einbehaltene "
            "Steuer als Forderung oder schon bei der Körperschaftsteuer steht."
        )
    if result.donations_carried_forward:
        warnings.append(
            f"{german_amount(result.donations_carried_forward)} € Spenden sind in diesem Jahr "
            "nicht abziehbar und gehen in den Vortrag."
        )
    if result.loss_carried_forward:
        warnings.append(
            "Voraussichtlicher Verlustvortrag für das Folgejahr: "
            f"{german_amount(result.loss_carried_forward)} €. Verbindlich ist der Bescheid."
        )
    excess = min(
        max(result.distributions - result.distributable_profit, ZERO),
        euro_floor(inputs.contribution_account),
    )
    if excess > result.contribution_used:
        warnings.append(
            f"Die Ausschüttung übersteigt den ausschüttbaren Gewinn. {german_amount(excess)} € "
            "kämen aus dem Einlagekonto, bescheinigt sind "
            f"{german_amount(result.contribution_used)} €. Nach der Feststellung lässt sich die "
            "Bescheinigung nicht mehr nachholen (§ 27 Abs. 5 KStG)."
        )
    return warnings


def save_corporate_tax_declaration(
    *,
    session: Session,
    company_id: int,
    values: Mapping[str, object],
    changed_by: str,
    confirmed: bool,
    year: object = None,
    fiscal_year_id: int | None = None,
) -> IncomeTaxReturn:
    """Hält die bestätigten Angaben fest; bis zur Abgabe ersetzt eine neue Fassung die alte."""
    return save_declaration(
        session=session,
        kind=KIND,
        company_id=company_id,
        values=values,
        changed_by=changed_by,
        confirmed=confirmed,
        year=year,
        fiscal_year_id=fiscal_year_id,
        compute=compute_corporate_tax_declaration,
    )


def corporate_tax_inputs_json(item: IncomeTaxReturn) -> Mapping[str, object] | None:
    """Festgehaltene Angaben für den Vordruck; ``None`` bei einer reinen Schätzung."""
    return declared_inputs(item, KIND)


def corporate_tax_filing_problem(session: Session, item: IncomeTaxReturn) -> str | None:
    """Warum dieser Stand nicht verbindlich abgegeben werden darf (sonst ``None``)."""
    return filing_problem(session, item, KIND)


def corporate_tax_ledger_problem(session: Session, item: IncomeTaxReturn) -> str | None:
    """Sperre für Prüfen und Senden in Jahren mit Steuerbuch (ADR-016)."""
    return ledger_problem(session, item, KIND)
