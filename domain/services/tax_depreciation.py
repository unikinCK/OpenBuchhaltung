"""Steuerliche Abschreibung eines Anlageguts (ADR-016).

Reine Berechnungslogik ohne Persistenz, wie ``depreciation``. Jenes Modul rechnet den gemeinsamen
bzw. handelsrechtlichen Plan, dieses den Plan für die Steuerbilanz. Zusätzlich kennt es:

* **Sonderabschreibung** (§ 7g Abs. 5 EStG): im Jahr der Anschaffung und in den vier folgenden
  Jahren zusammen höchstens 40 % der Anschaffungskosten (Anschaffung bis 2023: 20 %), neben der
  linearen oder degressiven AfA. Die AfA des Jahres bemisst sich ohne die Sonderabschreibung
  desselben Jahres; bei degressiver AfA mindert sie den Buchwert ab dem Folgejahr. Nach Ablauf des
  Begünstigungszeitraums zählen Restwert und Restnutzungsdauer (§ 7a Abs. 9 EStG), auch wenn vorher
  degressiv abgeschrieben wurde.
* **Kürzung der Anschaffungskosten** (§ 7g Abs. 2 Satz 3 EStG): im Jahr der Anschaffung um bis zu
  50 %. Sie mindert die Bemessungsgrundlage aller Abschreibungen und die Kosten, die für die
  Grenzen bei GWG und Sammelposten zählen. Dass eine Hinzurechnung in gleicher Höhe erklärt ist,
  kann dieses Modul nicht prüfen.
* **Degressive AfA** (§ 7 Abs. 2 EStG) nur für die gesetzlichen Anschaffungszeiträume und Sätze.
* **Wertänderungen:** außergewöhnliche Abnutzung (§ 7 Abs. 1 Satz 7 EStG, nicht neben degressiver
  AfA), niedrigerer Teilwert (§ 6 Abs. 1 Nr. 1 Satz 2 EStG) und Zuschreibung (Satz 4), jeweils zum
  Ende des Jahres. Ab dem Folgejahr verteilt sich der Restwert auf die Restnutzungsdauer. Das
  Gesetz regelt dies nur für Gebäude (§ 11c Abs. 2 EStDV); für bewegliche Güter folgt das Programm
  der Kommentarmeinung.
* **Abgang:** AfA zeitanteilig bis einschließlich des Abgangsmonats, danach steht der Restbuchwert.

Ohne diese Besonderheiten kommt derselbe Plan heraus wie aus ``depreciation``. Als
Wirtschaftsjahr gilt das Kalenderjahr. Ob die Voraussetzungen des § 7g Abs. 6 EStG vorliegen,
bestätigt der Benutzer.
"""

from __future__ import annotations

from dataclasses import dataclass, field, replace
from datetime import date
from decimal import ROUND_DOWN, Decimal

from domain.services.depreciation import (
    CENT,
    DEGRESSIVE,
    DIGITAL,
    GWG,
    GWG_THRESHOLD,
    LEISTUNG,
    LINEAR,
    SAMMELPOSTEN,
    SAMMELPOSTEN_LOWER,
    SAMMELPOSTEN_UPPER,
    AssetParams,
    DepreciationError,
    _q,
    compute_schedule,
    floor_value,
    max_degressive_rate,
)

ZERO = Decimal("0.00")

TAX_METHODS: frozenset[str] = frozenset({LINEAR, DEGRESSIVE, LEISTUNG, GWG, SAMMELPOSTEN, DIGITAL})

# § 7g Abs. 5 EStG: Jahr der Anschaffung und die vier folgenden Jahre.
SPECIAL_WINDOW_YEARS = 5
SPECIAL_PERCENT = Decimal("40")
SPECIAL_PERCENT_UNTIL_2023 = Decimal("20")
# § 7g Abs. 2 Satz 3 EStG.
REDUCTION_PERCENT = Decimal("50")


@dataclass(frozen=True, slots=True)
class DegressiveWindow:
    """Anschaffungszeitraum mit Höchstsatz nach § 7 Abs. 2 EStG."""

    first: date
    last: date
    factor: Decimal
    cap_percent: Decimal


# § 7 Abs. 2 EStG; ältere Zeiträume nach § 52 Abs. 15 Satz 4 EStG.
DEGRESSIVE_WINDOWS: tuple[DegressiveWindow, ...] = (
    DegressiveWindow(date(2020, 1, 1), date(2022, 12, 31), Decimal("2.5"), Decimal("25")),
    DegressiveWindow(date(2024, 4, 1), date(2024, 12, 31), Decimal("2"), Decimal("20")),
    DegressiveWindow(date(2025, 7, 1), date(2027, 12, 31), Decimal("3"), Decimal("30")),
)


@dataclass(frozen=True, slots=True)
class TaxAssetParams:
    """Steuerliche Werte eines Anlageguts."""

    method: str
    acquisition_cost: Decimal
    acquisition_date: date
    useful_life_months: int | None = None
    degressive_rate: Decimal | None = None  # Prozentsatz p. a.
    # Kürzung nach § 7g Abs. 2 Satz 3 EStG im Jahr der Anschaffung.
    cost_reduction: Decimal = ZERO
    # Sonderabschreibung nach § 7g Abs. 5 EStG {Jahr: Betrag}.
    special_per_year: dict[int, Decimal] = field(default_factory=dict)
    residual_value: Decimal = ZERO
    keep_memo_value: bool = False
    total_units: Decimal | None = None
    units_per_year: dict[int, Decimal] = field(default_factory=dict)
    # Wertänderungen zum Jahresende {Jahr: Betrag}, siehe Modulbeschreibung.
    extraordinary_per_year: dict[int, Decimal] = field(default_factory=dict)
    lower_value_per_year: dict[int, Decimal] = field(default_factory=dict)
    write_up_per_year: dict[int, Decimal] = field(default_factory=dict)
    disposal_date: date | None = None

    @property
    def value_changes(self) -> dict[int, Decimal]:
        """Änderung des Buchwerts je Jahr durch Abwertung (−) und Zuschreibung (+)."""
        result: dict[int, Decimal] = {}
        for sign, amounts in (
            (-1, self.extraordinary_per_year),
            (-1, self.lower_value_per_year),
            (1, self.write_up_per_year),
        ):
            for year, amount in amounts.items():
                if amount:
                    result[year] = result.get(year, ZERO) + sign * amount
        return result


@dataclass(frozen=True, slots=True)
class TaxScheduleRow:
    """Steuerliche Bewegungen eines Wirtschaftsjahres."""

    year: int
    months: int
    book_value_start: Decimal
    cost_reduction: Decimal
    depreciation: Decimal
    special: Decimal
    book_value_end: Decimal
    note: str = ""
    extraordinary: Decimal = ZERO
    lower_value: Decimal = ZERO
    write_up: Decimal = ZERO

    @property
    def total(self) -> Decimal:
        decrease = self.cost_reduction + self.depreciation + self.special
        return decrease + self.extraordinary + self.lower_value - self.write_up


def special_window(acquisition_date: date) -> range:
    """Jahre, in denen die Sonderabschreibung möglich ist (Begünstigungszeitraum)."""
    return range(acquisition_date.year, acquisition_date.year + SPECIAL_WINDOW_YEARS)


def max_cost_reduction(acquisition_cost: Decimal) -> Decimal:
    """Höchste Kürzung nach § 7g Abs. 2 Satz 3 EStG, ohne Blick auf die Hinzurechnung."""
    return _percent_of(acquisition_cost, REDUCTION_PERCENT)


def max_special_depreciation(
    acquisition_cost: Decimal, acquisition_date: date, *, cost_reduction: Decimal = ZERO
) -> Decimal:
    """Höchste Sonderabschreibung über den ganzen Begünstigungszeitraum."""
    percent = SPECIAL_PERCENT if acquisition_date.year >= 2024 else SPECIAL_PERCENT_UNTIL_2023
    return _percent_of(acquisition_cost - cost_reduction, percent)


def max_degressive_rate_for(acquisition_date: date, useful_life_months: int) -> Decimal | None:
    """Höchster degressiver Satz in Prozent; ``None``, wenn es keine degressive AfA gibt."""
    for window in DEGRESSIVE_WINDOWS:
        if window.first <= acquisition_date <= window.last:
            return max_degressive_rate(
                useful_life_months, factor=window.factor, cap_percent=window.cap_percent
            )
    return None


def require_extraordinary_allowed(method: str) -> None:
    """Neben degressiver AfA gibt es keine außergewöhnliche Abschreibung (§ 7 Abs. 2 Satz 4)."""
    if method == DEGRESSIVE:
        raise DepreciationError(
            "Neben der degressiven AfA ist steuerlich keine Absetzung für außergewöhnliche "
            "Abnutzung zulässig (§ 7 Abs. 2 Satz 4 EStG)."
        )


def disposal_endangers_7g(params: TaxAssetParams) -> bool:
    """Ob der Abgang vor Ende des Folgejahres Vergünstigungen nach § 7g EStG gefährdet.

    Das Gut muss bis zum Ende des Jahres nach der Anschaffung im Betrieb bleiben
    (§ 7g Abs. 1 Satz 1, Abs. 4 und Abs. 6 Nr. 2 EStG).
    """
    used = params.cost_reduction > ZERO or any(params.special_per_year.values())
    return (
        used
        and params.disposal_date is not None
        and params.disposal_date.year <= params.acquisition_date.year + 1
    )


def compute_tax_schedule(params: TaxAssetParams) -> list[TaxScheduleRow]:
    """Steuerlicher Abschreibungsplan, bei Abgang bis einschließlich des Abgangsjahres.

    Der Restbuchwert beim Abgang ist ``book_value_end`` der letzten Zeile. Für den Sammelposten
    endet der Plan nicht mit dem Abgang (§ 6 Abs. 2a Satz 3 EStG).
    """
    _validate(params)
    if params.method in (LINEAR, DEGRESSIVE):
        rows = _schedule_with_special(params)
    elif params.method == LEISTUNG:
        rows = _schedule_by_units(params)
    else:
        rows = _schedule_from_base_method(params)
    _validate_write_ups(params, rows)
    return rows


def write_up_limits(params: TaxAssetParams) -> dict[int, Decimal]:
    """Buchwert je Jahr ohne Wertänderungen: Darüber geht keine Zuschreibung."""
    plain = replace(
        params, extraordinary_per_year={}, lower_value_per_year={}, write_up_per_year={}
    )
    return {row.year: row.book_value_end for row in compute_tax_schedule(plain)}


def _validate_write_ups(params: TaxAssetParams, rows: list[TaxScheduleRow]) -> None:
    if not any(params.write_up_per_year.values()):
        return
    limits = write_up_limits(params)
    cost = params.acquisition_cost - params.cost_reduction
    for row in rows:
        reached = [year for year in limits if year <= row.year]
        limit = limits[max(reached)] if reached else cost
        if row.write_up and row.book_value_end > limit:
            allowed = max(limit - (row.book_value_end - row.write_up), ZERO)
            raise DepreciationError(
                f"Die Zuschreibung {row.year} darf höchstens {allowed} betragen: Der Wert steigt "
                "nicht über den Betrag, der ohne die frühere Abwertung stünde "
                "(§ 6 Abs. 1 Nr. 1 Satz 4 EStG)."
            )


def _percent_of(amount: Decimal, percent: Decimal) -> Decimal:
    return (amount * percent / Decimal(100)).quantize(CENT, rounding=ROUND_DOWN)


def _require_cents(label: str, amount: Decimal) -> None:
    if not amount.is_finite() or amount != amount.quantize(CENT):
        raise DepreciationError(f"{label}: Betrag mit höchstens zwei Nachkommastellen angeben.")
    if amount < ZERO:
        raise DepreciationError(f"{label}: Der Betrag darf nicht negativ sein.")


def _validate(params: TaxAssetParams) -> None:
    if params.method not in TAX_METHODS:
        raise DepreciationError(f"Unbekanntes steuerliches AfA-Verfahren: {params.method}")
    _require_cents("Anschaffungskosten", params.acquisition_cost)
    _require_cents("Restwert", params.residual_value)
    if params.acquisition_cost == ZERO:
        raise DepreciationError("Anschaffungskosten müssen größer 0 sein.")
    if params.disposal_date is not None and params.disposal_date < params.acquisition_date:
        raise DepreciationError("Der Abgang darf nicht vor der Anschaffung liegen.")

    _require_cents("Kürzung nach § 7g Abs. 2 EStG", params.cost_reduction)
    limit = max_cost_reduction(params.acquisition_cost)
    if params.cost_reduction > limit:
        raise DepreciationError(
            f"Die Kürzung nach § 7g Abs. 2 EStG darf höchstens 50 % der Anschaffungskosten "
            f"betragen ({limit})."
        )
    _validate_thresholds(params)
    _validate_degressive(params)
    _validate_special(params)
    _validate_value_changes(params)


def _validate_value_changes(params: TaxAssetParams) -> None:
    groups = {
        "Außergewöhnliche Abnutzung": params.extraordinary_per_year,
        "Niedrigerer Teilwert": params.lower_value_per_year,
        "Zuschreibung": params.write_up_per_year,
    }
    for label, amounts in groups.items():
        for year, amount in amounts.items():
            _require_cents(f"{label} {year}", amount)
            if amount and year < params.acquisition_date.year:
                raise DepreciationError(f"{label} {year}: Das Jahr liegt vor der Anschaffung.")
    if not params.value_changes:
        return
    if params.method == SAMMELPOSTEN:
        raise DepreciationError(
            "Der Sammelposten wird nur mit einem Fünftel im Jahr aufgelöst. Wertänderungen "
            "einzelner Güter zählen nicht (§ 6 Abs. 2a EStG, R 6.13 Abs. 6 EStR)."
        )
    if params.method in (GWG, DIGITAL):
        raise DepreciationError(
            "Das Gut ist steuerlich schon im Jahr der Anschaffung voll abgeschrieben; "
            "Wertänderungen sind nicht möglich."
        )
    if any(params.extraordinary_per_year.values()):
        require_extraordinary_allowed(params.method)
    for year, amount in params.write_up_per_year.items():
        if amount and (
            params.extraordinary_per_year.get(year) or params.lower_value_per_year.get(year)
        ):
            raise DepreciationError(
                f"{year}: Abwertung und Zuschreibung im selben Jahr schließen sich aus."
            )


def _validate_thresholds(params: TaxAssetParams) -> None:
    cost = params.acquisition_cost - params.cost_reduction
    if params.method == GWG and cost > GWG_THRESHOLD:
        raise DepreciationError(
            f"Geringwertige Wirtschaftsgüter dürfen höchstens {GWG_THRESHOLD} kosten "
            "(§ 6 Abs. 2 EStG)."
        )
    if params.method == SAMMELPOSTEN and not SAMMELPOSTEN_LOWER < cost <= SAMMELPOSTEN_UPPER:
        raise DepreciationError(
            f"In den Sammelposten gehören Güter über {SAMMELPOSTEN_LOWER} bis "
            f"{SAMMELPOSTEN_UPPER} (§ 6 Abs. 2a EStG)."
        )


def _validate_degressive(params: TaxAssetParams) -> None:
    if params.method != DEGRESSIVE:
        return
    rate = params.degressive_rate
    if not rate or rate <= 0:
        raise DepreciationError("Für die degressive AfA ist ein Prozentsatz erforderlich.")
    limit = max_degressive_rate_for(params.acquisition_date, _useful_life(params))
    if limit is None:
        raise DepreciationError(
            "Für dieses Anschaffungsdatum gibt es keine degressive AfA (§ 7 Abs. 2 EStG)."
        )
    if rate > limit:
        raise DepreciationError(
            f"Der degressive Satz darf höchstens {limit.quantize(Decimal('0.0001'))} % betragen "
            "(§ 7 Abs. 2 Satz 2 EStG)."
        )


def _validate_special(params: TaxAssetParams) -> None:
    amounts = {year: amount for year, amount in params.special_per_year.items() if amount}
    if not amounts:
        return
    if params.method not in (LINEAR, DEGRESSIVE):
        raise DepreciationError(
            "Die Sonderabschreibung nach § 7g Abs. 5 EStG wird nur neben linearer oder "
            "degressiver AfA gerechnet."
        )
    window = special_window(params.acquisition_date)
    for year, amount in amounts.items():
        _require_cents(f"Sonderabschreibung {year}", amount)
        if year not in window:
            raise DepreciationError(
                f"Die Sonderabschreibung ist nur von {window[0]} bis {window[-1]} möglich "
                f"(§ 7g Abs. 5 EStG), nicht {year}."
            )
    limit = max_special_depreciation(
        params.acquisition_cost, params.acquisition_date, cost_reduction=params.cost_reduction
    )
    if sum(amounts.values()) > limit:
        raise DepreciationError(
            f"Die Sonderabschreibung darf zusammen höchstens {limit} betragen (§ 7g Abs. 5 EStG)."
        )


def _useful_life(params: TaxAssetParams) -> int:
    if not params.useful_life_months or params.useful_life_months <= 0:
        raise DepreciationError(
            "Nutzungsdauer (in Monaten) ist für dieses Verfahren erforderlich."
        )
    return params.useful_life_months


def _base_params(params: TaxAssetParams) -> AssetParams:
    """Dieselben Werte für ``depreciation``, mit gekürzten Anschaffungskosten."""
    return AssetParams(
        method=params.method,
        acquisition_cost=params.acquisition_cost - params.cost_reduction,
        in_service_date=params.acquisition_date,
        useful_life_months=params.useful_life_months,
        degressive_rate=params.degressive_rate,
        residual_value=params.residual_value,
        keep_memo_value=params.keep_memo_value,
        total_units=params.total_units,
        units_per_year=params.units_per_year,
    )


def _schedule_from_base_method(params: TaxAssetParams) -> list[TaxScheduleRow]:
    """GWG, Sammelposten und digitale Güter wie im gemeinsamen Rechenkern."""
    last_year = None
    if params.disposal_date is not None and params.method != SAMMELPOSTEN:
        last_year = params.disposal_date.year
    rows: list[TaxScheduleRow] = []
    for row in compute_schedule(_base_params(params)):
        if last_year is not None and row.year > last_year:
            break
        reduction = params.cost_reduction if not rows else ZERO
        rows.append(
            TaxScheduleRow(
                year=row.year,
                months=row.months,
                book_value_start=row.book_value_start + reduction,
                cost_reduction=reduction,
                depreciation=row.depreciation,
                special=ZERO,
                book_value_end=row.book_value_end,
                note=row.note,
            )
        )
    return rows


def _apply_value_change(
    params: TaxAssetParams, year: int, book_value: Decimal
) -> tuple[Decimal, dict[str, Decimal]]:
    """Buchwert nach den Wertänderungen des Jahres und deren Beträge für die Planzeile."""
    changed = book_value + params.value_changes.get(year, ZERO)
    if changed < ZERO:
        raise DepreciationError(
            f"Die Abwertung {year} darf höchstens den Buchwert von {book_value} betragen."
        )
    return changed, {
        "extraordinary": params.extraordinary_per_year.get(year, ZERO),
        "lower_value": params.lower_value_per_year.get(year, ZERO),
        "write_up": params.write_up_per_year.get(year, ZERO),
    }


def _schedule_by_units(params: TaxAssetParams) -> list[TaxScheduleRow]:
    """AfA nach Leistung; nach einer Wertänderung aus Restwert und restlicher Leistung."""
    total = params.total_units
    if not total or total <= ZERO:
        raise DepreciationError("Für die Leistungs-AfA ist die Gesamtleistung erforderlich.")
    floor = floor_value(_base_params(params))
    book_value = params.acquisition_cost - params.cost_reduction
    if book_value <= floor:
        raise DepreciationError("Restwert darf die Anschaffungskosten nicht erreichen.")

    used = {year: units for year, units in params.units_per_year.items() if units > ZERO}
    changes = params.value_changes
    last_year = params.disposal_date.year if params.disposal_date is not None else None
    per_unit = (book_value - floor) / total
    left = total
    rows: list[TaxScheduleRow] = []
    for year in sorted({*used, *changes}):
        if last_year is not None and year > last_year:
            break
        if book_value <= floor and year not in changes:
            continue
        units = used.get(year, ZERO)
        depreciation = min(_q(per_unit * units), max(book_value - floor, ZERO))
        reduction = params.cost_reduction if not rows else ZERO
        opening = book_value + reduction
        left -= units
        book_value, amounts = _apply_value_change(params, year, book_value - depreciation)
        if year in changes:
            per_unit = max(book_value - floor, ZERO) / left if left > ZERO else ZERO
        rows.append(
            TaxScheduleRow(
                year=year,
                months=0,
                book_value_start=opening,
                cost_reduction=reduction,
                depreciation=depreciation,
                special=ZERO,
                book_value_end=book_value,
                note=f"{units} Einheiten" if units else "",
                **amounts,
            )
        )
    _require_changes_used(changes, rows)
    return rows


def _schedule_with_special(params: TaxAssetParams) -> list[TaxScheduleRow]:
    """Lineare und degressive AfA, daneben Sonderabschreibung nach § 7g Abs. 5 EStG."""
    remaining_months = _useful_life(params)
    floor = floor_value(_base_params(params))
    cost = params.acquisition_cost - params.cost_reduction
    if cost <= floor:
        raise DepreciationError("Restwert darf die Anschaffungskosten nicht erreichen.")

    specials = {year: amount for year, amount in params.special_per_year.items() if amount}
    window_end = special_window(params.acquisition_date)[-1]
    rate = (params.degressive_rate or ZERO) / Decimal(100)
    degressive = params.method == DEGRESSIVE
    # Fester Monatsbetrag der linearen AfA. Nach einem Wechsel aus der degressiven AfA bleibt er
    # offen und wird je Jahr aus Restwert und Restnutzungsdauer gebildet (§ 7 Abs. 3 EStG).
    monthly = None if degressive else (cost - floor) / Decimal(remaining_months)
    # Sonderabschreibungen seit dem Wechsel: Sie mindern die lineare AfA erst nach Ablauf des
    # Begünstigungszeitraums.
    special_since_switch = ZERO
    # Alle Sonderabschreibungen im Begünstigungszeitraum; gebraucht, wenn die lineare AfA nach
    # einer Wertänderung neu aus dem Restwert gebildet wird.
    special_in_window = ZERO
    changes = params.value_changes
    last_change = max(changes, default=0)

    rows: list[TaxScheduleRow] = []
    book_value = cost
    special_taken = False
    year = params.acquisition_date.year
    first_month = params.acquisition_date.month
    while remaining_months > 0 and (book_value > floor or year <= last_change):
        last_month = 12
        if params.disposal_date is not None and params.disposal_date.year == year:
            last_month = params.disposal_date.month
        months = min(remaining_months, last_month - first_month + 1)

        note = ""
        if special_taken and year == window_end + 1:
            degressive = False
            monthly = max(book_value - floor, ZERO) / Decimal(remaining_months)
            special_since_switch = special_in_window = ZERO
        if special_taken and year > window_end:
            note = "Restwert und Restnutzungsdauer (§ 7a Abs. 9 EStG)"

        if monthly is not None:
            planned = _q(monthly * Decimal(months))
        else:
            linear = _q(
                max(book_value + special_since_switch - floor, ZERO)
                / Decimal(remaining_months)
                * Decimal(months)
            )
            planned = _q(book_value * rate * Decimal(months) / Decimal(12))
            if not degressive or linear >= planned:
                degressive = False
                planned = linear
                note = (
                    "linear (Übergang)"
                    if params.method == DEGRESSIVE
                    else "Rest neu verteilt"
                )
            else:
                note = "degressiv"

        remaining_months -= months
        # Nach einer Abwertung kann der Buchwert unter dem Restwert liegen.
        available = max(book_value - floor, ZERO)
        depreciation = available if remaining_months == 0 else min(planned, available)
        special = specials.pop(year, ZERO)
        if special > available - depreciation:
            raise DepreciationError(
                f"Für die Sonderabschreibung {year} bleiben nach der AfA nur "
                f"{available - depreciation} übrig."
            )
        if special:
            special_taken = True
            special_in_window += special
            if monthly is None and not degressive:
                special_since_switch += special

        reduction = params.cost_reduction if not rows else ZERO
        opening = book_value + reduction
        book_value, amounts = _apply_value_change(
            params, year, book_value - depreciation - special
        )
        if year in changes and monthly is not None:
            # Ab dem Folgejahr Restwert durch Restnutzungsdauer.
            monthly, special_since_switch = None, special_in_window
        rows.append(
            TaxScheduleRow(
                year=year,
                months=months,
                book_value_start=opening,
                cost_reduction=reduction,
                depreciation=depreciation,
                special=special,
                book_value_end=book_value,
                note=note,
                **amounts,
            )
        )
        if params.disposal_date is not None and params.disposal_date.year == year:
            break
        year += 1
        first_month = 1

    if specials:
        raise DepreciationError(
            f"Für die Sonderabschreibung {min(specials)} ist kein Buchwert mehr vorhanden."
        )
    _require_changes_used(changes, rows)
    return rows


def _require_changes_used(changes: dict[int, Decimal], rows: list[TaxScheduleRow]) -> None:
    if left := sorted(set(changes) - {row.year for row in rows}):
        raise DepreciationError(
            f"{left[0]}: Eine Wertänderung ist nicht mehr möglich, weil die Nutzungsdauer "
            "abgelaufen oder das Gut abgegangen ist."
        )
