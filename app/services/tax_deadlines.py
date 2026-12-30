"""Fristen der laufenden Steueranmeldungen: UStVA, ZM und Lohnsteuer-Anmeldung.

Fristen und Beträge rechnet das Programm, nicht das Sprachmodell. Welcher Zeitraum gilt, steht in
den Firmendaten (``vat_filing_period``, ``vat_deadline_extension``, ``wage_tax_filing_period``).
Fehlt die Angabe, wird sie aus den festgehaltenen Meldungen abgeleitet, sonst gilt monatlich; das
Ergebnis nennt diese Annahme.

Jahreserklärungen sind nicht enthalten.
"""

from __future__ import annotations

from dataclasses import asdict, dataclass
from datetime import date, timedelta
from decimal import Decimal
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.services.vat_returns import compute_vat_return, period_bounds
from app.services.wage_tax_returns import compute_wage_tax_return
from app.services.workdays import add_months, next_working_day
from app.services.zm import compute_zm
from domain.models import Company, JournalEntry, PayrollRun, VatReturn, WageTaxReturn, ZmReturn

ZERO = Decimal("0.00")
MONTHLY, QUARTERLY, YEARLY = "monthly", "quarterly", "yearly"
FILING_PERIODS = (MONTHLY, QUARTERLY, YEARLY)
FILING_PERIOD_LABELS = {MONTHLY: "monatlich", QUARTERLY: "vierteljährlich", YEARLY: "jährlich"}

KIND_VAT, KIND_ZM, KIND_WAGE_TAX = "ustva", "zm", "lsta"
KIND_LABELS = {
    KIND_VAT: "Umsatzsteuer-Voranmeldung",
    KIND_ZM: "Zusammenfassende Meldung",
    KIND_WAGE_TAX: "Lohnsteuer-Anmeldung",
}

STATUS_RUNNING = "laeuft"
STATUS_OPEN = "offen"
STATUS_SAVED = "festgehalten"
STATUS_FILED = "uebermittelt"
STATUS_LABELS = {
    STATUS_RUNNING: "Zeitraum läuft noch",
    STATUS_OPEN: "offen",
    STATUS_SAVED: "festgehalten, nicht übermittelt",
    STATUS_FILED: "übermittelt",
}
LOOKBACK_MONTHS = 12


@dataclass(frozen=True, slots=True)
class Deadline:
    kind: str
    title: str
    period: str
    date_from: date
    date_to: date
    due_date: date
    status: str
    # Zahllast (positiv) oder Erstattung (negativ); ``None`` bei der ZM.
    amount: Decimal | None
    days_left: int

    @property
    def overdue(self) -> bool:
        return self.days_left < 0 and self.status != STATUS_FILED

    def as_dict(self) -> dict[str, Any]:
        return {
            **asdict(self),
            "date_from": self.date_from.isoformat(),
            "date_to": self.date_to.isoformat(),
            "due_date": self.due_date.isoformat(),
            "amount": str(self.amount) if self.amount is not None else None,
            "status_label": STATUS_LABELS[self.status],
            "overdue": self.overdue,
        }


def vat_due_date(date_to: date, *, extended: bool = False) -> date:
    """10. Tag nach dem Zeitraum (§ 18 Abs. 1 UStG), mit Dauerfrist einen Monat später."""
    first = date_to + timedelta(days=1)
    return next_working_day((add_months(first, 1) if extended else first).replace(day=10))


def zm_due_date(date_to: date) -> date:
    """25. Tag nach dem Zeitraum (§ 18a Abs. 1 UStG); die Dauerfristverlängerung gilt nicht."""
    return next_working_day((date_to + timedelta(days=1)).replace(day=25))


def _period_kind(label: str) -> str:
    if "-" not in label:
        return YEARLY
    return QUARTERLY if "-Q" in label else MONTHLY


def _label(day: date, kind: str) -> str:
    if kind == YEARLY:
        return str(day.year)
    if kind == QUARTERLY:
        return f"{day.year}-Q{(day.month + 2) // 3}"
    return f"{day:%Y-%m}"


def _periods(start: date, as_of: date, kind: str) -> list[tuple[date, date, str]]:
    """Alle Zeiträume von ``start`` bis zu dem, in dem ``as_of`` liegt."""
    result = []
    day = start
    while True:
        bounds = period_bounds(_label(day, kind))
        if bounds[0] > as_of:
            return result
        result.append(bounds)
        day = bounds[1] + timedelta(days=1)


def _latest(rows: list[Any]) -> dict[str, Any]:
    """Je Zeitraum die jüngste Fassung; eine übermittelte bleibt übermittelt."""
    result: dict[str, Any] = {}
    for row in sorted(rows, key=lambda row: row.id):
        known = result.get(row.period_label)
        if known is None or known.status != STATUS_FILED or row.status == STATUS_FILED:
            result[row.period_label] = row
    return result


def _saved(session: Session, model: type, company_id: int) -> list[Any]:
    return list(session.scalars(select(model).where(model.company_id == company_id)))


def _amount_of(row: Any, kennzahl: str = "83") -> Decimal | None:
    for value in row.kennzahlen or []:
        if str(value.get("kennzahl") or value.get("kennziffer")) == kennzahl:
            return Decimal(str(value["amount"]))
    return None


def tax_deadlines(
    session: Session, company: Company, *, as_of: date | None = None
) -> dict[str, Any]:
    """Fristen der letzten zwölf Monate und des laufenden Zeitraums samt Stand und Betrag.

    ``deadlines`` ist nach Frist sortiert. Zeiträume vor der ersten Buchung bzw. vor der ersten
    hier festgehaltenen Meldung fehlen: Sie wurden nicht mit OpenBuchhaltung bearbeitet.
    """
    as_of = as_of or date.today()
    notes: list[str] = []
    first_entry = session.scalar(
        select(func.min(JournalEntry.entry_date)).where(JournalEntry.company_id == company.id)
    )
    deadlines: list[Deadline] = []
    vat_rows = [
        row
        for row in _saved(session, VatReturn, company.id)
        if _period_kind(row.period_label) != YEARLY
    ]
    zm_rows = _saved(session, ZmReturn, company.id)
    wage_rows = _saved(session, WageTaxReturn, company.id)
    earliest = add_months(as_of.replace(day=1), -LOOKBACK_MONTHS)

    def start(rows: list[Any], first: date | None) -> date | None:
        if rows:
            first = min(row.date_from for row in rows)
        return max(first, earliest) if first is not None else None

    def filing_period(value: str | None, rows: list[Any], what: str) -> str:
        if value in FILING_PERIODS:
            return value
        kind = _period_kind(max(rows, key=lambda row: row.date_to).period_label) if rows else None
        source = "aus der letzten festgehaltenen Meldung abgeleitet" if kind else "angenommen"
        kind = kind or MONTHLY
        notes.append(
            f"{what}: {FILING_PERIOD_LABELS[kind]} ({source}). Den Zeitraum in den Firmendaten "
            "eintragen, damit die Fristen sicher stimmen."
        )
        return kind

    def add(kind: str, bounds: tuple[date, date, str], due: date, row: Any, amount) -> None:
        if row is not None:
            status = STATUS_FILED if row.status == STATUS_FILED else STATUS_SAVED
        else:
            status = STATUS_RUNNING if bounds[1] >= as_of else STATUS_OPEN
        deadlines.append(
            Deadline(
                kind=kind,
                title=KIND_LABELS[kind],
                period=bounds[2],
                date_from=bounds[0],
                date_to=bounds[1],
                due_date=due,
                status=status,
                amount=amount,
                days_left=(due - as_of).days,
            )
        )

    vat_kind = YEARLY
    if not company.is_small_business and (begin := start(vat_rows, first_entry)):
        vat_kind = filing_period(
            company.vat_filing_period, vat_rows, "Umsatzsteuer-Voranmeldung"
        )
        saved = _latest(vat_rows)
        if vat_kind == YEARLY:
            notes.append("Umsatzsteuer: laut Firmendaten nur Jahreserklärung, keine Voranmeldung.")
        for bounds in _periods(begin, as_of, vat_kind) if vat_kind != YEARLY else []:
            row = saved.get(bounds[2])
            amount = _amount_of(row) if row is not None else None
            if amount is None:
                rows = compute_vat_return(
                    session=session,
                    company_id=company.id,
                    date_from=bounds[0],
                    date_to=bounds[1],
                )
                amount = next((Decimal(r.amount) for r in rows if r.kennziffer == "83"), ZERO)
            due = vat_due_date(bounds[1], extended=bool(company.vat_deadline_extension))
            add(KIND_VAT, bounds, due, row, amount)
        if vat_kind != YEARLY:
            notes.append(
                "Dauerfristverlängerung: "
                + ("berücksichtigt." if company.vat_deadline_extension else "nicht eingetragen.")
            )

    if begin := start(zm_rows, first_entry):
        # Ohne eigene Meldungen folgt die ZM dem Voranmeldungszeitraum, höchstens vierteljährlich.
        zm_kind = (
            _period_kind(max(zm_rows, key=lambda row: row.date_to).period_label)
            if zm_rows
            else MONTHLY if vat_kind == MONTHLY else QUARTERLY
        )
        saved = _latest(zm_rows)
        for bounds in _periods(begin, as_of, zm_kind):
            row = saved.get(bounds[2])
            if row is None:
                result = compute_zm(
                    session=session, company_id=company.id, date_from=bounds[0], date_to=bounds[1]
                )
                # Ohne innergemeinschaftliche Umsätze ist keine ZM abzugeben.
                if not result.rows and not result.missing:
                    continue
            add(KIND_ZM, bounds, zm_due_date(bounds[1]), row, None)

    first_run = session.scalar(
        select(func.min(PayrollRun.payment_date)).where(PayrollRun.company_id == company.id)
    )
    if begin := start(wage_rows, first_run):
        wage_kind = filing_period(
            company.wage_tax_filing_period, wage_rows, "Lohnsteuer-Anmeldung"
        )
        saved = _latest(wage_rows)
        for bounds in _periods(begin, as_of, wage_kind):
            row = saved.get(bounds[2])
            result = compute_wage_tax_return(
                session=session, company_id=company.id, period_label=bounds[2]
            )
            amount = _amount_of(row) if row is not None else None
            add(
                KIND_WAGE_TAX,
                bounds,
                result.due_date,
                row,
                amount if amount is not None else result.amount("83"),
            )

    deadlines.sort(key=lambda item: (item.due_date, item.kind, item.period))
    return {
        "company_id": company.id,
        "as_of": as_of,
        "deadlines": deadlines,
        "notes": notes
        + [
            "Fällt eine Frist auf ein Wochenende oder einen bundesweiten Feiertag, gilt der "
            "nächste Werktag; Feiertage einzelner Länder sind nicht berücksichtigt."
        ],
    }


def serialize_tax_deadlines(result: dict[str, Any]) -> dict[str, Any]:
    return {
        **result,
        "as_of": result["as_of"].isoformat(),
        "deadlines": [item.as_dict() for item in result["deadlines"]],
    }
