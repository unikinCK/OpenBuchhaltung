"""Steuerliche Werte je Anlagegut: Plan, Unterschied zur Handelsbilanz und Prüfung (ADR-016).

Liest nur und greift allein auf Modelle und Rechenkern zu, damit Anlagenbuchhaltung, Storno,
Steuerbuch und Integritätsprüfung dieselben Regeln ohne Ringimport benutzen können.
"""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from datetime import date
from decimal import Decimal

from sqlalchemy import select
from sqlalchemy.orm import Session, selectinload

from domain.models import (
    AssetTaxMovement,
    AssetTaxValuation,
    Company,
    DepreciationEntry,
    FiscalYear,
    FixedAsset,
    TaxAdjustment,
)
from domain.services.depreciation import (
    DEGRESSIVE,
    DIGITAL,
    GWG,
    LEISTUNG,
    LINEAR,
    SAMMELPOSTEN,
    SAMMELPOSTEN_LOWER,
    SAMMELPOSTEN_UPPER,
    DepreciationError,
)
from domain.services.tax_depreciation import TaxAssetParams, TaxScheduleRow, compute_tax_schedule

ZERO = Decimal("0.00")

METHOD_LABELS = {
    LINEAR: "linear",
    DEGRESSIVE: "degressiv",
    LEISTUNG: "nach Leistung",
    GWG: "Sofortabschreibung (GWG)",
    SAMMELPOSTEN: "Sammelposten",
    DIGITAL: "digitales Wirtschaftsgut, ein Jahr Nutzungsdauer",
}
METHOD_LEGAL_BASIS = {
    LINEAR: "§ 7 Abs. 1 EStG",
    DEGRESSIVE: "§ 7 Abs. 2 EStG",
    LEISTUNG: "§ 7 Abs. 1 Satz 6 EStG",
    GWG: "§ 6 Abs. 2 EStG",
    SAMMELPOSTEN: "§ 6 Abs. 2a EStG",
    DIGITAL: "§ 7 Abs. 1 EStG, BMF 22.02.2022",
}
SPECIAL_LEGAL_BASIS = "§ 7g Abs. 5 EStG"
REDUCTION_LEGAL_BASIS = "§ 7g Abs. 2 Satz 3 EStG"
MOVEMENT_LABELS = {
    "planned": "Abschreibung",
    "special": f"Sonderabschreibung ({SPECIAL_LEGAL_BASIS})",
    "cost_reduction": f"Kürzung der Anschaffungskosten ({REDUCTION_LEGAL_BASIS})",
}


def asset_label(asset: FixedAsset) -> str:
    return f"{asset.asset_number} {asset.name}"


def acquisition_date_fits(asset: FixedAsset, day: date) -> bool:
    """Der steuerliche Anschaffungstag liegt zwischen Anschaffung und Inbetriebnahme."""
    return asset.acquisition_date <= day <= max(asset.in_service_date, asset.acquisition_date)


def _year_amounts(values: Mapping[str, str] | None) -> dict[int, Decimal]:
    return {int(year): Decimal(amount) for year, amount in (values or {}).items()}


def tax_params(valuation: AssetTaxValuation) -> TaxAssetParams:
    asset = valuation.fixed_asset
    return TaxAssetParams(
        method=valuation.method,
        acquisition_cost=asset.acquisition_cost,
        acquisition_date=valuation.acquisition_date,
        useful_life_months=valuation.useful_life_months,
        degressive_rate=valuation.degressive_rate,
        cost_reduction=valuation.cost_reduction,
        special_per_year=_year_amounts(valuation.special_per_year),
        residual_value=valuation.residual_value,
        keep_memo_value=valuation.keep_memo_value,
        total_units=valuation.total_units,
        units_per_year=_year_amounts(valuation.units_per_year),
    )


def tax_plan(valuation: AssetTaxValuation) -> list[TaxScheduleRow]:
    return compute_tax_schedule(tax_params(valuation))


def tax_legal_basis(valuation: AssetTaxValuation, year: TaxYear | None = None) -> str:
    """Vorschriften hinter den Werten, insgesamt oder für ein Jahr; Folge der Angaben."""
    special = year.special if year else bool(valuation.special_per_year)
    reduction = year.cost_reduction if year else valuation.cost_reduction
    parts = [METHOD_LEGAL_BASIS[valuation.method]]
    if special:
        parts.append(SPECIAL_LEGAL_BASIS)
    if reduction:
        parts.append(REDUCTION_LEGAL_BASIS)
    return "; ".join(parts)


@dataclass(frozen=True, slots=True)
class TaxYear:
    """Ein Wirtschaftsjahr eines Anlageguts in beiden Bilanzen."""

    year: int
    commercial_start: Decimal
    commercial: Decimal
    tax_start: Decimal
    planned: Decimal
    special: Decimal
    cost_reduction: Decimal
    note: str = ""

    @property
    def tax(self) -> Decimal:
        return self.planned + self.special + self.cost_reduction

    @property
    def commercial_end(self) -> Decimal:
        return self.commercial_start - self.commercial

    @property
    def tax_end(self) -> Decimal:
        return self.tax_start - self.tax

    @property
    def result_effect(self) -> Decimal:
        """Um wie viel das steuerliche Ergebnis des Jahres höher ist als das der Handelsbilanz."""
        return self.commercial - self.tax

    @property
    def is_due(self) -> bool:
        return bool(self.tax or self.commercial)

    def movements(self) -> dict[str, Decimal]:
        """``planned`` steht immer dabei, auch mit null: Daran ist das gebuchte Jahr erkennbar."""
        result = {"planned": self.planned}
        for kind in ("special", "cost_reduction"):
            if amount := getattr(self, kind):
                result[kind] = amount
        return result


def tax_years(
    valuation: AssetTaxValuation, commercial: Mapping[int, Decimal], until: int
) -> list[TaxYear]:
    """Beide Buchwerte je Jahr ab der Anschaffung, mindestens bis ``until``.

    ``commercial`` sind die tatsächlich gebuchten handelsrechtlichen Abschreibungen je Jahr.
    """
    plan = {row.year: row for row in tax_plan(valuation)}
    first = valuation.acquisition_date.year
    commercial_value = tax_value = valuation.fixed_asset.acquisition_cost
    years: list[TaxYear] = []
    for year in range(first, max(until, first) + 1):
        booked = commercial.get(year, ZERO)
        if year == first:
            booked = sum((amount for key, amount in commercial.items() if key <= first), ZERO)
        row = plan.get(year)
        item = TaxYear(
            year=year,
            commercial_start=commercial_value,
            commercial=booked,
            tax_start=tax_value,
            planned=row.depreciation if row else ZERO,
            special=row.special if row else ZERO,
            cost_reduction=row.cost_reduction if row else ZERO,
            note=row.note if row else "",
        )
        commercial_value, tax_value = item.commercial_end, item.tax_end
        years.append(item)
    return years


def commercial_depreciation(
    session: Session, asset_ids: Iterable[int]
) -> dict[int, dict[int, Decimal]]:
    """Handelsrechtliche Abschreibungen je Gut und Buchungsjahr, wie sie im Hauptbuch stehen."""
    result: dict[int, dict[int, Decimal]] = defaultdict(lambda: defaultdict(lambda: ZERO))
    for asset_id, day, amount in session.execute(
        select(
            DepreciationEntry.fixed_asset_id,
            DepreciationEntry.depreciation_date,
            DepreciationEntry.amount,
        ).where(DepreciationEntry.fixed_asset_id.in_(list(asset_ids)))
    ):
        result[asset_id][day.year] += amount
    return result


def expected_lines(valuation: AssetTaxValuation, year: TaxYear) -> dict[int, Decimal]:
    """Satz des Jahres im Steuerbuch: Konto → Soll minus Haben; leer ohne Unterschied."""
    asset = valuation.fixed_asset
    amounts: dict[int, Decimal] = defaultdict(lambda: ZERO)
    amounts[asset.depreciation_account_id] += year.planned - year.commercial
    if year.special:
        amounts[valuation.special_account_id] += year.special
    if year.cost_reduction:
        amounts[valuation.reduction_account_id] += year.cost_reduction
    amounts[asset.asset_account_id] += year.result_effect
    return {account_id: amount for account_id, amount in amounts.items() if amount}


def booked_lines(item: TaxAdjustment | None) -> dict[int, Decimal]:
    if item is None:
        return {}
    return {line.account_id: line.debit_amount - line.credit_amount for line in item.lines}


def movements_by_year(valuation: AssetTaxValuation) -> dict[int, list[AssetTaxMovement]]:
    """Gebuchte steuerliche Bewegungen je Kalenderjahr."""
    result: dict[int, list[AssetTaxMovement]] = defaultdict(list)
    for movement in valuation.movements:
        result[movement.fiscal_year.start_date.year].append(movement)
    return dict(result)


def year_is_current(
    valuation: AssetTaxValuation, year: TaxYear, booked: list[AssetTaxMovement]
) -> bool:
    """Ob Bewegungen und Satz des Jahres zu den heutigen Werten beider Seiten passen."""
    return {
        item.kind: item.amount for item in booked
    } == year.movements() and booked_lines(booked[0].adjustment) == expected_lines(
        valuation, year
    )


def asset_tax_valuations(
    session: Session, company_id: int, *, asset_id: int | None = None, until: int | None = None
) -> list[AssetTaxValuation]:
    """Steuerliche Bewertungen der Gesellschaft, nach Inventarnummer; ``until`` = Jahr."""
    query = (
        select(AssetTaxValuation)
        .join(FixedAsset, FixedAsset.id == AssetTaxValuation.fixed_asset_id)
        .where(AssetTaxValuation.company_id == company_id)
        .options(
            selectinload(AssetTaxValuation.fixed_asset),
            selectinload(AssetTaxValuation.movements).selectinload(AssetTaxMovement.fiscal_year),
            selectinload(AssetTaxValuation.movements)
            .selectinload(AssetTaxMovement.adjustment)
            .selectinload(TaxAdjustment.lines),
        )
        .order_by(FixedAsset.asset_number, FixedAsset.id)
    )
    if asset_id is not None:
        query = query.where(AssetTaxValuation.fixed_asset_id == asset_id)
    if until is not None:
        query = query.where(AssetTaxValuation.acquisition_date <= date(until, 12, 31))
    return list(session.scalars(query))


# --- Einheitliche Behandlung kleiner Güter ------------------------------------------------------


def pool_conflicts(session: Session, company_id: int, year: int) -> list[str]:
    """Güter, die neben einem Sammelposten desselben Jahres anders abgeschrieben werden.

    Den Sammelposten gibt es nur einheitlich für alle beweglichen, selbständig nutzbaren Güter
    des Jahres über 250 bis 1.000 Euro (§ 6 Abs. 2a Satz 5 EStG).
    """
    valuations = {
        item.fixed_asset_id: item
        for item in session.scalars(
            select(AssetTaxValuation).where(AssetTaxValuation.company_id == company_id)
        )
    }
    pooled = False
    others: list[str] = []
    for asset in session.scalars(
        select(FixedAsset)
        .where(FixedAsset.company_id == company_id, FixedAsset.status != "cancelled")
        .order_by(FixedAsset.asset_number, FixedAsset.id)
    ):
        valuation = valuations.get(asset.id)
        acquired = valuation.acquisition_date if valuation else asset.acquisition_date
        if acquired.year != year or (valuation and not valuation.independently_usable):
            continue
        cost = asset.acquisition_cost - (valuation.cost_reduction if valuation else ZERO)
        if not SAMMELPOSTEN_LOWER < cost <= SAMMELPOSTEN_UPPER:
            continue
        if (valuation.method if valuation else asset.method) == SAMMELPOSTEN:
            pooled = True
        else:
            others.append(asset_label(asset))
    return others if pooled else []


def pool_conflict_message(year: int, others: list[str]) -> str:
    return (
        f"Sammelposten {year}: Er gilt nur einheitlich für alle beweglichen, selbständig "
        "nutzbaren Güter des Jahres über 250 bis 1.000 € (§ 6 Abs. 2a Satz 5 EStG). Anders "
        f"abgeschrieben werden: {', '.join(others)}. Bitte angleichen oder am Gut angeben, dass "
        "es nicht selbständig nutzbar ist."
    )


# --- Prüfung ------------------------------------------------------------------------------------


@dataclass(slots=True)
class AssetTaxIssues:
    """``blocking`` sperrt Auswertungen, ``notices`` weist nur auf Unvollständiges hin."""

    blocking: list[str] = field(default_factory=list)
    notices: list[str] = field(default_factory=list)


def valuation_issues(
    valuation: AssetTaxValuation,
    commercial: Mapping[int, Decimal],
    fiscal_year: FiscalYear,
) -> AssetTaxIssues:
    """Ob die Sätze eines Guts bis zum Wirtschaftsjahr vollständig und aktuell sind."""
    issues = AssetTaxIssues()
    label = asset_label(valuation.fixed_asset)
    until = fiscal_year.start_date.year
    try:
        years = tax_years(valuation, commercial, until)
    except DepreciationError as exc:
        issues.blocking.append(
            f"{label}: Die steuerlichen Angaben passen nicht mehr zum Anlagegut. {exc}"
        )
        return issues
    if not acquisition_date_fits(valuation.fixed_asset, valuation.acquisition_date):
        issues.blocking.append(
            f"{label}: Der steuerliche Tag der Anschaffung passt nicht mehr zu den Daten am "
            "Anlagegut. Bitte unter Anlagen → Steuerrecht anpassen."
        )
        return issues
    booked = movements_by_year(valuation)
    for year in years:
        if year.year in booked:
            if not year_is_current(valuation, year, booked[year.year]):
                issues.blocking.append(
                    f"{label}: Die steuerliche Abschreibung {year.year} passt nicht mehr zu den "
                    "aktuellen Werten. Bitte neu berechnen."
                )
        elif not year.is_due:
            continue
        elif year.year < until or year.commercial or fiscal_year.is_closed:
            issues.blocking.append(
                f"{label}: Die steuerliche Abschreibung {year.year} ist noch nicht gebucht."
            )
        else:
            issues.notices.append(
                f"{label}: Für {year.year} ist noch keine Abschreibung gebucht, weder "
                "handelsrechtlich noch steuerlich. Die Werte sind insoweit vorläufig."
            )
    return issues


def asset_tax_issues(
    session: Session, company_id: int, fiscal_year: FiscalYear
) -> AssetTaxIssues:
    """Alle Befunde der Gesellschaft bis zum Wirtschaftsjahr."""
    until = fiscal_year.start_date.year
    valuations = asset_tax_valuations(session, company_id, until=until)
    result = AssetTaxIssues()
    if not valuations:
        return result
    commercial = commercial_depreciation(session, [item.fixed_asset_id for item in valuations])
    for valuation in valuations:
        issues = valuation_issues(
            valuation, commercial.get(valuation.fixed_asset_id, {}), fiscal_year
        )
        result.blocking += issues.blocking
        result.notices += issues.notices
    for year in sorted({item.acquisition_date.year for item in valuations}):
        if others := pool_conflicts(session, company_id, year):
            result.notices.append(pool_conflict_message(year, others))
    return result


# --- Sperren in der Anlagenbuchhaltung ----------------------------------------------------------


def has_tax_valuation(session: Session, asset_id: int) -> bool:
    return (
        session.scalar(
            select(AssetTaxValuation.id).where(AssetTaxValuation.fixed_asset_id == asset_id)
        )
        is not None
    )


def _lock_company(session: Session, company_id: int) -> None:
    """Dieselbe Sperre wie beim Erfassen steuerlicher Werte, damit keine dazwischenkommen."""
    session.execute(
        select(Company.id).where(Company.id == company_id).with_for_update(key_share=True)
    )


def disposal_block(session: Session, asset: FixedAsset) -> str | None:
    """Warum der Abgang gesperrt ist: Er braucht zwei Restbuchwerte, je Bilanz einen."""
    _lock_company(session, asset.company_id)
    if not has_tax_valuation(session, asset.id):
        return None
    return (
        f"{asset_label(asset)} hat eigene steuerliche Werte. Der Abgang mit zwei Restbuchwerten "
        "ist noch nicht möglich."
    )


def reversal_block(session: Session, asset: FixedAsset, *, lock: bool = True) -> str | None:
    """Warum Storno gesperrt ist, solange es steuerliche Werte gibt."""
    if lock:
        _lock_company(session, asset.company_id)
    if not has_tax_valuation(session, asset.id):
        return None
    return (
        f"{asset_label(asset)} hat eigene steuerliche Werte. Ein Storno ist erst möglich, wenn "
        "sie unter Anlagen → Steuerrecht entfernt sind; danach lassen sie sich neu erfassen."
    )


def depreciation_reversal_block(
    session: Session, journal_entry_id: int, *, lock: bool
) -> str | None:
    """Dasselbe für den Storno einer Abschreibungsbuchung.

    ``lock=False``, wenn der Aufrufer schon ins Audit-Log geschrieben haben kann: Die
    Gesellschaft kommt in der Sperrreihenfolge davor.
    """
    asset = session.scalar(
        select(FixedAsset)
        .join(DepreciationEntry, DepreciationEntry.fixed_asset_id == FixedAsset.id)
        .where(DepreciationEntry.journal_entry_id == journal_entry_id)
        .limit(1)
    )
    return reversal_block(session, asset, lock=lock) if asset is not None else None
