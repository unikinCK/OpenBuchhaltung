"""Steuerlicher Rechenkern (ADR-016, PR 2). Alle Güter und Beträge sind erfunden."""

from __future__ import annotations

from dataclasses import replace
from datetime import date
from decimal import Decimal
from itertools import product

import pytest

from domain.services.depreciation import AssetParams, DepreciationError, compute_schedule
from domain.services.tax_depreciation import (
    TaxAssetParams,
    compute_tax_schedule,
    disposal_endangers_7g,
    max_cost_reduction,
    max_degressive_rate_for,
    max_special_depreciation,
    require_extraordinary_allowed,
    write_up_limits,
)

D = Decimal

# Güter des Beispiels in docs/tasks/phase-11-handels-und-steuerbilanz.md
TABLE = TaxAssetParams(
    method="degressive",
    acquisition_cost=D("6000.00"),
    acquisition_date=date(2026, 7, 15),
    useful_life_months=120,
    degressive_rate=D("30"),
    special_per_year={2026: D("2400.00")},
)
NOTEBOOK = TaxAssetParams(
    method="digital", acquisition_cost=D("2400.00"), acquisition_date=date(2026, 10, 5)
)
SCANNER = TaxAssetParams(
    method="digital", acquisition_cost=D("1500.00"), acquisition_date=date(2026, 11, 20)
)
GAUGE = TaxAssetParams(
    method="linear",
    acquisition_cost=D("10000.00"),
    acquisition_date=date(2027, 1, 4),
    useful_life_months=96,
    cost_reduction=D("2000.00"),
)


def _totals(params: TaxAssetParams) -> dict[int, Decimal]:
    return {row.year: row.total for row in compute_tax_schedule(params)}


def _commercial(cost: str, start: date, months: int) -> dict[int, Decimal]:
    rows = compute_schedule(
        AssetParams(
            method="linear",
            acquisition_cost=D(cost),
            in_service_date=start,
            useful_life_months=months,
        )
    )
    return {row.year: row.depreciation for row in rows}


# --- Beispiel aus dem Phasenplan -------------------------------------------------


def test_example_table_degressive_with_special_depreciation() -> None:
    rows = compute_tax_schedule(TABLE)
    assert [(row.year, row.depreciation, row.special) for row in rows] == [
        (2026, D("900.00"), D("2400.00")),
        (2027, D("810.00"), D("0.00")),
        (2028, D("567.00"), D("0.00")),
        (2029, D("396.90"), D("0.00")),
        (2030, D("277.83"), D("0.00")),
        (2031, D("117.87"), D("0.00")),
        (2032, D("117.87"), D("0.00")),
        (2033, D("117.87"), D("0.00")),
        (2034, D("117.87"), D("0.00")),
        (2035, D("117.87"), D("0.00")),
        (2036, D("58.92"), D("0.00")),
    ]
    assert rows[0].book_value_end == D("2700.00")
    assert rows[4].book_value_end == D("648.27")
    assert "§ 7a Abs. 9" in rows[5].note and "§ 7a" not in rows[4].note
    assert rows[-1].book_value_end == D("0.00")


def test_example_differences_reverse_to_zero() -> None:
    """Jahresunterschiede der Güter A, B, C und E laut Beispieltabelle, am Ende null."""
    notebook = _commercial("2400.00", date(2026, 10, 5), 36)
    # Verschrottung im Juni 2028: sechs Monate AfA und der Restbuchwert.
    notebook = {2026: notebook[2026], 2027: notebook[2027], 2028: D("1400.00")}
    commercial = [
        _commercial("6000.00", date(2026, 7, 15), 120),
        notebook,
        _commercial("1500.00", date(2026, 11, 20), 36),
        _commercial("10000.00", date(2027, 1, 4), 96),
    ]
    tax = [_totals(params) for params in (TABLE, NOTEBOOK, SCANNER, GAUGE)]
    differences = {
        year: sum((plan.get(year, D(0)) for plan in commercial), D(0))
        - sum((plan.get(year, D(0)) for plan in tax), D(0))
        for year in range(2026, 2037)
    }
    # Gut D (Rückstellung) ist kein Anlagegut: 2026 fehlen +3.000,00, 2027 −3.000,00.
    assert differences == {
        2026: D("-6616.67"),
        2027: D("-660.00"),
        2028: D("2183.00"),
        2029: D("869.77"),
        2030: D("572.17"),
        2031: D("732.13"),
        2032: D("732.13"),
        2033: D("732.13"),
        2034: D("732.13"),
        2035: D("482.13"),
        2036: D("241.08"),
    }
    assert sum(differences.values()) == 0


def test_example_cost_reduction_lowers_depreciation_base() -> None:
    rows = compute_tax_schedule(GAUGE)
    first = rows[0]
    assert first.book_value_start == D("10000.00")
    assert (first.cost_reduction, first.depreciation) == (D("2000.00"), D("1000.00"))
    assert first.total == D("3000.00")
    assert first.book_value_end == D("7000.00")
    assert all(row.cost_reduction == 0 for row in rows[1:])
    assert {row.depreciation for row in rows} == {D("1000.00")}
    assert len(rows) == 8


# --- Gleichheit mit dem gemeinsamen Rechenkern ------------------------------------


@pytest.mark.parametrize(
    ("method", "cost", "month", "life", "memo"),
    list(
        product(
            ("linear", "degressive"),
            ("999.99", "6000.00", "12345.67"),
            (7, 9, 12),
            (36, 60, 84, 156),
            (False, True),
        )
    ),
)
def test_without_tax_specials_plan_equals_common_plan(method, cost, month, life, memo) -> None:
    start = date(2026, month, 15)
    rate = max_degressive_rate_for(start, life) if method == "degressive" else None
    common = compute_schedule(
        AssetParams(
            method=method,
            acquisition_cost=D(cost),
            in_service_date=start,
            useful_life_months=life,
            degressive_rate=rate,
            keep_memo_value=memo,
        )
    )
    tax = compute_tax_schedule(
        TaxAssetParams(
            method=method,
            acquisition_cost=D(cost),
            acquisition_date=start,
            useful_life_months=life,
            degressive_rate=rate,
            keep_memo_value=memo,
        )
    )
    assert [(r.year, r.months, r.depreciation, r.book_value_end) for r in tax] == [
        (r.year, r.months, r.depreciation, r.book_value_end) for r in common
    ]


# --- Sonderabschreibung -----------------------------------------------------------


def test_special_depreciation_limit_uses_reduced_cost_and_acquisition_year() -> None:
    assert max_special_depreciation(D("6000.00"), date(2026, 7, 15)) == D("2400.00")
    reduced = max_special_depreciation(
        D("10000.00"), date(2027, 1, 4), cost_reduction=D("2000.00")
    )
    assert reduced == D("3200.00")
    assert max_special_depreciation(D("1000.00"), date(2023, 12, 31)) == D("200.00")
    assert max_special_depreciation(D("1000.00"), date(2024, 1, 1)) == D("400.00")
    # Nie über 40 % runden.
    assert max_special_depreciation(D("999.99"), date(2026, 1, 1)) == D("399.99")


def test_special_depreciation_over_limit_is_rejected() -> None:
    with pytest.raises(DepreciationError, match="höchstens 2400.00"):
        compute_tax_schedule(
            replace(TABLE, special_per_year={2026: D("2400.00"), 2027: D("0.01")})
        )


def test_special_depreciation_can_be_spread_over_five_years() -> None:
    spread = {year: D("480.00") for year in range(2026, 2031)}
    params = replace(
        TABLE, method="linear", degressive_rate=None, special_per_year=spread
    )
    rows = compute_tax_schedule(params)
    # Bis 2030 linear von den vollen Kosten, danach Restwert 900,00 auf 66 Monate.
    assert [row.depreciation for row in rows[:5]] == [D("300.00")] + [D("600.00")] * 4
    assert rows[4].book_value_end == D("900.00")
    assert rows[5].depreciation == D("163.64")
    assert sum(row.total for row in rows) == D("6000.00")
    assert rows[-1].book_value_end == 0


@pytest.mark.parametrize("year", [2025, 2031])
def test_special_depreciation_outside_window_is_rejected(year: int) -> None:
    with pytest.raises(DepreciationError, match="2026 bis 2030"):
        compute_tax_schedule(replace(TABLE, special_per_year={year: D("100.00")}))


def test_special_after_switch_to_linear_reduces_depreciation_only_after_window() -> None:
    params = TaxAssetParams(
        method="degressive",
        acquisition_cost=D("7200.00"),
        acquisition_date=date(2026, 1, 1),
        useful_life_months=72,
        degressive_rate=D("30"),
        special_per_year={2029: D("400.00")},
    )
    rows = {row.year: row for row in compute_tax_schedule(params)}
    # 2028: Restwert 3.528,00 auf 48 Monate ergibt 882,00 linear, degressiv wären es 1.058,40.
    assert rows[2028].note == "degressiv"
    # 2029: 2.469,60 auf 36 Monate = 823,20 linear, degressiv 740,88: Wechsel.
    assert (rows[2029].note, rows[2029].depreciation) == ("linear (Übergang)", D("823.20"))
    # Die Sonderabschreibung 2029 mindert die lineare AfA 2030 noch nicht.
    assert rows[2030].depreciation == D("823.20")
    # 2031 nur noch der Restwert.
    assert rows[2031].depreciation == D("423.20")
    assert rows[2031].book_value_end == 0


def test_special_without_remaining_book_value_is_rejected() -> None:
    params = TaxAssetParams(
        method="linear",
        acquisition_cost=D("3600.00"),
        acquisition_date=date(2026, 1, 1),
        useful_life_months=36,
        special_per_year={2028: D("100.00")},
    )
    with pytest.raises(DepreciationError, match="bleiben nach der AfA nur"):
        compute_tax_schedule(params)
    with pytest.raises(DepreciationError, match="kein Buchwert"):
        compute_tax_schedule(replace(params, special_per_year={2029: D("100.00")}))


@pytest.mark.parametrize("method", ["digital", "leistung", "gwg"])
def test_special_depreciation_needs_linear_or_degressive(method: str) -> None:
    with pytest.raises(DepreciationError, match="linearer oder degressiver"):
        compute_tax_schedule(
            TaxAssetParams(
                method=method,
                acquisition_cost=D("700.00"),
                acquisition_date=date(2026, 5, 1),
                special_per_year={2026: D("100.00")},
            )
        )


# --- Kürzung nach § 7g Abs. 2 -----------------------------------------------------


def test_cost_reduction_limit() -> None:
    assert max_cost_reduction(D("999.99")) == D("499.99")
    compute_tax_schedule(replace(GAUGE, cost_reduction=D("5000.00")))
    with pytest.raises(DepreciationError, match="höchstens 50 %"):
        compute_tax_schedule(replace(GAUGE, cost_reduction=D("5000.01")))


def test_cost_reduction_counts_for_low_value_threshold() -> None:
    params = TaxAssetParams(
        method="gwg", acquisition_cost=D("1600.00"), acquisition_date=date(2026, 5, 1)
    )
    with pytest.raises(DepreciationError, match="800.00"):
        compute_tax_schedule(params)
    (row,) = compute_tax_schedule(replace(params, cost_reduction=D("800.00")))
    assert (row.cost_reduction, row.depreciation) == (D("800.00"), D("800.00"))
    assert (row.book_value_start, row.book_value_end) == (D("1600.00"), D("0.00"))


@pytest.mark.parametrize(
    ("cost", "allowed"),
    [("250.00", False), ("250.01", True), ("1000.00", True), ("1000.01", False)],
)
def test_pool_thresholds(cost: str, allowed: bool) -> None:
    params = TaxAssetParams(
        method="sammelposten", acquisition_cost=D(cost), acquisition_date=date(2026, 5, 1)
    )
    if allowed:
        assert sum(_totals(params).values()) == D(cost)
    else:
        with pytest.raises(DepreciationError, match="Sammelposten"):
            compute_tax_schedule(params)


# --- Degressive AfA ---------------------------------------------------------------


@pytest.mark.parametrize(
    ("acquired", "limit"),
    [
        (date(2019, 12, 31), None),
        (date(2020, 1, 1), D("25")),
        (date(2022, 12, 31), D("25")),
        (date(2023, 1, 1), None),
        (date(2024, 3, 31), None),
        (date(2024, 4, 1), D("20")),
        (date(2024, 12, 31), D("20")),
        (date(2025, 6, 30), None),
        (date(2025, 7, 1), D("30")),
        (date(2027, 12, 31), D("30")),
        (date(2028, 1, 1), None),
    ],
)
def test_degressive_windows(acquired: date, limit: Decimal | None) -> None:
    assert max_degressive_rate_for(acquired, 120) == limit
    params = TaxAssetParams(
        method="degressive",
        acquisition_cost=D("1200.00"),
        acquisition_date=acquired,
        useful_life_months=120,
        degressive_rate=limit or D("10"),
    )
    if limit is None:
        with pytest.raises(DepreciationError, match="keine degressive AfA"):
            compute_tax_schedule(params)
    else:
        assert sum(_totals(params).values()) == D("1200.00")
        with pytest.raises(DepreciationError, match="höchstens"):
            compute_tax_schedule(replace(params, degressive_rate=limit + D("0.01")))


def test_degressive_rate_is_limited_to_three_times_linear() -> None:
    # 13 Jahre: linear 7,6923 %, dreifach 23,0769 %. Gespeichert werden vier Nachkommastellen.
    params = replace(
        TABLE, useful_life_months=156, degressive_rate=D("23.0769"), special_per_year={}
    )
    assert sum(_totals(params).values()) == D("6000.00")
    with pytest.raises(DepreciationError, match="23.0769 %"):
        compute_tax_schedule(replace(params, degressive_rate=D("23.0770")))


def test_no_extraordinary_depreciation_beside_degressive() -> None:
    require_extraordinary_allowed("linear")
    with pytest.raises(DepreciationError, match="§ 7 Abs. 2 Satz 4"):
        require_extraordinary_allowed("degressive")


# --- Abgang -----------------------------------------------------------------------


def test_disposal_stops_plan_with_remaining_book_value() -> None:
    rows = compute_tax_schedule(replace(TABLE, disposal_date=date(2028, 6, 10)))
    assert [row.year for row in rows] == [2026, 2027, 2028]
    # 1.890,00 × 30 % × 6/12
    assert (rows[-1].months, rows[-1].depreciation) == (6, D("283.50"))
    assert rows[-1].book_value_end == D("1606.50")


def test_disposal_in_acquisition_year_counts_both_months() -> None:
    (row,) = compute_tax_schedule(
        replace(TABLE, special_per_year={}, disposal_date=date(2026, 9, 1))
    )
    assert (row.months, row.depreciation) == (3, D("450.00"))


def test_disposal_of_fully_depreciated_and_pooled_assets() -> None:
    (row,) = compute_tax_schedule(replace(NOTEBOOK, disposal_date=date(2028, 6, 30)))
    assert row.book_value_end == 0
    pool = TaxAssetParams(
        method="sammelposten",
        acquisition_cost=D("500.00"),
        acquisition_date=date(2026, 5, 1),
        disposal_date=date(2027, 3, 1),
    )
    assert [row.depreciation for row in compute_tax_schedule(pool)] == [D("100.00")] * 5


def test_disposal_before_acquisition_is_rejected() -> None:
    with pytest.raises(DepreciationError, match="nicht vor der Anschaffung"):
        compute_tax_schedule(replace(TABLE, disposal_date=date(2026, 7, 14)))


@pytest.mark.parametrize(
    ("disposed", "endangered"),
    [(date(2026, 12, 1), True), (date(2027, 12, 31), True), (date(2028, 1, 1), False)],
)
def test_early_disposal_endangers_7g(disposed: date, endangered: bool) -> None:
    assert disposal_endangers_7g(replace(TABLE, disposal_date=disposed)) is endangered
    plain = replace(TABLE, special_per_year={}, disposal_date=disposed)
    assert disposal_endangers_7g(plain) is False


# --- Allgemein --------------------------------------------------------------------


@pytest.mark.parametrize("cost", ["777.77", "6000.00", "98765.43"])
@pytest.mark.parametrize("life", [36, 60, 61, 120, 156])
@pytest.mark.parametrize("method", ["linear", "degressive"])
@pytest.mark.parametrize("reduction", ["0", "50"])
def test_total_always_equals_acquisition_cost(cost, life, method, reduction) -> None:
    acquired = date(2026, 8, 3)
    reduced = max_cost_reduction(D(cost)) if reduction == "50" else D("0.00")
    special = max_special_depreciation(D(cost), acquired, cost_reduction=reduced)
    rate = max_degressive_rate_for(acquired, life) if method == "degressive" else None
    rows = compute_tax_schedule(
        TaxAssetParams(
            method=method,
            acquisition_cost=D(cost),
            acquisition_date=acquired,
            useful_life_months=life,
            degressive_rate=rate,
            cost_reduction=reduced,
            special_per_year={2026: special},
        )
    )
    assert sum(row.total for row in rows) == D(cost)
    assert rows[-1].book_value_end == 0
    previous = D(cost)
    for row in rows:
        assert row.book_value_start == previous
        assert row.book_value_start - row.total == row.book_value_end
        assert row.depreciation >= 0 and row.total == row.total.quantize(D("0.01"))
        previous = row.book_value_end


@pytest.mark.parametrize(
    ("changes", "message"),
    [
        ({"method": "manuell"}, "Unbekanntes"),
        ({"acquisition_cost": D("0.00")}, "größer 0"),
        ({"acquisition_cost": D("100.001")}, "zwei Nachkommastellen"),
        ({"cost_reduction": D("-1.00")}, "nicht negativ"),
        ({"special_per_year": {2026: D("-1.00")}}, "nicht negativ"),
        ({"useful_life_months": None}, "Nutzungsdauer"),
        ({"degressive_rate": None}, "Prozentsatz"),
        ({"residual_value": D("6000.00")}, "Restwert"),
    ],
)
def test_invalid_input_is_rejected(changes, message) -> None:
    with pytest.raises(DepreciationError, match=message):
        compute_tax_schedule(replace(TABLE, **changes))


# --- Abwertung und Zuschreibung (PR 5) --------------------------------------------

LINE = TaxAssetParams(
    method="linear",
    acquisition_cost=D("6000.00"),
    acquisition_date=date(2026, 1, 10),
    useful_life_months=60,
)


def _values(params: TaxAssetParams) -> dict[int, tuple[Decimal, Decimal]]:
    """Jahr → (AfA, Buchwert am Jahresende)."""
    return {
        row.year: (row.depreciation, row.book_value_end) for row in compute_tax_schedule(params)
    }


@pytest.mark.parametrize("kind", ["extraordinary", "lower_value"])
def test_write_down_spreads_the_rest_over_the_remaining_life(kind: str) -> None:
    params = replace(LINE, **{f"{kind}_per_year": {2027: D("1800.00")}})
    assert _values(params) == {
        2026: (D("1200.00"), D("4800.00")), 2027: (D("1200.00"), D("1800.00")),
        2028: (D("600.00"), D("1200.00")), 2029: (D("600.00"), D("600.00")),
        2030: (D("600.00"), D("0.00")),
    }
    row = compute_tax_schedule(params)[1]
    assert getattr(row, kind) == D("1800.00") and row.total == D("3000.00")


def test_write_up_reaches_at_most_the_value_without_the_write_down() -> None:
    params = replace(
        LINE, lower_value_per_year={2027: D("1800.00")}, write_up_per_year={2028: D("1200.00")}
    )
    assert write_up_limits(params)[2028] == D("2400.00")
    assert _values(params)[2028] == (D("600.00"), D("2400.00"))
    assert _values(params)[2030] == (D("1200.00"), D("0.00"))
    with pytest.raises(DepreciationError, match="höchstens 1200.00"):
        compute_tax_schedule(replace(params, write_up_per_year={2028: D("1200.01")}))
    with pytest.raises(DepreciationError, match="höchstens 0"):
        compute_tax_schedule(replace(LINE, write_up_per_year={2027: D("1.00")}))


def test_degressive_rate_applies_to_the_reduced_value() -> None:
    params = replace(TABLE, special_per_year={}, lower_value_per_year={2027: D("1000.00")})
    rows = {row.year: row for row in compute_tax_schedule(params)}
    assert rows[2027].book_value_end == D("2570.00")
    assert rows[2028].depreciation == D("771.00") and rows[2028].note == "degressiv"
    with pytest.raises(DepreciationError, match="§ 7 Abs. 2 Satz 4"):
        compute_tax_schedule(replace(TABLE, extraordinary_per_year={2027: D("1.00")}))


def test_write_down_with_units_of_production() -> None:
    params = TaxAssetParams(
        method="leistung", acquisition_cost=D("1000.00"), acquisition_date=date(2026, 1, 1),
        total_units=D("100"), units_per_year={2026: D("20"), 2027: D("40"), 2028: D("40")},
        lower_value_per_year={2026: D("400.00")},
    )
    assert _values(params) == {
        2026: (D("200.00"), D("400.00")), 2027: (D("200.00"), D("200.00")),
        2028: (D("200.00"), D("0.00")),
    }


@pytest.mark.parametrize("life", [48, 61, 120])
@pytest.mark.parametrize("method", ["linear", "degressive"])
@pytest.mark.parametrize("special", ["0", "500.00"])
@pytest.mark.parametrize("month", [1, 8, 12])
def test_total_stays_acquisition_cost_with_value_changes(life, method, special, month) -> None:
    acquired = date(2026, month, 3)
    params = TaxAssetParams(
        method=method, acquisition_cost=D("7777.77"), acquisition_date=acquired,
        useful_life_months=life,
        degressive_rate=max_degressive_rate_for(acquired, life) if method != "linear" else None,
        special_per_year={2027: D(special)},
        lower_value_per_year={2027: D("333.33")}, write_up_per_year={2028: D("77.77")},
    )
    rows = compute_tax_schedule(params)
    assert sum(row.total for row in rows) == D("7777.77") and rows[-1].book_value_end == 0
    assert all(row.depreciation >= 0 and row.book_value_end >= 0 for row in rows)
    limits = write_up_limits(params)
    assert rows[2].book_value_end <= limits[2028]


@pytest.mark.parametrize(
    ("base", "changes", "message"),
    [
        (LINE, {"lower_value_per_year": {2027: D("3600.01")}}, "höchstens den Buchwert"),
        (LINE, {"lower_value_per_year": {2025: D("1.00")}}, "vor der Anschaffung"),
        (LINE, {"lower_value_per_year": {2031: D("1.00")}}, "2031: Eine Wertänderung"),
        (LINE, {"lower_value_per_year": {2027: D("-1.00")}}, "nicht negativ"),
        (
            LINE,
            {"lower_value_per_year": {2027: D("9.00")}, "write_up_per_year": {2027: D("1.00")}},
            "im selben Jahr",
        ),
        (NOTEBOOK, {"lower_value_per_year": {2026: D("1.00")}}, "voll abgeschrieben"),
        (
            replace(NOTEBOOK, method="sammelposten", acquisition_cost=D("900.00")),
            {"lower_value_per_year": {2026: D("1.00")}},
            "Sammelposten",
        ),
    ],
)
def test_impossible_value_changes_are_rejected(base, changes, message) -> None:
    with pytest.raises(DepreciationError, match=message):
        compute_tax_schedule(replace(base, **changes))
