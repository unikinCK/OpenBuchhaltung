"""Abschluss-Checkliste: die Schritte des Jahresabschlusses in ihrer Reihenfolge (ADR-016).

Der Stand wird bei jedem Aufruf aus Buchhaltung, Steuerbuch und Meldungen ermittelt, nicht
abgehakt. Was sich nicht feststellen lässt, heißt „selbst prüfen“.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import asdict, dataclass, field
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.orm import Session, selectinload

from app.services import corporate_tax, trade_tax
from app.services.annual_declaration import DeclarationKind, filing_problem, latest_declaration
from app.services.ebilanz import (
    e_balance_filing_problem,
    e_balance_versions,
    filed_e_balance_sheet,
)
from app.services.ebilanz_taxonomy import taxonomy_for
from app.services.elster_gewst_xml import GEWST_MAX_YEAR
from app.services.elster_kst_xml import KST_MAX_YEAR
from app.services.fixed_assets import depreciation_schedule
from app.services.income_taxes import filed_income_tax_return
from app.services.tax_ledger import _company, _fiscal_year, tax_reconciliation
from app.services.tax_ledger_closing import closing_status
from domain.formatting import format_amount
from domain.models import (
    BankTransaction,
    FiscalYear,
    FixedAsset,
    IncomeTaxReturn,
    JournalEntry,
)
from domain.services.depreciation import LEISTUNG, MANUELL, DepreciationError

DONE, OPEN, CHECK, WAITING, NOT_NEEDED = "done", "open", "check", "waiting", "not_needed"
STATES = {
    DONE: "erledigt",
    OPEN: "offen",
    CHECK: "selbst prüfen",
    WAITING: "wartet",
    NOT_NEEDED: "entfällt",
}
LISTED = 5


@dataclass(slots=True)
class Step:
    key: str
    title: str
    # Was dazugehört; ``notes`` nennt den ermittelten Stand.
    description: str
    state: str = OPEN
    notes: list[str] = field(default_factory=list)


def _names(names: list[str]) -> str:
    more = len(names) - LISTED
    return ", ".join(names[:LISTED]) + (f" und {more} weitere" if more > 0 else "")


def _missing_depreciation(session: Session, fiscal_year: FiscalYear) -> tuple[list[str], list[str]]:
    """Güter ohne handelsrechtliche AfA des Jahres und solche ohne festen Plan."""
    year = fiscal_year.end_date.year
    missing, by_hand = [], []
    for asset in session.scalars(
        select(FixedAsset)
        .where(
            FixedAsset.company_id == fiscal_year.company_id,
            FixedAsset.status == "active",
            FixedAsset.acquisition_date <= fiscal_year.end_date,
        )
        .options(selectinload(FixedAsset.depreciation_entries))
        .order_by(FixedAsset.asset_number, FixedAsset.id)
    ):
        if any(
            item.fiscal_year == year and item.kind == "planmaessig"
            for item in asset.depreciation_entries
        ):
            continue
        name = f"{asset.asset_number} {asset.name}"
        if asset.method in (LEISTUNG, MANUELL):
            by_hand.append(name)
            continue
        try:
            due = any(row.year == year and row.depreciation for row in depreciation_schedule(asset))
        except DepreciationError:
            by_hand.append(name)
        else:
            if due:
                missing.append(name)
    return missing, by_hand


def _count(session: Session, model: Any, *conditions: Any) -> int:
    return session.scalar(select(func.count()).select_from(model).where(*conditions)) or 0


def _bookings(session: Session, fiscal_year: FiscalYear) -> Step:
    step = Step(
        "bookings",
        "Laufende Buchungen und Abschlussbuchungen",
        "Alle Belege buchen, handelsrechtliche Abschreibung buchen, dazu Inventur, "
        "Rückstellungen und Abgrenzungen.",
    )
    if fiscal_year.is_closed:
        step.state = DONE
        step.notes.append("Das Wirtschaftsjahr ist abgeschlossen.")
        return step
    missing, by_hand = _missing_depreciation(session, fiscal_year)
    unmatched = _count(
        session,
        BankTransaction,
        BankTransaction.company_id == fiscal_year.company_id,
        BankTransaction.status == "open",
        BankTransaction.booking_date.between(fiscal_year.start_date, fiscal_year.end_date),
    )
    drafts = _count(
        session,
        JournalEntry,
        JournalEntry.fiscal_year_id == fiscal_year.id,
        JournalEntry.is_finalized.is_(False),
    )
    if missing:
        step.notes.append(f"Abschreibung noch nicht gebucht: {_names(missing)}.")
    if by_hand:
        step.notes.append(f"Abschreibung ohne festen Plan, bitte selbst prüfen: {_names(by_hand)}.")
    if unmatched:
        step.notes.append(f"Bankumsätze ohne Buchung: {unmatched}.")
    if drafts:
        step.notes.append(f"Buchungen, die noch nicht festgeschrieben sind: {drafts}.")
    step.state = OPEN if missing or unmatched else CHECK
    return step


def _tax_values(report: dict[str, Any] | None, closed: bool) -> Step:
    step = Step(
        "tax_values",
        "Steuerliche Werte erfassen",
        "Anlagegüter, Rückstellungen und andere Unterschiede zwischen Handels- und Steuerbilanz.",
    )
    if report is None:
        step.state = NOT_NEEDED
        step.notes.append(
            "Kein Steuerbuch: Handels- und Steuerbilanz sind gleich. Gibt es doch Unterschiede, "
            "schalten Sie es zuerst ein."
        )
        return step
    step.notes += report["blocking"] + report["problems"]
    if report["blocking"] or report["mismatches"]:
        return step
    step.state = DONE if closed else CHECK
    step.notes.append(
        f"Sätze im Steuerbuch: {len(report['adjustments'])}. Unterschied zum Jahresergebnis: "
        f"{format_amount(report['result']['difference'])} €."
    )
    return step


def _tax_calculation(
    session: Session, fiscal_year: FiscalYear, report: dict[str, Any] | None
) -> Step:
    step = Step(
        "tax_calculation",
        "Körperschaftsteuer und Gewerbesteuer berechnen",
        "Steuerliches Ergebnis vor Ertragsteuern prüfen, außerbilanzielle Korrekturen eintragen, "
        "beide Steuern berechnen.",
    )
    if report is not None:
        if report["blocking"] or report["mismatches"]:
            step.state = WAITING
            step.notes.append("Erst müssen die steuerlichen Werte stimmen (vorheriger Schritt).")
            return step
        step.notes.append(
            "Jahresergebnis laut Steuerbilanz: "
            f"{format_amount(report['result']['tax_net_income'])} €."
        )
    found = set(
        session.scalars(
            select(IncomeTaxReturn.tax_type).where(
                IncomeTaxReturn.company_id == fiscal_year.company_id,
                IncomeTaxReturn.period_label == fiscal_year.label,
            )
        )
    )
    missing = [
        name
        for kind, name in (
            (corporate_tax.KIND, "Körperschaftsteuer"),
            (trade_tax.KIND, "Gewerbesteuer"),
        )
        if kind.tax_type not in found
    ]
    if missing:
        step.notes.append(f"Noch keine Berechnung festgehalten: {', '.join(missing)}.")
    else:
        step.state = DONE
    return step


def _provision(fiscal_year: FiscalYear) -> Step:
    step = Step(
        "tax_provision",
        "Steuerrückstellung buchen",
        "Berechnete Steuern abzüglich der Vorauszahlungen als Rückstellung im Hauptbuch buchen. "
        "Das ändert das steuerliche Einkommen nicht, denn die Steuern zählen dort wieder mit.",
    )
    if fiscal_year.is_closed:
        step.state = DONE
        step.notes.append("Das Wirtschaftsjahr ist abgeschlossen.")
    else:
        step.state = CHECK
    return step


def _close_year(session: Session, fiscal_year: FiscalYear) -> Step:
    step = Step(
        "commercial_close",
        "Handelsbilanz prüfen und Wirtschaftsjahr abschließen",
        "Danach sind im Hauptbuch keine Buchungen in diesem Jahr mehr möglich. Das lässt sich "
        "nicht zurücknehmen.",
    )
    if fiscal_year.is_closed:
        step.state = DONE
        return step
    earlier = list(
        session.scalars(
            select(FiscalYear.label)
            .where(
                FiscalYear.company_id == fiscal_year.company_id,
                FiscalYear.end_date < fiscal_year.start_date,
                FiscalYear.is_closed.is_(False),
            )
            .order_by(FiscalYear.start_date)
        )
    )
    if earlier:
        step.state = WAITING
        step.notes.append(f"Erst frühere Jahre abschließen: {', '.join(earlier)}.")
    return step


def _seal(status: dict[str, Any]) -> Step:
    step = Step(
        "tax_ledger_close",
        "Steuerbuch festschreiben",
        "Versiegelt die Sätze des Jahres und legt Überleitungsrechnung, Steuerbilanz und "
        "Verzeichnis der Anlagegüter bei den Belegen ab.",
    )
    if not status["enabled"]:
        step.state = NOT_NEEDED
        step.notes.append("Kein Steuerbuch in diesem Jahr.")
    elif status["is_closed"]:
        closing = status["closings"][0]
        step.state = DONE
        step.notes.append(
            f"Festgeschrieben am {closing['closed_at']:%d.%m.%Y} von {closing['closed_by']}."
        )
    elif status["obstacles"]:
        step.state = WAITING
        step.notes += status["obstacles"]
    return step


def _not_yet_possible(name: str, year: int) -> str:
    return (
        f"{name}: Für {year} noch nicht über OpenBuchhaltung möglich; der Vordruck kommt mit einer "
        "neueren ERiC-Version."
    )


def _filings(session: Session, fiscal_year: FiscalYear, status: dict[str, Any]) -> Step:
    step = Step(
        "filings",
        "E-Bilanz, Körperschaftsteuer und Gewerbesteuer senden",
        "Alle drei aus demselben Stand festhalten, mit ERiC prüfen und erst dann verbindlich "
        "senden."
        + (
            " Danach lässt sich das Steuerbuch des Jahres nicht mehr öffnen."
            if status["enabled"]
            else ""
        ),
    )
    year = fiscal_year.end_date.year
    filed = []
    latest = next(iter(e_balance_versions(session, fiscal_year.id)), None)
    if taxonomy_for(fiscal_year.start_date) is None:
        note = f"E-Bilanz: Für {fiscal_year.label} ist noch keine Taxonomie eingebunden."
    else:
        note = _filing_note(
            "E-Bilanz",
            filed_e_balance_sheet(session, fiscal_year.id),
            latest,
            lambda: e_balance_filing_problem(session, latest),
        )
    filed.append(filed_e_balance_sheet(session, fiscal_year.id) is not None)
    step.notes.append(note)
    kinds: tuple[tuple[str, DeclarationKind, int], ...] = (
        ("Körperschaftsteuer", corporate_tax.KIND, KST_MAX_YEAR),
        ("Gewerbesteuer", trade_tax.KIND, GEWST_MAX_YEAR),
    )
    for name, kind, last in kinds:
        done = filed_income_tax_return(session, fiscal_year.company_id, kind.tax_type, year)
        item = latest_declaration(session, fiscal_year.company_id, kind, fiscal_year.label)
        filed.append(done is not None)
        step.notes.append(
            _not_yet_possible(name, year)
            if done is None and year > last
            else _filing_note(
                name, done, item, lambda item=item, kind=kind: filing_problem(session, item, kind)
            )
        )
    if all(filed):
        step.state = DONE
    elif status["enabled"] and not status["is_closed"]:
        step.state = WAITING
    return step


def _filing_note(name: str, filed: Any, latest: Any, problem: Callable[[], str | None]) -> str:
    if filed is not None:
        return f"{name}: verbindlich abgegeben."
    if latest is None:
        return f"{name}: noch nicht festgehalten."
    if text := problem():
        return f"{name}: {text}"
    return f"{name}: bereit zum Prüfen und Senden (Fassung {latest.version})."


def _disclosure(with_ledger: bool) -> Step:
    return Step(
        "disclosure",
        "Handelsbilanz offenlegen",
        "Nur die Handelsbilanz beim Unternehmensregister einreichen"
        + (", nie Steuerbuch oder Überleitungsrechnung" if with_ledger else "")
        + ". Das geschieht außerhalb von OpenBuchhaltung.",
        state=CHECK,
    )


def year_end_checklist(session: Session, company_id: int, fiscal_year_id: int) -> dict[str, Any]:
    """Alle Schritte des Jahresabschlusses mit dem heutigen Stand."""
    company = _company(session, company_id)
    fiscal_year = _fiscal_year(session, company, fiscal_year_id)
    status = closing_status(session, company_id, fiscal_year_id)
    report = (
        tax_reconciliation(session, company_id, fiscal_year_id, allow_stale=True)
        if status["enabled"]
        else None
    )
    steps = [
        _bookings(session, fiscal_year),
        _tax_values(report, status["is_closed"]),
        _tax_calculation(session, fiscal_year, report),
        _provision(fiscal_year),
        _close_year(session, fiscal_year),
        _seal(status),
        _filings(session, fiscal_year, status),
        _disclosure(status["enabled"]),
    ]
    return {
        "company_id": company.id,
        "fiscal_year_id": fiscal_year.id,
        "period_label": fiscal_year.label,
        "tax_ledger_enabled": status["enabled"],
        "steps": [
            {"number": number, **asdict(step), "state_label": STATES[step.state]}
            for number, step in enumerate(steps, start=1)
        ],
    }
