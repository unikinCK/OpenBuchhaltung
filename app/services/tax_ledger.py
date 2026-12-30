"""Steuerbuch: Unterschiede der Steuerbilanz zur Handelsbilanz (ADR-016).

Das Hauptbuch bleibt die Handelsbilanz und wird hier nur gelesen. Das Steuerbuch hält allein die
Unterschiede. Steuerbilanzwert eines Kontos = Saldo im Hauptbuch + Summe seiner Sätze. Bilanzkonten
summieren sich über die Jahre, Erfolgskonten zählen nur in ihrem Jahr. Der steuerliche
Ausgleichsposten wird daraus gerechnet und nie gebucht.
"""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Iterable, Mapping
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session, selectinload

from app.services.asset_tax_rules import (
    asset_label,
    asset_tax_issues,
    asset_tax_valuations,
    commercial_depreciation,
    has_tax_valuation,
    tax_years,
)
from app.services.audit_log import log_audit_event
from app.services.company_lock import lock_company_for_snapshot
from app.services.reports import balance_sheet_for_company, income_statement_for_company
from app.services.tax_ledger_rules import (
    ASSET_KIND,
    BALANCE_TYPES,
    MANUAL_TOPICS,
    OFF_BALANCE_TOPICS,
    OPENING_KIND,
    OTHER_KIND,
    TOPICS,
    TaxLedgerError,
    ledger_spans,
    ledger_switches,
    off_balance_problem,
    span_for,
)
from app.services.tax_ledger_seal import (
    active_closing,
    check_year_open,
    closed_fiscal_years,
    in_effect,
)
from domain.formatting import format_amount
from domain.models import (
    Account,
    AssetTaxMovement,
    AssetTaxValuation,
    Company,
    EBalanceSheet,
    FiscalYear,
    FixedAsset,
    IncomeTaxReturn,
    TaxAdjustment,
    TaxAdjustmentAsset,
    TaxAdjustmentLine,
    TaxLedgerYear,
)
from domain.services.depreciation import DepreciationError

ZERO = Decimal("0.00")
MAX_AMOUNT = Decimal("999999999999.99")
TEXT_LIMIT = 255
REASON_LIMIT = 4000
MAX_LINES = 50
REVENUE_TYPES = {"revenue", "income"}


class TaxLedgerNotFound(TaxLedgerError):
    """Gesellschaft, Wirtschaftsjahr oder Satz gibt es nicht."""


class TaxLedgerStale(TaxLedgerError):
    """Sätze zu Anlagegütern fehlen oder sind veraltet; Auswertungen wären falsch."""

    def __init__(self, problems: list[str]) -> None:
        self.problems = problems
        super().__init__(
            "Auswertung gesperrt, weil steuerliche Abschreibungen fehlen oder veraltet sind: "
            + " ".join(problems)
        )


# --- Prüfen der Eingaben ------------------------------------------------------------------------


def _text(value: object, label: str, limit: int) -> str:
    if not isinstance(value, str) or not value.strip():
        raise TaxLedgerError(f"{label} ist Pflicht.")
    text = value.strip()
    if len(text) > limit:
        raise TaxLedgerError(f"{label} darf höchstens {limit} Zeichen lang sein.")
    return text


def _amount(value: object, label: str) -> Decimal:
    if value is None or value == "":
        return ZERO
    try:
        amount = Decimal(str(value).strip())
    except InvalidOperation as exc:
        raise TaxLedgerError(f"{label} ist keine gültige Zahl.") from exc
    if not amount.is_finite():
        raise TaxLedgerError(f"{label} ist keine gültige Zahl.")
    if abs(amount) > MAX_AMOUNT:
        raise TaxLedgerError(f"{label} ist zu groß.")
    rounded = amount.quantize(ZERO)
    if rounded != amount:
        raise TaxLedgerError(f"{label} hat mehr als zwei Nachkommastellen.")
    return rounded


def _company(session: Session, company_id: int) -> Company:
    company = session.get(Company, company_id)
    if company is None:
        raise TaxLedgerNotFound("Gesellschaft nicht gefunden.")
    return company


def _fiscal_year(session: Session, company: Company, fiscal_year_id: int) -> FiscalYear:
    fiscal_year = session.get(FiscalYear, fiscal_year_id)
    if fiscal_year is None or fiscal_year.company_id != company.id:
        raise TaxLedgerNotFound("Wirtschaftsjahr nicht gefunden.")
    return fiscal_year


def _check_supported(company: Company, fiscal_year: FiscalYear) -> None:
    if company.currency_code != "EUR":
        raise TaxLedgerError("Das Steuerbuch setzt eine Buchhaltung in Euro voraus.")
    start, end = fiscal_year.start_date, fiscal_year.end_date
    if (end.month, end.day) != (12, 31) or start.year != end.year:
        raise TaxLedgerError(
            f"Das Steuerbuch setzt voraus, dass das Wirtschaftsjahr am 31.12. endet. "
            f"{fiscal_year.label} weicht davon ab."
        )


# --- Ein- und Ausschalten -----------------------------------------------------------------------


def tax_ledger_status(session: Session, company_id: int) -> dict[str, object]:
    """Ab welchen Wirtschaftsjahren die Gesellschaft ein Steuerbuch führt."""
    spans = ledger_spans(session, company_id)
    return {
        "company_id": company_id,
        "enabled": bool(spans) and spans[-1].end is None,
        "spans": [
            {
                "from_fiscal_year_id": span.start.id,
                "from_label": span.start.label,
                "until_before_fiscal_year_id": span.end.id if span.end else None,
                "until_before_label": span.end.label if span.end else None,
            }
            for span in spans
        ],
    }


def filed_labels(session: Session, company_id: int, fiscal_year: FiscalYear) -> list[str]:
    """Ab dem Jahr verbindlich abgegebene Meldungen; das Steuerbuch darf sie nicht mehr ändern."""
    names = {
        "corporate_income": "Körperschaftsteuererklärung",
        "trade_tax": "Gewerbesteuererklärung",
    }
    labels = [
        f"{names.get(tax_type, 'Steuererklärung')} {label}"
        for tax_type, label in session.execute(
            select(IncomeTaxReturn.tax_type, IncomeTaxReturn.period_label)
            .where(
                IncomeTaxReturn.company_id == company_id,
                IncomeTaxReturn.status == "uebermittelt",
                IncomeTaxReturn.date_to >= fiscal_year.start_date,
            )
            .order_by(IncomeTaxReturn.date_to, IncomeTaxReturn.id)
        )
    ]
    labels += [
        f"E-Bilanz {label}"
        for label in session.scalars(
            select(EBalanceSheet.period_label)
            .where(
                EBalanceSheet.company_id == company_id,
                EBalanceSheet.status == "uebermittelt",
                EBalanceSheet.date_to >= fiscal_year.start_date,
            )
            .order_by(EBalanceSheet.date_to, EBalanceSheet.id)
        )
    ]
    return labels


def set_tax_ledger_year(
    *,
    session: Session,
    company_id: int,
    fiscal_year_id: int,
    enabled: bool,
    changed_by: str,
) -> dict[str, object]:
    """Schaltet das Steuerbuch ab einem Wirtschaftsjahr ein oder aus, jeweils samt Folgejahren."""
    if not isinstance(enabled, bool):
        raise TaxLedgerError("enabled muss true oder false sein.")
    lock_company_for_snapshot(session, company_id)
    company = _company(session, company_id)
    fiscal_year = _fiscal_year(session, company, fiscal_year_id)
    before = tax_ledger_status(session, company_id)
    start = fiscal_year.start_date
    active = span_for(session, company_id, start, start) is not None
    if active == enabled:
        state = "schon eingeschaltet" if enabled else "nicht eingeschaltet"
        raise TaxLedgerError(f"Für {fiscal_year.label} ist das Steuerbuch {state}.")

    if closed := [
        item.label for item in closed_fiscal_years(session, company_id) if item.start_date >= start
    ]:
        raise TaxLedgerError(
            f"Das Steuerbuch {', '.join(closed)} ist festgeschrieben. Ein- und Ausschalten geht "
            "erst nach dem Wiederöffnen."
        )

    switches = ledger_switches(session, company_id)
    later = [item for item in switches if item.fiscal_year.start_date >= start]
    if enabled:
        _check_supported(company, fiscal_year)
        if filed := filed_labels(session, company_id, fiscal_year):
            raise TaxLedgerError(
                f"Schon abgegeben: {', '.join(filed)}. Ein Steuerbuch ab {fiscal_year.label} "
                "würde diese Werte nachträglich ändern."
            )
        if _openings_from(session, company_id, fiscal_year):
            raise TaxLedgerError(
                "In einem späteren Jahr ist ein Eröffnungsunterschied erfasst. Er gehört in das "
                "erste Jahr des Steuerbuchs; bitte zuerst dort löschen."
            )
    else:
        _check_no_differences(session, company, fiscal_year)

    was_active_before = any(
        span.start.start_date < start and (span.end is None or start <= span.end.start_date)
        for span in ledger_spans(session, company_id)
    )
    for item in later:
        session.delete(item)
    session.flush()
    if was_active_before != enabled:
        session.add(
            TaxLedgerYear(
                tenant_id=company.tenant_id,
                company_id=company.id,
                fiscal_year_id=fiscal_year.id,
                is_enabled=enabled,
                created_by=changed_by,
            )
        )
        session.flush()
    after = tax_ledger_status(session, company_id)
    log_audit_event(
        session=session,
        tenant_id=company.tenant_id,
        company_id=company.id,
        entity_type="tax_ledger_year",
        entity_id=str(fiscal_year.id),
        action="enabled" if enabled else "disabled",
        changed_by=changed_by,
        payload={"period_label": fiscal_year.label, "before": before, "after": after},
    )
    session.commit()
    return after


def _openings_from(session: Session, company_id: int, fiscal_year: FiscalYear) -> bool:
    return (
        session.scalar(
            select(TaxAdjustment.id)
            .join(FiscalYear, FiscalYear.id == TaxAdjustment.fiscal_year_id)
            .where(
                TaxAdjustment.company_id == company_id,
                TaxAdjustment.kind == OPENING_KIND,
                in_effect(),
                FiscalYear.start_date >= fiscal_year.start_date,
            )
            .limit(1)
        )
        is not None
    )


def _check_no_differences(session: Session, company: Company, fiscal_year: FiscalYear) -> None:
    """Abschalten geht nur ohne Sätze ab diesem Jahr und wenn alle früheren sich aufheben."""
    open_accounts: dict[int, Decimal] = defaultdict(lambda: ZERO)
    names: dict[int, str] = {}
    for item in _adjustments(session, company.id):
        if item.fiscal_year.start_date >= fiscal_year.start_date:
            if item.content_hash is not None:
                raise TaxLedgerError(
                    f"Das Steuerbuch {item.fiscal_year.label} enthält festgeschriebene Sätze; sie "
                    "bleiben stehen, auch storniert. Abschalten geht erst ab einem späteren Jahr, "
                    "wenn alle Unterschiede null sind."
                )
            raise TaxLedgerError(
                f"Das Steuerbuch enthält noch Sätze für {item.fiscal_year.label}. Abschalten "
                "geht erst, wenn alle Unterschiede null sind."
            )
        for line in item.lines:
            if line.account.account_type in BALANCE_TYPES:
                open_accounts[line.account_id] += line.debit_amount - line.credit_amount
                names[line.account_id] = f"{line.account.code} {line.account.name}"
    _check_assets_finished(session, company, fiscal_year)
    remaining = sorted(names[key] for key, amount in open_accounts.items() if amount)
    if remaining:
        raise TaxLedgerError(
            "Abschalten geht erst, wenn alle Unterschiede null sind. Offen: "
            f"{', '.join(remaining)}."
        )


def _check_assets_finished(session: Session, company: Company, fiscal_year: FiscalYear) -> None:
    """Eigene steuerliche Werte wirken fort, bis beide Buchwerte auf Dauer gleich sind."""
    valuations = asset_tax_valuations(session, company.id)
    commercial = commercial_depreciation(session, [item.fixed_asset_id for item in valuations])
    year = fiscal_year.start_date.year
    open_assets = []
    for item in valuations:
        try:
            years = tax_years(item, commercial.get(item.fixed_asset_id, {}), year + 100)
        except DepreciationError:
            open_assets.append(asset_label(item.fixed_asset))
            continue
        later = [row for row in years if row.year >= year]
        if any(row.tax or row.tax_end != row.commercial_end for row in later):
            open_assets.append(asset_label(item.fixed_asset))
    if open_assets:
        raise TaxLedgerError(
            "Abschalten geht erst, wenn alle Unterschiede null sind. Eigene steuerliche Werte "
            f"haben noch: {', '.join(open_assets)}."
        )


# --- Sätze --------------------------------------------------------------------------------------


def topic_catalog() -> list[dict[str, object]]:
    return [
        {
            "kind": kind,
            "label": topic.label,
            "legal_basis": topic.legal_basis or None,
            "account_types": sorted(topic.account_types),
            "reversal": topic.reversal,
        }
        for kind, topic in MANUAL_TOPICS.items()
    ]


def _adjustments(
    session: Session, company_id: int, *, until: FiscalYear | None = None
) -> list[TaxAdjustment]:
    """Alle Sätze der Gesellschaft bis einschließlich ``until``, zeitlich geordnet."""
    query = (
        select(TaxAdjustment)
        .join(FiscalYear, FiscalYear.id == TaxAdjustment.fiscal_year_id)
        .where(TaxAdjustment.company_id == company_id)
        .options(
            selectinload(TaxAdjustment.lines).selectinload(TaxAdjustmentLine.account),
            selectinload(TaxAdjustment.fiscal_year),
            selectinload(TaxAdjustment.reversed_by),
            selectinload(TaxAdjustment.asset_link).selectinload(TaxAdjustmentAsset.fixed_asset),
            selectinload(TaxAdjustment.asset_movements)
            .selectinload(AssetTaxMovement.valuation)
            .selectinload(AssetTaxValuation.fixed_asset),
        )
        .order_by(FiscalYear.start_date, TaxAdjustment.id)
    )
    if until is not None:
        query = query.where(FiscalYear.start_date <= until.start_date)
    return list(session.scalars(query))


def list_tax_adjustments(
    session: Session, company_id: int, fiscal_year_id: int | None = None
) -> list[TaxAdjustment]:
    return [
        item
        for item in _adjustments(session, company_id)
        if fiscal_year_id is None or item.fiscal_year_id == fiscal_year_id
    ]


def equity_effect(item: TaxAdjustment) -> Decimal:
    """Wirkung auf das steuerliche Eigenkapital; außer bei der Eröffnung zugleich aufs Ergebnis."""
    return sum(
        (
            line.debit_amount - line.credit_amount
            for line in item.lines
            if line.account.account_type in BALANCE_TYPES
        ),
        ZERO,
    )


def adjustment_asset(item: TaxAdjustment) -> FixedAsset | None:
    """Das Anlagegut, das der Satz betrifft, bei gebildeten wie bei von Hand erfassten Sätzen.

    Ein stornierter gebildeter Satz hat keine Bewegungen mehr, aber seit dem Festschreiben die
    Zuordnung.
    """
    if item.asset_movements:
        return item.asset_movements[0].valuation.fixed_asset
    return item.asset_link.fixed_asset if item.asset_link else None


def serialize_tax_adjustment(item: TaxAdjustment) -> dict[str, object]:
    topic = TOPICS.get(item.kind)
    effect = equity_effect(item)
    opening = item.kind == OPENING_KIND
    asset = adjustment_asset(item)
    return {
        "id": item.id,
        "company_id": item.company_id,
        "fiscal_year_id": item.fiscal_year_id,
        "period_label": item.fiscal_year.label,
        "kind": item.kind,
        "kind_label": topic.label if topic else item.kind,
        "description": item.description,
        "legal_basis": item.legal_basis,
        "reason": item.reason,
        # Gebildet aus den steuerlichen Werten des Anlageguts und nur dort änderbar.
        "is_generated": item.kind == ASSET_KIND,
        "fixed_asset_id": asset.id if asset else None,
        "asset_number": asset.asset_number if asset else None,
        "no_fixed_asset": item.asset_link is not None and asset is None,
        "lines": [
            {
                "line_number": line.line_number,
                "account_code": line.account.code,
                "account_name": line.account.name,
                "account_type": line.account.account_type,
                "debit_amount": line.debit_amount,
                "credit_amount": line.credit_amount,
            }
            for line in item.lines
        ],
        "result_effect": ZERO if opening else effect,
        # Gerechnete Gegenseite des Eröffnungsunterschieds, nicht gebucht.
        "opening_balancing_item": effect if opening else None,
        # Festgeschrieben ist der Satz unveränderlich; korrigiert wird per Storno.
        "is_sealed": item.content_hash is not None,
        "sealed_at": item.sealed_at,
        "sealed_by": item.sealed_by,
        "reversal_of_id": item.reversal_of_id,
        "reversed_by_id": item.reversed_by.id if item.reversed_by else None,
        "created_at": item.created_at,
        "created_by": item.created_by,
        "updated_at": item.updated_at,
        "updated_by": item.updated_by,
    }


def _accounts_by_code(
    session: Session, company_id: int, codes: Iterable[str]
) -> dict[str, Account]:
    return {
        account.code: account
        for account in session.scalars(
            select(Account).where(Account.company_id == company_id, Account.code.in_(set(codes)))
        )
    }


def _parse_lines(
    session: Session,
    company: Company,
    kind: str,
    raw_lines: object,
    *,
    known_account_ids: frozenset[int] = frozenset(),
) -> list[TaxAdjustmentLine]:
    minimum = 1 if kind == OPENING_KIND else 2
    if not isinstance(raw_lines, (list, tuple)) or len(raw_lines) < minimum:
        needed = "eine Zeile" if minimum == 1 else "zwei Zeilen"
        raise TaxLedgerError(f"Ein Satz braucht mindestens {needed}.")
    if len(raw_lines) > MAX_LINES:
        raise TaxLedgerError(f"Ein Satz hat höchstens {MAX_LINES} Zeilen.")
    for number, raw in enumerate(raw_lines, start=1):
        if not isinstance(raw, Mapping) or not str(raw.get("account_code") or "").strip():
            raise TaxLedgerError(f"Zeile {number}: Die Kontonummer fehlt.")
    accounts = _accounts_by_code(
        session, company.id, (str(raw["account_code"]).strip() for raw in raw_lines)
    )
    lines: list[TaxAdjustmentLine] = []
    for number, raw in enumerate(raw_lines, start=1):
        code = str(raw["account_code"]).strip()
        account = accounts.get(code)
        if account is None:
            raise TaxLedgerError(f"Zeile {number}: Das Konto {code} gibt es nicht.")
        if not account.is_active and account.id not in known_account_ids:
            raise TaxLedgerError(f"Zeile {number}: Das Konto {code} ist inaktiv.")
        _check_account_type(number, account, kind)
        debit = _amount(raw.get("debit_amount"), f"Zeile {number}: Soll")
        credit = _amount(raw.get("credit_amount"), f"Zeile {number}: Haben")
        if debit < 0 or credit < 0 or (debit > 0) == (credit > 0):
            raise TaxLedgerError(
                f"Zeile {number}: Bitte einen positiven Betrag im Soll oder im Haben angeben."
            )
        lines.append(
            TaxAdjustmentLine(
                line_number=number, account=account, debit_amount=debit, credit_amount=credit
            )
        )
    if not any(line.account.account_type in BALANCE_TYPES for line in lines):
        raise TaxLedgerError(
            "Ein Satz im Steuerbuch ändert mindestens ein Bilanzkonto. Was nur das zu "
            "versteuernde Einkommen ändert, gehört in die Steuererklärung."
        )
    debit_total = sum((line.debit_amount for line in lines), ZERO)
    credit_total = sum((line.credit_amount for line in lines), ZERO)
    if kind != OPENING_KIND and debit_total != credit_total:
        raise TaxLedgerError(
            f"Soll und Haben sind nicht gleich: Soll {format_amount(debit_total)}, "
            f"Haben {format_amount(credit_total)}."
        )
    return lines


def _check_account_type(number: int, account: Account, kind: str) -> None:
    if account.account_type == "equity":
        raise TaxLedgerError(
            f"Zeile {number}: Eigenkapital ({account.code} {account.name}) bleibt in beiden "
            "Bilanzen gleich. Den Unterschied zeigt der steuerliche Ausgleichsposten, den das "
            "Programm selbst rechnet."
        )
    topic = TOPICS[kind]
    if account.account_type not in topic.account_types:
        hint = (
            " Erlaubt sind nur Aktiv- und Fremdkapitalkonten; die Gegenseite rechnet das Programm."
            if kind == OPENING_KIND
            else ""
        )
        raise TaxLedgerError(
            f"Zeile {number}: Konto {account.code} {account.name} passt nicht zu "
            f"„{topic.label}“.{hint}"
        )


def _lines_from_tax_value(
    session: Session,
    company: Company,
    fiscal_year: FiscalYear,
    kind: str,
    raw: object,
    *,
    replaced_id: int | None = None,
) -> list[dict[str, object]]:
    """Zwei Zeilen, die ein Bilanzkonto auf seinen steuerlichen Wert bringen."""
    if kind == OPENING_KIND:
        raise TaxLedgerError("Beim Eröffnungsunterschied bitte die Zeilen selbst angeben.")
    if not isinstance(raw, Mapping):
        raise TaxLedgerError("tax_value braucht account_code, amount und counter_account_code.")
    code = _text(str(raw.get("account_code") or ""), "Das Bilanzkonto", 20)
    counter_code = _text(str(raw.get("counter_account_code") or ""), "Das Gegenkonto", 20)
    if raw.get("amount") in (None, ""):
        raise TaxLedgerError(
            "Der Wert laut Steuerbilanz ist Pflicht (0, wenn nichts anzusetzen ist)."
        )
    target = _amount(raw["amount"], "Der Wert laut Steuerbilanz")
    accounts = _accounts_by_code(session, company.id, (code, counter_code))
    account = accounts.get(code)
    if account is None:
        raise TaxLedgerError(f"Das Konto {code} gibt es nicht.")
    if account.account_type not in BALANCE_TYPES:
        raise TaxLedgerError(
            f"{account.code} {account.name} ist kein Aktiv- oder Fremdkapitalkonto. Den "
            "steuerlichen Wert gibt es nur für Bilanzkonten."
        )
    current = sum(
        (
            row["amount"]
            for row in _commercial_rows(session, fiscal_year)
            if row["account_id"] == account.id
        ),
        ZERO,
    )
    for item in _adjustments(session, company.id, until=fiscal_year):
        if item.id != replaced_id:
            current += sum(
                (
                    _presented(account.account_type, line.debit_amount - line.credit_amount)
                    for line in item.lines
                    if line.account_id == account.id
                ),
                ZERO,
            )
    difference = _presented(account.account_type, target - current)
    if difference == 0:
        raise TaxLedgerError(
            f"{account.code} {account.name} steht in der Steuerbilanz schon mit "
            f"{format_amount(target)} €. Ein Satz ist nicht nötig."
        )
    amount = str(abs(difference))
    account_side, counter_side = (
        ("debit_amount", "credit_amount") if difference > 0 else ("credit_amount", "debit_amount")
    )
    return [
        {"account_code": code, account_side: amount},
        {"account_code": counter_code, counter_side: amount},
    ]


def _asset_link(
    session: Session,
    company: Company,
    lines: Iterable[TaxAdjustmentLine],
    fixed_asset_id: object,
    no_fixed_asset: object,
) -> TaxAdjustmentAsset | None:
    """Ordnet einen von Hand erfassten Satz einem Anlagegut zu oder ausdrücklich keinem.

    Berührt er ein Konto der Anlagenbuchhaltung, ist die Angabe Pflicht. Güter mit eigenen
    steuerlichen Werten sind ausgeschlossen, sonst zählte ihr Unterschied doppelt.
    """
    if no_fixed_asset not in (None, True, False):
        raise TaxLedgerError("no_fixed_asset muss true oder false sein.")
    if fixed_asset_id not in (None, ""):
        if no_fixed_asset:
            raise TaxLedgerError(
                "Bitte entweder ein Anlagegut angeben oder bestätigen, dass keines betroffen ist."
            )
        try:
            asset = session.get(FixedAsset, int(str(fixed_asset_id)))
        except ValueError as exc:
            raise TaxLedgerError("fixed_asset_id ist keine gültige Nummer.") from exc
        if asset is None or asset.company_id != company.id or asset.status == "cancelled":
            raise TaxLedgerError("Das Anlagegut gibt es nicht.")
        if has_tax_valuation(session, asset.id):
            raise TaxLedgerError(
                f"{asset_label(asset)} hat eigene steuerliche Werte; daraus entsteht der Satz im "
                "Steuerbuch von selbst. Ein weiterer Satz würde den Unterschied doppelt zählen. "
                "Bitte unter Anlagen → Steuerrecht ändern."
            )
        return TaxAdjustmentAsset(fixed_asset=asset)
    if no_fixed_asset:
        return TaxAdjustmentAsset(fixed_asset=None)
    asset_accounts = _asset_account_ids(session, company.id)
    touched = [line.account for line in lines if line.account.id in asset_accounts]
    if touched:
        names = ", ".join(dict.fromkeys(f"{item.code} {item.name}" for item in touched))
        raise TaxLedgerError(
            f"Konten der Anlagenbuchhaltung: {names}. Bitte angeben, welches Anlagegut der Satz "
            "betrifft, oder bestätigen, dass er keines betrifft. So zählt kein Unterschied "
            "doppelt."
        )
    return None


def _asset_account_ids(session: Session, company_id: int) -> set[int]:
    """Konten, auf denen Anlagegüter und ihre Abschreibungen stehen, handels- wie steuerlich."""
    rows = [
        *session.execute(
            select(FixedAsset.asset_account_id, FixedAsset.depreciation_account_id)
            .where(FixedAsset.company_id == company_id, FixedAsset.status != "cancelled")
            .distinct()
        ),
        *session.execute(
            select(AssetTaxValuation.special_account_id, AssetTaxValuation.reduction_account_id)
            .where(AssetTaxValuation.company_id == company_id)
            .distinct()
        ),
    ]
    return {account_id for row in rows for account_id in row if account_id is not None}


def _check_kind(kind: object, legal_basis: str) -> str:
    kind = str(kind or "").strip()
    if kind == ASSET_KIND:
        raise TaxLedgerError(
            "Unterschiede bei der Abschreibung bildet das Programm selbst. Bitte die "
            "steuerlichen Werte am Anlagegut erfassen (Anlagen → Steuerrecht)."
        )
    if problem := off_balance_problem(kind, legal_basis):
        raise TaxLedgerError(problem)
    if kind not in MANUAL_TOPICS:
        raise TaxLedgerError(
            f"Der Sachverhalt ist unbekannt. Möglich sind {', '.join(MANUAL_TOPICS)}."
        )
    return kind


def _legal_basis(kind: str, legal_basis: str) -> str:
    if not legal_basis and kind == OTHER_KIND:
        raise TaxLedgerError("Bei einem sonstigen Unterschied ist die Rechtsgrundlage Pflicht.")
    return _text(legal_basis or TOPICS[kind].legal_basis, "Die Rechtsgrundlage", TEXT_LIMIT)


def _check_year(session: Session, company: Company, fiscal_year: FiscalYear, kind: str) -> None:
    span = span_for(session, company.id, fiscal_year.start_date, fiscal_year.start_date)
    if span is None:
        raise TaxLedgerError(
            f"Für {fiscal_year.label} ist kein Steuerbuch eingeschaltet. Bitte zuerst einschalten."
        )
    _check_supported(company, fiscal_year)
    check_year_open(session, fiscal_year)
    if kind == OPENING_KIND and span.start.id != fiscal_year.id:
        raise TaxLedgerError(
            f"Ein Eröffnungsunterschied gehört in das erste Jahr des Steuerbuchs "
            f"({span.start.label})."
        )


def _audit(
    session: Session,
    item: TaxAdjustment,
    action: str,
    changed_by: str,
    payload: dict[str, Any],
) -> None:
    log_audit_event(
        session=session,
        tenant_id=item.tenant_id,
        company_id=item.company_id,
        entity_type="tax_adjustment",
        entity_id=str(item.id),
        action=action,
        changed_by=changed_by,
        payload=payload,
    )


def _snapshot(item: TaxAdjustment) -> dict[str, Any]:
    """Inhalt für das Audit-Log; Zeitstempel und Bearbeiter führt es selbst."""
    data = json_ready(serialize_tax_adjustment(item))
    return {
        key: value
        for key, value in data.items()
        if key not in {"created_at", "created_by", "updated_at", "updated_by"}
    }


def create_tax_adjustment(
    *,
    session: Session,
    company_id: int,
    fiscal_year_id: int,
    changed_by: str,
    kind: object = None,
    description: object = None,
    reason: object = None,
    legal_basis: object = None,
    lines: object = None,
    tax_value: object = None,
    fixed_asset_id: object = None,
    no_fixed_asset: object = None,
) -> TaxAdjustment:
    """Erfasst einen Unterschied, entweder als Zeilen oder als steuerlichen Wert eines Kontos."""
    lock_company_for_snapshot(session, company_id)
    company = _company(session, company_id)
    fiscal_year = _fiscal_year(session, company, fiscal_year_id)
    given_basis = str(legal_basis or "").strip()
    topic = _check_kind(kind, given_basis)
    _check_year(session, company, fiscal_year, topic)
    if (lines is None) == (tax_value is None):
        raise TaxLedgerError(
            "Bitte entweder den Wert laut Steuerbilanz (tax_value) "
            "oder Soll und Haben (lines) angeben."
        )
    if tax_value is not None:
        lines = _lines_from_tax_value(session, company, fiscal_year, topic, tax_value)
    parsed_lines = _parse_lines(session, company, topic, lines)
    now = datetime.now(timezone.utc)
    item = TaxAdjustment(
        tenant_id=company.tenant_id,
        company_id=company.id,
        fiscal_year=fiscal_year,
        kind=topic,
        description=_text(description, "Die Bezeichnung", TEXT_LIMIT),
        legal_basis=_legal_basis(topic, given_basis),
        reason=_text(reason, "Die Begründung", REASON_LIMIT),
        lines=parsed_lines,
        asset_link=_asset_link(session, company, parsed_lines, fixed_asset_id, no_fixed_asset),
        created_at=now,
        created_by=changed_by,
        updated_at=now,
        updated_by=changed_by,
    )
    session.add(item)
    session.flush()
    _audit(session, item, "created", changed_by, {"before": None, "after": _snapshot(item)})
    session.commit()
    return item


def _locked_adjustment(session: Session, company_id: int, adjustment_id: int) -> TaxAdjustment:
    """Der Satz nach der Sperre frisch gelesen; er kann inzwischen geändert oder gelöscht sein."""
    lock_company_for_snapshot(session, company_id)
    item = session.get(TaxAdjustment, adjustment_id, populate_existing=True)
    if item is None or item.company_id != company_id:
        raise TaxLedgerNotFound("Den Satz im Steuerbuch gibt es nicht.")
    if item.kind == ASSET_KIND:
        asset = adjustment_asset(item)
        raise TaxLedgerError(
            "Dieser Satz entsteht aus den steuerlichen Werten von "
            f"{asset_label(asset) if asset else 'einem Anlagegut'}. Bitte dort ändern "
            "(Anlagen → Steuerrecht)."
        )
    check_year_open(session, item.fiscal_year)
    return item


def _open_adjustment(session: Session, company_id: int, adjustment_id: int) -> TaxAdjustment:
    """Ein Satz, der sich noch ändern oder löschen lässt."""
    item = _locked_adjustment(session, company_id, adjustment_id)
    if item.content_hash is not None:
        raise TaxLedgerError(
            "Dieser Satz ist festgeschrieben und unveränderlich. Bitte stornieren und bei Bedarf "
            "neu erfassen."
        )
    return item


def update_tax_adjustment(
    *,
    session: Session,
    company_id: int,
    adjustment_id: int,
    changed_by: str,
    values: Mapping[str, object],
) -> tuple[TaxAdjustment, bool]:
    """Ändert die angegebenen Felder außer dem Jahr. Zweiter Wert: ob sich etwas geändert hat."""
    item = _open_adjustment(session, company_id, adjustment_id)
    if item.reversal_of_id is not None:
        raise TaxLedgerError(
            "Ein Storno hebt genau den ursprünglichen Satz auf und lässt sich nur löschen."
        )
    company, fiscal_year = _company(session, company_id), item.fiscal_year
    before = _snapshot(item)
    new_kind = values.get("kind", item.kind)
    # Ein anderer Sachverhalt bringt seine Vorschrift mit, wenn keine angegeben ist.
    kept_basis = item.legal_basis if new_kind == item.kind else ""
    given_basis = str(values.get("legal_basis", kept_basis) or "").strip()
    kind = _check_kind(new_kind, given_basis)
    _check_year(session, company, fiscal_year, kind)
    description = _text(values.get("description", item.description), "Die Bezeichnung", TEXT_LIMIT)
    reason = _text(values.get("reason", item.reason), "Die Begründung", REASON_LIMIT)
    legal_basis = _legal_basis(kind, given_basis)
    raw_lines = values.get("lines")
    if values.get("tax_value") is not None:
        if raw_lines is not None:
            raise TaxLedgerError(
                "Bitte entweder den Wert laut Steuerbilanz (tax_value) "
                "oder Soll und Haben (lines) angeben."
            )
        raw_lines = _lines_from_tax_value(
            session, company, fiscal_year, kind, values["tax_value"], replaced_id=item.id
        )
    if raw_lines is None:
        raw_lines = before["lines"]
    lines = _parse_lines(
        session,
        company,
        kind,
        raw_lines,
        known_account_ids=frozenset(line.account_id for line in item.lines),
    )

    link = item.asset_link
    link_given = "fixed_asset_id" in values or "no_fixed_asset" in values
    new_link = _asset_link(
        session,
        company,
        lines,
        values.get("fixed_asset_id") if link_given else link and link.fixed_asset_id,
        values.get("no_fixed_asset")
        if link_given
        else link is not None and link.fixed_asset_id is None,
    )

    def link_content(row: TaxAdjustmentAsset | None) -> tuple[bool, int | None]:
        return row is not None, row.fixed_asset.id if row and row.fixed_asset else None

    def content(rows: Iterable[TaxAdjustmentLine]) -> list[tuple[int, Decimal, Decimal]]:
        return [(row.account.id, row.debit_amount, row.credit_amount) for row in rows]

    fields = {
        "kind": kind,
        "description": description,
        "reason": reason,
        "legal_basis": legal_basis,
    }
    same_lines = content(lines) == content(item.lines)
    same_link = link_content(new_link) == link_content(link)
    same_fields = all(getattr(item, key) == value for key, value in fields.items())
    if same_lines and same_link and same_fields:
        session.rollback()
        return session.get(TaxAdjustment, adjustment_id), False
    for key, value in fields.items():
        setattr(item, key, value)
    if not same_lines:
        # Erst löschen, sonst verletzen die neuen Zeilen kurz die eindeutige Zeilennummer.
        item.lines = []
        session.flush()
        item.lines = lines
    if not same_link:
        item.asset_link = None
        session.flush()
        item.asset_link = new_link
    item.updated_at = datetime.now(timezone.utc)
    item.updated_by = changed_by
    session.flush()
    _audit(session, item, "updated", changed_by, {"before": before, "after": _snapshot(item)})
    session.commit()
    return item, True


def delete_tax_adjustment(
    *,
    session: Session,
    company_id: int,
    adjustment_id: int,
    changed_by: str,
    reason: object = None,
) -> None:
    """Löscht einen offenen Satz; sein vollständiger Inhalt bleibt im Audit-Log."""
    item = _open_adjustment(session, company_id, adjustment_id)
    note = reason.strip()[:REASON_LIMIT] if isinstance(reason, str) else ""
    _audit(
        session,
        item,
        "deleted",
        changed_by,
        {"before": _snapshot(item), "after": None, "reason": note or None},
    )
    session.delete(item)
    session.commit()


def add_reversal(
    session: Session, item: TaxAdjustment, changed_by: str, reason: str
) -> TaxAdjustment:
    """Hebt einen festgeschriebenen Satz durch einen Gegensatz auf (ohne Commit)."""
    if item.reversed_by is not None:
        raise TaxLedgerError(f"Satz {item.id} ist schon storniert (Satz {item.reversed_by.id}).")
    now = datetime.now(timezone.utc)
    link = item.asset_link
    reversal = TaxAdjustment(
        tenant_id=item.tenant_id,
        company_id=item.company_id,
        fiscal_year=item.fiscal_year,
        kind=item.kind,
        description=f"Storno Satz {item.id}: {item.description}"[:TEXT_LIMIT],
        legal_basis=item.legal_basis,
        reason=reason,
        lines=[
            TaxAdjustmentLine(
                line_number=line.line_number,
                account=line.account,
                debit_amount=line.credit_amount,
                credit_amount=line.debit_amount,
            )
            for line in item.lines
        ],
        asset_link=TaxAdjustmentAsset(fixed_asset=link.fixed_asset) if link else None,
        created_at=now,
        created_by=changed_by,
        updated_at=now,
        updated_by=changed_by,
    )
    session.add(reversal)
    item.reversed_by = reversal
    session.flush()
    _audit(
        session,
        reversal,
        "reversal_created",
        changed_by,
        {"before": None, "after": _snapshot(reversal)},
    )
    return reversal


def reverse_tax_adjustment(
    *,
    session: Session,
    company_id: int,
    adjustment_id: int,
    changed_by: str,
    reason: object = None,
) -> TaxAdjustment:
    """Storniert einen festgeschriebenen Satz in einem wieder geöffneten Jahr."""
    item = _locked_adjustment(session, company_id, adjustment_id)
    if item.content_hash is None:
        raise TaxLedgerError(
            "Dieser Satz ist noch nicht festgeschrieben. Bitte ändern oder löschen."
        )
    if item.reversal_of_id is not None:
        raise TaxLedgerError(
            "Ein Storno lässt sich nicht stornieren. Bitte den Unterschied neu erfassen."
        )
    note = _text(reason, "Die Begründung", REASON_LIMIT)
    reversal = add_reversal(session, item, changed_by, note)
    session.commit()
    return reversal


# --- Überleitung und Steuerbilanz ---------------------------------------------------------------


def _presented(account_type: str, balance: Decimal) -> Decimal:
    """Soll minus Haben als Betrag, wie ihn die Bilanz zeigt (die Umkehrung ist dieselbe)."""
    return balance if account_type in {"asset", "expense"} else -balance


def _commercial_rows(session: Session, fiscal_year: FiscalYear) -> list[dict[str, Any]]:
    """Bilanzkonten laut Handelsbilanz samt Abschlussbuchungen; ohne die Zeile zum Ergebnis."""
    sheet = _commercial_sheet(session, fiscal_year)
    return [{**row, "account_type": "asset"} for row in sheet["assets"]] + [
        row for row in sheet["liabilities_and_equity"] if row["account_id"] is not None
    ]


def _commercial_sheet(session: Session, fiscal_year: FiscalYear) -> dict[str, Any]:
    return balance_sheet_for_company(
        session=session,
        company_id=fiscal_year.company_id,
        date_to=fiscal_year.end_date,
        include_closing_entries=True,
    )


class _Differences:
    """Summen der Sätze bis zu einem Wirtschaftsjahr, getrennt nach früher und diesem Jahr."""

    def __init__(self, items: Iterable[TaxAdjustment], fiscal_year: FiscalYear) -> None:
        self.accounts: dict[int, Account] = {}
        self.before: dict[int, Decimal] = defaultdict(lambda: ZERO)
        self.during: dict[int, Decimal] = defaultdict(lambda: ZERO)
        self.opening = self.previous_years = self.current = ZERO
        self.year_items: list[TaxAdjustment] = []
        self.topics: dict[str, dict[str, Decimal]] = {}
        for item in items:
            in_year = item.fiscal_year_id == fiscal_year.id
            is_opening = item.kind == OPENING_KIND
            effect = equity_effect(item)
            topic = self.topics.setdefault(item.kind, {"previous": ZERO, "current": ZERO})
            if is_opening:
                self.opening += effect
            elif in_year:
                self.current += effect
            else:
                self.previous_years += effect
            topic["current" if in_year and not is_opening else "previous"] += effect
            if in_year:
                self.year_items.append(item)
            for line in item.lines:
                is_balance = line.account.account_type in BALANCE_TYPES
                if not is_balance and not in_year:
                    continue  # Erfolgskonten zählen nur in ihrem Jahr.
                self.accounts[line.account_id] = line.account
                target = self.during if in_year and not is_opening else self.before
                target[line.account_id] += line.debit_amount - line.credit_amount

    @property
    def previous(self) -> Decimal:
        return self.opening + self.previous_years

    def row(self, account_id: int, code: str, name: str, account_type: str, commercial: Decimal):
        before = _presented(account_type, self.before.get(account_id, ZERO))
        during = _presented(account_type, self.during.get(account_id, ZERO))
        return {
            "account_id": account_id,
            "code": code,
            "name": name,
            "account_type": account_type,
            "commercial": commercial,
            "previous_difference": before,
            "current_difference": during,
            "difference": before + during,
            "tax": commercial + before + during,
        }

    def rows(self, commercial: Iterable[dict[str, Any]], types: set[str]) -> list[dict[str, Any]]:
        """Handelsbilanzkonten samt Konten, die es nur im Steuerbuch gibt."""
        result = {
            row["account_id"]: self.row(
                row["account_id"], row["code"], row["name"], row["account_type"], row["amount"]
            )
            for row in commercial
            if row["account_type"] in types
        }
        for account_id, account in self.accounts.items():
            if account_id not in result and account.account_type in types:
                result[account_id] = self.row(
                    account_id, account.code, account.name, account.account_type, ZERO
                )
        return sorted(result.values(), key=lambda row: (row["code"], row["account_id"]))


def _totals(rows: Iterable[dict[str, Any]]) -> dict[str, Decimal]:
    keys = ("commercial", "previous_difference", "current_difference", "difference", "tax")
    totals = dict.fromkeys(keys, ZERO)
    for row in rows:
        for key in keys:
            totals[key] += row[key]
    return totals


def seal_note(session: Session, fiscal_year_id: int) -> dict[str, Any] | None:
    """Wann und von wem das Steuerbuch des Jahres festgeschrieben ist; sonst ``None``."""
    closing = active_closing(session, fiscal_year_id)
    if closing is None:
        return None
    return {
        "version": closing.version,
        "closed_at": closing.closed_at,
        "closed_by": closing.closed_by,
    }


def tax_reconciliation(
    session: Session, company_id: int, fiscal_year_id: int, *, allow_stale: bool = False
) -> dict[str, Any]:
    """Überleitung der Handelsbilanz zur Steuerbilanz samt Ausgleichsposten.

    Die Handelsbilanz kommt unverändert aus den Berichten, einschließlich Abschlussbuchungen.
    Fehlen Sätze zu Anlagegütern oder sind sie veraltet, wird die Auswertung abgelehnt. Nur wer
    die Werte nicht zeigt, darf sie mit ``allow_stale`` lesen (``blocking`` nennt die Gründe).
    """
    company = _company(session, company_id)
    fiscal_year = _fiscal_year(session, company, fiscal_year_id)
    span = span_for(session, company.id, fiscal_year.start_date, fiscal_year.start_date)
    asset_issues = asset_tax_issues(session, company.id, fiscal_year)
    if asset_issues.blocking and not allow_stale:
        raise TaxLedgerStale(asset_issues.blocking)
    differences = _Differences(_adjustments(session, company.id, until=fiscal_year), fiscal_year)

    sheet = _commercial_sheet(session, fiscal_year)
    balance_rows = _commercial_rows(session, fiscal_year)
    accumulated = sum(
        (row["amount"] for row in sheet["liabilities_and_equity"] if row["account_id"] is None),
        ZERO,
    )
    statement = income_statement_for_company(
        session=session,
        company_id=company.id,
        date_from=fiscal_year.start_date,
        date_to=fiscal_year.end_date,
        include_closing_entries=True,
    )
    net_income = statement["totals"]["net_income"]
    # Ergebnis früherer Jahre, das noch nicht in das Eigenkapital vorgetragen ist.
    not_carried_forward = accumulated - net_income

    assets = differences.rows(balance_rows, {"asset"})
    liabilities = differences.rows(balance_rows, {"liability"})
    equity = differences.rows(balance_rows, {"equity"})
    result_rows = [{**row, "account_type": "revenue"} for row in statement["revenues"]] + [
        {**row, "account_type": "expense"} for row in statement["expenses"]
    ]
    revenues = differences.rows(result_rows, REVENUE_TYPES)
    expenses = differences.rows(result_rows, {"expense"})
    revenue_totals, expense_totals = _totals(revenues), _totals(expenses)
    asset_totals, liability_totals = _totals(assets), _totals(liabilities)
    equity_total = _totals(equity)["commercial"]

    current = differences.current
    closing = differences.previous + current
    tax_net_income = net_income + current
    commercial_equity = equity_total + not_carried_forward + net_income
    tax_equity = commercial_equity + closing
    totals = {
        "commercial": {
            "assets": asset_totals["commercial"],
            "liabilities": liability_totals["commercial"],
            "equity": commercial_equity,
            "liabilities_and_equity": liability_totals["commercial"] + commercial_equity,
        },
        "tax": {
            "assets": asset_totals["tax"],
            "liabilities": liability_totals["tax"],
            "equity": tax_equity,
            "liabilities_and_equity": liability_totals["tax"] + tax_equity,
        },
    }
    problems = []
    if totals["commercial"]["assets"] != totals["commercial"]["liabilities_and_equity"]:
        problems.append(
            "Die Handelsbilanz geht nicht auf. Bitte die Bilanz unter Berichte prüfen."
        )
    # Beide Wege zum steuerlichen Ergebnis müssen denselben Wert liefern.
    if revenue_totals["tax"] - expense_totals["tax"] != tax_net_income:
        problems.append(
            "Das steuerliche Ergebnis aus der Gewinn- und Verlustrechnung passt nicht zu den "
            "Unterschieden in der Bilanz. Bitte die Integritätsprüfung ausführen."
        )
    is_balanced = totals["tax"]["assets"] == totals["tax"]["liabilities_and_equity"]
    if not is_balanced and not problems:
        problems.append("Aktiva und Passiva der Steuerbilanz weichen voneinander ab.")

    return {
        "company_id": company.id,
        "company_name": company.name,
        "fiscal_year_id": fiscal_year.id,
        "period_label": fiscal_year.label,
        "date_from": fiscal_year.start_date,
        "date_to": fiscal_year.end_date,
        "fiscal_year_closed": fiscal_year.is_closed,
        "enabled": span is not None,
        "first_year_label": span.start.label if span else None,
        "closing": seal_note(session, fiscal_year.id),
        "result": {
            "commercial_net_income": net_income,
            "items": [
                {
                    "adjustment_id": item.id,
                    "kind": item.kind,
                    "kind_label": TOPICS[item.kind].label if item.kind in TOPICS else item.kind,
                    "description": item.description,
                    "legal_basis": item.legal_basis,
                    "amount": equity_effect(item),
                }
                for item in differences.year_items
                if item.kind != OPENING_KIND
            ],
            "difference": current,
            "tax_net_income": tax_net_income,
        },
        "balancing_item": {
            "opening": differences.opening,
            "previous_years": differences.previous_years,
            "previous": differences.previous,
            "current": current,
            "closing": closing,
        },
        "topics": [
            {
                "kind": kind,
                "kind_label": TOPICS[kind].label if kind in TOPICS else kind,
                **amounts,
                "closing": amounts["previous"] + amounts["current"],
            }
            for kind, amounts in differences.topics.items()
        ],
        "balance_sheet": {
            "assets": assets,
            "liabilities": liabilities,
            "equity": equity,
            "not_carried_forward": not_carried_forward,
            "totals": totals,
            "is_balanced": is_balanced,
        },
        "income_statement": {
            "revenues": revenues,
            "expenses": expenses,
            "totals": {"revenues": revenue_totals, "expenses": expense_totals},
        },
        "adjustments": [serialize_tax_adjustment(item) for item in differences.year_items],
        "problems": problems + asset_issues.notices,
        # Nur rechnerische Widersprüche: Damit darf keine Steuermeldung rechnen.
        "mismatches": problems,
        "blocking": asset_issues.blocking,
    }


def changed_accounts(report: Mapping[str, Any]) -> list[dict[str, Any]]:
    """Bilanzkonten mit Unterschied am Jahresende oder Bewegung im Steuerbuch."""
    sheet = report["balance_sheet"]
    return [
        row
        for row in (*sheet["assets"], *sheet["liabilities"])
        if row["previous_difference"] or row["current_difference"]
    ]


def json_ready(value: Any) -> Any:
    """Beträge und Daten maschinenlesbar für API und Audit-Log."""
    if isinstance(value, Decimal):
        # Beträge haben zwei Stellen, degressive Sätze bis zu vier.
        exact = value == value.quantize(ZERO)
        return f"{value:.2f}" if exact else format(value.normalize(), "f")
    if hasattr(value, "isoformat"):
        return value.isoformat()
    if isinstance(value, Mapping):
        return {str(key): json_ready(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [json_ready(item) for item in value]
    return value


__all__ = [
    "OFF_BALANCE_TOPICS",
    "TaxLedgerError",
    "TaxLedgerNotFound",
    "TaxLedgerStale",
    "add_reversal",
    "changed_accounts",
    "create_tax_adjustment",
    "delete_tax_adjustment",
    "filed_labels",
    "json_ready",
    "list_tax_adjustments",
    "reverse_tax_adjustment",
    "seal_note",
    "serialize_tax_adjustment",
    "set_tax_ledger_year",
    "tax_ledger_status",
    "tax_reconciliation",
    "topic_catalog",
    "update_tax_adjustment",
]
