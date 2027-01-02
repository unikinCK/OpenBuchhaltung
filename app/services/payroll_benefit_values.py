"""Steuerlicher Wert laufender Sachbezüge in einem Lohnmonat.

Firmenwagen nach der pauschalen Methode (§ 8 Abs. 2 Satz 2 und 3, § 6 Abs. 1 Nr. 4 Satz 2 EStG,
R 8.1 Abs. 9 LStR, BMF-Schreiben vom 05.11.2021 und 03.03.2022): monatlich 1 % des
Bruttolistenpreises, dazu 0,03 % je Entfernungskilometer zur ersten Tätigkeitsstätte. Bei Elektro-
und begünstigten Hybridfahrzeugen zählt nur ein Viertel oder die Hälfte; erst wird geteilt, dann
auf volle 100 € abgerundet. Die Umsatzsteuer rechnet immer mit dem vollen Listenpreis
(Abschn. 15.23 Abs. 11 UStAE), deshalb hat jeder Wert einen eigenen Betrag dafür.

Nicht enthalten: Fahrtenbuch, Einzelbewertung mit 0,002 %, Familienheimfahrten, Zuzahlungen des
Arbeitnehmers, Begrenzung auf die Gesamtkosten und Pauschalversteuerung.
"""

from __future__ import annotations

from calendar import monthrange
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import date
from decimal import ROUND_HALF_UP, Decimal

from domain.formatting import format_amount
from domain.models import PayrollBenefit

COMPANY_CAR = "company_car"
GOODS = "goods"
OTHER = "other"
BENEFIT_KINDS = {
    COMPANY_CAR: "Firmenwagen",
    GOODS: "Sachbezug mit 50-€-Freigrenze",
    OTHER: "Sachbezug ohne Freigrenze",
}
DRIVE_TYPES = {
    "combustion": "Verbrenner oder nicht begünstigter Hybrid",
    "electric": "Elektro oder Brennstoffzelle (0 g CO₂/km)",
    "hybrid": "Plug-in-Hybrid, begünstigt (bis 50 g CO₂/km oder elektrische Mindestreichweite)",
}
# Freigrenze des § 8 Abs. 2 Satz 11 EStG je Kalendermonat, für alle Sachbezüge zusammen.
GOODS_EXEMPTION_LIMIT = Decimal("50.00")

_CENT = Decimal("0.01")
_PRIVATE_RATE = Decimal("0.01")
_COMMUTE_RATE = Decimal("0.0003")
_REDUCED_FROM = date(2019, 1, 1)
_REDUCED_UNTIL = date(2030, 12, 31)
# Höchster Listenpreis für den Ansatz mit einem Viertel. Bei Arbeitnehmern zählt nicht die
# Anschaffung, sondern die erste Überlassung zur privaten Nutzung (BMF 05.11.2021, Rn. 22).
_QUARTER_LIMITS = (
    (date(2025, 7, 1), Decimal("100000")),
    (date(2024, 1, 1), Decimal("70000")),
    (_REDUCED_FROM, Decimal("60000")),
)
_FRACTION_TEXT = {1: "", 2: "die Hälfte von ", 4: "ein Viertel von "}


class BenefitValueError(ValueError):
    """Der Sachbezug lässt sich mit den Angaben nicht bewerten."""


@dataclass(frozen=True, slots=True)
class BenefitValue:
    """Monatswert eines Sachbezugs und wie er zustande kommt."""

    value: Decimal
    # Bruttowert für die Umsatzsteuer, beim Elektrofahrzeug höher als ``value``.
    vat_gross: Decimal
    explanation: str


def list_price_divisor(
    *, drive_type: str, first_provided_on: date | None, list_price: Decimal
) -> int:
    """Durch wie viel der Listenpreis geteilt wird: 4, 2 oder 1."""
    if drive_type == "combustion":
        return 1
    if first_provided_on is None:
        raise BenefitValueError(
            "Für Elektro- und Hybridfahrzeuge ist der Tag der ersten Überlassung Pflicht."
        )
    if first_provided_on < _REDUCED_FROM:
        raise BenefitValueError(
            "Elektro- und Hybridfahrzeuge mit erster Überlassung vor 2019 werden nicht "
            "unterstützt."
        )
    if first_provided_on > _REDUCED_UNTIL:
        return 1
    if drive_type == "hybrid":
        return 2
    limit = next(limit for start, limit in _QUARTER_LIMITS if first_provided_on >= start)
    return 4 if list_price <= limit else 2


def company_car_value(
    *,
    list_price: Decimal,
    drive_type: str,
    first_provided_on: date | None,
    commute_km: int,
) -> BenefitValue:
    """Monatlicher Nutzungswert eines Firmenwagens nach der 1-%-Regelung."""
    divisor = list_price_divisor(
        drive_type=drive_type, first_provided_on=first_provided_on, list_price=list_price
    )
    base = _full_hundreds(list_price / divisor)
    explanation = (
        f"1 % von {format_amount(base, 0)} EUR ({_FRACTION_TEXT[divisor]}"
        f"{format_amount(list_price)} EUR Listenpreis) = "
        f"{format_amount(_money(base * _PRIVATE_RATE))} EUR"
    )
    if commute_km:
        explanation += (
            f", Weg zur Arbeit 0,03 % × {commute_km} km = "
            f"{format_amount(_money(base * _COMMUTE_RATE * commute_km))} EUR"
        )
    return BenefitValue(
        value=_monthly_use(base, commute_km),
        vat_gross=_monthly_use(_full_hundreds(list_price), commute_km),
        explanation=explanation,
    )


def benefit_value(benefit: PayrollBenefit) -> BenefitValue:
    """Monatswert eines Sachbezugs, noch ohne die Freigrenze."""
    if benefit.kind == COMPANY_CAR:
        return company_car_value(
            list_price=Decimal(benefit.list_price or 0),
            drive_type=benefit.drive_type or "combustion",
            first_provided_on=benefit.first_provided_on,
            commute_km=int(benefit.commute_km or 0),
        )
    value = _money(Decimal(benefit.monthly_value or 0))
    return BenefitValue(value=value, vat_gross=value, explanation="")


def active_benefits(benefits: Iterable[PayrollBenefit], period_label: str) -> list[PayrollBenefit]:
    """Sachbezüge, die im Lohnmonat ``JJJJ-MM`` zählen.

    Die Monatswerte gelten auch dann voll, wenn das Fahrzeug nur zeitweise zur Verfügung stand
    (R 8.1 Abs. 9 Nr. 1 Satz 4 LStR). Wechselt der Firmenwagen im Monat, zählt nur der
    überwiegend überlassene (BMF 03.03.2022, Rn. 15).
    """
    year, month = (int(part) for part in period_label.split("-", 1))
    first, last = date(year, month, 1), date(year, month, monthrange(year, month)[1])
    active = [
        benefit
        for benefit in benefits
        if benefit.valid_from <= last and (benefit.valid_to is None or benefit.valid_to >= first)
    ]
    cars = [benefit for benefit in active if benefit.kind == COMPANY_CAR]
    return [
        benefit
        for benefit in active
        if benefit.kind != COMPANY_CAR
        or not any(_outweighs(other, benefit, first, last) for other in cars)
    ]


def _outweighs(other: PayrollBenefit, car: PayrollBenefit, first: date, last: date) -> bool:
    """Löst ``other`` den Wagen im Monat ab oder umgekehrt, und wurde er länger überlassen?

    Gleichzeitig überlassene Wagen zählen alle; ein gemeinsamer Übergabetag ist noch ein Wechsel.
    Bei gleich vielen Tagen zählt der neue Wagen.
    """
    if other is car:
        return False
    if other.valid_from < (car.valid_to or date.max) and car.valid_from < (
        other.valid_to or date.max
    ):
        return False

    def weight(item: PayrollBenefit) -> tuple[int, date]:
        days = min(item.valid_to or last, last) - max(item.valid_from, first)
        return days.days, item.valid_from

    return weight(other) > weight(car)


def month_benefits(
    benefits: Iterable[PayrollBenefit], period_label: str
) -> list[dict[str, object]]:
    """Sachbezüge des Lohnmonats, wie die Lohnlaufzeile sie festhält (Werte, Konten)."""
    active = [(item, benefit_value(item)) for item in active_benefits(benefits, period_label)]
    goods_total = sum(
        (result.value for benefit, result in active if benefit.kind == GOODS), Decimal("0.00")
    )
    goods_exempt = goods_total <= GOODS_EXEMPTION_LIMIT
    return [
        {
            "id": benefit.id,
            "kind": benefit.kind,
            "description": benefit.description,
            "value": str(result.value),
            "tax_free": benefit.kind == GOODS and goods_exempt,
            "explanation": result.explanation,
            "vat_gross": str(result.vat_gross),
            "expense_account_id": benefit.expense_account_id,
            "offset_account_id": benefit.offset_account_id,
            "taxed_offset_account_id": benefit.taxed_offset_account_id,
            "tax_code_id": benefit.tax_code_id,
        }
        for benefit, result in active
    ]


def taxable_total(items: Iterable[dict[str, object]]) -> Decimal:
    return sum(
        (Decimal(str(item["value"])) for item in items if not item["tax_free"]), Decimal("0.00")
    )


def _monthly_use(base: Decimal, commute_km: int) -> Decimal:
    return _money(base * _PRIVATE_RATE + base * _COMMUTE_RATE * commute_km)


def _full_hundreds(value: Decimal) -> Decimal:
    return value // 100 * 100


def _money(value: Decimal) -> Decimal:
    return value.quantize(_CENT, rounding=ROUND_HALF_UP)
