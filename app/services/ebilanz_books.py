"""Zahlen der Buchhaltung für die E-Bilanz: Salden, Zuordnung, Anlagen und Eigenkapital."""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field, fields, replace
from datetime import date, timedelta
from decimal import Decimal

from sqlalchemy import exists, func, select
from sqlalchemy.orm import Session

from app.services.annual_declaration import amount_text, german_amount
from app.services.asset_tax_rules import (
    asset_tax_valuations,
    disposal_gaps,
    movements_by_year,
    signed_amount,
    tax_disposal_date,
)
from app.services.ebilanz_taxonomy import (
    APPROPRIATION,
    BALANCING_CURRENT,
    BALANCING_PREVIOUS,
    CHARTS,
    EQUITY,
    FIXED_ASSETS,
    NET_INCOME,
    UNSUPPORTED_REASONS,
    Position,
    account_range,
    is_part_of,
    position_for_version,
    positions,
)
from app.services.journal_entries import CARRYFORWARD_SOURCES, SOURCE_CARRYFORWARD
from app.services.reports import (
    account_balance_rows,
    balance_sheet_conditions,
    income_statement_conditions,
)
from app.services.tax_profit import ZERO
from domain.models import (
    Account,
    AssetTaxValuation,
    EBalanceAccountPosition,
    FiscalYear,
    FixedAsset,
    JournalEntry,
    JournalEntryLine,
)
from domain.services.depreciation import SAMMELPOSTEN, SAMMELPOSTEN_YEARS

BALANCE_TYPES = frozenset({"asset", "liability", "equity"})
RETAINED_EARNINGS = "bs.eqLiab.equity.retainedEarnings"
# Diese Positionen rechnet OpenBuchhaltung selbst.
COMPUTED_POSITIONS = frozenset(
    {
        "bs.eqLiab.equity.netIncome",
        "bs.eqLiab.equity.profitLoss",
        "bs.eqLiab.equity.deficitNotCoveredByCapital",
        f"{APPROPRIATION}.netIncome",
        BALANCING_PREVIOUS,
        BALANCING_CURRENT,
    }
)
# Die Unterposition für GmbH-Gesellschafter gilt auch für die UG, nicht aber für AG und SE.
_GMBH_FORMS = frozenset({"gmbh", "ug"})
_GMBH_SUFFIX = ".gmbh"


@dataclass(frozen=True, slots=True)
class AccountBalance:
    account_id: int
    code: str
    name: str
    account_type: str
    # Soll minus Haben.
    balance: Decimal

    @property
    def side(self) -> str:
        return "debit" if self.balance > 0 else "credit"

    @property
    def title(self) -> str:
        side = "Soll" if self.balance > 0 else "Haben"
        return f"Konto {self.code} {self.name} ({side} {german_amount(abs(self.balance))} €)"


@dataclass(frozen=True, slots=True)
class TaxDifferences:
    """Unterschiede der Steuerbilanz zur Handelsbilanz laut Steuerbuch (ADR-016)."""

    # Bilanzkonten zum Ende des Vorjahres; der Eröffnungsunterschied zählt dazu.
    opening: tuple[AccountBalance, ...]
    # Bewegung des Wirtschaftsjahres auf Bilanz- und Erfolgskonten.
    current: tuple[AccountBalance, ...]
    # Steuerlicher Ausgleichsposten: letzter Stichtag und laufendes Jahr.
    previous_effect: Decimal
    current_effect: Decimal

    @property
    def exist(self) -> bool:
        return bool(self.opening or self.current)


@dataclass(frozen=True, slots=True)
class AssignedAccount:
    account: AccountBalance
    position: str
    # Eigene Zuordnung der Gesellschaft statt des Vorschlags.
    custom: bool = False


@dataclass(slots=True)
class Assignment:
    rows: list[AssignedAccount] = field(default_factory=list)
    # Konten, die das Festhalten blockieren, mit Grund.
    open_accounts: list[tuple[AccountBalance, str]] = field(default_factory=list)


def selectable_positions(version: str) -> list[Position]:
    """Positionen, denen sich Konten zuordnen lassen."""
    return [
        item
        for item in positions(version).values()
        if item.selectable
        and item.name not in COMPUTED_POSITIONS
        and item.name.startswith(("bs.", "is.", f"{APPROPRIATION}."))
    ]


def _with_differences(
    balances: Iterable[AccountBalance], *differences: Iterable[AccountBalance]
) -> list[AccountBalance]:
    """Salden des Hauptbuchs zuzüglich Steuerbuch, auch für Konten, die nur dort vorkommen."""
    result = {row.account_id: row for row in balances}
    for rows in differences:
        for row in rows:
            known = result.get(row.account_id)
            result[row.account_id] = (
                replace(known, balance=known.balance + row.balance) if known else row
            )
    return [row for row in result.values() if row.balance != 0]


def account_balances(
    session: Session, fiscal_year: FiscalYear, tax: TaxDifferences | None = None
) -> list[AccountBalance]:
    """Bilanzkonten zum Stichtag und Erfolgskonten des Wirtschaftsjahres, ohne Nullsalden.

    Mit ``tax`` sind es die Salden der Steuerbilanz.
    """
    company_id = fiscal_year.company_id
    conditions, _ = balance_sheet_conditions(
        session=session,
        company_id=company_id,
        as_of=fiscal_year.end_date,
        include_closing_entries=True,
    )
    closing = account_balance_rows(
        session,
        company_id,
        date_from=None,
        date_to=fiscal_year.end_date,
        conditions=conditions,
    )
    income = account_balance_rows(
        session,
        company_id,
        date_from=fiscal_year.start_date,
        date_to=fiscal_year.end_date,
        conditions=income_statement_conditions(include_closing_entries=True),
    )
    rows = [row for row in closing if row["account_type"] in BALANCE_TYPES] + [
        row for row in income if row["account_type"] not in BALANCE_TYPES
    ]
    balances = [
        AccountBalance(
            account_id=row["account_id"],
            code=row["code"],
            name=row["name"],
            account_type=row["account_type"],
            balance=row["debit_total"] - row["credit_total"],
        )
        for row in rows
    ]
    if tax is not None:
        balances = _with_differences(balances, tax.opening, tax.current)
    return sorted((row for row in balances if row.balance != 0), key=lambda row: row.code)


def custom_positions(session: Session, company_id: int) -> dict[int, EBalanceAccountPosition]:
    return {
        row.account_id: row
        for row in session.scalars(
            select(EBalanceAccountPosition).where(EBalanceAccountPosition.company_id == company_id)
        )
    }


def fits_account_type(position: str, account_type: str) -> bool:
    # Eigenkapital des SKR03 (08xx) trägt im SKR04 die Nummern der Finanzanlagen.
    if account_type == "equity" and is_part_of(position, FIXED_ASSETS):
        return False
    return position.startswith("bs.") == (account_type in BALANCE_TYPES)


class AccountMapper:
    """Findet zu Konto und Saldoseite die Position: eigene Zuordnung vor dem Vorschlag."""

    def __init__(
        self,
        *,
        chart: str,
        version: str,
        legal_form: str,
        custom: Mapping[int, EBalanceAccountPosition],
    ) -> None:
        self.chart = chart
        self.version = version
        self.legal_form = legal_form
        self.custom = custom

    def _for_legal_form(self, name: str) -> str:
        if name.endswith(_GMBH_SUFFIX) and self.legal_form not in _GMBH_FORMS:
            return name.removesuffix(_GMBH_SUFFIX) + ".misc"
        return name

    def custom_position(self, account: AccountBalance, side: str) -> str | None:
        row = self.custom.get(account.account_id)
        return getattr(row, f"{side}_position") if row is not None else None

    def group(self, account: AccountBalance) -> str | None:
        """Gruppe, deren Salden zusammen eine Forderung oder Verbindlichkeit ergeben."""
        if account.account_id in self.custom:
            return None
        found = account_range(self.chart, account.code)
        return found.group if found else None

    def suggested(self, account: AccountBalance, side: str) -> tuple[str | None, str | None]:
        """Position laut Kontenrahmen oder der Grund, warum es keine gibt."""
        found = account_range(self.chart, account.code)
        chart = CHARTS[self.chart]
        if found is None:
            return None, f"Für diese Nummer enthält die Zuordnung des {chart} keine Position."
        if found.hint:
            return None, UNSUPPORTED_REASONS[found.hint]
        name = found.debit_position if side == "debit" else found.credit_position
        if name is None:
            word = "Soll" if side == "debit" else "Haben"
            return None, f"Ein Saldo im {word} ist für dieses Konto des {chart} nicht vorgesehen."
        name = self._for_legal_form(position_for_version(name, self.version))
        if not fits_account_type(name, account.account_type):
            return None, (
                f"Die Kontoart passt nicht zur Bedeutung dieser Nummer im {chart}. Bitte den "
                "Kontenrahmen und die Kontoart prüfen."
            )
        return name, None

    def position(self, account: AccountBalance, side: str) -> tuple[str | None, str | None]:
        custom = self.custom_position(account, side)
        if custom is None:
            return self.suggested(account, side)
        name = position_for_version(custom, self.version)
        if name not in positions(self.version):
            return None, "Die eigene Zuordnung gibt es in dieser Taxonomie nicht."
        if not fits_account_type(name, account.account_type):
            return None, "Die eigene Zuordnung passt nicht zur Kontoart."
        return name, None

    def assign(self, accounts: Iterable[AccountBalance]) -> Assignment:
        result = Assignment()
        accounts = list(accounts)
        group_totals: dict[str, Decimal] = defaultdict(lambda: ZERO)
        for account in accounts:
            if group := self.group(account):
                group_totals[group] += account.balance
        for account in accounts:
            group = self.group(account)
            total = group_totals[group] if group else account.balance
            side = "credit" if total < 0 else "debit"
            position, reason = self.position(account, side)
            if position is None:
                result.open_accounts.append((account, reason or ""))
            else:
                custom = self.custom_position(account, side) is not None
                result.rows.append(AssignedAccount(account, position, custom))
        return result


def suggest_chart(accounts: Iterable[AccountBalance], version: str) -> str | None:
    """Der Kontenrahmen, zu dem mehr Konten nach Nummer und Kontoart passen; sonst ``None``."""
    accounts = list(accounts)
    scores = {
        chart: len(
            AccountMapper(chart=chart, version=version, legal_form="gmbh", custom={})
            .assign(accounts)
            .rows
        )
        for chart in CHARTS
    }
    best = max(scores.values(), default=0)
    winners = [chart for chart, score in scores.items() if score == best]
    return winners[0] if best and len(winners) == 1 else None


def totals_by_position(rows: Iterable[tuple[str, Decimal]], version: str) -> dict[str, Decimal]:
    """Summiert die untersten Positionen bis zu den Oberpositionen auf."""
    tree = positions(version)
    totals: dict[str, Decimal] = defaultdict(lambda: ZERO)
    for name, amount in rows:
        current: str | None = name
        while current is not None:
            totals[current] += amount
            amount *= tree[current].weight
            current = tree[current].parent
    return dict(totals)


# --- Vorjahr und Eigenkapital -------------------------------------------------------------------


def has_earlier_entries(session: Session, fiscal_year: FiscalYear) -> bool:
    return bool(
        session.scalar(
            select(
                exists().where(
                    JournalEntry.company_id == fiscal_year.company_id,
                    JournalEntry.entry_date < fiscal_year.start_date,
                )
            )
        )
    )


def opening_balances(
    session: Session, fiscal_year: FiscalYear, tax: TaxDifferences | None = None
) -> list[AccountBalance]:
    """Salden zum Ende des Vorjahres, einschließlich des Ergebnisvortrags."""
    rows = account_balance_rows(
        session,
        fiscal_year.company_id,
        date_from=None,
        date_to=fiscal_year.start_date - timedelta(days=1),
        conditions=[JournalEntry.source != SOURCE_CARRYFORWARD],
    )
    balances = [
        AccountBalance(
            account_id=row["account_id"],
            code=row["code"],
            name=row["name"],
            account_type=row["account_type"],
            balance=row["debit_total"] - row["credit_total"],
        )
        for row in rows
    ]
    if tax is not None:
        return _with_differences(balances, tax.opening)
    return [row for row in balances if row.balance != 0]


@dataclass(frozen=True, slots=True)
class LineSum:
    """Summe eines Kontos innerhalb einer Buchung."""

    entry_id: int
    entry_date: date
    account_id: int
    debit: Decimal
    credit: Decimal


def year_lines(
    session: Session, fiscal_year: FiscalYear, account_ids: Iterable[int]
) -> list[LineSum]:
    rows = session.execute(
        select(
            JournalEntry.id,
            JournalEntry.entry_date,
            JournalEntryLine.account_id,
            func.sum(JournalEntryLine.debit_amount),
            func.sum(JournalEntryLine.credit_amount),
        )
        .join(JournalEntryLine, JournalEntryLine.journal_entry_id == JournalEntry.id)
        .where(
            JournalEntry.company_id == fiscal_year.company_id,
            JournalEntry.entry_date.between(fiscal_year.start_date, fiscal_year.end_date),
            JournalEntry.source.notin_(CARRYFORWARD_SOURCES),
            JournalEntryLine.account_id.in_(list(account_ids)),
        )
        .group_by(JournalEntry.id, JournalEntry.entry_date, JournalEntryLine.account_id)
        .order_by(JournalEntry.id)
    )
    return [
        LineSum(entry_id, entry_date, account_id, debit or ZERO, credit or ZERO)
        for entry_id, entry_date, account_id, debit, credit in rows
    ]


@dataclass(frozen=True, slots=True)
class EquityMovements:
    previous: Decimal
    distributions: Decimal
    contributions: Decimal


def all_accounts(session: Session, company_id: int) -> list[AccountBalance]:
    return [
        AccountBalance(account.id, account.code, account.name, account.account_type, ZERO)
        for account in session.scalars(select(Account).where(Account.company_id == company_id))
    ]


def accounts_under(
    mapper: AccountMapper, accounts: Iterable[AccountBalance], prefixes: tuple[str, ...]
) -> dict[int, str]:
    """Konten, deren Position unter einer der Oberpositionen liegt."""
    result = {}
    for account in accounts:
        for side in ("debit", "credit"):
            name, _ = mapper.position(account, side)
            if name and any(is_part_of(name, prefix) for prefix in prefixes):
                result[account.account_id] = name
                break
    return result


def equity_movements(
    session: Session,
    fiscal_year: FiscalYear,
    mapper: AccountMapper,
    *,
    earlier_entries: bool,
    founded: bool,
    tax: TaxDifferences | None = None,
) -> EquityMovements:
    """Vorschlag für den Betriebsvermögensvergleich.

    Ohne Buchungen vor dem Wirtschaftsjahr gelten die Buchungen des ersten Tages als
    Eröffnungsbilanz, außer im Gründungsjahr. Umbuchungen innerhalb des Eigenkapitals heben sich
    je Buchung auf, auch von einem Eigenkapitalkonto, das der Kontenrahmen nicht kennt. Mit
    Steuerbuch zählt der Ausgleichsposten zum Eigenkapital des Vorjahres.
    """
    accounts = all_accounts(session, fiscal_year.company_id)
    equity = set(accounts_under(mapper, accounts, (EQUITY, APPROPRIATION)))
    # Ohne Position entscheidet die Kontoart, etwa bei Altkonten aus einem anderen Kontenrahmen.
    # Haben sie am Stichtag noch einen Saldo, sperrt sie schon die Zuordnung.
    equity |= {
        account.account_id
        for account in accounts
        if account.account_type == "equity"
        and all(mapper.position(account, side)[0] is None for side in ("debit", "credit"))
    }
    previous = distributions = contributions = ZERO
    if earlier_entries:
        previous = -sum(
            (row.balance for row in opening_balances(session, fiscal_year)
             if row.account_id in equity),
            ZERO,
        )
    changes: dict[int, Decimal] = defaultdict(lambda: ZERO)
    first_day: set[int] = set()
    for line in year_lines(session, fiscal_year, equity):
        changes[line.entry_id] += line.credit - line.debit
        if line.entry_date == fiscal_year.start_date:
            first_day.add(line.entry_id)
    for entry_id, change in changes.items():
        if entry_id in first_day and not earlier_entries and not founded:
            previous += change
        elif change < 0:
            distributions -= change
        else:
            contributions += change
    if tax is not None:
        previous += tax.previous_effect
    return EquityMovements(previous, distributions, contributions)


# --- Anlagenspiegel -----------------------------------------------------------------------------


@dataclass(slots=True)
class AssetRow:
    """Entwicklung einer Anlageposition im Wirtschaftsjahr (Bruttomethode)."""

    cost_start: Decimal = ZERO
    cost_additions: Decimal = ZERO
    cost_disposals: Decimal = ZERO
    cost_transfers: Decimal = ZERO
    depreciation_start: Decimal = ZERO
    depreciation_regular: Decimal = ZERO
    depreciation_extraordinary: Decimal = ZERO
    depreciation_special: Decimal = ZERO
    deduction_7g: Decimal = ZERO
    deduction_6b: Decimal = ZERO
    depreciation_disposals: Decimal = ZERO
    depreciation_transfers: Decimal = ZERO
    write_ups: Decimal = ZERO

    @property
    def cost_end(self) -> Decimal:
        return self.cost_start + self.cost_additions - self.cost_disposals + self.cost_transfers

    @property
    def depreciation_year(self) -> Decimal:
        return (
            self.depreciation_regular
            + self.depreciation_extraordinary
            + self.depreciation_special
            + self.deduction_7g
            + self.deduction_6b
        )

    @property
    def depreciation_end(self) -> Decimal:
        return (
            self.depreciation_start
            + self.depreciation_year
            - self.depreciation_disposals
            + self.depreciation_transfers
        )

    @property
    def book_value_start(self) -> Decimal:
        return self.cost_start - self.depreciation_start

    @property
    def book_value_end(self) -> Decimal:
        return self.cost_end - self.depreciation_end + self.write_ups

    def add(self, other: AssetRow) -> None:
        for name in ASSET_FIELDS:
            setattr(self, name, getattr(self, name) + getattr(other, name))

    def as_json(self) -> dict[str, str]:
        return {name: amount_text(getattr(self, name)) for name in ASSET_FIELDS}


ASSET_FIELDS = tuple(item.name for item in fields(AssetRow))
# Nur Umbuchungen dürfen negativ sein.
SIGNED_ASSET_FIELDS = frozenset({"cost_transfers", "depreciation_transfers"})


def _register_row(asset: FixedAsset, fiscal_year: FiscalYear) -> AssetRow | None:
    """Entwicklung eines Anlageguts laut Anlagenbuchhaltung; ``None`` ohne Bezug zum Jahr."""
    start, end = fiscal_year.start_date, fiscal_year.end_date
    if asset.acquisition_date > end:
        return None
    if asset.disposal_date is not None and asset.disposal_date < start:
        return None
    row = AssetRow()
    if asset.acquisition_date < start:
        row.cost_start = asset.acquisition_cost
    else:
        row.cost_additions = asset.acquisition_cost
    for entry in asset.depreciation_entries:
        if entry.kind == "abgang" or entry.depreciation_date > end:
            continue
        if entry.depreciation_date < start:
            row.depreciation_start += entry.amount
        elif entry.kind == "planmaessig":
            row.depreciation_regular += entry.amount
        else:
            row.depreciation_extraordinary += entry.amount
    if asset.disposal_date is not None and asset.disposal_date <= end:
        row.cost_disposals = asset.acquisition_cost
        row.depreciation_disposals = row.depreciation_start + row.depreciation_year
    return row


def _tax_register_row(valuation: AssetTaxValuation, fiscal_year: FiscalYear) -> AssetRow | None:
    """Entwicklung eines Guts mit eigenen steuerlichen Werten, aus den gebuchten Bewegungen."""
    asset, year = valuation.fixed_asset, fiscal_year.start_date.year
    gaps = [(left.year, back.year) for left, back in disposal_gaps(valuation)]
    disposed = tax_disposal_date(valuation)
    last_year = disposed.year if disposed else None
    if valuation.method == SAMMELPOSTEN and asset.disposal_date is not None:
        # Der Sammelposten läuft steuerlich weiter; das Gut verlässt ihn erst mit dem letzten Jahr.
        last_year = max(
            valuation.acquisition_date.year + SAMMELPOSTEN_YEARS - 1, asset.disposal_date.year
        )
    if asset.acquisition_date > fiscal_year.end_date:
        return None
    if any(left < year < back for left, back in gaps):
        return None
    if last_year is not None and year > last_year:
        return None

    row = AssetRow()
    for booked_year, movements in movements_by_year(valuation).items():
        for item in movements:
            if booked_year > year or item.kind in ("disposal", "disposal_reversal"):
                continue
            if booked_year < year:
                row.depreciation_start += signed_amount(item.kind, item.amount)
            else:
                name = _MOVEMENT_FIELDS[item.kind]
                setattr(row, name, getattr(row, name) + item.amount)
    if asset.acquisition_date >= fiscal_year.start_date:
        row.cost_additions = asset.acquisition_cost
    elif any(back == year for _, back in gaps):
        # Der Storno eines Abgangs aus einem Vorjahr bringt den damaligen Buchwert zurück.
        row.cost_additions = asset.acquisition_cost - row.depreciation_start
        row.depreciation_start = ZERO
    else:
        row.cost_start = asset.acquisition_cost
    if year == last_year or any(left == year for left, _ in gaps):
        row.cost_disposals = row.cost_end
        row.depreciation_disposals = row.depreciation_end - row.write_ups
    return row


_MOVEMENT_FIELDS = {
    "planned": "depreciation_regular",
    "special": "depreciation_special",
    "cost_reduction": "deduction_7g",
    "extraordinary": "depreciation_extraordinary",
    "lower_value": "depreciation_extraordinary",
    "write_up": "write_ups",
}


def _add_tax_differences(
    result: dict[str, AssetRow], asset_positions: Mapping[int, str], tax: TaxDifferences
) -> None:
    """Von Hand erfasste Unterschiede auf Konten ohne Anlagenbuchhaltung, als Vorschlag."""
    for rows, lower, higher in (
        (tax.opening, "depreciation_start", "cost_start"),
        (tax.current, "depreciation_extraordinary", "write_ups"),
    ):
        for item in rows:
            if position := asset_positions.get(item.account_id):
                row, name = result[position], lower if item.balance < 0 else higher
                setattr(row, name, getattr(row, name) + abs(item.balance))


def asset_schedule_proposal(
    session: Session,
    fiscal_year: FiscalYear,
    mapper: AccountMapper,
    *,
    earlier_entries: bool,
    founded: bool,
    tax: TaxDifferences | None = None,
) -> dict[str, AssetRow]:
    """Anlagenspiegel aus der Anlagenbuchhaltung, sonst aus den Bewegungen des Kontos.

    Mit ``tax`` gelten für Güter mit steuerlicher Bewertung deren Werte.
    """
    accounts = {row.account_id: row for row in all_accounts(session, fiscal_year.company_id)}
    asset_positions = accounts_under(mapper, accounts.values(), (FIXED_ASSETS,))
    result: dict[str, AssetRow] = defaultdict(AssetRow)
    registered: set[int] = set()
    valuations = {}
    if tax is not None:
        valuations = {
            item.fixed_asset_id: item
            for item in asset_tax_valuations(session, fiscal_year.company_id)
            if item.acquisition_date <= fiscal_year.end_date
        }
    for asset in session.scalars(
        select(FixedAsset).where(
            FixedAsset.company_id == fiscal_year.company_id, FixedAsset.status != "cancelled"
        )
    ):
        position = asset_positions.get(asset.asset_account_id)
        valuation = valuations.get(asset.id)
        row = (
            _tax_register_row(valuation, fiscal_year)
            if valuation is not None
            else _register_row(asset, fiscal_year)
        )
        if position is None or row is None:
            continue
        registered.add(asset.asset_account_id)
        result[position].add(row)

    others = asset_positions.keys() - registered
    if earlier_entries:
        for opening in opening_balances(session, fiscal_year):
            if opening.account_id in others:
                result[asset_positions[opening.account_id]].cost_start += opening.balance
    for line in year_lines(session, fiscal_year, others):
        row = result[asset_positions[line.account_id]]
        opening_day = line.entry_date == fiscal_year.start_date
        if opening_day and not earlier_entries and not founded:
            row.cost_start += line.debit - line.credit
        else:
            row.cost_additions += line.debit
            row.cost_disposals += line.credit
    if tax is not None:
        _add_tax_differences(
            result, {key: asset_positions[key] for key in others}, tax
        )
    order = {name: index for index, name in enumerate(positions(mapper.version))}
    return {name: result[name] for name in sorted(result, key=order.__getitem__)}


def net_income_accounts(rows: Iterable[AssignedAccount]) -> Decimal:
    """Jahresüberschuss (Haben minus Soll) der Konten der Gewinn- und Verlustrechnung."""
    return -sum(
        (row.account.balance for row in rows if is_part_of(row.position, NET_INCOME)), ZERO
    )
