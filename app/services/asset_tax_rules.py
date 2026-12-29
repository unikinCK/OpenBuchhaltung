"""Steuerliche Werte je Anlagegut: Plan, Unterschied zur Handelsbilanz und Prüfung (ADR-016).

Liest nur und greift allein auf Modelle und Rechenkern zu, damit Anlagenbuchhaltung, Storno,
Steuerbuch und Integritätsprüfung dieselben Regeln ohne Ringimport benutzen können.
"""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field, replace
from datetime import date
from decimal import Decimal

from sqlalchemy import select
from sqlalchemy.orm import Session, selectinload

from domain.models import (
    AssetTaxMovement,
    AssetTaxValuation,
    AssetTaxValueChange,
    Company,
    DepreciationEntry,
    DepreciationReversal,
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
    SAMMELPOSTEN_YEARS,
    DepreciationError,
)
from domain.services.tax_depreciation import (
    TaxAssetParams,
    TaxScheduleRow,
    compute_tax_schedule,
    disposal_endangers_7g,
)

ZERO = Decimal("0.00")

# Verfahren, die der Umstellungsassistent für die Handelsbilanz annimmt.
COMMERCIAL_METHODS = (LINEAR, DEGRESSIVE)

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
    "extraordinary": "Außergewöhnliche Abnutzung",
    "lower_value": "Niedrigerer Teilwert",
    "write_up": "Zuschreibung",
    "disposal": "Abgang, Restbuchwert",
    "disposal_reversal": "Storno des Abgangs",
}
# Vom Benutzer erfasste Wertänderungen und ihre Vorschrift.
VALUE_CHANGE_LEGAL_BASIS = {
    "extraordinary": "§ 7 Abs. 1 Satz 7 EStG",
    "lower_value": "§ 6 Abs. 1 Nr. 1 Satz 2 EStG",
    "write_up": "§ 6 Abs. 1 Nr. 1 Satz 4 EStG",
}
# Bewegungen, die den steuerlichen Buchwert erhöhen; alle anderen mindern ihn.
INCREASING_KINDS = frozenset({"write_up", "disposal_reversal"})
# Alles neben laufender AfA, Sonderabschreibung und Kürzung: Abgang, Abwertung, Zuschreibung.
OTHER_KINDS = frozenset(MOVEMENT_LABELS) - {"planned", "special", "cost_reduction"}


def signed_amount(kind: str, amount: Decimal) -> Decimal:
    """Minderung des Buchwerts durch eine Bewegung; negativ, wenn sie ihn erhöht."""
    return -amount if kind in INCREASING_KINDS else amount


def asset_label(asset: FixedAsset) -> str:
    return f"{asset.asset_number} {asset.name}"


def acquisition_date_fits(asset: FixedAsset, day: date) -> bool:
    """Der steuerliche Anschaffungstag liegt zwischen Anschaffung und Inbetriebnahme."""
    return asset.acquisition_date <= day <= max(asset.in_service_date, asset.acquisition_date)


def _year_amounts(values: Mapping[str, str] | None) -> dict[int, Decimal]:
    return {int(year): Decimal(amount) for year, amount in (values or {}).items()}


def disposal_gaps(valuation: AssetTaxValuation) -> list[tuple[date, date]]:
    """Abgänge, deren Storno erst in einem späteren Jahr wirkt: (Abgang, Storno).

    Dazwischen stand das Gut in keiner der beiden Bilanzen. Wirkt der Storno im selben Jahr,
    hat es den Abgang für das Jahresende nie gegeben. Der Sammelposten kennt keinen Abgang
    (§ 6 Abs. 2a Satz 3 EStG).
    """
    if valuation.method == SAMMELPOSTEN:
        return []
    return sorted(
        (item.booked_on, item.reversed_on)
        for item in valuation.fixed_asset.depreciation_reversals
        if item.kind == "abgang" and item.booked_on.year < item.reversed_on.year
    )


def tax_disposal_date(valuation: AssetTaxValuation) -> date | None:
    """Tag, an dem das Gut die Steuerbilanz verlassen hat."""
    asset = valuation.fixed_asset
    if asset.status != "disposed" or valuation.method == SAMMELPOSTEN:
        return None
    return asset.disposal_date


def tax_params(
    valuation: AssetTaxValuation, disposal_date: date | None = None
) -> TaxAssetParams:
    """Angaben für den Rechenkern; Beträge für Jahre ohne das Gut bleiben außer Betracht."""
    asset = valuation.fixed_asset
    absent = {
        year for left, back in disposal_gaps(valuation) for year in range(left.year + 1, back.year)
    }

    def kept(amounts: Mapping[int, Decimal]) -> dict[int, Decimal]:
        return {
            year: amount
            for year, amount in amounts.items()
            if year not in absent and (disposal_date is None or year <= disposal_date.year)
        }

    def changes(kind: str) -> dict[int, Decimal]:
        return kept(
            {
                item.fiscal_year.start_date.year: item.amount
                for item in valuation.value_changes
                if item.kind == kind
            }
        )

    return TaxAssetParams(
        method=valuation.method,
        acquisition_cost=asset.acquisition_cost,
        acquisition_date=valuation.acquisition_date,
        useful_life_months=valuation.useful_life_months,
        degressive_rate=valuation.degressive_rate,
        cost_reduction=valuation.cost_reduction,
        special_per_year=kept(_year_amounts(valuation.special_per_year)),
        residual_value=valuation.residual_value,
        keep_memo_value=valuation.keep_memo_value,
        total_units=valuation.total_units,
        units_per_year=kept(_year_amounts(valuation.units_per_year)),
        extraordinary_per_year=changes("extraordinary"),
        lower_value_per_year=changes("lower_value"),
        write_up_per_year=changes("write_up"),
        disposal_date=disposal_date,
    )


def tax_plan(valuation: AssetTaxValuation) -> list[TaxScheduleRow]:
    """Steuerlicher Plan, nach einem Abgang bis einschließlich des Abgangsjahres."""
    return compute_tax_schedule(tax_params(valuation, tax_disposal_date(valuation)))


def tax_legal_basis(valuation: AssetTaxValuation, year: TaxYear | None = None) -> str:
    """Vorschriften hinter den Werten, insgesamt oder für ein Jahr; Folge der Angaben."""
    special = year.special if year else bool(valuation.special_per_year)
    reduction = year.cost_reduction if year else valuation.cost_reduction
    parts = [METHOD_LEGAL_BASIS[valuation.method]]
    if special:
        parts.append(SPECIAL_LEGAL_BASIS)
    if reduction:
        parts.append(REDUCTION_LEGAL_BASIS)
    recorded = {item.kind for item in valuation.value_changes}
    parts += [
        legal_basis
        for kind, legal_basis in VALUE_CHANGE_LEGAL_BASIS.items()
        if (getattr(year, kind) if year else kind in recorded)
    ]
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
    extraordinary: Decimal = ZERO
    lower_value: Decimal = ZERO
    write_up: Decimal = ZERO
    disposal: Decimal = ZERO
    disposal_reversal: Decimal = ZERO

    @property
    def tax(self) -> Decimal:
        """Minderung des steuerlichen Buchwerts im Jahr."""
        return sum(
            (signed_amount(kind, amount) for kind, amount in self.movements().items()), ZERO
        )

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
        return bool(self.commercial or any(self.movements().values()))

    @property
    def other(self) -> Decimal:
        """Minderung durch Abgang und Wertänderungen; negativ, wenn der Wert steigt."""
        return self.tax - self.planned - self.special - self.cost_reduction

    def movements(self) -> dict[str, Decimal]:
        """``planned`` steht immer dabei, auch mit null: Daran ist das gebuchte Jahr erkennbar."""
        result = {"planned": self.planned}
        for kind in MOVEMENT_LABELS:
            if amount := getattr(self, kind):
                result[kind] = amount
        return result


def _plan_value(
    plan: Mapping[int, TaxScheduleRow], year: int, valuation: AssetTaxValuation
) -> Decimal:
    """Wert laut Plan zum Beginn des Jahres."""
    if year in plan:
        return plan[year].book_value_start
    earlier = [key for key in plan if key < year]
    if earlier:
        return plan[max(earlier)].book_value_end
    return valuation.fixed_asset.acquisition_cost


def tax_years(
    valuation: AssetTaxValuation, commercial: Mapping[int, Decimal], until: int
) -> list[TaxYear]:
    """Beide Buchwerte je Jahr ab der Anschaffung, mindestens bis ``until``.

    ``commercial`` sind die tatsächlich gebuchten handelsrechtlichen Abschreibungen je Jahr.
    Beim Abgang steht der steuerliche Restbuchwert als eigene Bewegung. Wirkt dessen Storno erst
    in einem späteren Jahr, kommt der Wert dort zurück und die Abschreibung wird nachgeholt.
    """
    plan = {row.year: row for row in tax_plan(valuation)}
    gaps = disposal_gaps(valuation)
    leaving = {left.year: left for left, _ in gaps}
    returning = {back.year: left.year for left, back in gaps}
    if final := tax_disposal_date(valuation):
        leaving[final.year] = final

    first = valuation.acquisition_date.year
    commercial_value = tax_value = valuation.fixed_asset.acquisition_cost
    disposed: dict[int, Decimal] = {}
    years: list[TaxYear] = []
    for year in range(first, max(until, first) + 1):
        booked = commercial.get(year, ZERO)
        if year == first:
            booked = sum((amount for key, amount in commercial.items() if key <= first), ZERO)
        row = plan.get(year)
        if any(left.year < year < back.year for left, back in gaps):
            row = None
        elif year in leaving:
            left = compute_tax_schedule(tax_params(valuation, leaving[year]))
            row = next((item for item in left if item.year == year), None)
        restored = disposed[returning[year]] if year in returning else ZERO
        catch_up = (
            tax_value + restored - _plan_value(plan, year, valuation) if year in returning else ZERO
        )
        amounts = {
            kind: getattr(row, kind) if row else ZERO
            for kind in ("special", "cost_reduction", "extraordinary", "lower_value", "write_up")
        }
        item = TaxYear(
            year=year,
            commercial_start=commercial_value,
            commercial=booked,
            tax_start=tax_value,
            planned=(row.depreciation if row else ZERO) + catch_up,
            note=row.note if row else "",
            disposal_reversal=restored,
            **amounts,
        )
        if year in leaving:
            disposed[year] = item.tax_end
            item = replace(item, disposal=item.tax_end)
        commercial_value, tax_value = item.commercial_end, item.tax_end
        years.append(item)
    return years


def commercial_depreciation(
    session: Session, asset_ids: Iterable[int]
) -> dict[int, dict[int, Decimal]]:
    """Handelsrechtliche Abschreibungen je Gut und Buchungsjahr, wie sie im Hauptbuch stehen.

    Ein Storno in einem späteren Jahr lässt das alte Jahr stehen und mindert das neue.
    """
    asset_ids = list(asset_ids)
    result: dict[int, dict[int, Decimal]] = defaultdict(lambda: defaultdict(lambda: ZERO))
    for asset_id, day, amount in session.execute(
        select(
            DepreciationEntry.fixed_asset_id,
            DepreciationEntry.depreciation_date,
            DepreciationEntry.amount,
        ).where(DepreciationEntry.fixed_asset_id.in_(asset_ids))
    ):
        result[asset_id][day.year] += amount
    for item in session.scalars(
        select(DepreciationReversal).where(DepreciationReversal.fixed_asset_id.in_(asset_ids))
    ):
        if item.booked_on.year != item.reversed_on.year:
            result[item.fixed_asset_id][item.booked_on.year] += item.amount
            result[item.fixed_asset_id][item.reversed_on.year] -= item.amount
    return result


def expected_lines(valuation: AssetTaxValuation, year: TaxYear) -> dict[int, Decimal]:
    """Satz des Jahres im Steuerbuch: Konto → Soll minus Haben; leer ohne Unterschied."""
    asset = valuation.fixed_asset
    amounts: dict[int, Decimal] = defaultdict(lambda: ZERO)
    amounts[asset.depreciation_account_id] += (
        year.planned
        + year.extraordinary
        + year.lower_value
        + year.disposal
        - year.disposal_reversal
        - year.commercial
    )
    if year.write_up:
        amounts[_write_up_account_id(valuation, year.year)] -= year.write_up
    if year.special:
        amounts[valuation.special_account_id] += year.special
    if year.cost_reduction:
        amounts[valuation.reduction_account_id] += year.cost_reduction
    amounts[asset.asset_account_id] += year.result_effect
    return {account_id: amount for account_id, amount in amounts.items() if amount}


def _write_up_account_id(valuation: AssetTaxValuation, year: int) -> int:
    return next(
        item.account_id
        for item in valuation.value_changes
        if item.kind == "write_up" and item.fiscal_year.start_date.year == year
    )


def year_reason(valuation: AssetTaxValuation, year: TaxYear) -> str:
    """Begründung des Satzes: die der Bewertung und was in dem Jahr besonders war."""
    parts = [valuation.reason]
    parts += [
        f"{MOVEMENT_LABELS[item.kind]}: {item.reason}"
        for item in valuation.value_changes
        if item.fiscal_year.start_date.year == year.year and getattr(year, item.kind)
    ]
    days = [left for left, _ in disposal_gaps(valuation)]
    days += [day] if (day := tax_disposal_date(valuation)) else []
    parts += [f"Abgang am {day:%d.%m.%Y}." for day in days if day.year == year.year]
    parts += [
        f"Storno des Abgangs vom {left:%d.%m.%Y} am {back:%d.%m.%Y}."
        for left, back in disposal_gaps(valuation)
        if back.year == year.year
    ]
    return "\n".join(parts)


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
            selectinload(AssetTaxValuation.fixed_asset).selectinload(
                FixedAsset.depreciation_reversals
            ),
            selectinload(AssetTaxValuation.value_changes).selectinload(
                AssetTaxValueChange.fiscal_year
            ),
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
    if (day := valuation.fixed_asset.disposal_date) and day.year == until:
        issues.notices += [f"{label}: {text}" for text in disposal_warnings(valuation)]
    return issues


def disposal_warnings(valuation: AssetTaxValuation) -> list[str]:
    """Steuerliche Folgen des Abgangs, die das Programm nicht selbst zieht."""
    asset = valuation.fixed_asset
    if asset.status != "disposed" or asset.disposal_date is None:
        return []
    warnings = []
    if disposal_endangers_7g(tax_params(valuation, asset.disposal_date)):
        warnings.append(
            f"Das Gut ist vor dem {seven_g_hold_until(valuation):%d.%m.%Y} abgegangen. § 7g EStG "
            "verlangt, dass es bis dahin im Betrieb bleibt. Sonst sind Kürzung und "
            "Hinzurechnung rückgängig zu machen, für die Sonderabschreibung gilt das "
            "entsprechend (§ 7g Abs. 4 und Abs. 6 Nr. 2 EStG); betroffen ist auch das Jahr der "
            "Anschaffung. Bitte mit der Steuerberatung klären, ob das hier gilt, und die "
            "steuerlichen Werte gegebenenfalls ändern."
        )
    if valuation.method == SAMMELPOSTEN:
        warnings.append(
            "Der Sammelposten wird steuerlich durch den Abgang nicht gemindert (§ 6 Abs. 2a "
            f"Satz 3 EStG). Bitte die steuerliche Abschreibung bis "
            f"{valuation.acquisition_date.year + SAMMELPOSTEN_YEARS - 1} weiter buchen."
        )
    return warnings


def seven_g_hold_until(valuation: AssetTaxValuation) -> date | None:
    """Bis wann das Gut nach § 7g EStG im Betrieb bleiben muss; ``None`` ohne Förderung."""
    if not (valuation.cost_reduction or valuation.special_per_year):
        return None
    return date(valuation.acquisition_date.year + 1, 12, 31)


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


# --- Anlagenbuchhaltung ---------------------------------------------------------------------------


def has_tax_valuation(session: Session, asset_id: int) -> bool:
    return (
        session.scalar(
            select(AssetTaxValuation.id).where(AssetTaxValuation.fixed_asset_id == asset_id)
        )
        is not None
    )


def lock_asset(session: Session, asset: FixedAsset) -> None:
    """Sperrt die Gesellschaft und liest das Gut danach frisch.

    Dieselbe Sperre wie beim Erfassen steuerlicher Werte. Sie kommt in der Sperrreihenfolge vor
    dem Audit-Log, also vor jeder Buchung.
    """
    session.execute(
        select(Company.id).where(Company.id == asset.company_id).with_for_update(key_share=True)
    )
    session.refresh(asset)


def depreciation_reversal_block(
    session: Session, journal_entry_id: int, *, lock: bool
) -> str | None:
    """Warum sich eine Abschreibungsbuchung nicht stornieren lässt; sperrt dabei das Gut.

    ``lock=False``, wenn der Aufrufer schon ins Audit-Log geschrieben haben kann.
    """
    asset = session.scalar(
        select(FixedAsset)
        .join(DepreciationEntry, DepreciationEntry.fixed_asset_id == FixedAsset.id)
        .where(DepreciationEntry.journal_entry_id == journal_entry_id)
        .limit(1)
    )
    if asset is None:
        return None
    if lock:
        lock_asset(session, asset)
    if asset.status != "disposed" or not has_tax_valuation(session, asset.id):
        return None
    kinds = session.scalars(
        select(DepreciationEntry.kind).where(DepreciationEntry.journal_entry_id == journal_entry_id)
    ).all()
    if "abgang" in kinds:
        return None
    return (
        f"{asset_label(asset)} ist abgegangen und hat eigene steuerliche Werte. Bitte zuerst den "
        "Abgang zurücknehmen, danach diese Abschreibung stornieren."
    )
