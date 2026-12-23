"""Gewerbesteuererklärung einer Kapitalgesellschaft: Angaben, Probeberechnung, Festhalten.

Die Angaben entsprechen den Zeilen des Vordrucks GewSt 1 A. ELSTER erhält sie in voller Höhe;
Freibetrag, Verlustabzug und Messbetrag ermittelt das Finanzamt. Die Probeberechnung hier rechnet
dasselbe nach, damit der Benutzer das Ergebnis vor dem Senden kennt:

* § 8 Nr. 1 GewStG: ein Viertel der Finanzierungsanteile, soweit die Summe 200.000 € übersteigt.
* § 9 Nr. 5 GewStG: Spenden bis 20 % des Gewinns oder 4 ‰ der Umsätze und Löhne.
* § 10a GewStG: Verlustvortrag bis 1 Mio. € voll, darüber zu 60 %. Ein negativer Gewerbeertrag
  erhöht den Vortrag.
* § 11 GewStG: Abrundung auf volle 100 €, Messzahl 3,5 %, kein Freibetrag für Kapitalgesellschaften.

Was hier nicht abgebildet ist (``SPECIAL_CASES``), wird abgelehnt statt unvollständig gemeldet.
"""

from __future__ import annotations

import re
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import date
from decimal import Decimal

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.services.income_taxes import (
    DECLARATION_TYPE_DECLARATION,
    TAX_TYPE_TRADE_TAX,
    IncomeTaxConflict,
    IncomeTaxError,
    IncomeTaxPeriod,
    compute_income_tax_return,
    filed_income_tax_return,
    income_tax_versions,
    lock_company_for_snapshot,
    resolve_income_tax_period,
    store_income_tax_return,
    trade_tax_from_income,
)
from app.services.tax_profit import (
    ZERO,
    Donation,
    TaxProfit,
    donation_limit,
    euro_amount,
    euro_ceil,
    euro_floor,
    parse_donations,
)
from domain.models import Company, FiscalYear, IncomeTaxReturn

# Vordruck, dessen Angaben ein Stand enthält; Schätzungen ohne diese Angaben sind nicht sendbar.
TRADE_TAX_FORM = "GewSt1A"
# Ab 2022 führt der Vordruck den vortragsfähigen Verlust des Vorjahres.
TRADE_TAX_MIN_YEAR = 2022
# Ab 2025 wird die gebuchte Grundsteuer gekürzt, vorher 1,2 % des Einheitswerts (§ 9 Nr. 1).
PROPERTY_TAX_FROM_YEAR = 2025

FINANCING_ALLOWANCE = Decimal("200000.00")
LOSS_BASE_AMOUNT = Decimal("1000000.00")
LOSS_SHARE_ABOVE = Decimal("0.60")
MIN_MULTIPLIER = Decimal("200")
MAX_MULTIPLIER = Decimal("9999")
MAX_PURPOSE_LENGTH = 25

LEGAL_FORMS = {
    "gmbh": "GmbH",
    "ug": "UG (haftungsbeschränkt)",
    "ag": "AG",
    "se": "SE",
}

USE_MEIN_ELSTER = "Bitte geben Sie diese Gewerbesteuererklärung in Mein ELSTER ab."

# Fälle, die weitere Zeilen, Anlagen oder eine Zerlegungserklärung brauchen.
SPECIAL_CASES = {
    "multiple_municipalities": (
        "Betriebsstätten in mehreren Gemeinden oder im Ausland, eine Betriebsstätte über mehrere "
        "Gemeinden oder ein Umzug in eine andere Gemeinde (Zerlegung)"
    ),
    "tax_group": "Organschaft (Organträger oder Organgesellschaft)",
    "partnership_share": "Beteiligung an einer Personengesellschaft",
    "participation_income": (
        "Dividenden, Gewinne oder Verluste aus Anteilen an Kapitalgesellschaften"
    ),
    "foreign_income": "Ausländische Einkünfte oder ausländische Steuern",
    "extended_property_reduction": "Erweiterte Kürzung für Grundstücksunternehmen",
    "restricted_loss": (
        "Gewerbeverlust nach einem Anteilseignerwechsel (§§ 8c, 8d KStG) oder einer Umwandlung"
    ),
    "restructuring": "Umwandlung, Einbringung, Sanierungsertrag oder Liquidation",
    "tax_exempt": "Vollständige oder teilweise Befreiung von der Gewerbesteuer",
    "other": "Andere Angaben, die hier nicht vorkommen",
}

# (Schlüssel, Bezeichnung, Anteil an der Summe nach § 8 Nr. 1 GewStG)
FINANCING_ITEMS = (
    ("interest", "Entgelte für Schulden (Zinsen)", Decimal("1")),
    ("annuities", "Renten und dauernde Lasten", Decimal("1")),
    ("silent_partner_shares", "Gewinnanteile stiller Gesellschafter", Decimal("1")),
    ("movable_rents", "Mieten, Pachten, Leasing für bewegliche Wirtschaftsgüter", Decimal("0.20")),
    (
        "electric_vehicle_rents",
        "Mieten und Leasing für Elektro- und Hybridfahrzeuge und Fahrräder (§ 8 Nr. 1 "
        "Buchst. d Satz 2)",
        Decimal("0.10"),
    ),
    ("immovable_rents", "Mieten und Pachten für unbewegliche Wirtschaftsgüter", Decimal("0.50")),
    ("licence_fees", "Aufwendungen für Rechte und Lizenzen", Decimal("0.25")),
)


@dataclass(frozen=True, slots=True)
class TradeTaxInputs:
    """Bestätigte Angaben für den Vordruck GewSt 1 A."""

    legal_form: str
    business_purpose: str
    municipality_postal_code: str
    municipality_city: str
    municipality_multiplier: Decimal
    profit: TaxProfit
    financing: dict[str, Decimal]
    licence_fees_50a: Decimal = ZERO
    property_tax: Decimal = ZERO
    donations: tuple[Donation, ...] = ()
    revenue_and_wages: Decimal = ZERO
    loss_carryforward: Decimal = ZERO
    donation_carryforward: Decimal = ZERO
    prepayments: Decimal = ZERO

    @property
    def donations_total(self) -> Decimal:
        return sum((item.amount for item in self.donations), ZERO)

    @property
    def profit_before_donations(self) -> Decimal:
        """Zeile „Gewinn aus Gewerbebetrieb“, noch mit Cent."""
        return self.profit.before_donations(self.donations_total)

    @classmethod
    def parse(cls, values: Mapping[str, object], *, year: int) -> TradeTaxInputs:
        if year < TRADE_TAX_MIN_YEAR:
            raise IncomeTaxError(
                f"Die Gewerbesteuererklärung gibt es hier ab {TRADE_TAX_MIN_YEAR}. "
                f"{USE_MEIN_ELSTER}"
            )
        _check_special_cases(values)
        legal_form = str(values.get("legal_form") or "").strip().lower()
        if legal_form not in LEGAL_FORMS:
            raise IncomeTaxError(
                "Rechtsform: Möglich sind GmbH, UG (haftungsbeschränkt), AG und SE (gmbh, ug, ag, "
                f"se). Bei anderen Rechtsformen: {USE_MEIN_ELSTER}"
            )
        purpose = " ".join(str(values.get("business_purpose") or "").split())
        if not purpose or len(purpose) > MAX_PURPOSE_LENGTH:
            raise IncomeTaxError(
                "Gegenstand des Unternehmens: Bitte in höchstens "
                f"{MAX_PURPOSE_LENGTH} Zeichen angeben."
            )
        postal_code = str(values.get("municipality_postal_code") or "").strip()
        city = " ".join(str(values.get("municipality_city") or "").split())
        if not re.fullmatch(r"[0-9]{5}", postal_code) or not city:
            raise IncomeTaxError(
                "Betriebsstätte: Bitte Postleitzahl (fünf Ziffern) und Ort angeben."
            )
        multiplier = euro_amount(
            values, "municipality_multiplier", "Hebesatz der Gemeinde", required=True
        )
        if not MIN_MULTIPLIER <= multiplier <= MAX_MULTIPLIER:
            raise IncomeTaxError(
                "Hebesatz der Gemeinde: Bitte in Prozent angeben, mindestens 200 (§ 16 GewStG)."
            )
        financing = {key: euro_amount(values, key, label) for key, label, _ in FINANCING_ITEMS}
        licence_fees_50a = euro_amount(
            values, "licence_fees_50a", "Darin Vergütungen mit Steuerabzug nach § 50a EStG"
        )
        if licence_fees_50a > financing["licence_fees"]:
            raise IncomeTaxError(
                "Die Vergütungen mit Steuerabzug nach § 50a EStG dürfen nicht über den "
                "Aufwendungen für Rechte und Lizenzen liegen."
            )
        property_tax = euro_amount(
            values, "property_tax", "Als Betriebsausgabe erfasste Grundsteuer"
        )
        if property_tax and year < PROPERTY_TAX_FROM_YEAR:
            raise IncomeTaxError(
                f"Eigenen Grundbesitz kürzt der Vordruck bis {PROPERTY_TAX_FROM_YEAR - 1} nach dem "
                f"Einheitswert; das bildet OpenBuchhaltung nicht ab. {USE_MEIN_ELSTER}"
            )
        return cls(
            legal_form=legal_form,
            business_purpose=purpose,
            municipality_postal_code=postal_code,
            municipality_city=city,
            municipality_multiplier=multiplier,
            profit=TaxProfit.parse(values),
            financing=financing,
            licence_fees_50a=licence_fees_50a,
            property_tax=property_tax,
            donations=parse_donations(values.get("donations")),
            revenue_and_wages=euro_amount(
                values, "revenue_and_wages", "Umsätze, Löhne und Gehälter"
            ),
            loss_carryforward=euro_amount(
                values, "loss_carryforward", "Festgestellter Gewerbeverlust des Vorjahres"
            ),
            donation_carryforward=euro_amount(
                values, "donation_carryforward", "Festgestellter Spendenvortrag des Vorjahres"
            ),
            prepayments=euro_amount(values, "prepayments", "Vorauszahlungen"),
        )

    def as_json(self) -> dict[str, object]:
        return {
            "legal_form": self.legal_form,
            "business_purpose": self.business_purpose,
            "municipality_postal_code": self.municipality_postal_code,
            "municipality_city": self.municipality_city,
            "municipality_multiplier": str(self.municipality_multiplier),
            **self.profit.as_json(),
            **{key: str(amount) for key, amount in self.financing.items()},
            "licence_fees_50a": str(self.licence_fees_50a),
            "property_tax": str(self.property_tax),
            "donations": [item.as_json() for item in self.donations],
            "revenue_and_wages": str(self.revenue_and_wages),
            "loss_carryforward": str(self.loss_carryforward),
            "donation_carryforward": str(self.donation_carryforward),
            "prepayments": str(self.prepayments),
            "special_cases": [],
        }


def _check_special_cases(values: Mapping[str, object]) -> None:
    cases = values.get("special_cases")
    if not isinstance(cases, list):
        raise IncomeTaxError(
            "special_cases: Bitte angeben, welche Sonderfälle zutreffen; eine leere Liste, wenn "
            "keiner zutrifft."
        )
    unknown = [str(case) for case in cases if str(case) not in SPECIAL_CASES]
    if unknown:
        raise IncomeTaxError(
            f"special_cases: Unbekannt ist {', '.join(unknown)}. Möglich sind "
            f"{', '.join(SPECIAL_CASES)}."
        )
    if cases:
        names = "; ".join(SPECIAL_CASES[str(case)] for case in cases)
        raise IncomeTaxError(f"Nicht abgebildet: {names}. {USE_MEIN_ELSTER}")


@dataclass(frozen=True, slots=True)
class TradeTaxResult:
    """Probeberechnung vom Gewinn bis zum neuen Verlustvortrag (volle Euro)."""

    profit: Decimal
    financing_total: Decimal
    financing_addition: Decimal
    property_tax_reduction: Decimal
    donation_reduction: Decimal
    donations_carried_forward: Decimal
    income_before_loss: Decimal
    loss_used: Decimal
    loss_carried_forward: Decimal

    @property
    def taxable_income(self) -> Decimal:
        return max(self.income_before_loss, ZERO) - self.loss_used


def calculate_trade_tax(inputs: TradeTaxInputs) -> TradeTaxResult:
    profit = euro_floor(inputs.profit_before_donations)
    financing_total = sum(
        (euro_floor(inputs.financing[key]) * share for key, _, share in FINANCING_ITEMS), ZERO
    )
    addition = euro_floor(max(financing_total - FINANCING_ALLOWANCE, ZERO) / 4)
    property_tax = euro_ceil(inputs.property_tax)
    donations = euro_ceil(inputs.donations_total) + euro_floor(inputs.donation_carryforward)
    donation_reduction = min(
        donations, euro_ceil(donation_limit(profit, euro_floor(inputs.revenue_and_wages)))
    )
    income = profit + addition - property_tax - donation_reduction
    carryforward = euro_floor(inputs.loss_carryforward)
    allowed = min(max(income, ZERO), LOSS_BASE_AMOUNT) + euro_floor(
        max(income - LOSS_BASE_AMOUNT, ZERO) * LOSS_SHARE_ABOVE
    )
    loss_used = min(carryforward, allowed)
    return TradeTaxResult(
        profit=profit,
        financing_total=financing_total,
        financing_addition=addition,
        property_tax_reduction=property_tax,
        donation_reduction=donation_reduction,
        donations_carried_forward=donations - donation_reduction,
        income_before_loss=income,
        loss_used=loss_used,
        loss_carried_forward=carryforward - loss_used + max(-income, ZERO),
    )


def _company_and_period(
    session: Session, company_id: int, year: object, fiscal_year_id: int | None
) -> tuple[Company, IncomeTaxPeriod]:
    company = session.get(Company, company_id)
    if company is None:
        raise IncomeTaxError("Gesellschaft nicht gefunden.")
    period = resolve_income_tax_period(
        session=session,
        company=company,
        year=year,
        fiscal_year_id=fiscal_year_id,
    )
    return company, period


def _booked_net_income(session: Session, company_id: int, year: int, fiscal_year_id) -> str:
    """Jahresergebnis laut GuV einschließlich der Abschlussbuchungen."""
    result = compute_income_tax_return(
        session=session,
        company_id=company_id,
        year=year,
        fiscal_year_id=fiscal_year_id,
        tax_type=TAX_TYPE_TRADE_TAX,
        include_closing_entries=True,
    )
    return result["basis"]["net_income"]


def trade_tax_declaration_proposal(
    *, session: Session, company_id: int, year: object = None, fiscal_year_id: int | None = None
) -> dict[str, object]:
    """Vorschlag für die Angaben: letzter Stand oder Jahresergebnis und Anschrift.

    Beträge, die OpenBuchhaltung nicht sicher kennt (Steuern im Aufwand, Zinsen, Mieten …), bleiben
    leer; der Benutzer trägt sie ein.
    """
    company, period = _company_and_period(session, company_id, year, fiscal_year_id)
    booked = _booked_net_income(
        session, company_id, period.date_to.year, period.fiscal_year_id
    )
    latest = next(
        (
            item
            for item in income_tax_versions(
                session, company_id, TAX_TYPE_TRADE_TAX, DECLARATION_TYPE_DECLARATION, period.label
            )
            if trade_tax_inputs_json(item) is not None
        ),
        None,
    )
    inputs = dict(trade_tax_inputs_json(latest) or {}) if latest else {
        "net_income": booked,
        "municipality_postal_code": company.postal_code or "",
        "municipality_city": company.city or "",
    }
    return {
        "company_id": company.id,
        "period_label": period.label,
        "fiscal_year_id": period.fiscal_year_id,
        "assessment_year": period.date_to.year,
        "date_from": period.date_from.isoformat(),
        "date_to": period.date_to.isoformat(),
        "booked_net_income": booked,
        "latest_return_id": latest.id if latest else None,
        "latest_version": latest.version if latest else None,
        "latest_status": latest.status if latest else None,
        "inputs": inputs,
        "legal_forms": LEGAL_FORMS,
        "special_cases": SPECIAL_CASES,
    }


def compute_trade_tax_declaration(
    *,
    session: Session,
    company_id: int,
    values: Mapping[str, object],
    year: object = None,
    fiscal_year_id: int | None = None,
) -> dict[str, object]:
    """Probeberechnung zu den Angaben, aufgebaut wie ``compute_income_tax_return``."""
    company, period = _company_and_period(session, company_id, year, fiscal_year_id)
    assessment_year = period.date_to.year
    if problem := _several_fiscal_years(session, company.id, assessment_year):
        raise IncomeTaxError(problem)
    inputs = TradeTaxInputs.parse(values, year=assessment_year)
    result = calculate_trade_tax(inputs)
    booked = _booked_net_income(session, company_id, assessment_year, period.fiscal_year_id)

    additions = [
        (
            "income_tax_expense",
            "Körperschaftsteuer und Solidaritätszuschlag im Aufwand",
            inputs.profit.income_tax_expense,
        ),
        ("trade_tax_expense", "Gewerbesteuer im Aufwand", inputs.profit.trade_tax_expense),
        (
            "other_non_deductible",
            "Weitere nicht abziehbare Aufwendungen",
            inputs.profit.other_non_deductible,
        ),
        ("donations", "Spenden im Aufwand", inputs.donations_total),
        ("financing_addition", "Hinzurechnung nach § 8 Nr. 1 GewStG", result.financing_addition),
    ]
    reductions = [
        (
            "tax_free_income",
            "Steuerfreie Erträge und andere Abzüge",
            inputs.profit.tax_free_income,
        ),
        (
            "property_tax",
            "Kürzung für Grundsteuer (§ 9 Nr. 1 GewStG)",
            result.property_tax_reduction,
        ),
        (
            "donation_reduction",
            "Kürzung für Spenden (§ 9 Nr. 5 GewStG)",
            result.donation_reduction,
        ),
    ]
    warnings = []
    if inputs.profit.net_income != Decimal(booked):
        warnings.append(
            f"Das Jahresergebnis weicht von der GuV ab (dort {_german(Decimal(booked))} €)."
        )
    if result.donations_carried_forward:
        warnings.append(
            f"{_german(result.donations_carried_forward)} € Spenden sind in diesem Jahr nicht "
            "abziehbar und gehen in den Vortrag."
        )
    if result.loss_carried_forward:
        warnings.append(
            "Voraussichtlicher Gewerbeverlust für das Folgejahr: "
            f"{_german(result.loss_carried_forward)} €. Verbindlich ist der Bescheid."
        )
    return {
        "company_id": company_id,
        "fiscal_year_id": period.fiscal_year_id,
        "tax_type": TAX_TYPE_TRADE_TAX,
        "declaration_type": DECLARATION_TYPE_DECLARATION,
        "period_label": period.label,
        "date_from": period.date_from.isoformat(),
        "date_to": period.date_to.isoformat(),
        "include_closing_entries": True,
        "basis": {
            "net_income": str(inputs.profit.net_income),
            "additions": _adjustments(additions),
            "additions_total": _total(additions),
            "reductions": _adjustments(reductions),
            "reductions_total": _total(reductions),
            "loss_carryforward": _text(result.loss_used),
            "taxable_income_before_floor": _text(result.income_before_loss - result.loss_used),
            "taxable_income": _text(result.taxable_income),
        },
        "calculation": trade_tax_from_income(
            taxable_income=result.taxable_income,
            prepayments=inputs.prepayments,
            municipality_multiplier=inputs.municipality_multiplier,
        ),
        "legal_basis": {
            "summary": (
                "Probeberechnung zur Gewerbesteuererklärung. Freibetrag, Verlustabzug und "
                "Messbetrag setzt das Finanzamt fest."
            ),
            "references": ["GewStG §§ 7 bis 11", "GewStG § 16", "KStG §§ 9, 10"],
        },
        "warnings": warnings,
        "declaration": {
            "form": TRADE_TAX_FORM,
            "assessment_year": assessment_year,
            "inputs": inputs.as_json(),
            "booked_net_income": booked,
            "result": {
                "profit": _text(result.profit),
                "financing_total": _text(result.financing_total),
                "financing_allowance": _text(FINANCING_ALLOWANCE),
                "financing_addition": _text(result.financing_addition),
                "property_tax_reduction": _text(result.property_tax_reduction),
                "donation_reduction": _text(result.donation_reduction),
                "donations_carried_forward": _text(result.donations_carried_forward),
                "income_before_loss": _text(result.income_before_loss),
                "loss_used": _text(result.loss_used),
                "loss_carried_forward": _text(result.loss_carried_forward),
            },
        },
    }


def save_trade_tax_declaration(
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
    if confirmed is not True:
        raise IncomeTaxError("Bitte bestätigen Sie, dass die Angaben geprüft und vollständig sind.")
    lock_company_for_snapshot(session, company_id)
    company, period = _company_and_period(session, company_id, year, fiscal_year_id)
    calculation = compute_trade_tax_declaration(
        session=session,
        company_id=company_id,
        values=values,
        year=period.date_to.year,
        fiscal_year_id=period.fiscal_year_id,
    )
    filed = filed_income_tax_return(
        session, company_id, TAX_TYPE_TRADE_TAX, period.date_to.year
    )
    if filed is not None:
        raise IncomeTaxConflict(
            f"Die Gewerbesteuererklärung {period.date_to.year} ist schon abgegeben. Eine "
            "Berichtigung geben Sie in Mein ELSTER ab."
        )
    versions = income_tax_versions(
        session, company_id, TAX_TYPE_TRADE_TAX, DECLARATION_TYPE_DECLARATION, period.label
    )
    if versions and versions[0].calculation == calculation:
        raise IncomeTaxConflict(
            f"Die Gewerbesteuererklärung {period.label} ist mit genau diesen Angaben schon "
            "festgehalten."
        )
    return store_income_tax_return(
        session=session,
        company=company,
        period=period,
        tax_type=TAX_TYPE_TRADE_TAX,
        declaration_type=DECLARATION_TYPE_DECLARATION,
        calculation=calculation,
        changed_by=changed_by,
        version=versions[0].version + 1 if versions else 1,
    )


def trade_tax_inputs_json(item: IncomeTaxReturn) -> Mapping[str, object] | None:
    """Festgehaltene Angaben für den Vordruck; ``None`` bei einer reinen Schätzung."""
    declaration = (item.calculation or {}).get("declaration") or {}
    if item.tax_type != TAX_TYPE_TRADE_TAX or declaration.get("form") != TRADE_TAX_FORM:
        return None
    return declaration.get("inputs")


def trade_tax_filing_problem(session: Session, item: IncomeTaxReturn) -> str | None:
    """Warum dieser Stand nicht verbindlich abgegeben werden darf (sonst ``None``)."""
    if trade_tax_inputs_json(item) is None:
        return None  # Den Grund nennt schon der Bau des Datensatzes.
    versions = income_tax_versions(
        session, item.company_id, item.tax_type, item.declaration_type, item.period_label
    )
    if versions and versions[0].id != item.id:
        return "Für diesen Zeitraum gibt es eine neuere Fassung der Gewerbesteuererklärung."
    year = item.date_to.year
    filed = filed_income_tax_return(session, item.company_id, item.tax_type, year)
    if filed is not None and filed.id != item.id:
        return f"Für {year} ist schon eine Gewerbesteuererklärung abgegeben."
    if problem := _several_fiscal_years(session, item.company_id, year):
        return problem
    booked = _booked_net_income(session, item.company_id, year, item.fiscal_year_id)
    if booked != item.calculation["declaration"]["booked_net_income"]:
        return (
            "Das Jahresergebnis der Buchhaltung hat sich seit dem Festhalten geändert. Bitte die "
            "Angaben prüfen und neu festhalten."
        )
    return None


def _several_fiscal_years(session: Session, company_id: int, year: int) -> str | None:
    count = session.scalar(
        select(func.count())
        .select_from(FiscalYear)
        .where(
            FiscalYear.company_id == company_id,
            FiscalYear.end_date.between(date(year, 1, 1), date(year, 12, 31)),
        )
    )
    if (count or 0) < 2:
        return None
    return (
        f"{year} enden mehrere Wirtschaftsjahre; das bildet OpenBuchhaltung in der "
        f"Gewerbesteuererklärung nicht ab. {USE_MEIN_ELSTER}"
    )


def _text(amount: Decimal) -> str:
    return str(amount.quantize(ZERO))


def _german(amount: Decimal) -> str:
    return f"{amount:,.2f}".translate(str.maketrans(",.", ".,"))


def _adjustments(items: list[tuple[str, str, Decimal]]) -> list[dict[str, str]]:
    return [
        {"code": code, "label": label, "amount": _text(amount)}
        for code, label, amount in items
        if amount != 0
    ]


def _total(items: list[tuple[str, str, Decimal]]) -> str:
    return _text(sum((amount for _, _, amount in items), ZERO))
