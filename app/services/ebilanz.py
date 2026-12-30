"""E-Bilanz (§ 5b EStG) kleiner Kapitalgesellschaften: Vorschlag, Berechnung und Festhalten.

Unterstützt ist die Kerntaxonomie mit Gewinn- und Verlustrechnung nach dem Gesamtkostenverfahren,
als Einheitsbilanz oder, bei Unterschieden im Steuerbuch, als errechnete Steuerbilanz (ADR-016).
Bilanz und Ergebnis müssen cent-genau mit den Auswertungen der Buchhaltung samt Steuerbuch
übereinstimmen; jede Abweichung und jedes Konto ohne Zuordnung blockiert das Festhalten.
"""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import timedelta
from decimal import Decimal

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.services.annual_declaration import (
    BEFORE_TAX_LEDGER,
    LEGAL_FORMS,
    DeclarationKind,
    amount_text,
    check_special_cases,
    german_amount,
    outdated_basis,
    parse_legal_form,
)
from app.services.audit_log import log_audit_event
from app.services.company_lock import lock_company_for_snapshot
from app.services.ebilanz_books import (
    ASSET_FIELDS,
    RETAINED_EARNINGS,
    SIGNED_ASSET_FIELDS,
    AccountBalance,
    AccountMapper,
    AssetRow,
    AssignedAccount,
    EquityMovements,
    account_balances,
    asset_schedule_proposal,
    custom_positions,
    equity_movements,
    fits_account_type,
    has_earlier_entries,
    net_income_accounts,
    opening_balances,
    selectable_positions,
    suggest_chart,
    totals_by_position,
)
from app.services.ebilanz_tax import TAX_LAW, TaxBooks, consistency_problems, tax_books
from app.services.ebilanz_taxonomy import (
    APPROPRIATION,
    ASSETS,
    BALANCING_CURRENT,
    BALANCING_PREVIOUS,
    CAPITAL_COMPARISON,
    CHARTS,
    EQUITY,
    FIXED_ASSETS,
    LIABILITIES,
    NET_INCOME,
    TAXONOMIES,
    Taxonomy,
    ancestors,
    is_part_of,
    positions,
    taxonomy_for,
)
from app.services.income_taxes import IncomeTaxConflict, IncomeTaxError
from app.services.reports import balance_sheet_for_company, income_statement_for_company
from app.services.tax_ledger_rules import span_for
from app.services.tax_ledger_seal import active_closing, release_problem
from app.services.tax_profit import ZERO, euro_amount
from domain.models import (
    Account,
    Company,
    EBalanceAccountPosition,
    EBalanceSheet,
    FiscalYear,
)

KIND = DeclarationKind(
    tax_type="e_balance",
    form="E-Bilanz",
    name="E-Bilanz",
    elsewhere=(
        "Bitte übermitteln Sie die E-Bilanz in diesem Fall mit einem anderen Programm oder über "
        "Ihre Steuerberatung."
    ),
)

SPECIAL_CASES = {
    "separate_tax_balance": (
        "abweichende Steuerbilanz, die nicht im Steuerbuch von OpenBuchhaltung steht, oder "
        "Überleitungsrechnung an das Finanzamt"
    ),
    "cost_of_sales": "Umsatzkostenverfahren",
    "industry_taxonomy": (
        "Branchentaxonomie (z. B. Banken, Versicherungen, Krankenhäuser, Land- und "
        "Forstwirtschaft, Wohnungswirtschaft, Verkehrsunternehmen)"
    ),
    "group_accounts": "Konzernabschluss",
    "tax_group": "Organschaft oder Ergebnisabführungsvertrag",
    "liquidation": "Liquidation oder Insolvenz",
    "tax_privileged": "steuerbegünstigte Körperschaft oder Betrieb gewerblicher Art",
    "foreign_company": "inländische Betriebsstätte eines ausländischen Unternehmens",
    "partnership_option": "Option zur Körperschaftsbesteuerung (§ 1a KStG)",
    "capital_adjustment": (
        "Vorjahresbilanz nachträglich geändert (z. B. nach einer Betriebsprüfung) oder "
        "Umwandlung im Wirtschaftsjahr"
    ),
}

INPUT_KEYS = (
    "legal_form",
    "chart",
    "special_cases",
    "founded",
    "previous_equity",
    "distributions",
    "contributions",
    "asset_schedule",
)

ASSET_FIELD_LABELS = {
    "cost_start": "Anschaffungskosten Jahresbeginn",
    "cost_additions": "Zugänge",
    "cost_disposals": "Abgänge",
    "cost_transfers": "Umbuchungen",
    "depreciation_start": "Abschreibungen bis Jahresbeginn",
    "depreciation_regular": "Planmäßige Abschreibung",
    "depreciation_extraordinary": "Außerplanmäßige Abschreibung",
    "depreciation_special": "Sonderabschreibung",
    "deduction_7g": "Kürzung nach § 7g Abs. 2 EStG",
    "deduction_6b": "Abzug nach § 6b Abs. 3 EStG",
    "depreciation_disposals": "Abschreibungen auf Abgänge",
    "depreciation_transfers": "Abschreibungen auf Umbuchungen",
    "write_ups": "Zuschreibungen",
}

# Erfolgswirksame Abschreibungen auf das Anlagevermögen in der GuV; Sonderabschreibung und Kürzung
# nach § 7g Abs. 2 EStG sind Unterpositionen der ersten.
_DEPRECIATION_POSITIONS = (
    "is.netIncome.regular.operatingTC.deprAmort.fixAss",
    "is.netIncome.regular.fin.netParticipation.amortFinanc.financialsExcept",
)


class EBalanceBlocked(IncomeTaxError):
    """Die Buchhaltung lässt noch keine E-Bilanz zu; ``problems`` nennt jeden Grund."""

    def __init__(self, problems: list[str]) -> None:
        self.problems = problems
        super().__init__(" ".join(problems))


@dataclass(slots=True)
class Statement:
    """Bilanz und GuV in den Positionen der Taxonomie samt Abstimmung zur Buchhaltung."""

    taxonomy: Taxonomy
    rows: list[AssignedAccount]
    open_accounts: list[tuple[AccountBalance, str]]
    totals: dict[str, Decimal] = field(default_factory=dict)
    net_income: Decimal = ZERO
    # Eigenkapital laut Bilanz; negativ bei einem nicht gedeckten Fehlbetrag.
    equity: Decimal = ZERO
    with_appropriation: bool = False
    reconciliation: dict[str, object] = field(default_factory=dict)
    problems: list[str] = field(default_factory=list)


def _euro(amount: Decimal) -> str:
    return f"{german_amount(amount)} €"


def e_balance_ledger_problem(session: Session, item: EBalanceSheet) -> str | None:
    """Sperre für Prüfen und Senden in Jahren mit Steuerbuch, auch für Testmeldungen (ADR-016).

    Frei ist nur, was zum festgeschriebenen Stand passt.
    """
    stored = item.calculation.get("tax_basis")
    if stored is None:
        with_ledger = span_for(session, item.company_id, item.date_from, item.date_to)
        return f"Gesperrt: {BEFORE_TAX_LEDGER}" if with_ledger else None
    try:
        tax = tax_books(session, item.fiscal_year)
    except IncomeTaxError as exc:
        return f"Gesperrt: {exc}"
    if problem := outdated_basis(stored, tax.result if tax else None) or _changed(session, item):
        return f"Gesperrt: {problem}"
    return release_problem(session, item.fiscal_year_id, tax.result.fingerprint)


def _changed(session: Session, item: EBalanceSheet) -> str | None:
    """Warum die Fassung nicht mehr zu Buchhaltung und Zuordnung passt (sonst ``None``)."""
    try:
        current = compute_e_balance_sheet(
            session=session,
            company_id=item.company_id,
            fiscal_year_id=item.fiscal_year_id,
            values=item.calculation["inputs"],
        )
    except IncomeTaxError as exc:
        return f"Die Buchhaltung passt nicht mehr zu dieser Fassung: {exc}"
    if current != item.calculation:
        return (
            "Buchhaltung oder Zuordnung haben sich seit dem Festhalten geändert. Bitte die "
            "Angaben prüfen und neu festhalten."
        )
    return None


def company_fiscal_year(
    session: Session, company_id: int, fiscal_year_id: int
) -> tuple[Company, FiscalYear, Taxonomy]:
    company = session.get(Company, company_id)
    if company is None:
        raise IncomeTaxError("Gesellschaft nicht gefunden.")
    fiscal_year = session.get(FiscalYear, fiscal_year_id)
    if fiscal_year is None or fiscal_year.company_id != company.id:
        raise IncomeTaxError("Wirtschaftsjahr nicht gefunden.")
    if company.currency_code != "EUR":
        raise IncomeTaxError("Die E-Bilanz setzt eine Buchhaltung in Euro voraus.")
    taxonomy = taxonomy_for(fiscal_year.start_date)
    if taxonomy is None:
        years = " und ".join(str(item.fiscal_year_start) for item in TAXONOMIES)
        raise IncomeTaxError(
            f"Die E-Bilanz ist für Wirtschaftsjahre möglich, die {years} beginnen. Für "
            f"{fiscal_year.label} ist keine Taxonomie eingebunden."
        )
    return company, fiscal_year, taxonomy


def position_label(version: str, name: str) -> str:
    item = positions(version).get(name)
    return item.label if item and item.label else name


def _signed(version: str, name: str, balance: Decimal) -> Decimal:
    return balance if positions(version)[name].balance == "debit" else -balance


def _move_retained_earnings(rows: list[AssignedAccount]) -> list[AssignedAccount]:
    """Mit Bilanzgewinn steht der Vortrag in der Ergebnisverwendung statt im Eigenkapital."""
    total = sum((row.account.balance for row in rows if row.position == RETAINED_EARNINGS), ZERO)
    target = f"{APPROPRIATION}.{'accumLossPrevYear' if total > 0 else 'retainedEarningsPrevYear'}"
    return [
        AssignedAccount(row.account, target, row.custom)
        if row.position == RETAINED_EARNINGS
        else row
        for row in rows
    ]


def _reconcile(
    session: Session,
    fiscal_year: FiscalYear,
    statement: Statement,
    deficit: Decimal,
    tax: TaxBooks | None,
) -> None:
    """Gleicht Bilanzsumme und Ergebnis mit den Auswertungen der Buchhaltung ab.

    Mit Steuerbuch kommen dessen Unterschiede zu den Werten der Handelsbilanz hinzu.
    """
    books = balance_sheet_for_company(
        session=session,
        company_id=fiscal_year.company_id,
        date_to=fiscal_year.end_date,
        include_closing_entries=True,
    )["totals"]
    result = income_statement_for_company(
        session=session,
        company_id=fiscal_year.company_id,
        date_from=fiscal_year.start_date,
        date_to=fiscal_year.end_date,
        include_closing_entries=True,
    )["totals"]["net_income"]

    moves = []
    for row in statement.rows:
        before = row.account.balance if row.account.account_type == "asset" else ZERO
        after = row.account.balance if is_part_of(row.position, ASSETS) else ZERO
        if before != after:
            moves.append(
                {
                    "account_code": row.account.code,
                    "account_name": row.account.name,
                    "position": row.position,
                    "amount": amount_text(after - before),
                }
            )
    appropriation = -sum(
        (
            row.account.balance
            for row in statement.rows
            if is_part_of(row.position, APPROPRIATION)
            and not row.account.account_type == "equity"
        ),
        ZERO,
    )
    total = statement.totals.get(ASSETS, ZERO)
    statement.reconciliation = {
        "books_total": amount_text(books["total_assets"]),
        "moves": moves,
        "deficit": amount_text(deficit),
        "total": amount_text(total),
        "books_net_income": amount_text(result),
        "appropriation": amount_text(appropriation),
        "net_income": amount_text(statement.net_income),
    }
    books_total = books["total_assets"]
    if tax is not None:
        statement.reconciliation |= {
            "tax_ledger_total": amount_text(tax.assets_difference),
            "tax_ledger_net_income": amount_text(tax.result.difference),
        }
        books_total += tax.assets_difference
        result = tax.result.net_income
    if not books["is_balanced"]:
        statement.problems.append(
            "Die Bilanz der Buchhaltung geht nicht auf. Bitte die Bilanz unter Auswertungen prüfen."
        )
    # Nicht zugeordnete Konten erklären jede weitere Differenz und werden einzeln genannt.
    if statement.open_accounts:
        return
    if statement.net_income + appropriation != result:
        statement.problems.append(
            f"Der Jahresüberschuss der E-Bilanz ({_euro(statement.net_income)}) passt nicht zum "
            f"Ergebnis der {'Buchhaltung' if tax is None else 'Steuerbilanz'} ({_euro(result)})."
        )
    expected = books_total + deficit
    expected += sum((Decimal(move["amount"]) for move in moves), ZERO)
    if total != expected or total != statement.totals.get(LIABILITIES, ZERO):
        statement.problems.append(
            f"Die Bilanzsumme der E-Bilanz ({_euro(total)}) passt nicht zur Buchhaltung "
            f"({_euro(expected)}) oder Aktiva und Passiva weichen voneinander ab."
        )


def build_statement(
    session: Session,
    fiscal_year: FiscalYear,
    taxonomy: Taxonomy,
    mapper: AccountMapper,
    tax: TaxBooks | None = None,
) -> Statement:
    version = taxonomy.version
    differences = tax.differences if tax else None
    assignment = mapper.assign(account_balances(session, fiscal_year, differences))
    rows = assignment.rows
    with_appropriation = any(is_part_of(row.position, APPROPRIATION) for row in rows)
    if with_appropriation:
        rows = _move_retained_earnings(rows)
    statement = Statement(
        taxonomy=taxonomy,
        rows=rows,
        open_accounts=assignment.open_accounts,
        net_income=net_income_accounts(rows),
        with_appropriation=with_appropriation,
    )
    leaves = [
        (row.position, _signed(version, row.position, row.account.balance)) for row in rows
    ]
    # Ergebnisverwendung und Eigenkapital bleiben handelsrechtlich; der Unterschied steht allein im
    # Ausgleichsposten, auch bei Ausweis eines Bilanzgewinns.
    commercial = statement.net_income
    if tax is not None and tax.standard == TAX_LAW:
        commercial -= tax.differences.current_effect
        leaves += [
            (BALANCING_PREVIOUS, tax.differences.previous_effect),
            (BALANCING_CURRENT, tax.differences.current_effect),
        ]
    if with_appropriation:
        leaves.append((f"{APPROPRIATION}.netIncome", commercial))
        result = totals_by_position(leaves, version).get(APPROPRIATION, ZERO)
        leaves.append((f"{EQUITY}.profitLoss", result))
    else:
        leaves.append((f"{EQUITY}.netIncome", commercial))
    # Auch ein Ergebnis von null ist ein Wert.
    leaves.append((NET_INCOME, ZERO))
    totals = totals_by_position(leaves, version)
    statement.equity = totals.get(EQUITY, ZERO)
    deficit = max(-statement.equity, ZERO)
    if deficit:
        leaves += [
            (f"{EQUITY}.deficitNotCoveredByCapital", deficit),
            (f"{ASSETS}.deficitNotCoveredByCapital", deficit),
        ]
        totals = totals_by_position(leaves, version)
    statement.totals = totals

    open_prior = [
        row
        for row in opening_balances(session, fiscal_year)
        if fits_account_type(NET_INCOME, row.account_type)
    ]
    if open_prior:
        statement.problems.append(
            "Das Ergebnis der Vorjahre ist noch nicht vorgetragen. Bitte zuerst den "
            "Jahresabschluss des Vorjahres durchführen."
        )
    _reconcile(session, fiscal_year, statement, deficit, tax)
    return statement


def blocking_problems(statement: Statement) -> list[str]:
    accounts = [f"{account.title}: {reason}" for account, reason in statement.open_accounts]
    return accounts + statement.problems


# --- Angaben ------------------------------------------------------------------------------------


def parse_chart(values: Mapping[str, object]) -> str:
    chart = str(values.get("chart") or "").strip().lower()
    if chart not in CHARTS:
        raise IncomeTaxError("Kontenrahmen: Möglich sind SKR03 und SKR04 (skr03, skr04).")
    return chart


def _parse_schedule(raw: object, version: str) -> dict[str, AssetRow]:
    if not isinstance(raw, list):
        raise IncomeTaxError("Anlagenspiegel: Bitte eine Liste von Positionen angeben.")
    known = {
        item.name for item in selectable_positions(version) if is_part_of(item.name, FIXED_ASSETS)
    }
    result: dict[str, AssetRow] = {}
    for item in raw:
        name = str(item.get("position") or "") if isinstance(item, Mapping) else ""
        if name not in known:
            raise IncomeTaxError(
                f"Anlagenspiegel: „{name}“ ist keine Anlageposition der Taxonomie {version}."
            )
        if name in result:
            raise IncomeTaxError(
                f"Anlagenspiegel: {position_label(version, name)} ist doppelt angegeben."
            )
        unknown = sorted(set(item) - {"position", *ASSET_FIELDS})
        if unknown:
            raise IncomeTaxError(f"Anlagenspiegel: Unbekannt ist {', '.join(unknown)}.")
        row = AssetRow()
        for key in ASSET_FIELDS:
            label = (
                f"Anlagenspiegel, {position_label(version, name)}, {ASSET_FIELD_LABELS[key]}"
            )
            setattr(row, key, euro_amount(item, key, label, signed=key in SIGNED_ASSET_FIELDS))
        if any(getattr(row, key) for key in ASSET_FIELDS):
            result[name] = row
    return result


def _schedule_problems(
    session: Session,
    fiscal_year: FiscalYear,
    mapper: AccountMapper,
    statement: Statement,
    schedule: Mapping[str, AssetRow],
    *,
    earlier_entries: bool,
    tax: TaxBooks | None = None,
) -> list[str]:
    version = statement.taxonomy.version
    problems = []
    closing = {
        name: amount
        for name, amount in statement.totals.items()
        if is_part_of(name, FIXED_ASSETS) and positions(version)[name].selectable
    }
    opening: dict[str, Decimal] = {}
    if earlier_entries:
        for row in mapper.assign(
            row
            for row in opening_balances(session, fiscal_year, tax.differences if tax else None)
            if not fits_account_type(NET_INCOME, row.account_type)
        ).rows:
            if is_part_of(row.position, FIXED_ASSETS):
                opening[row.position] = opening.get(row.position, ZERO) + row.account.balance
    names = [
        name for name in positions(version) if name in closing or name in opening
        or name in schedule
    ]
    for name in names:
        row = schedule.get(name) or AssetRow()
        label = position_label(version, name)
        expected = closing.get(name, ZERO)
        if row.book_value_end != expected:
            problems.append(
                f"Anlagenspiegel, {label}: Der Buchwert am Jahresende beträgt "
                f"{_euro(row.book_value_end)}, in der Bilanz stehen {_euro(expected)}."
            )
        expected = opening.get(name, ZERO)
        if earlier_entries and row.book_value_start != expected:
            problems.append(
                f"Anlagenspiegel, {label}: Der Buchwert am Jahresbeginn beträgt "
                f"{_euro(row.book_value_start)}, in der Buchhaltung stehen {_euro(expected)}."
            )
        if row.cost_end < 0 or row.depreciation_end < 0:
            problems.append(
                f"Anlagenspiegel, {label}: Anschaffungskosten und Abschreibungen dürfen am "
                "Jahresende nicht negativ sein."
            )
    for key in sorted(SIGNED_ASSET_FIELDS):
        if sum((getattr(row, key) for row in schedule.values()), ZERO):
            problems.append(
                f"Anlagenspiegel: {ASSET_FIELD_LABELS[key]} müssen sich insgesamt aufheben."
            )
    return problems


def _schedule_notes(statement: Statement, schedule: Mapping[str, AssetRow]) -> list[str]:
    booked = sum((statement.totals.get(name, ZERO) for name in _DEPRECIATION_POSITIONS), ZERO)
    shown = sum((row.depreciation_year for row in schedule.values()), ZERO)
    if booked == shown:
        return []
    return [
        f"Die Abschreibungen des Jahres betragen im Anlagenspiegel {_euro(shown)}, in der "
        f"Gewinn- und Verlustrechnung {_euro(booked)}. Bitte prüfen."
    ]


def _schedule_json(schedule: Mapping[str, AssetRow]) -> list[dict[str, str]]:
    return [{"position": name, **row.as_json()} for name, row in schedule.items()]


def _capital_comparison(
    statement: Statement, previous: Decimal, distributions: Decimal, contributions: Decimal
) -> tuple[dict[str, Decimal], str | None]:
    """Betriebsvermögensvergleich; er muss den Jahresüberschuss ergeben."""
    profit = statement.equity - previous + distributions - contributions
    values = {
        CAPITAL_COMPARISON: profit,
        f"{CAPITAL_COMPARISON}.assetsCurrentYear": statement.equity,
        f"{CAPITAL_COMPARISON}.assetsPreviousYear": previous,
        f"{CAPITAL_COMPARISON}.assetsPreviousYear.assets": previous,
        f"{CAPITAL_COMPARISON}.withdrawalDistrib": distributions,
        f"{CAPITAL_COMPARISON}.contribution": contributions,
    }
    if profit == statement.net_income:
        return values, None
    return values, (
        f"Betriebsvermögensvergleich: Eigenkapital am Jahresende {_euro(statement.equity)} minus "
        f"Vorjahr {_euro(previous)} plus Ausschüttungen {_euro(distributions)} minus Einlagen "
        f"{_euro(contributions)} ergibt {_euro(profit)}, der Jahresüberschuss beträgt "
        f"{_euro(statement.net_income)}. Bitte die drei Angaben prüfen."
    )


def _mapper(
    session: Session, company: Company, taxonomy: Taxonomy, chart: str, legal_form: str
) -> AccountMapper:
    return AccountMapper(
        chart=chart,
        version=taxonomy.version,
        legal_form=legal_form,
        custom=custom_positions(session, company.id),
    )


def compute_e_balance_sheet(
    *,
    session: Session,
    company_id: int,
    fiscal_year_id: int,
    values: Mapping[str, object],
) -> dict[str, object]:
    """Berechnet alle Werte der E-Bilanz oder nennt, was ihr im Weg steht."""
    company, fiscal_year, taxonomy = company_fiscal_year(session, company_id, fiscal_year_id)
    unknown = sorted(set(values) - set(INPUT_KEYS))
    if unknown:
        raise IncomeTaxError(
            f"Unbekannt ist {', '.join(unknown)}. Möglich sind {', '.join(INPUT_KEYS)}."
        )
    legal_form = parse_legal_form(values, KIND)
    check_special_cases(values, SPECIAL_CASES, KIND)
    chart = parse_chart(values)
    founded = values.get("founded", False)
    if not isinstance(founded, bool):
        raise IncomeTaxError("founded: Bitte true oder false angeben.")
    previous = euro_amount(
        values, "previous_equity", "Eigenkapital am Ende des Vorjahres", required=True, signed=True
    )
    distributions = euro_amount(values, "distributions", "Ausschüttungen", required=True)
    contributions = euro_amount(values, "contributions", "Einlagen", required=True)

    mapper = _mapper(session, company, taxonomy, chart, legal_form)
    earlier = has_earlier_entries(session, fiscal_year)
    tax = tax_books(session, fiscal_year)
    differences = tax.differences if tax else None
    statement = build_statement(session, fiscal_year, taxonomy, mapper, tax)
    problems = blocking_problems(statement)
    if not statement.rows and not problems:
        problems.append(f"Für {fiscal_year.label} gibt es keine Buchungen.")
    if founded and (previous or earlier):
        problems.append(
            "Im Gründungsjahr gibt es kein Eigenkapital des Vorjahres und keine früheren Buchungen."
        )
    if earlier:
        booked = equity_movements(
            session, fiscal_year, mapper, earlier_entries=True, founded=False, tax=differences
        ).previous
        if booked != previous:
            problems.append(
                f"Das Eigenkapital am Ende des Vorjahres beträgt laut Buchhaltung {_euro(booked)}, "
                f"angegeben sind {_euro(previous)}."
            )
    raw_schedule = values.get("asset_schedule")
    if raw_schedule is None:
        schedule = asset_schedule_proposal(
            session, fiscal_year, mapper, earlier_entries=earlier, founded=founded, tax=differences
        )
    else:
        schedule = _parse_schedule(raw_schedule, taxonomy.version)
    # Fehlende Konten verfälschen Eigenkapital und Anlagen; ihre Folgefehler helfen niemandem.
    comparison, comparison_problem = _capital_comparison(
        statement, previous, distributions, contributions
    )
    if not statement.open_accounts:
        problems += _schedule_problems(
            session, fiscal_year, mapper, statement, schedule, earlier_entries=earlier, tax=tax
        )
        if comparison_problem:
            problems.append(comparison_problem)
    if problems:
        raise EBalanceBlocked(problems)

    version = taxonomy.version
    calculation = {
        "form": KIND.form,
        "taxonomy": version,
        "inputs": {
            "legal_form": legal_form,
            "chart": chart,
            "special_cases": [],
            "founded": founded,
            "previous_equity": amount_text(previous),
            "distributions": amount_text(distributions),
            "contributions": amount_text(contributions),
            "asset_schedule": _schedule_json(schedule),
        },
        "previous_period": None if founded else _previous_period(session, fiscal_year),
        "with_appropriation": statement.with_appropriation,
        "values": {
            name: amount_text(amount)
            for name, amount in {**statement.totals, **comparison}.items()
        },
        "accounts": [
            {
                "position": row.position,
                "code": row.account.code,
                "name": row.account.name,
                "amount": amount_text(_signed(version, row.position, row.account.balance)),
            }
            for row in statement.rows
        ],
        "reconciliation": statement.reconciliation,
        "notes": _schedule_notes(statement, schedule),
        **(tax.as_json() if tax else {}),
    }
    if problems := consistency_problems(calculation):
        raise EBalanceBlocked(problems)
    return calculation


def _previous_period(session: Session, fiscal_year: FiscalYear) -> dict[str, str]:
    """Das Vorjahr laut Buchhaltung, sonst zwölf Monate vor dem Wirtschaftsjahr."""
    end = fiscal_year.start_date - timedelta(days=1)
    start = session.scalar(
        select(FiscalYear.start_date).where(
            FiscalYear.company_id == fiscal_year.company_id, FiscalYear.end_date == end
        )
    )
    first = fiscal_year.start_date
    return {
        "start": (start or first.replace(year=first.year - 1)).isoformat(),
        "end": end.isoformat(),
    }


# --- Vorschlag, Fassungen und Zuordnung ---------------------------------------------------------


def e_balance_versions(session: Session, fiscal_year_id: int) -> list[EBalanceSheet]:
    """Alle Fassungen eines Wirtschaftsjahres, die neueste zuerst."""
    return list(
        session.scalars(
            select(EBalanceSheet)
            .where(EBalanceSheet.fiscal_year_id == fiscal_year_id)
            .order_by(EBalanceSheet.version.desc())
        )
    )


def list_e_balance_sheets(
    session: Session, company_id: int, fiscal_year_id: int | None = None
) -> list[EBalanceSheet]:
    query = select(EBalanceSheet).where(EBalanceSheet.company_id == company_id)
    if fiscal_year_id is not None:
        query = query.where(EBalanceSheet.fiscal_year_id == fiscal_year_id)
    return list(
        session.scalars(
            query.order_by(EBalanceSheet.date_to.desc(), EBalanceSheet.version.desc())
        )
    )


def _last_inputs(session: Session, company_id: int) -> Mapping[str, object]:
    latest = session.scalar(
        select(EBalanceSheet)
        .where(EBalanceSheet.company_id == company_id)
        .order_by(EBalanceSheet.id.desc())
        .limit(1)
    )
    return latest.calculation["inputs"] if latest is not None else {}


def propose_e_balance_sheet(
    *,
    session: Session,
    company_id: int,
    fiscal_year_id: int,
    chart: str | None = None,
    legal_form: str | None = None,
    founded: bool | None = None,
    from_books: bool = False,
) -> dict[str, object]:
    """Vorschlag für die Angaben, Zuordnung jedes Kontos und alles, was noch im Weg steht.

    Gibt es für das Wirtschaftsjahr schon eine Fassung, gelten deren Angaben weiter. Ein anderer
    Kontenrahmen, eine andere Rechtsform, ``founded`` oder ``from_books`` rechnet sie neu aus.
    """
    company, fiscal_year, taxonomy = company_fiscal_year(session, company_id, fiscal_year_id)
    versions = e_balance_versions(session, fiscal_year_id)
    latest = versions[0] if versions else None
    last = latest.calculation["inputs"] if latest else _last_inputs(session, company_id)
    tax = tax_books(session, fiscal_year)
    differences = tax.differences if tax else None
    accounts = account_balances(session, fiscal_year, differences)
    if chart:
        parse_chart({"chart": chart})
    chart = (
        chart
        or str(last.get("chart") or "")
        or suggest_chart(accounts, taxonomy.version)
    )
    if legal_form:
        parse_legal_form({"legal_form": legal_form}, KIND)
    legal_form = legal_form or str(last.get("legal_form") or "") or None
    result: dict[str, object] = {
        "company_id": company.id,
        "fiscal_year_id": fiscal_year.id,
        "period_label": fiscal_year.label,
        "date_from": fiscal_year.start_date.isoformat(),
        "date_to": fiscal_year.end_date.isoformat(),
        "fiscal_year_closed": fiscal_year.is_closed,
        "tax_ledger_closed": active_closing(session, fiscal_year.id) is not None,
        "taxonomy": taxonomy.version,
        "latest_id": latest.id if latest else None,
        "latest_version": latest.version if latest else None,
        "latest_status": latest.status if latest else None,
        "legal_forms": LEGAL_FORMS,
        "charts": CHARTS,
        "special_cases": SPECIAL_CASES,
        "inputs_from_version": None,
        "inputs": {"legal_form": legal_form, "chart": chart},
        "accounts": [],
        "problems": [],
        "notes": [],
        "reconciliation": None,
        "values": {},
    }
    if tax is not None:
        result |= {
            **tax.as_json(),
            "latest_is_outdated": latest is not None and _is_outdated(session, latest, tax),
        }
    if chart is None:
        result["problems"] = [
            "Der Kontenrahmen ist aus den Konten nicht eindeutig erkennbar. Bitte SKR03 oder "
            "SKR04 auswählen."
        ]
        return result

    mapper = _mapper(session, company, taxonomy, chart, legal_form or "gmbh")
    statement = build_statement(session, fiscal_year, taxonomy, mapper, tax)
    earlier = has_earlier_entries(session, fiscal_year)
    kept = latest.calculation["inputs"] if latest and not from_books else {}
    if kept and ("tax_basis" in latest.calculation) != (tax is not None):
        # Eigenkapital und Anlagen galten für die andere Bilanz.
        founded = bool(kept["founded"]) if founded is None else founded
        kept = {}
    basis = {"legal_form": legal_form, "chart": chart, "founded": founded}
    if any(value is not None and value != kept.get(key) for key, value in basis.items()):
        kept = {}
    if kept:
        founded = bool(kept["founded"])
        movements = EquityMovements(
            *(Decimal(kept[key]) for key in ("previous_equity", "distributions", "contributions"))
        )
        schedule = _parse_schedule(kept["asset_schedule"], taxonomy.version)
        result["inputs_from_version"] = latest.version
    else:
        founded = bool(founded)
        movements = equity_movements(
            session, fiscal_year, mapper, earlier_entries=earlier, founded=founded, tax=differences
        )
        schedule = asset_schedule_proposal(
            session, fiscal_year, mapper, earlier_entries=earlier, founded=founded, tax=differences
        )
    problems = blocking_problems(statement)
    if not statement.open_accounts:
        problems += _schedule_problems(
            session, fiscal_year, mapper, statement, schedule, earlier_entries=earlier, tax=tax
        )
        _, comparison_problem = _capital_comparison(
            statement, movements.previous, movements.distributions, movements.contributions
        )
        if comparison_problem:
            problems.append(comparison_problem)
    result["inputs"] = {
        "legal_form": legal_form,
        "chart": chart,
        "founded": founded,
        "previous_equity": amount_text(movements.previous),
        "distributions": amount_text(movements.distributions),
        "contributions": amount_text(movements.contributions),
        "asset_schedule": _schedule_json(schedule),
    }
    version = taxonomy.version
    result["accounts"] = _account_rows(statement, mapper, tax)
    result["problems"] = problems
    result["notes"] = _schedule_notes(statement, schedule)
    result["reconciliation"] = statement.reconciliation
    result["values"] = {
        name: amount_text(amount)
        for name, amount in statement.totals.items()
        if name in positions(version)
    }
    return result


def _is_outdated(session: Session, item: EBalanceSheet, tax: TaxBooks) -> bool:
    return bool(
        outdated_basis(item.calculation.get("tax_basis"), tax.result) or _changed(session, item)
    )


def _account_rows(
    statement: Statement, mapper: AccountMapper, tax: TaxBooks | None = None
) -> list[dict[str, object]]:
    version = statement.taxonomy.version
    rows: list[dict[str, object]] = [
        {
            "account_id": row.account.account_id,
            "code": row.account.code,
            "name": row.account.name,
            "account_type": row.account.account_type,
            "balance": amount_text(row.account.balance),
            "position": row.position,
            "position_label": position_label(version, row.position),
            "custom": row.custom,
            "reason": None,
        }
        for row in statement.rows
    ]
    rows += [
        {
            "account_id": account.account_id,
            "code": account.code,
            "name": account.name,
            "account_type": account.account_type,
            "balance": amount_text(account.balance),
            "position": None,
            "position_label": None,
            "custom": account.account_id in mapper.custom,
            "reason": reason,
        }
        for account, reason in statement.open_accounts
    ]
    if tax is not None:
        ledger: dict[int, Decimal] = defaultdict(lambda: ZERO)
        for item in (*tax.differences.opening, *tax.differences.current):
            ledger[item.account_id] += item.balance
        for row in rows:
            row["tax_ledger"] = amount_text(ledger[row["account_id"]])
    return sorted(rows, key=lambda row: str(row["code"]))


def statement_tables(version: str, values: Mapping[str, str]) -> list[dict[str, object]]:
    """Belegte Positionen in der Gliederung der Taxonomie, zum Anzeigen."""
    tree = positions(version)
    titles = {
        ASSETS: "Aktiva",
        LIABILITIES: "Passiva",
        NET_INCOME: "Gewinn- und Verlustrechnung",
        APPROPRIATION: "Ergebnisverwendung",
        CAPITAL_COMPARISON: "Betriebsvermögensvergleich",
    }
    result = []
    for root, title in titles.items():
        rows = [
            {
                "label": item.label or item.name,
                "amount": values[item.name],
                "depth": len(list(ancestors(version, item.name))) - 1,
            }
            for item in tree.values()
            if is_part_of(item.name, root)
            and item.name in values
            and (item.name == root or Decimal(values[item.name]))
        ]
        if rows:
            result.append({"title": title, "rows": rows})
    return result


def asset_schedule_table(
    version: str, schedule: list[Mapping[str, str]]
) -> list[dict[str, object]]:
    """Anlagenspiegel zum Anzeigen, je Position mit den Endständen."""
    return [
        {
            "position": item["position"],
            "label": position_label(version, str(item["position"])),
            "row": row,
        }
        for item in schedule
        for row in [AssetRow(**{key: Decimal(item[key]) for key in ASSET_FIELDS})]
    ]


def e_balance_positions(version: str) -> list[dict[str, str]]:
    """Auswählbare Positionen mit ihrer Gliederung."""
    tree = positions(version)
    result = []
    for item in selectable_positions(version):
        parent = tree[item.parent] if item.parent else None
        result.append(
            {
                "position": item.name,
                "label": item.label,
                "parent_label": parent.label if parent else "",
                "section": "Bilanz"
                if item.name.startswith("bs.")
                else "Gewinn- und Verlustrechnung"
                if is_part_of(item.name, NET_INCOME)
                else "Ergebnisverwendung",
            }
        )
    return result


def set_account_position(
    *,
    session: Session,
    company_id: int,
    account_id: int,
    position: str | None,
    side: str | None,
    changed_by: str,
) -> EBalanceAccountPosition | None:
    """Ordnet ein Konto selbst zu; ohne Position gilt wieder der Vorschlag.

    ``side`` ist ``debit`` oder ``credit`` für den Saldo, den die Zuordnung betrifft; ohne Angabe
    gilt sie für beide Seiten. Erfolgskonten haben immer nur eine Position.
    """
    account = session.get(Account, account_id)
    if account is None or account.company_id != company_id:
        raise IncomeTaxError("Konto nicht gefunden.")
    if side not in (None, "debit", "credit"):
        raise IncomeTaxError("side: Möglich sind debit (Soll) und credit (Haben).")
    if position is not None:
        known = {
            item.name for taxonomy in TAXONOMIES for item in selectable_positions(taxonomy.version)
        }
        if position not in known:
            raise IncomeTaxError(f"„{position}“ ist keine Position, der sich Konten zuordnen.")
        if not fits_account_type(position, account.account_type):
            raise IncomeTaxError(
                f"Konto {account.code} {account.name} ist ein "
                f"{'Erfolgs' if position.startswith('bs.') else 'Bilanz'}konto; die Position "
                "gehört zum anderen Teil des Abschlusses."
            )
        if not position.startswith("bs."):
            side = None
    row = session.get(EBalanceAccountPosition, account_id)
    before = (
        {"debit_position": row.debit_position, "credit_position": row.credit_position}
        if row is not None
        else {"debit_position": None, "credit_position": None}
    )
    after = {
        key: position if side in (None, key.removesuffix("_position")) else old
        for key, old in before.items()
    }
    if after == before:
        return row
    if not any(after.values()):
        session.delete(row)
        row = None
    elif row is None:
        row = EBalanceAccountPosition(
            account_id=account.id,
            tenant_id=account.tenant_id,
            company_id=company_id,
            **after,
        )
        session.add(row)
    else:
        row.debit_position = after["debit_position"]
        row.credit_position = after["credit_position"]
    session.flush()
    log_audit_event(
        session=session,
        tenant_id=account.tenant_id,
        company_id=company_id,
        entity_type="e_balance_account_position",
        entity_id=str(account.id),
        action="updated",
        changed_by=changed_by,
        payload={"account_code": account.code, "before": before, "after": after},
    )
    session.commit()
    return row


def filed_e_balance_sheet(session: Session, fiscal_year_id: int) -> EBalanceSheet | None:
    return session.scalar(
        select(EBalanceSheet)
        .where(
            EBalanceSheet.fiscal_year_id == fiscal_year_id,
            EBalanceSheet.status == "uebermittelt",
        )
        .limit(1)
    )


def save_e_balance_sheet(
    *,
    session: Session,
    company_id: int,
    fiscal_year_id: int,
    values: Mapping[str, object],
    changed_by: str,
    confirmed: bool,
) -> EBalanceSheet:
    """Hält die geprüften Werte als neue Fassung fest."""
    if confirmed is not True:
        raise IncomeTaxError("Bitte bestätigen Sie, dass die Angaben geprüft und vollständig sind.")
    lock_company_for_snapshot(session, company_id)
    company, fiscal_year, _ = company_fiscal_year(session, company_id, fiscal_year_id)
    calculation = compute_e_balance_sheet(
        session=session, company_id=company_id, fiscal_year_id=fiscal_year_id, values=values
    )
    if filed_e_balance_sheet(session, fiscal_year_id) is not None:
        raise IncomeTaxConflict(
            f"Die E-Bilanz {fiscal_year.label} ist schon übermittelt. Berichtigungen bildet "
            f"OpenBuchhaltung nicht ab. {KIND.elsewhere}"
        )
    versions = e_balance_versions(session, fiscal_year_id)
    if versions and versions[0].calculation == calculation:
        raise IncomeTaxConflict(
            f"Die E-Bilanz {fiscal_year.label} ist mit genau diesen Werten schon festgehalten."
        )
    item = EBalanceSheet(
        tenant_id=company.tenant_id,
        company_id=company.id,
        fiscal_year_id=fiscal_year.id,
        period_label=fiscal_year.label,
        date_from=fiscal_year.start_date,
        date_to=fiscal_year.end_date,
        version=versions[0].version + 1 if versions else 1,
        calculation=calculation,
        status="erstellt",
        created_by=changed_by,
    )
    session.add(item)
    try:
        session.flush()
        log_audit_event(
            session=session,
            tenant_id=company.tenant_id,
            company_id=company.id,
            entity_type="e_balance_sheet",
            entity_id=str(item.id),
            action="created",
            changed_by=changed_by,
            payload={
                "period_label": item.period_label,
                "version": item.version,
                "fiscal_year_id": fiscal_year.id,
                "calculation": calculation,
            },
        )
        session.commit()
    except IntegrityError as exc:
        session.rollback()
        raise IncomeTaxConflict(
            "Die E-Bilanz wurde gerade in einem anderen Fenster festgehalten."
        ) from exc
    session.refresh(item)
    return item


def e_balance_filing_problem(session: Session, item: EBalanceSheet) -> str | None:
    """Warum diese Fassung nicht verbindlich übermittelt werden darf (sonst ``None``)."""
    if problem := e_balance_ledger_problem(session, item):
        return problem
    versions = e_balance_versions(session, item.fiscal_year_id)
    if versions and versions[0].id != item.id:
        return "Für dieses Wirtschaftsjahr gibt es eine neuere Fassung der E-Bilanz."
    filed = filed_e_balance_sheet(session, item.fiscal_year_id)
    if filed is not None and filed.id != item.id:
        return f"Für {item.period_label} ist schon eine E-Bilanz übermittelt."
    if not item.fiscal_year.is_closed:
        return (
            f"Das Wirtschaftsjahr {item.period_label} ist noch nicht abgeschlossen. Verbindlich "
            "senden geht erst nach dem Jahresabschluss."
        )
    return _changed(session, item)


def serialize_e_balance_sheet(item: EBalanceSheet, *, details: bool = True) -> dict[str, object]:
    result: dict[str, object] = {
        "id": item.id,
        "company_id": item.company_id,
        "fiscal_year_id": item.fiscal_year_id,
        "period_label": item.period_label,
        "date_from": item.date_from.isoformat(),
        "date_to": item.date_to.isoformat(),
        "version": item.version,
        "status": item.status,
        "taxonomy": item.calculation["taxonomy"],
        "total": item.calculation["values"].get(ASSETS, "0.00"),
        "net_income": item.calculation["values"][NET_INCOME],
        **(
            {"accounting_standard": item.calculation["accounting_standard"]}
            if "accounting_standard" in item.calculation
            else {}
        ),
        "created_at": item.created_at.isoformat(),
        "created_by": item.created_by,
    }
    if details:
        result["calculation"] = item.calculation
    return result
