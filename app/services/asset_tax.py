"""Steuerliche Werte je Anlagegut erfassen und den Satz im Steuerbuch bilden (ADR-016).

Die handelsrechtliche Seite (Anlagegut, gebuchte Abschreibungen, Hauptbuch) wird nur gelesen. Der
Unterschied entsteht je Wirtschaftsjahr aus beiden Buchwerten und steht als ein Satz je Gut im
Steuerbuch. Geänderte steuerliche Angaben bilden die schon gebuchten Jahre sofort neu; ändert sich
die handelsrechtliche Seite, sperrt die Prüfung in ``asset_tax_rules`` die Auswertungen, bis der
Satz neu berechnet ist. Abgang und Storno in der Anlagenbuchhaltung ziehen das Steuerbuch in
derselben Transaktion mit (``check_disposal``, ``settle_disposal``, ``release_tax_year``).

Festgeschriebene Jahre ändert nichts davon. In einem wieder geöffneten Jahr hebt ein Storno den
festgeschriebenen Satz auf, und daneben entsteht ein neuer.
"""

from __future__ import annotations

import re
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import date, datetime, timezone
from decimal import Decimal, InvalidOperation
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.services.account_chart_check import detect_company_chart
from app.services.accounts import create_account_with_audit
from app.services.asset_tax_rules import (
    METHOD_LABELS,
    MOVEMENT_LABELS,
    OTHER_KINDS,
    VALUE_CHANGE_LEGAL_BASIS,
    ZERO,
    AssetTaxIssues,
    TaxYear,
    acquisition_date_fits,
    asset_label,
    asset_tax_valuations,
    commercial_depreciation,
    disposal_gaps,
    disposal_warnings,
    expected_lines,
    movements_by_year,
    pool_conflict_message,
    pool_conflicts,
    seven_g_hold_until,
    tax_legal_basis,
    tax_plan,
    tax_years,
    valuation_issues,
    year_is_current,
    year_reason,
)
from app.services.audit_log import log_audit_event
from app.services.company_lock import lock_company_for_snapshot
from app.services.fixed_assets import commercial_floor, depreciation_schedule
from app.services.tax_ledger import (
    REASON_LIMIT,
    TEXT_LIMIT,
    TaxLedgerNotFound,
    _amount,
    _check_supported,
    _check_year,
    _company,
    _fiscal_year,
    _snapshot,
    _text,
    add_reversal,
    json_ready,
)
from app.services.tax_ledger_rules import ASSET_KIND, TaxLedgerError, span_for
from app.services.tax_ledger_seal import active_closing, closed_fiscal_years, in_effect
from domain.formatting import format_amount
from domain.models import (
    Account,
    AssetTaxMovement,
    AssetTaxValuation,
    AssetTaxValueChange,
    Company,
    DepreciationEntry,
    FiscalYear,
    FixedAsset,
    TaxAdjustment,
    TaxAdjustmentAsset,
    TaxAdjustmentLine,
)
from domain.services.depreciation import (
    DEGRESSIVE,
    GWG,
    LEISTUNG,
    LINEAR,
    MANUELL,
    SAMMELPOSTEN,
    SAMMELPOSTEN_LOWER,
    SAMMELPOSTEN_UPPER,
    DepreciationError,
)
from domain.services.tax_depreciation import TAX_METHODS, max_cost_reduction

VALUE_FIELDS = (
    "acquisition_date",
    "method",
    "useful_life_months",
    "degressive_rate",
    "total_units",
    "units_per_year",
    "special_per_year",
    "cost_reduction",
    "income_addition",
    "residual_value",
    "keep_memo_value",
    "independently_usable",
    "profit_limit_confirmed",
    "business_use_confirmed",
    "special_account_code",
    "reduction_account_code",
    "reason",
)
FLAGS = (
    "keep_memo_value",
    "independently_usable",
    "profit_limit_confirmed",
    "business_use_confirmed",
)
MAX_LIFE_MONTHS = 1200
_VALUES_CHANGED = "Die steuerlichen Werte des Anlageguts wurden geändert."


# --- Konten -------------------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class TaxAccount:
    """Konto je Kontenrahmen: (ohne Fahrzeuge, Fahrzeuge) oder eines für alle Güter."""

    label: str
    name: str
    codes: Mapping[str, tuple[str, ...]]
    # Woran der Name erkennen lässt, dass ein vorhandenes Konto dasselbe bedeutet.
    meaning: re.Pattern[str]
    account_type: str = "expense"

    def fits(self, account: Account) -> bool:
        kind = "income" if account.account_type == "revenue" else account.account_type
        return account.is_active and kind == self.account_type

    def means(self, account: Account) -> bool:
        return self.meaning.search(account.name) is not None


SEVEN_G_ACCOUNTS = {
    "special": TaxAccount(
        "Konto für die Sonderabschreibung",
        "Sonderabschreibungen nach § 7g Abs. 5 EStG",
        {"skr03": ("4851", "4852"), "skr04": ("6241", "6242")},
        re.compile(r"(?i)^(?=.*sonder-?\s?(abschr|afa)).*7\s?g"),
    ),
    "reduction": TaxAccount(
        "Konto für die Kürzung der Anschaffungskosten",
        "Kürzung der Anschaffungskosten nach § 7g Abs. 2 EStG",
        {"skr03": ("4853", "4854"), "skr04": ("6243", "6244")},
        re.compile(r"(?i)^(?=.*(kürzung|herabsetzung|minderung)).*7\s?g"),
    ),
}
TAX_ACCOUNTS = {
    **SEVEN_G_ACCOUNTS,
    "write_up": TaxAccount(
        "Konto für die Zuschreibung",
        "Erträge aus Zuschreibungen des Sachanlagevermögens",
        {"skr03": ("2710",), "skr04": ("4910",)},
        re.compile(r"(?i)^(?!.*(umlauf|finanz|immateri)).*zuschreib"),
        "income",
    ),
}
VEHICLE_DEPRECIATION_CODES = {"4832", "6222"}


def _find_account(session: Session, company_id: int, code: str) -> Account | None:
    return session.scalar(
        select(Account).where(Account.company_id == company_id, Account.code == code)
    )


def _account_proposal(
    session: Session, asset: FixedAsset, purpose: str
) -> tuple[Account | None, dict[str, str] | None]:
    """Vorhandenes Konto oder Vorschlag zum Anlegen; ohne klaren Kontenrahmen beides ``None``.

    Steht unter der üblichen Nummer ein Konto mit anderer Bedeutung, wird es nicht genommen: Dann
    muss der Benutzer eines nennen.
    """
    chart = detect_company_chart(session=session, company_id=asset.company_id)
    if chart is None:
        return None, None
    spec = TAX_ACCOUNTS[purpose]
    codes = spec.codes[chart]
    vehicle = asset.depreciation_account.code in VEHICLE_DEPRECIATION_CODES
    code = codes[vehicle] if len(codes) > 1 else codes[0]
    found = _find_account(session, asset.company_id, code)
    if found is None:
        suffix = (" (Fahrzeuge)" if vehicle else " (ohne Fahrzeuge)") if len(codes) > 1 else ""
        return None, {"code": code, "name": f"{spec.name}{suffix}"}
    if not spec.fits(found) or not spec.means(found):
        raise TaxLedgerError(
            f"{spec.label}: Unter der üblichen Nummer {code} steht hier „{found.name}“. Passt "
            "dieses Konto trotzdem, bitte die Nummer ausdrücklich angeben, sonst ein anderes."
        )
    return found, None


def _resolve_account(
    session: Session,
    company: Company,
    asset: FixedAsset,
    purpose: str,
    given_code: str | None,
    *,
    create: bool,
    changed_by: str,
    created: list[dict[str, str]],
) -> Account:
    spec = TAX_ACCOUNTS[purpose]
    kind = "Aufwandskonto" if spec.account_type == "expense" else "Ertragskonto"
    if given_code:
        account = _find_account(session, company.id, given_code)
        if account is None:
            raise TaxLedgerError(f"{spec.label}: Das Konto {given_code} gibt es nicht.")
        if not spec.fits(account):
            raise TaxLedgerError(
                f"{spec.label}: {account.code} {account.name} ist kein aktives {kind}."
            )
        return account
    account, proposal = _account_proposal(session, asset, purpose)
    if account is not None:
        return account
    if proposal is None:
        raise TaxLedgerError(
            f"{spec.label}: Es ließ sich nicht sicher bestimmen. Bitte die Kontonummer angeben."
        )
    if not create:
        raise TaxLedgerError(
            f"Es fehlt das Konto {proposal['code']} {proposal['name']}. Bitte bestätigen, dass "
            f"es angelegt wird (create_accounts), oder ein anderes {kind} angeben."
        )
    created.append(proposal)
    return create_account_with_audit(
        session=session,
        company=company,
        code=proposal["code"],
        name=proposal["name"],
        account_type=spec.account_type,
        changed_by=changed_by,
    )


# --- Angaben lesen und prüfen -------------------------------------------------------------------


def _date(value: object, label: str) -> date:
    if isinstance(value, date):
        return value
    try:
        return date.fromisoformat(str(value).strip())
    except ValueError as exc:
        raise TaxLedgerError(f"{label} ist kein gültiges Datum (JJJJ-MM-TT).") from exc


def _positive(value: object, label: str, places: str) -> Decimal | None:
    if value in (None, ""):
        return None
    try:
        number = Decimal(str(value).strip())
    except InvalidOperation as exc:
        raise TaxLedgerError(f"{label} ist keine gültige Zahl.") from exc
    if not number.is_finite() or not 0 < number < Decimal("1e12"):
        raise TaxLedgerError(f"{label} muss größer als 0 sein.")
    if number != number.quantize(Decimal(places)):
        raise TaxLedgerError(f"{label} hat zu viele Nachkommastellen.")
    return number


def _per_year(value: object, label: str) -> dict[str, str]:
    if value in (None, ""):
        return {}
    if not isinstance(value, Mapping):
        raise TaxLedgerError(f'{label}: Bitte je Jahr einen Betrag angeben, z. B. {{"2026": "…"}}.')
    result: dict[str, str] = {}
    for raw_year, raw_amount in value.items():
        text = str(raw_year).strip()
        if not (text.isascii() and text.isdigit() and len(text) == 4):
            raise TaxLedgerError(f"{label}: „{raw_year}“ ist kein Jahr.")
        amount = _amount(raw_amount, f"{label} {text}")
        if amount < 0:
            raise TaxLedgerError(f"{label} {text} darf nicht negativ sein.")
        if amount:
            result[text] = f"{amount:.2f}"
    return dict(sorted(result.items()))


def _life(value: object, label: str = "Die steuerliche Nutzungsdauer") -> int | None:
    if value in (None, ""):
        return None
    text = str(value).strip()
    if isinstance(value, bool) or not (text.isascii() and text.isdigit()):
        raise TaxLedgerError(f"{label} bitte in ganzen Monaten angeben.")
    if not 0 < int(text) <= MAX_LIFE_MONTHS:
        raise TaxLedgerError(
            f"{label} muss zwischen 1 und {MAX_LIFE_MONTHS} Monaten liegen."
        )
    return int(text)


def _default_acquisition_date(asset: FixedAsset) -> date | None:
    """Der Tag, wenn Anschaffung und Inbetriebnahme in denselben Monat fallen, sonst offen."""
    first, second = asset.acquisition_date, asset.in_service_date
    return first if (first.year, first.month) == (second.year, second.month) else None


def valuation_values(valuation: AssetTaxValuation) -> dict[str, Any]:
    """Angaben der Bewertung, wie sie auch eingegeben werden."""
    data = {
        key: getattr(valuation, key) for key in VALUE_FIELDS if not key.endswith("_account_code")
    }
    for purpose in SEVEN_G_ACCOUNTS:
        account = getattr(valuation, f"{purpose}_account")
        data[f"{purpose}_account_code"] = account.code if account else None
    return data


def default_values(asset: FixedAsset) -> dict[str, Any]:
    """Vorgaben für eine neue Bewertung. Verfahren und Nutzungsdauer gibt niemand vor."""
    return {
        **dict.fromkeys(VALUE_FIELDS),
        "acquisition_date": _default_acquisition_date(asset),
        "units_per_year": {},
        "special_per_year": {},
        "cost_reduction": ZERO,
        "residual_value": asset.residual_value,
        "keep_memo_value": asset.keep_memo_value,
        "independently_usable": True,
        "profit_limit_confirmed": False,
        "business_use_confirmed": False,
    }


def _parse(values: Mapping[str, object]) -> dict[str, Any]:
    method = str(values["method"] or "").strip()
    if method not in TAX_METHODS:
        raise TaxLedgerError(
            f"Das steuerliche Verfahren ist unbekannt. Möglich sind {', '.join(METHOD_LABELS)}."
        )
    for key in FLAGS:
        if not isinstance(values[key], bool):
            raise TaxLedgerError(f"{key} muss true oder false sein.")
    if values["acquisition_date"] in (None, ""):
        raise TaxLedgerError(
            "Anschaffung und Inbetriebnahme liegen in verschiedenen Monaten. Bitte den Tag der "
            "Anschaffung angeben, also der betriebsbereiten Lieferung (§ 9a EStDV)."
        )
    by_life, by_units = method in (LINEAR, DEGRESSIVE), method == LEISTUNG
    whole = method in (GWG, SAMMELPOSTEN)
    residual = ZERO if whole else _amount(values["residual_value"], "Der Restwert")
    addition = values["income_addition"]
    parsed = {
        "acquisition_date": _date(values["acquisition_date"], "Der Tag der Anschaffung"),
        "method": method,
        "useful_life_months": _life(values["useful_life_months"]) if by_life else None,
        "degressive_rate": (
            _positive(values["degressive_rate"], "Der degressive Satz", "0.0001")
            if method == DEGRESSIVE
            else None
        ),
        "total_units": (
            _positive(values["total_units"], "Die Gesamtleistung", "0.01") if by_units else None
        ),
        "units_per_year": _per_year(values["units_per_year"], "Leistung") if by_units else {},
        "special_per_year": _per_year(values["special_per_year"], "Sonderabschreibung"),
        "cost_reduction": _amount(values["cost_reduction"], "Die Kürzung nach § 7g Abs. 2 EStG"),
        "income_addition": (
            None if addition in (None, "") else _amount(addition, "Die Hinzurechnung")
        ),
        "residual_value": residual,
        "keep_memo_value": values["keep_memo_value"] and not whole,
        **{key: values[key] for key in FLAGS if key != "keep_memo_value"},
        "reason": _text(values["reason"], "Die Begründung", REASON_LIMIT),
    }
    if parsed["cost_reduction"] < 0 or residual < 0:
        raise TaxLedgerError("Kürzung und Restwert dürfen nicht negativ sein.")
    return parsed


def _check_seven_g(asset: FixedAsset, parsed: Mapping[str, Any]) -> None:
    """§ 7g EStG: Bestätigungen des Benutzers und Hinzurechnung zur Kürzung."""
    special, reduction = parsed["special_per_year"], parsed["cost_reduction"]
    if special and not parsed["profit_limit_confirmed"]:
        raise TaxLedgerError(
            "Die Sonderabschreibung setzt voraus, dass der Gewinn im Jahr vor der Anschaffung "
            "höchstens 200.000 € betrug (§ 7g Abs. 6 Nr. 1 EStG). Bitte bestätigen."
        )
    if (special or reduction) and not parsed["business_use_confirmed"]:
        raise TaxLedgerError(
            "§ 7g EStG setzt ein bewegliches Gut voraus, das bis zum Ende des Folgejahres fast "
            "ausschließlich betrieblich genutzt oder vermietet wird (§ 7g Abs. 1 und Abs. 6 "
            "Nr. 2 EStG). Bitte bestätigen."
        )
    addition = parsed["income_addition"]
    if not reduction:
        if addition:
            raise TaxLedgerError(
                "Die Hinzurechnung gehört in die Steuererklärung. Hier zählt sie nur zusammen "
                "mit einer Kürzung der Anschaffungskosten."
            )
        return
    if addition is None or addition < reduction:
        raise TaxLedgerError(
            "Die Kürzung darf höchstens so hoch sein wie die Hinzurechnung des "
            "Investitionsabzugsbetrags für dieses Gut (§ 7g Abs. 2 Satz 3 EStG). Bitte die "
            "Hinzurechnung angeben."
        )
    if addition > (limit := max_cost_reduction(asset.acquisition_cost)):
        raise TaxLedgerError(
            f"Die Hinzurechnung darf höchstens 50 % der Anschaffungskosten betragen, hier "
            f"{format_amount(limit)} € (§ 7g Abs. 2 Satz 1 EStG)."
        )


def _check_values(asset: FixedAsset, parsed: Mapping[str, Any]) -> None:
    day = parsed["acquisition_date"]
    if not acquisition_date_fits(asset, day):
        raise TaxLedgerError(
            "Der Tag der Anschaffung muss zwischen dem Anschaffungsdatum und der Inbetriebnahme "
            "am Anlagegut liegen."
        )
    if parsed["method"] in (GWG, SAMMELPOSTEN) and not parsed["independently_usable"]:
        raise TaxLedgerError(
            "Sofortabschreibung und Sammelposten gibt es nur für bewegliche, selbständig "
            "nutzbare Güter (§ 6 Abs. 2 und 2a EStG)."
        )
    if (
        parsed["method"] == LEISTUNG
        and parsed["cost_reduction"]
        and str(day.year) not in parsed["units_per_year"]
    ):
        raise TaxLedgerError(
            "Die Kürzung wirkt im Jahr der Anschaffung. Bitte dafür auch die Leistung angeben."
        )
    _check_seven_g(asset, parsed)


def check_manual_adjustments(session: Session, asset: FixedAsset) -> None:
    """Dasselbe Gut darf nicht zugleich von Hand und aus steuerlichen Werten erfasst sein."""
    linked = list(
        session.scalars(
            select(TaxAdjustmentAsset.adjustment_id)
            .join(TaxAdjustment, TaxAdjustment.id == TaxAdjustmentAsset.adjustment_id)
            .where(
                TaxAdjustmentAsset.fixed_asset_id == asset.id,
                TaxAdjustment.kind != ASSET_KIND,
                in_effect(),
            )
            .order_by(TaxAdjustmentAsset.adjustment_id)
        )
    )
    if linked:
        raise TaxLedgerError(
            f"Für dieses Gut gibt es schon von Hand erfasste Sätze im Steuerbuch "
            f"({_numbers(linked)}). Sonst würde der Unterschied doppelt zählen; bitte zuerst "
            "dort löschen oder, wenn sie festgeschrieben sind, stornieren."
        )
    unclear = list(
        session.scalars(
            select(TaxAdjustment.id)
            .join(TaxAdjustmentLine, TaxAdjustmentLine.adjustment_id == TaxAdjustment.id)
            .outerjoin(TaxAdjustmentAsset, TaxAdjustmentAsset.adjustment_id == TaxAdjustment.id)
            .where(
                TaxAdjustment.company_id == asset.company_id,
                TaxAdjustment.kind != ASSET_KIND,
                in_effect(),
                TaxAdjustmentAsset.adjustment_id.is_(None),
                TaxAdjustmentLine.account_id.in_(
                    (asset.asset_account_id, asset.depreciation_account_id)
                ),
            )
            .distinct()
            .order_by(TaxAdjustment.id)
        )
    )
    if unclear:
        raise TaxLedgerError(
            "Auf den Konten dieses Guts stehen von Hand erfasste Sätze im Steuerbuch, bei denen "
            f"nicht angegeben ist, welches Anlagegut sie betreffen ({_numbers(unclear)}). Bitte "
            "dort zuerst angeben, damit nichts doppelt zählt."
        )


def _numbers(ids: list[int]) -> str:
    return ", ".join(f"Satz {number}" for number in ids)


def _check_asset(asset: FixedAsset, valuation: AssetTaxValuation | None) -> None:
    """Nach dem Abgang lassen sich vorhandene Werte noch ändern, etwa wegen § 7g Abs. 4 EStG."""
    if asset.status == "disposed" and valuation is None:
        raise TaxLedgerError("Das Anlagegut ist bereits abgegangen.")
    if asset.status == "cancelled":
        raise TaxLedgerError("Das Anlagegut ist storniert.")


def _check_closed_years(session: Session, valuation: AssetTaxValuation) -> None:
    """Neue Angaben dürfen kein festgeschriebenes Jahr ändern, wohl aber die Jahre danach."""
    closed = closed_fiscal_years(session, valuation.company_id)
    if not closed:
        return
    booked = movements_by_year(valuation)
    commercial = _booked_commercial(session, valuation.fixed_asset)
    until = closed[-1].start_date.year
    try:
        years = {item.year: item for item in tax_years(valuation, commercial, until)}
    except DepreciationError as exc:
        raise TaxLedgerError(str(exc)) from exc
    for fiscal_year in closed:
        movements = booked.get(fiscal_year.start_date.year)
        year = years.get(fiscal_year.start_date.year)
        if movements:
            unchanged = year is not None and year_is_current(valuation, year, movements)
        else:
            # Ohne Unterschied galt der handelsrechtliche Wert schon steuerlich.
            unchanged = year is None or not expected_lines(valuation, year)
        if not unchanged:
            raise _closed_year_error(valuation.fixed_asset, fiscal_year)


def _book_uniform_closed_years(
    session: Session, valuation: AssetTaxValuation, changed_by: str
) -> None:
    """Trägt festgeschriebene Jahre nach, in denen beide Bilanzen gleich sind; ohne Satz."""
    closed = closed_fiscal_years(session, valuation.company_id)
    if not closed:
        return
    booked = movements_by_year(valuation)
    commercial = _booked_commercial(session, valuation.fixed_asset)
    records = {item.start_date.year: item for item in closed}
    for year in tax_years(valuation, commercial, max(records)):
        if year.year in records and year.year not in booked and year.is_due:
            _sync_year(session, valuation, year, records[year.year], changed_by)


def check_master_data(session: Session, asset: FixedAsset) -> None:
    """Geänderte Stammdaten dürfen festgeschriebene Jahre nicht nachträglich unpassend machen."""
    valuation = _valuation(session, asset)
    if valuation is None:
        return
    closed = closed_fiscal_years(session, asset.company_id)
    if any(item.start_date.year in movements_by_year(valuation) for item in closed) and not (
        acquisition_date_fits(asset, valuation.acquisition_date)
    ):
        raise _closed_year_error(asset, closed[-1])
    _check_closed_years(session, valuation)


def _closed_year_error(asset: FixedAsset, fiscal_year: FiscalYear) -> TaxLedgerError:
    return TaxLedgerError(
        f"{asset_label(asset)}: Das würde das festgeschriebene Steuerbuch {fiscal_year.label} "
        "ändern. Das geht nur nach dem Wiederöffnen, also vor der verbindlichen Abgabe der "
        "Steuermeldungen."
    )


def _check_year_changeable(
    session: Session, valuation: AssetTaxValuation, fiscal_year: FiscalYear
) -> None:
    if active_closing(session, fiscal_year.id) is not None:
        raise _closed_year_error(valuation.fixed_asset, fiscal_year)


def check_first_year(session: Session, company: Company, day: date) -> None:
    """Ob das Steuerbuch im Jahr der Anschaffung schon galt; es darf festgeschrieben sein."""
    fiscal_year = _year_record(session, company.id, day.year)
    if fiscal_year is None:
        raise TaxLedgerError(f"Für {day.year} gibt es noch kein Wirtschaftsjahr.")
    if span_for(session, company.id, day, day) is None:
        raise TaxLedgerError(
            f"Angeschafft {day.year}, das Steuerbuch ist für dieses Jahr nicht eingeschaltet. "
            "Eigene steuerliche Werte gibt es für Güter, die ab dem ersten Jahr des Steuerbuchs "
            "angeschafft wurden; für ältere gilt der vorhandene Buchwert in beiden Bilanzen."
        )
    _check_supported(company, fiscal_year)


def _year_record(session: Session, company_id: int, year: int) -> FiscalYear | None:
    return session.scalar(
        select(FiscalYear).where(
            FiscalYear.company_id == company_id,
            FiscalYear.end_date == date(year, 12, 31),
        )
    )


# --- Lesen --------------------------------------------------------------------------------------


def _commercial_plan(asset: FixedAsset) -> dict[int, Decimal]:
    if asset.status == "disposed":
        return {}
    try:
        return {row.year: row.depreciation for row in depreciation_schedule(asset)}
    except DepreciationError:
        return {}


def _booked_commercial(session: Session, asset: FixedAsset) -> dict[int, Decimal]:
    return dict(commercial_depreciation(session, [asset.id]).get(asset.id, {}))


def _schedule(
    session: Session, asset: FixedAsset, valuation: AssetTaxValuation
) -> list[dict[str, object]]:
    """Beide Pläne nebeneinander: gebuchte handelsrechtliche Beträge, für den Rest der Plan."""
    booked = _booked_commercial(session, asset)
    planned = {
        year: amount for year, amount in _commercial_plan(asset).items() if year not in booked
    }
    tax_until = max((row.year for row in tax_plan(valuation)), default=0)
    done = movements_by_year(valuation)
    until = max(tax_until, *booked, *planned, *done, valuation.acquisition_date.year)
    actual = {year.year: year for year in tax_years(valuation, booked, until)}
    result = []
    for year in tax_years(valuation, {**planned, **booked}, until):
        movements = done.get(year.year)
        result.append(
            {
                "year": year.year,
                "commercial_depreciation": year.commercial,
                "commercial_is_booked": year.year in booked,
                "commercial_book_value": year.commercial_end,
                "planned": year.planned,
                "special": year.special,
                "cost_reduction": year.cost_reduction,
                "extraordinary": year.extraordinary,
                "lower_value": year.lower_value,
                "write_up": year.write_up,
                "disposal": year.disposal,
                "disposal_reversal": year.disposal_reversal,
                "other": year.other,
                "other_label": ", ".join(
                    MOVEMENT_LABELS[kind] for kind in year.movements() if kind in OTHER_KINDS
                ),
                "tax_depreciation": year.tax,
                "tax_book_value": year.tax_end,
                "result_effect": year.result_effect,
                "difference": year.tax_end - year.commercial_end,
                "note": year.note,
                "is_booked": bool(movements),
                "is_current": bool(movements)
                and year_is_current(valuation, actual[year.year], movements),
                "tax_adjustment_id": movements[0].tax_adjustment_id if movements else None,
            }
        )
    return result


def _issues(session: Session, valuation: AssetTaxValuation) -> AssetTaxIssues:
    """Befunde bis zum letzten Jahr, für das es ein Wirtschaftsjahr gibt."""
    booked = _booked_commercial(session, valuation.fixed_asset)
    last = max([*booked, *movements_by_year(valuation)], default=None)
    record = _year_record(session, valuation.company_id, last) if last else None
    if record is None:
        return AssetTaxIssues()
    return valuation_issues(valuation, booked, record)


def tax_valuation_detail(
    session: Session, asset: FixedAsset, valuation: AssetTaxValuation | None = None
) -> dict[str, Any]:
    """Steuerliche Werte eines Guts samt Plan; ohne Bewertung die Vorgaben für eine neue."""
    if valuation is None:
        valuation = _valuation(session, asset)
    detail: dict[str, Any] = {
        "asset_id": asset.id,
        "company_id": asset.company_id,
        "asset_number": asset.asset_number,
        "name": asset.name,
        "status": asset.status,
        "acquisition_cost": asset.acquisition_cost,
        "asset_notes": asset.notes,
        "commercial": {
            "method": asset.method,
            "useful_life_months": asset.useful_life_months,
            "degressive_rate": asset.degressive_rate,
        },
        "valuation": None,
        "defaults": default_values(asset),
        "legal_basis": None,
        "schedule": [],
        "value_changes": [],
        "seven_g_hold_until": None,
        "disposal": None,
        "accounts_to_create": [],
        "problems": [],
    }
    if valuation is None:
        return detail
    detail["valuation"] = valuation_values(valuation)
    detail["legal_basis"] = tax_legal_basis(valuation)
    detail["value_changes"] = [_change_snapshot(item) for item in _changes(valuation)]
    detail["seven_g_hold_until"] = seven_g_hold_until(valuation)
    detail["disposal"] = _disposal(valuation)
    issues = _issues(session, valuation)
    detail["problems"] = issues.blocking
    try:
        detail["schedule"] = _schedule(session, asset, valuation)
    except DepreciationError as exc:
        if not issues.blocking:
            detail["problems"] = [str(exc)]
    return detail


def _changes(valuation: AssetTaxValuation) -> list[AssetTaxValueChange]:
    return sorted(valuation.value_changes, key=lambda item: (item.fiscal_year.start_date, item.id))


def _change_snapshot(item: AssetTaxValueChange) -> dict[str, Any]:
    return {
        "year": item.fiscal_year.start_date.year,
        "fiscal_year_id": item.fiscal_year_id,
        "kind": item.kind,
        "label": MOVEMENT_LABELS[item.kind],
        "legal_basis": VALUE_CHANGE_LEGAL_BASIS[item.kind],
        "amount": item.amount,
        "reason": item.reason,
        "account_code": item.account.code if item.account else None,
    }


def _disposal(valuation: AssetTaxValuation) -> dict[str, Any] | None:
    """Beide Restbuchwerte beim Abgang samt Hinweisen auf steuerliche Folgen."""
    asset = valuation.fixed_asset
    if asset.status != "disposed" or asset.disposal_date is None:
        return None
    booked = movements_by_year(valuation).get(asset.disposal_date.year, [])
    return {
        "disposal_date": asset.disposal_date,
        "commercial_residual_value": sum(
            (item.amount for item in asset.depreciation_entries if item.kind == "abgang"), ZERO
        ),
        # Der Sammelposten hat keinen Restbuchwert je Gut; er läuft unverändert weiter.
        "tax_residual_value": (
            None
            if valuation.method == SAMMELPOSTEN
            else sum((item.amount for item in booked if item.kind == "disposal"), ZERO)
        ),
        "warnings": disposal_warnings(valuation),
    }


def disposal_summary(session: Session, asset: FixedAsset) -> dict[str, Any] | None:
    valuation = _valuation(session, asset)
    return _disposal(valuation) if valuation else None


def _valuation(session: Session, asset: FixedAsset) -> AssetTaxValuation | None:
    found = asset_tax_valuations(session, asset.company_id, asset_id=asset.id)
    return found[0] if found else None


def _locked_asset(session: Session, company_id: int, asset_id: int) -> FixedAsset:
    """Das Gut nach der Sperre der Gesellschaft frisch gelesen."""
    lock_company_for_snapshot(session, company_id)
    asset = session.get(FixedAsset, asset_id, populate_existing=True)
    if asset is None or asset.company_id != company_id:
        raise TaxLedgerNotFound("Anlagegut nicht gefunden.")
    return asset


# --- Schreiben ----------------------------------------------------------------------------------


def _audit(
    session: Session,
    valuation: AssetTaxValuation,
    action: str,
    changed_by: str,
    payload: Mapping[str, Any],
) -> None:
    log_audit_event(
        session=session,
        tenant_id=valuation.tenant_id,
        company_id=valuation.company_id,
        entity_type="asset_tax_valuation",
        entity_id=str(valuation.id),
        action=action,
        changed_by=changed_by,
        payload=json_ready(
            {
                "fixed_asset_id": valuation.fixed_asset_id,
                "asset_number": valuation.fixed_asset.asset_number,
                **payload,
            }
        ),
    )


def _year_snapshot(movements: list[AssetTaxMovement]) -> dict[str, Any] | None:
    if not movements:
        return None
    adjustment = movements[0].adjustment
    return {
        "movements": {item.kind: item.amount for item in movements},
        "tax_adjustment": _snapshot(adjustment) if adjustment else None,
    }


def _sync_year(
    session: Session,
    valuation: AssetTaxValuation,
    year: TaxYear,
    fiscal_year: FiscalYear,
    changed_by: str,
) -> bool:
    """Bildet Bewegungen und Satz eines Jahres neu; ``False``, wenn schon alles stimmt."""
    movements = movements_by_year(valuation).get(year.year, [])
    adjustment = movements[0].adjustment if movements else None
    current = bool(movements) and year_is_current(valuation, year, movements)
    if active_closing(session, fiscal_year.id) is not None:
        if current or (not movements and not year.is_due):
            return False  # Bezeichnung und Begründung bleiben, wie sie festgeschrieben sind.
        if movements or expected_lines(valuation, year):
            raise _closed_year_error(valuation.fixed_asset, fiscal_year)
    sealed = adjustment is not None and adjustment.content_hash is not None
    if sealed and current:
        return False
    texts = {
        "description": asset_label(valuation.fixed_asset)[:TEXT_LIMIT],
        "legal_basis": tax_legal_basis(valuation, year)[:TEXT_LIMIT],
        "reason": year_reason(valuation, year)[:REASON_LIMIT],
    }
    same_texts = adjustment is None or all(
        getattr(adjustment, key) == value for key, value in texts.items()
    )
    if current and same_texts:
        return False

    before = _year_snapshot(movements)
    now = datetime.now(timezone.utc)
    lines = expected_lines(valuation, year)
    if sealed:
        # Der festgeschriebene Satz bleibt stehen, ein Storno hebt ihn auf.
        add_reversal(session, adjustment, changed_by, _VALUES_CHANGED)
        adjustment = None
    if lines:
        if adjustment is None:
            adjustment = TaxAdjustment(
                tenant_id=valuation.tenant_id,
                company_id=valuation.company_id,
                fiscal_year=fiscal_year,
                kind=ASSET_KIND,
                created_at=now,
                created_by=changed_by,
            )
            session.add(adjustment)
        elif adjustment.lines:
            # Erst löschen, sonst verletzen die neuen Zeilen kurz die eindeutige Zeilennummer.
            adjustment.lines = []
            session.flush()
        for key, value in texts.items():
            setattr(adjustment, key, value)
        adjustment.updated_at, adjustment.updated_by = now, changed_by
        adjustment.lines = [
            TaxAdjustmentLine(
                line_number=number,
                account=session.get(Account, account_id),
                debit_amount=max(amount, ZERO),
                credit_amount=max(-amount, ZERO),
            )
            for number, (account_id, amount) in enumerate(lines.items(), start=1)
        ]
        session.flush()

    wanted = year.movements()
    for item in movements:
        if item.kind not in wanted:
            valuation.movements.remove(item)
    for kind, amount in wanted.items():
        item = next((item for item in movements if item.kind == kind), None)
        if item is None:
            item = AssetTaxMovement(
                tenant_id=valuation.tenant_id,
                company_id=valuation.company_id,
                fiscal_year=fiscal_year,
                kind=kind,
                created_at=now,
                created_by=changed_by,
            )
            valuation.movements.append(item)
        item.amount = amount
        item.adjustment = adjustment if lines else None
    session.flush()
    if adjustment is not None and not lines:
        session.delete(adjustment)
        session.flush()
    _audit(
        session,
        valuation,
        "depreciation_renewed" if before else "depreciation_posted",
        changed_by,
        {
            "fiscal_year": year.year,
            "before": before,
            "after": _year_snapshot(movements_by_year(valuation)[year.year]),
        },
    )
    return True


def _drop_year(
    session: Session, valuation: AssetTaxValuation, year: int, changed_by: str
) -> None:
    movements = movements_by_year(valuation).get(year, [])
    if not movements:
        return
    _check_year_changeable(session, valuation, movements[0].fiscal_year)
    adjustment = movements[0].adjustment
    for item in movements:
        valuation.movements.remove(item)
    session.flush()
    if adjustment is None:
        return
    if adjustment.content_hash is not None:
        add_reversal(session, adjustment, changed_by, _VALUES_CHANGED)
        return
    session.delete(adjustment)
    session.flush()


def _renew_booked_years(
    session: Session, valuation: AssetTaxValuation, changed_by: str
) -> list[int]:
    """Gleicht alle schon gebuchten Jahre an die heutigen Werte an."""
    booked = movements_by_year(valuation)
    if not booked:
        return []
    commercial = _booked_commercial(session, valuation.fixed_asset)
    changed = []
    first = valuation.acquisition_date.year
    for year in sorted(booked):
        if year < first:
            # Der Tag der Anschaffung liegt jetzt in einem späteren Jahr.
            before = _year_snapshot(booked[year])
            _drop_year(session, valuation, year, changed_by)
            _audit(
                session,
                valuation,
                "depreciation_removed",
                changed_by,
                {"fiscal_year": year, "before": before, "after": None},
            )
            changed.append(year)
    for item in tax_years(valuation, commercial, max(booked)):
        if item.year in booked and _sync_year(
            session, valuation, item, booked[item.year][0].fiscal_year, changed_by
        ):
            changed.append(item.year)
    return changed


def set_tax_valuation(
    *,
    session: Session,
    company_id: int,
    asset_id: int,
    values: Mapping[str, object],
    changed_by: str,
    create_accounts: bool = False,
    preview: bool = False,
) -> dict[str, Any]:
    """Erfasst oder ändert die steuerlichen Werte; nicht genannte Angaben bleiben, wie sie sind.

    Mit ``preview`` wird alles gerechnet und nichts gespeichert.
    """
    if unknown := sorted(set(values) - set(VALUE_FIELDS)):
        raise TaxLedgerError(f"Unbekannte Angaben: {', '.join(unknown)}.")
    asset = _locked_asset(session, company_id, asset_id)
    company = _company(session, company_id)
    valuation, created, changed = store_valuation(
        session, company, asset, values, changed_by, create_accounts=create_accounts or preview
    )
    renewed = _renew_booked_years(session, valuation, changed_by)
    session.flush()
    detail = {
        **tax_valuation_detail(session, asset, valuation),
        "accounts_to_create": created if preview else [],
        "accounts_created": [] if preview else created,
        "changed": changed or bool(renewed),
        "renewed_years": renewed,
        "preview": preview,
    }
    if preview:
        session.rollback()
    else:
        session.commit()
    return detail


def store_valuation(
    session: Session,
    company: Company,
    asset: FixedAsset,
    values: Mapping[str, object],
    changed_by: str,
    *,
    create_accounts: bool,
) -> tuple[AssetTaxValuation, list[dict[str, str]], bool]:
    """Prüft und speichert die Angaben ohne Commit; liefert auch angelegte Konten und ob sich
    etwas geändert hat."""
    valuation = _valuation(session, asset)
    _check_asset(asset, valuation)
    before = valuation_values(valuation) if valuation else None
    base = valuation_values(valuation) if valuation else default_values(asset)
    merged = {**base, **values}
    parsed = _parse(merged)
    _check_values(asset, parsed)
    check_first_year(session, company, parsed["acquisition_date"])
    check_manual_adjustments(session, asset)

    created: list[dict[str, str]] = []
    needed = {"special": bool(parsed["special_per_year"]), "reduction": parsed["cost_reduction"]}
    accounts = {
        purpose: _resolve_account(
            session,
            company,
            asset,
            purpose,
            str(merged[f"{purpose}_account_code"] or "").strip() or None,
            create=create_accounts,
            changed_by=changed_by,
            created=created,
        )
        if needed[purpose]
        else None
        for purpose in SEVEN_G_ACCOUNTS
    }

    now = datetime.now(timezone.utc)
    is_new = valuation is None
    if valuation is None:
        valuation = AssetTaxValuation(
            tenant_id=company.tenant_id,
            company_id=company.id,
            fixed_asset=asset,
            created_at=now,
            created_by=changed_by,
            updated_at=now,
            updated_by=changed_by,
        )
    for key, value in parsed.items():
        setattr(valuation, key, value)
    valuation.special_account = accounts["special"]
    valuation.reduction_account = accounts["reduction"]
    try:
        tax_plan(valuation)
    except DepreciationError as exc:
        raise TaxLedgerError(str(exc)) from exc
    session.add(valuation)
    session.flush()
    _check_closed_years(session, valuation)
    after = valuation_values(valuation)
    changed = before != after
    if changed:
        valuation.updated_at, valuation.updated_by = now, changed_by
        _audit(
            session,
            valuation,
            "created" if is_new else "updated",
            changed_by,
            {"before": before, "after": after},
        )
    _book_uniform_closed_years(session, valuation, changed_by)
    return valuation, created, changed


def delete_tax_valuation(
    *,
    session: Session,
    company_id: int,
    asset_id: int,
    changed_by: str,
    reason: object = None,
) -> list[int]:
    """Entfernt die steuerlichen Werte samt gebildeten Sätzen; der Inhalt bleibt im Audit-Log.

    Danach gilt der handelsrechtliche Wert auch steuerlich. Zurück kommen die betroffenen Jahre.
    """
    asset = _locked_asset(session, company_id, asset_id)
    valuation = _valuation(session, asset)
    if valuation is None:
        raise TaxLedgerNotFound("Zu diesem Anlagegut gibt es keine eigenen steuerlichen Werte.")
    note = reason.strip()[:REASON_LIMIT] if isinstance(reason, str) else ""
    removed = _remove_valuation(session, valuation, changed_by, note)
    session.commit()
    return removed


def _remove_valuation(
    session: Session, valuation: AssetTaxValuation, changed_by: str, note: str
) -> list[int]:
    booked = movements_by_year(valuation)
    for movements in booked.values():
        _check_year_changeable(session, valuation, movements[0].fiscal_year)
    _audit(
        session,
        valuation,
        "deleted",
        changed_by,
        {
            "before": {
                **valuation_values(valuation),
                "value_changes": [_change_snapshot(item) for item in _changes(valuation)],
                "years": {year: _year_snapshot(items) for year, items in sorted(booked.items())},
            },
            "after": None,
            "reason": note or None,
        },
    )
    for year in booked:
        _drop_year(session, valuation, year, changed_by)
    session.delete(valuation)
    session.flush()
    return sorted(booked)


# --- Abwertung und Zuschreibung -----------------------------------------------------------------


def set_tax_value_change(
    *,
    session: Session,
    company_id: int,
    asset_id: int,
    fiscal_year_id: int,
    kind: str,
    amount: object,
    changed_by: str,
    reason: object = None,
    permanent_confirmed: bool = False,
    account_code: str | None = None,
    create_accounts: bool = False,
    preview: bool = False,
) -> dict[str, Any]:
    """Erfasst eine steuerliche Abwertung oder Zuschreibung eines Jahres; Betrag 0 entfernt sie.

    Sie gilt nur für die Steuerbilanz. Schon gebuchte Jahre werden sofort neu berechnet.
    """
    if kind not in VALUE_CHANGE_LEGAL_BASIS:
        raise TaxLedgerError(
            f"Unbekannte Art. Möglich sind {', '.join(VALUE_CHANGE_LEGAL_BASIS)}."
        )
    asset = _locked_asset(session, company_id, asset_id)
    company = _company(session, company_id)
    valuation = _valuation(session, asset)
    if valuation is None:
        raise TaxLedgerError(
            "Eine rein steuerliche Wertänderung setzt eigene steuerliche Werte voraus. Bitte "
            "diese zuerst erfassen."
        )
    fiscal_year = _fiscal_year(session, company, fiscal_year_id)
    _check_year(session, company, fiscal_year, ASSET_KIND)
    year = fiscal_year.start_date.year
    value = ZERO if amount in (None, "") else _amount(amount, "Der Betrag")
    if value < 0:
        raise TaxLedgerError("Der Betrag darf nicht negativ sein.")
    existing = next(
        (
            item
            for item in valuation.value_changes
            if item.kind == kind and item.fiscal_year_id == fiscal_year.id
        ),
        None,
    )
    if not value and existing is None:
        raise TaxLedgerNotFound(f"Für {year} ist keine solche Wertänderung erfasst.")
    before = _change_snapshot(existing) if existing else None
    created: list[dict[str, str]] = []
    if value:
        _check_value_change(valuation, kind, year, permanent_confirmed)
        text = _text(
            reason if reason is not None else (existing.reason if existing else None),
            "Die Begründung",
            REASON_LIMIT,
        )
        account = None
        if kind == "write_up":
            known = existing.account.code if existing and existing.account else None
            account = _resolve_account(
                session,
                company,
                asset,
                "write_up",
                (account_code or "").strip() or known,
                create=create_accounts or preview,
                changed_by=changed_by,
                created=created,
            )
        now = datetime.now(timezone.utc)
        if existing is None:
            existing = AssetTaxValueChange(
                tenant_id=company.tenant_id,
                company_id=company.id,
                fiscal_year=fiscal_year,
                kind=kind,
                created_at=now,
                created_by=changed_by,
            )
            valuation.value_changes.append(existing)
        existing.amount, existing.reason, existing.account = value, text, account
        after = _change_snapshot(existing) | {"fiscal_year_id": fiscal_year.id}
        if before != after:
            existing.updated_at, existing.updated_by = now, changed_by
    else:
        valuation.value_changes.remove(existing)
        after = None
    changed = before != after
    try:
        tax_years(valuation, _booked_commercial(session, asset), year)
    except DepreciationError as exc:
        raise TaxLedgerError(str(exc)) from exc
    session.flush()
    if changed:
        _audit(
            session,
            valuation,
            "value_changed",
            changed_by,
            {"fiscal_year": year, "before": before, "after": after},
        )
    renewed = _renew_booked_years(session, valuation, changed_by)
    session.flush()
    detail = {
        **tax_valuation_detail(session, asset, valuation),
        "accounts_to_create": created if preview else [],
        "accounts_created": [] if preview else created,
        "changed": changed or bool(renewed),
        "renewed_years": renewed,
        "preview": preview,
    }
    if preview:
        session.rollback()
    else:
        session.commit()
    return detail


def _check_value_change(
    valuation: AssetTaxValuation, kind: str, year: int, permanent_confirmed: bool
) -> None:
    asset = valuation.fixed_asset
    absent = any(left.year < year < back.year for left, back in disposal_gaps(valuation))
    if absent or (asset.disposal_date is not None and year > asset.disposal_date.year):
        raise TaxLedgerError(f"{year} war das Anlagegut schon abgegangen.")
    if kind == "lower_value" and permanent_confirmed is not True:
        raise TaxLedgerError(
            "Der niedrigere Teilwert setzt eine voraussichtlich dauernde Wertminderung voraus "
            "(§ 6 Abs. 1 Nr. 1 Satz 2 EStG). Bei abnutzbaren Gütern heißt das: Der Wert liegt "
            "mindestens für die halbe Restnutzungsdauer unter dem planmäßigen Buchwert (BFH "
            "14.03.2006, I R 22/05). Bitte bestätigen."
        )


# --- Abgang und Storno in der Anlagenbuchhaltung ------------------------------------------------


def remove_for_cancellation(session: Session, asset: FixedAsset, changed_by: str) -> None:
    """Ein storniertes Gut gehörte nie ins Anlagevermögen, auch nicht in der Steuerbilanz."""
    if valuation := _valuation(session, asset):
        _remove_valuation(session, valuation, changed_by, "Anlagegut storniert")


def check_disposal(session: Session, asset: FixedAsset, disposal_date: date) -> None:
    """Ob der Abgang in beiden Bilanzen auf vollständigen Vorjahren aufsetzt."""
    valuation = _valuation(session, asset)
    company = _company(session, asset.company_id)
    if valuation is None:
        if asset.method == SAMMELPOSTEN and span_for(
            session, company.id, asset.acquisition_date, asset.acquisition_date
        ):
            raise TaxLedgerError(
                f"{asset_label(asset)}: Steuerlich mindert der Abgang den Sammelposten nicht "
                "(§ 6 Abs. 2a Satz 3 EStG), in der Handelsbilanz schon. Bitte zuerst unter "
                "Anlagen → Steuerrecht das steuerliche Verfahren Sammelposten erfassen."
            )
        return
    label, year = asset_label(asset), disposal_date.year
    fiscal_year = _year_record(session, company.id, year)
    if fiscal_year is None:
        raise TaxLedgerError(f"Für {year} gibt es noch kein Wirtschaftsjahr.")
    if fiscal_year.is_closed:
        raise TaxLedgerError(f"Das Wirtschaftsjahr {fiscal_year.label} ist abgeschlossen.")
    _check_year(session, company, fiscal_year, ASSET_KIND)
    if disposal_date < valuation.acquisition_date:
        raise TaxLedgerError(
            f"{label}: Der Abgang liegt vor dem steuerlichen Tag der Anschaffung "
            f"({valuation.acquisition_date:%d.%m.%Y})."
        )
    if any(disposal_date < back for _, back in disposal_gaps(valuation)):
        raise TaxLedgerError(f"{label}: Der Abgang liegt vor dem Storno des früheren Abgangs.")
    commercial = _booked_commercial(session, asset)
    if later := [key for key, amount in commercial.items() if key > year and amount]:
        raise TaxLedgerError(
            f"{label}: Für {max(later)} ist schon eine Abschreibung gebucht. Bitte zuerst diese "
            "stornieren oder ein späteres Abgangsdatum wählen."
        )
    if year > asset.in_service_date.year:
        _check_commercial_first(session, asset, year - 1)
    booked = movements_by_year(valuation)
    try:
        years = tax_years(valuation, commercial, year)
    except DepreciationError as exc:
        raise TaxLedgerError(f"{label}: {exc}") from exc
    _check_earlier_years(asset, years, booked)


def settle_disposal(session: Session, asset: FixedAsset, changed_by: str) -> None:
    """Bucht nach dem Abgang im Hauptbuch den steuerlichen Restbuchwert aus."""
    valuation = _valuation(session, asset)
    if valuation is None:
        return
    session.flush()
    session.expire(asset, ["depreciation_entries"])
    year = asset.disposal_date.year
    try:
        target = tax_years(valuation, _booked_commercial(session, asset), year)[-1]
    except DepreciationError as exc:
        raise TaxLedgerError(f"{asset_label(asset)}: {exc}") from exc
    record = _year_record(session, asset.company_id, year)
    _sync_year(session, valuation, target, record, changed_by)
    _renew_booked_years(session, valuation, changed_by)


def release_tax_year(session: Session, asset: FixedAsset, day: date, changed_by: str) -> bool:
    """Nimmt nach einem Storno den Satz des Jahres zurück, in dem der Storno wirkt.

    Frühere Jahre bleiben stehen, auch im Hauptbuch. Das Jahr ist danach neu zu buchen.
    """
    valuation = _valuation(session, asset)
    movements = movements_by_year(valuation).get(day.year) if valuation else None
    if not movements:
        return False
    before = _year_snapshot(movements)
    _drop_year(session, valuation, day.year, changed_by)
    _audit(
        session,
        valuation,
        "depreciation_removed",
        changed_by,
        {
            "fiscal_year": day.year,
            "before": before,
            "after": None,
            "reason": "Storno in der Anlagenbuchhaltung",
        },
    )
    return True


# --- Jahr buchen --------------------------------------------------------------------------------


def _check_commercial_first(session: Session, asset: FixedAsset, year: int) -> None:
    """Die handelsrechtliche Abschreibung kommt zuerst, sonst wäre der Unterschied vorläufig.

    Das gilt auch für Vorjahre, etwa nach einem Storno, der erst später wirkt.
    """
    if asset.method in (LEISTUNG, MANUELL):
        return  # Ohne festen Plan ist nicht erkennbar, ob noch etwas fehlt.
    booked = set(
        session.scalars(
            select(DepreciationEntry.fiscal_year).where(
                DepreciationEntry.fixed_asset_id == asset.id,
                DepreciationEntry.kind == "planmaessig",
            )
        )
    )
    missing = [
        key
        for key, amount in sorted(_commercial_plan(asset).items())
        if amount and key <= year and key not in booked
    ]
    value = asset.acquisition_cost - sum(_booked_commercial(session, asset).values(), ZERO)
    if missing and value > commercial_floor(asset):
        raise TaxLedgerError(
            f"{asset_label(asset)}: Bitte zuerst die handelsrechtliche Abschreibung {missing[0]} "
            "buchen. Ist das Jahr abgeschlossen, geben Sie ein Buchungsdatum im offenen Jahr an."
        )


def _check_earlier_years(
    asset: FixedAsset, years: list[TaxYear], booked: Mapping[int, object]
) -> None:
    for earlier in years[:-1]:
        if earlier.is_due and earlier.year not in booked:
            raise TaxLedgerError(
                f"{asset_label(asset)}: Bitte zuerst die steuerliche Abschreibung "
                f"{earlier.year} buchen."
            )


def _check_pool(session: Session, valuation: AssetTaxValuation, year: int) -> None:
    if valuation.acquisition_date.year != year or not valuation.independently_usable:
        return
    cost = valuation.fixed_asset.acquisition_cost - valuation.cost_reduction
    if not SAMMELPOSTEN_LOWER < cost <= SAMMELPOSTEN_UPPER:
        return
    if others := pool_conflicts(session, valuation.company_id, year):
        raise TaxLedgerError(pool_conflict_message(year, others))


def post_valuation_year(
    session: Session, valuation: AssetTaxValuation, fiscal_year: FiscalYear, changed_by: str
) -> dict[str, Any] | None:
    """Bucht das Jahr eines Guts ohne Commit; ``None``, wenn nichts zu buchen ist."""
    year = fiscal_year.start_date.year
    asset = valuation.fixed_asset
    _check_asset(asset, valuation)
    commercial = _booked_commercial(session, asset)
    try:
        years = tax_years(valuation, commercial, year)
    except DepreciationError as exc:
        raise TaxLedgerError(f"{asset_label(asset)}: {exc}") from exc
    booked = movements_by_year(valuation)
    _check_earlier_years(asset, years, booked)
    target = years[-1]
    _check_commercial_first(session, asset, year)
    changed: list[int] = []
    if target.is_due or year in booked:
        _check_pool(session, valuation, year)
        if _sync_year(session, valuation, target, fiscal_year, changed_by):
            changed.append(year)
    changed += _renew_booked_years(session, valuation, changed_by)
    if not changed and year not in booked:
        return None
    return {
        "asset_id": asset.id,
        "asset_number": asset.asset_number,
        "name": asset.name,
        "changed_years": sorted(changed),
        "movements": target.movements(),
        "commercial_depreciation": target.commercial,
        "result_effect": target.result_effect,
        "commercial_book_value": target.commercial_end,
        "tax_book_value": target.tax_end,
    }


def post_tax_depreciation(
    *,
    session: Session,
    company_id: int,
    fiscal_year_id: int,
    changed_by: str,
    asset_id: int | None = None,
) -> dict[str, Any]:
    """Bucht die steuerlichen Bewegungen eines Jahres und bildet die Sätze im Steuerbuch.

    Ohne ``asset_id`` für alle Güter mit eigenen steuerlichen Werten. Schon gebuchte Jahre werden
    dabei an die heutigen Werte angeglichen. Das Hauptbuch bleibt unverändert.
    """
    lock_company_for_snapshot(session, company_id)
    company = _company(session, company_id)
    fiscal_year = _fiscal_year(session, company, fiscal_year_id)
    _check_year(session, company, fiscal_year, ASSET_KIND)
    year = fiscal_year.start_date.year
    if asset_id is not None:
        asset = session.get(FixedAsset, asset_id)
        if asset is None or asset.company_id != company.id:
            raise TaxLedgerNotFound("Anlagegut nicht gefunden.")
        if _valuation(session, asset) is None:
            raise TaxLedgerError(
                f"{asset_label(asset)} hat keine eigenen steuerlichen Werte. Es gilt der "
                "handelsrechtliche Wert."
            )
    results = []
    for valuation in asset_tax_valuations(session, company.id, asset_id=asset_id, until=year):
        if item := post_valuation_year(session, valuation, fiscal_year, changed_by):
            results.append(item)
    if asset_id is not None and not results:
        raise TaxLedgerError(f"Für {fiscal_year.label} ist bei diesem Anlagegut nichts zu buchen.")
    session.commit()
    return {
        "company_id": company.id,
        "fiscal_year_id": fiscal_year.id,
        "period_label": fiscal_year.label,
        "assets": results,
        "changed": any(item["changed_years"] for item in results),
    }
