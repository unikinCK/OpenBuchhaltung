from __future__ import annotations

import calendar
import re
from dataclasses import dataclass, replace
from datetime import date, datetime, timedelta, timezone
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation

from sqlalchemy import and_, or_, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session, selectinload

from app.services.asset_tax_rules import depreciation_reversal_block
from app.services.audit_log import log_audit_event
from app.services.compliance_integrity import seal_journal_entry
from app.services.controlling import ControllingError, validate_controlling_assignment
from app.services.partners import (
    PartnerError,
    find_partner_by_number,
    validate_partner_assignment,
)
from app.services.tax_codes import company_tax_accounts
from domain.formatting import format_number
from domain.models import (
    TAX_KIND_INPUT,
    TAX_KIND_OUTPUT,
    Account,
    BankTransaction,
    BusinessPartner,
    CashEntry,
    Company,
    ControllingUnit,
    DepreciationEntry,
    DepreciationReversal,
    FiscalYear,
    FixedAsset,
    JournalEntry,
    JournalEntryLine,
    OpenItem,
    OpenItemSettlement,
    PayrollRun,
    Period,
    PeriodLock,
    PostingNumberSequence,
    SalesInvoice,
    TaxCode,
    VatReturn,
)
from domain.services.journal_entry_validation import (
    JournalEntryDraft,
    JournalEntryValidator,
    ValidationLine,
)


class JournalEntryCreationError(ValueError):
    """Raised when a journal entry request cannot be persisted."""


@dataclass(slots=True)
class JournalLineInput:
    # Konto entweder direkt per interner ID oder per Kontonummer (``account_code``)
    # angeben. Ist nur die Nummer gesetzt, löst der Service sie zur ID auf.
    account_id: int | None = None
    debit_amount: Decimal = Decimal("0.00")
    credit_amount: Decimal = Decimal("0.00")
    description: str | None = None
    tax_code_id: int | None = None
    account_code: str | None = None
    cost_center_id: int | None = None
    profit_center_id: int | None = None
    # Geschäftspartner per ID oder Personenkontonummer (Debitor/Kreditor); die
    # Nummer wird zur ID aufgelöst. Auf Sammelkonten bildet er das Nebenbuch,
    # auf allen anderen Konten den Partnerbezug der Buchung.
    partner_id: int | None = None
    partner_number: str | None = None
    # Fremdwährung (ADR-010): Soll/Haben bleiben in Firmenwährung, Fremdbetrag und Kurs stehen
    # zusätzlich an der Zeile. Ohne Kurs ergibt er sich aus den beiden Beträgen.
    foreign_currency_code: str | None = None
    foreign_amount: Decimal | None = None
    exchange_rate: Decimal | None = None


@dataclass(slots=True)
class JournalEntryInput:
    company_id: int
    entry_date: date
    description: str
    status: str
    lines: list[JournalLineInput]
    changed_by: str = "system"
    # Buchung in die Abschlussperiode (Periode 13) statt in die datumsbezogene Monatsperiode.
    post_to_closing_period: bool = False
    # Herkunft der Buchung (z. B. "manual", "storno").
    source: str = "manual"
    # Gesetzt auf Stornobuchungen: ID der stornierten Originalbuchung.
    reversal_of_id: int | None = None
    # Automatische USt-/VSt-Teilbuchung für Zeilen mit Steuercode. Stornos
    # schalten das ab: sie spiegeln die bereits expandierten Zeilen 1:1 und
    # behalten die Steuercodes nur als Kennzeichnung (z. B. für die UStVA).
    expand_tax_lines: bool = True
    # Leistungsdatum (Lieferung/Leistung, bei Zeiträumen deren Ende): bestimmt den
    # Umsatzsteuer-Meldezeitraum (``app.services.tax_period``); None = Buchungsdatum.
    service_date: date | None = None
    # Geschäftspartner der Buchung (ID oder Personenkontonummer): Vorgabe für alle
    # Zeilen ohne eigenen Partner, ausgenommen Steuerzeilen (``apply_entry_partner``).
    partner_id: int | None = None
    partner_number: str | None = None


# Feste Nummer der Abschlussperiode je Wirtschaftsjahr (DATEV-Konvention: Periode 13).
CLOSING_PERIOD_NUMBER = 13
MAX_REGULAR_PERIODS = 12

# Herkunft (``JournalEntry.source``) von Buchungen, die das System selbst erzeugt.
SOURCE_MANUAL = "manual"
SOURCE_STORNO = "storno"
# Ergebnisvortrag beim Jahresabschluss: Erfolgskonten gegen Gewinnvortrag
# glattgestellt (Abschlussperiode 13).
SOURCE_YEAR_END_CLOSE = "year_end_close"
# Saldovortrag der Bestandskonten ins Folgejahr (EB-Werte, Periode 1).
SOURCE_CARRYFORWARD = "carryforward"
# Buchung aus einem Kassenbuch-Eintrag (``app.services.cash_book``).
SOURCE_CASH_BOOK = "cash_book"
# Kursdifferenz beim Ausgleich und Stichtagsbewertung offener Posten (ADR-010).
SOURCE_FX_DIFFERENCE = "fx_difference"
SOURCE_FX_VALUATION = "fx_valuation"
# Steuer zum Monatskurs statt zum Rechnungskurs bei Istversteuerung; kein Umsatz (ADR-010).
SOURCE_VAT_FX_DIFFERENCE = "vat_fx_difference"
# Vortragsbuchungen: technische Buchungen des Jahresabschlusses, die in GuV,
# UStVA und Ertragsteuern nie Ergebnis oder Umsatz darstellen.
CARRYFORWARD_SOURCES = (SOURCE_YEAR_END_CLOSE, SOURCE_CARRYFORWARD)
# Quellen, die bestehende Partnerzuordnungen nur übernehmen (auch inaktive Partner).
PARTNER_MIRROR_SOURCES = (
    SOURCE_STORNO,
    SOURCE_CARRYFORWARD,
    SOURCE_FX_DIFFERENCE,
    SOURCE_FX_VALUATION,
)
# Versuche, eine Buchung mit neuer Nummer anzulegen, wenn die gezogene Nummer
# bereits vergeben ist (Altbestand mit gesellschaftsweitem Zähler, Wettlauf).
POSTING_NUMBER_ATTEMPTS = 5


def _last_day_of_month(year: int, month: int) -> int:
    return calendar.monthrange(year, month)[1]


def fiscal_year_bounds(start_month: int, dt: date) -> tuple[date, date, str]:
    """Grenzen und Label des regulären Wirtschaftsjahres, das ``dt`` enthält.

    ``start_month`` = 1 entspricht dem Kalenderjahr; jeder andere Wert einem
    abweichenden Wirtschaftsjahr, das im angegebenen Monat beginnt.
    """
    if start_month == 1:
        return date(dt.year, 1, 1), date(dt.year, 12, 31), str(dt.year)

    start_year = dt.year if dt.month >= start_month else dt.year - 1
    end_year = start_year + 1
    end_month = start_month - 1
    start_date = date(start_year, start_month, 1)
    end_date = date(end_year, end_month, _last_day_of_month(end_year, end_month))
    return start_date, end_date, f"{start_year}/{end_year}"


def build_periods_for_fiscal_year(fiscal_year: FiscalYear) -> list[Period]:
    """Erzeugt die Monatsperioden (auf die WJ-Grenzen zugeschnitten) plus Abschlussperiode.

    Für Rumpf- und abweichende Wirtschaftsjahre können die erste und letzte Periode
    Teilmonate sein. Perioden werden fortlaufend ab 1 nummeriert; die Abschlussperiode
    erhält immer die Nummer 13.
    """
    periods: list[Period] = []
    number = 1
    cursor = fiscal_year.start_date
    while cursor <= fiscal_year.end_date:
        month_end = date(cursor.year, cursor.month, _last_day_of_month(cursor.year, cursor.month))
        segment_end = min(month_end, fiscal_year.end_date)
        periods.append(
            Period(
                tenant_id=fiscal_year.tenant_id,
                fiscal_year_id=fiscal_year.id,
                period_number=number,
                start_date=cursor,
                end_date=segment_end,
                status="open",
                is_closing=False,
            )
        )
        number += 1
        if segment_end >= fiscal_year.end_date:
            break
        cursor = month_end + timedelta(days=1)

    if len(periods) > MAX_REGULAR_PERIODS:
        raise ValueError(
            "Ein Wirtschaftsjahr darf höchstens 12 Perioden umfassen. "
            "Bitte den Beginn auf einen Monatsersten legen."
        )

    periods.append(
        Period(
            tenant_id=fiscal_year.tenant_id,
            fiscal_year_id=fiscal_year.id,
            period_number=CLOSING_PERIOD_NUMBER,
            start_date=fiscal_year.end_date,
            end_date=fiscal_year.end_date,
            status="open",
            is_closing=True,
        )
    )
    return periods


def create_journal_entry(
    *, session: Session, payload: JournalEntryInput, commit: bool = True
) -> JournalEntry:
    """Legt eine Buchung an.

    Mit ``commit=False`` wird nur geflusht — der Aufrufer committet selbst und
    kann so weitere Änderungen (z. B. den Statuswechsel eines Bankumsatzes)
    atomar mit der Buchung zusammenfassen.
    """
    company = session.get(Company, payload.company_id)
    if company is None:
        raise JournalEntryCreationError("Gesellschaft nicht gefunden.")

    lines = _resolve_account_codes(session=session, company=company, lines=payload.lines)
    lines = _resolve_foreign_amounts(company=company, lines=lines)
    lines = _resolve_partner_numbers(session=session, company=company, lines=lines)
    lines = apply_entry_partner(
        session=session,
        company_id=company.id,
        lines=lines,
        partner_id=resolve_partner_reference(
            session=session,
            company_id=company.id,
            partner_id=payload.partner_id,
            partner_number=payload.partner_number,
        ),
    )
    tax_codes = _load_tax_codes(session=session, company=company, lines=lines)
    if payload.expand_tax_lines:
        lines = _expand_tax_lines(lines=lines, tax_codes=tax_codes)

    JournalEntryValidator.validate(
        JournalEntryDraft(
            status=payload.status,
            lines=[
                ValidationLine(
                    account_id=line.account_id,
                    debit_amount=line.debit_amount,
                    credit_amount=line.credit_amount,
                )
                for line in lines
            ],
        )
    )

    accounts = {
        account.id: account
        for account in session.execute(
            select(Account).where(
                Account.company_id == company.id,
                Account.id.in_([line.account_id for line in lines]),
            )
        )
        .scalars()
        .all()
    }

    for line in lines:
        account = accounts.get(line.account_id)
        if account is None:
            raise JournalEntryCreationError("Konto für Buchungszeile nicht gefunden.")
        # Ein Storno spiegelt eine vorhandene Buchung und bleibt auch dann möglich, wenn eines
        # ihrer Konten inzwischen abgeschaltet ist.
        if not account.is_active and payload.reversal_of_id is None:
            raise JournalEntryCreationError("Inaktive Konten dürfen nicht bebucht werden.")
        try:
            validate_controlling_assignment(
                session=session,
                company_id=company.id,
                entry_date=payload.entry_date,
                unit_id=line.cost_center_id,
                expected_type="cost_center",
            )
            validate_controlling_assignment(
                session=session,
                company_id=company.id,
                entry_date=payload.entry_date,
                unit_id=line.profit_center_id,
                expected_type="profit_center",
            )
        except ControllingError as exc:
            raise JournalEntryCreationError(str(exc)) from exc
        try:
            validate_partner_assignment(
                session=session,
                company_id=company.id,
                partner_id=line.partner_id,
                account=account,
                # Storno, Saldovortrag und Kursdifferenzen führen Bestehendes fort – auch bei
                # inzwischen deaktivierten Partnern.
                allow_inactive=payload.source in PARTNER_MIRROR_SOURCES,
            )
        except PartnerError as exc:
            raise JournalEntryCreationError(str(exc)) from exc

    _validate_tax_code_usage(lines=lines, accounts=accounts, tax_codes=tax_codes)

    fiscal_year = _get_or_create_fiscal_year(
        session=session,
        tenant_id=company.tenant_id,
        company_id=company.id,
        dt=payload.entry_date,
    )
    if fiscal_year.is_closed:
        raise JournalEntryCreationError(
            "Das Geschäftsjahr ist abgeschlossen. Buchung nicht möglich."
        )
    period = _get_or_create_period(
        session=session,
        tenant_id=company.tenant_id,
        fiscal_year_id=fiscal_year.id,
        dt=payload.entry_date,
        closing=payload.post_to_closing_period,
    )
    _ensure_period_is_open(session=session, period_id=period.id)

    for attempt in range(1, POSTING_NUMBER_ATTEMPTS + 1):
        posting_number = _next_posting_number(session=session, fiscal_year=fiscal_year)
        entry = JournalEntry(
            tenant_id=company.tenant_id,
            company_id=company.id,
            fiscal_year_id=fiscal_year.id,
            period_id=period.id,
            posting_number=posting_number,
            entry_date=payload.entry_date,
            service_date=payload.service_date,
            description=payload.description,
            source=payload.source,
            reversal_of_id=payload.reversal_of_id,
        )
        try:
            with session.begin_nested():
                session.add(entry)
                session.flush()
        except IntegrityError as exc:
            if not _is_posting_number_conflict(exc) or attempt == POSTING_NUMBER_ATTEMPTS:
                raise
            # Nummer bereits vergeben (Altbestand/Wettlauf): nächste Nummer ziehen.
            continue
        break

    for idx, line in enumerate(lines, start=1):
        line_payload = {
            "tenant_id": company.tenant_id,
            "journal_entry_id": entry.id,
            "line_number": idx,
            "account_id": line.account_id,
            "description": line.description,
            "currency_code": company.currency_code,
            "tax_code_id": line.tax_code_id,
            "cost_center_id": line.cost_center_id,
            "profit_center_id": line.profit_center_id,
            "partner_id": line.partner_id,
            "foreign_currency_code": line.foreign_currency_code,
            "foreign_amount": line.foreign_amount,
            "exchange_rate": line.exchange_rate,
        }
        if line.debit_amount > Decimal("0.00"):
            line_payload["debit_amount"] = line.debit_amount
        if line.credit_amount > Decimal("0.00"):
            line_payload["credit_amount"] = line.credit_amount

        session.add(JournalEntryLine(**line_payload))

    log_audit_event(
        session=session,
        tenant_id=company.tenant_id,
        company_id=company.id,
        entity_type="journal_entry",
        entity_id=str(entry.id),
        action="created",
        changed_by=payload.changed_by,
        payload={
            "posting_number": entry.posting_number,
            "entry_date": entry.entry_date.isoformat(),
            "description": entry.description,
            "line_count": len(lines),
            **(
                {"service_date": entry.service_date.isoformat()}
                if entry.service_date is not None
                else {}
            ),
        },
    )

    if commit:
        session.commit()
        session.refresh(entry)
    else:
        session.flush()
    return entry


def _resolve_account_codes(
    *,
    session: Session,
    company: Company,
    lines: list[JournalLineInput],
) -> list[JournalLineInput]:
    """Ersetzt Kontonummern (``account_code``) durch die interne Konto-ID.

    Zeilen mit gesetzter ``account_id`` bleiben unverändert. Für Zeilen, die nur
    eine Kontonummer tragen, wird das Konto der Gesellschaft anhand der eindeutigen
    Kontonummer nachgeschlagen.
    """
    codes_needed = {
        line.account_code.strip()
        for line in lines
        if line.account_id is None and line.account_code and line.account_code.strip()
    }
    id_by_code: dict[str, int] = {}
    if codes_needed:
        id_by_code = {
            code: account_id
            for account_id, code in session.execute(
                select(Account.id, Account.code).where(
                    Account.company_id == company.id,
                    Account.code.in_(codes_needed),
                )
            ).all()
        }

    resolved: list[JournalLineInput] = []
    for line in lines:
        if line.account_id is not None:
            resolved.append(line)
            continue
        code = (line.account_code or "").strip()
        if not code:
            raise JournalEntryCreationError(
                "Buchungszeile ohne Konto: account_id oder account_code angeben."
            )
        account_id = id_by_code.get(code)
        if account_id is None:
            raise JournalEntryCreationError(
                f"Konto mit Nummer {code} in dieser Gesellschaft nicht gefunden."
            )
        resolved.append(replace(line, account_id=account_id, account_code=code))
    return resolved


def _load_tax_codes(
    *, session: Session, company: Company, lines: list[JournalLineInput]
) -> dict[int, TaxCode]:
    """Steuercodes der Gesellschaft, die in den Zeilen referenziert werden."""
    tax_code_ids = {line.tax_code_id for line in lines if line.tax_code_id is not None}
    if not tax_code_ids:
        return {}
    return {
        tax_code.id: tax_code
        for tax_code in session.execute(
            select(TaxCode).where(
                TaxCode.company_id == company.id,
                TaxCode.id.in_(tax_code_ids),
            )
        )
        .scalars()
        .all()
    }


# Kontoarten, auf denen die Bemessungsgrundlage eines Steuercodes liegen darf:
# Vorsteuer entsteht aus Aufwand und Anlagenzugängen, Umsatzsteuer aus Erlösen
# (und erhaltenen Anzahlungen auf Verbindlichkeitskonten).
_ALLOWED_BASE_ACCOUNT_TYPES = {
    TAX_KIND_INPUT: {"expense", "asset"},
    TAX_KIND_OUTPUT: {"revenue", "income", "liability"},
}
_TAX_KIND_HINTS = {
    TAX_KIND_INPUT: "Vorsteuer gehört auf Aufwands- oder Anlagenkonten",
    TAX_KIND_OUTPUT: "Umsatzsteuer gehört auf Erlös- bzw. Ertragskonten",
}


def _validate_tax_code_usage(
    *,
    lines: list[JournalLineInput],
    accounts: dict[int, Account],
    tax_codes: dict[int, TaxCode],
) -> None:
    """Prüft die Richtung der Steuercodes gegen Kontoart und Soll-/Haben-Seite.

    Ein Vorsteuercode auf einer Erlöszeile würde die Vorsteuer im Haben mindern
    statt Umsatzsteuer auszuweisen (Kz 66 sinkt statt Kz 81 steigt). Explizite
    Steuerzeilen (Zeile auf dem Steuerkonto des Codes, z. B. Storno oder
    Netto-aus-Brutto) müssen auf derselben Seite stehen wie ihre
    Bemessungsgrundlage. Codes mit 0 % erzeugen keine Steuer und werden nicht
    gegen die Kontoart geprüft.
    """
    base_sides: dict[int, set[str]] = {}
    tax_lines: list[tuple[TaxCode, str]] = []
    for line in lines:
        if line.tax_code_id is None:
            continue
        tax_code = tax_codes.get(line.tax_code_id)
        if tax_code is None:
            raise JournalEntryCreationError("Steuercode für Buchungszeile nicht gefunden.")
        side = "debit" if line.debit_amount > Decimal("0.00") else "credit"
        if tax_code.vat_account_id is not None and line.account_id == tax_code.vat_account_id:
            tax_lines.append((tax_code, side))
            continue
        base_sides.setdefault(tax_code.id, set()).add(side)
        if tax_code.rate == Decimal("0.00"):
            continue
        account = accounts[line.account_id]
        if account.account_type not in _ALLOWED_BASE_ACCOUNT_TYPES.get(tax_code.kind, set()):
            label = "Vorsteuer" if tax_code.kind == TAX_KIND_INPUT else "Umsatzsteuer"
            raise JournalEntryCreationError(
                f"Steuercode {tax_code.code} ({label}) ist auf Konto {account.code} "
                f"(Kontoart {account.account_type}) nicht zulässig — "
                f"{_TAX_KIND_HINTS.get(tax_code.kind, '')}."
            )
    for tax_code, side in tax_lines:
        sides = base_sides.get(tax_code.id)
        if sides and side not in sides:
            raise JournalEntryCreationError(
                f"Die Steuerzeile zu {tax_code.code} muss auf derselben Seite (Soll/Haben) "
                "stehen wie ihre Bemessungsgrundlage."
            )


def resolve_partner_reference(
    *,
    session: Session,
    company_id: int,
    partner_id: int | None,
    partner_number: str | None,
) -> int | None:
    """Partner-ID aus ID und/oder Personenkontonummer; beide müssen übereinstimmen."""
    number = (partner_number or "").strip()
    if not number:
        if partner_id is not None:
            partner = session.get(BusinessPartner, partner_id)
            if partner is None or partner.company_id != company_id:
                raise JournalEntryCreationError(
                    "Geschäftspartner in dieser Gesellschaft nicht gefunden."
                )
        return partner_id
    partner = find_partner_by_number(session=session, company_id=company_id, number=number)
    if partner is None:
        raise JournalEntryCreationError(
            f"Geschäftspartner mit Nummer {number} in dieser Gesellschaft nicht gefunden."
        )
    if partner_id is not None and partner_id != partner.id:
        raise JournalEntryCreationError(
            f"partner_id und partner_number {number} bezeichnen verschiedene Partner."
        )
    return partner.id


def _resolve_partner_numbers(
    *,
    session: Session,
    company: Company,
    lines: list[JournalLineInput],
) -> list[JournalLineInput]:
    """Ersetzt Personenkontonummern (``partner_number``) durch die Partner-ID."""
    resolved: list[JournalLineInput] = []
    for line in lines:
        number = (line.partner_number or "").strip()
        if not number:
            resolved.append(line)
            continue
        partner_id = resolve_partner_reference(
            session=session,
            company_id=company.id,
            partner_id=line.partner_id,
            partner_number=number,
        )
        resolved.append(replace(line, partner_id=partner_id, partner_number=number))
    return resolved


def tax_account_ids(session: Session, company_id: int) -> set[int]:
    """Steuerkonten der Gesellschaft (Steuerkonto eines aktiven oder inaktiven Steuercodes)."""
    return set(
        session.execute(
            select(TaxCode.vat_account_id).where(
                TaxCode.company_id == company_id, TaxCode.vat_account_id.is_not(None)
            )
        ).scalars()
    )


def apply_entry_partner(
    *,
    session: Session,
    company_id: int,
    lines: list[JournalLineInput],
    partner_id: int | None,
) -> list[JournalLineInput]:
    """Setzt den Geschäftspartner der Buchung auf alle Zeilen ohne eigenen Partner.

    Steuerzeilen (Steuerkonto eines Steuercodes) bleiben ohne Partner – wie die
    automatisch erzeugten USt-/VSt-Zeilen. Auf Sammelkonten muss die Rolle des
    Partners passen; das prüft ``validate_partner_assignment`` beim Buchen.
    """
    if partner_id is None:
        return list(lines)
    tax_accounts = tax_account_ids(session, company_id)
    return [
        replace(line, partner_id=partner_id)
        if line.partner_id is None and line.account_id not in tax_accounts
        else line
        for line in lines
    ]


def _expand_tax_lines(
    *,
    lines: list[JournalLineInput],
    tax_codes: dict[int, TaxCode],
) -> list[JournalLineInput]:
    """Erzeugt für Zeilen mit Steuercode die automatische USt-/VSt-Teilbuchung.

    Beträge der Ursprungszeile gelten als Netto; die Steuerzeile wird auf derselben
    Seite (Soll/Haben) auf dem Steuerkonto des Steuercodes ergänzt.
    """
    if not tax_codes:
        return list(lines)

    expanded: list[JournalLineInput] = []
    for line in lines:
        expanded.append(line)
        if line.tax_code_id is None:
            continue

        tax_code = tax_codes.get(line.tax_code_id)
        if tax_code is None:
            raise JournalEntryCreationError("Steuercode für Buchungszeile nicht gefunden.")
        if not tax_code.is_active:
            raise JournalEntryCreationError("Inaktive Steuercodes dürfen nicht verwendet werden.")
        if tax_code.rate == Decimal("0.00"):
            continue
        if tax_code.vat_account_id is None:
            raise JournalEntryCreationError(
                f"Steuercode {tax_code.code} hat kein Steuerkonto hinterlegt."
            )

        net_amount = line.debit_amount if line.debit_amount > 0 else line.credit_amount
        tax_amount = (net_amount * tax_code.rate / Decimal("100")).quantize(
            Decimal("0.01"), rounding=ROUND_HALF_UP
        )
        if tax_amount <= Decimal("0.00"):
            continue

        is_debit = line.debit_amount > 0
        expanded.append(
            JournalLineInput(
                account_id=tax_code.vat_account_id,
                debit_amount=tax_amount if is_debit else Decimal("0.00"),
                credit_amount=tax_amount if not is_debit else Decimal("0.00"),
                description=f"{tax_code.code} {tax_code.rate}% auf {net_amount}",
                tax_code_id=tax_code.id,
                cost_center_id=line.cost_center_id,
                profit_center_id=line.profit_center_id,
            )
        )

    return expanded


def parse_decimal(value: str, *, places: int | None = 2) -> Decimal:
    """Parst einen Dezimalstring.

    Mit ``places`` (Standard 2 = Cent) werden Werte mit mehr Nachkommastellen
    abgelehnt statt stillschweigend gerundet (0,015 + 0,015 wäre sonst als
    0,03 buchbar); das Ergebnis ist auf ``places`` Stellen quantisiert
    (``"5"`` → ``5.00``). ``places=None`` parst ohne Stellenprüfung, z. B. für
    Prozentsätze, AfA-Sätze oder Mengen.
    """
    try:
        parsed = Decimal(str(value).strip())
    except (InvalidOperation, TypeError, AttributeError):
        raise JournalEntryCreationError("Betrag ist keine gültige Dezimalzahl.") from None
    if not parsed.is_finite():
        raise JournalEntryCreationError("Betrag ist keine gültige Dezimalzahl.")
    if places is None:
        return parsed
    quantum = Decimal(1).scaleb(-places)
    try:
        quantized = parsed.quantize(quantum)
    except InvalidOperation:
        raise JournalEntryCreationError("Betrag ist zu groß.") from None
    if quantized != parsed:
        raise JournalEntryCreationError(
            f"Betrag darf höchstens {places} Nachkommastellen haben ({format_number(parsed)})."
        )
    return quantized


def get_or_create_fiscal_year(
    *, session: Session, tenant_id: int, company_id: int, dt: date
) -> FiscalYear:
    """Geschäftsjahr zum Datum — vorhanden oder regulär angelegt (siehe unten)."""
    return _get_or_create_fiscal_year(
        session=session, tenant_id=tenant_id, company_id=company_id, dt=dt
    )


def _get_or_create_fiscal_year(
    *,
    session: Session,
    tenant_id: int,
    company_id: int,
    dt: date,
) -> FiscalYear:
    # Zuerst ein bereits vorhandenes (auch manuell angelegtes Rumpf-/abweichendes)
    # Wirtschaftsjahr suchen, dessen Zeitraum das Buchungsdatum umfasst.
    fiscal_year = _find_fiscal_year_containing(session=session, company_id=company_id, dt=dt)
    if fiscal_year:
        return fiscal_year

    # Sonst ein reguläres Wirtschaftsjahr anhand des Beginn-Monats der Gesellschaft anlegen.
    company = session.get(Company, company_id)
    start_month = company.fiscal_year_start_month if company else 1
    start_date, end_date, label = fiscal_year_bounds(start_month, dt)

    # Das automatische Jahr darf sich nicht mit manuell angelegten (Rumpf-/
    # abweichenden) Geschäftsjahren überschneiden — sonst entstünden zwei
    # Jahre für dasselbe Datum und die Zuordnung wäre Zufall.
    overlapping = (
        session.execute(
            select(FiscalYear.label)
            .where(
                FiscalYear.company_id == company_id,
                FiscalYear.start_date <= end_date,
                FiscalYear.end_date >= start_date,
            )
            .order_by(FiscalYear.start_date)
        )
        .scalars()
        .all()
    )
    if overlapping:
        raise JournalEntryCreationError(
            f"Für das Buchungsdatum {dt.isoformat()} existiert kein Geschäftsjahr; das "
            f"automatische Geschäftsjahr {label} ({start_date.isoformat()} – "
            f"{end_date.isoformat()}) würde sich mit {', '.join(overlapping)} überschneiden. "
            "Bitte das passende Geschäftsjahr in der Periodenverwaltung manuell anlegen."
        )

    fiscal_year = FiscalYear(
        tenant_id=tenant_id,
        company_id=company_id,
        label=label,
        start_date=start_date,
        end_date=end_date,
        is_closed=False,
    )
    try:
        with session.begin_nested():
            session.add(fiscal_year)
            session.flush()
            for period in build_periods_for_fiscal_year(fiscal_year):
                session.add(period)
    except IntegrityError:
        # Wettlauf: Eine parallele Buchung hat das Geschäftsjahr inzwischen
        # angelegt (UNIQUE auf Bezeichnung) — erneut nachschlagen.
        fiscal_year = _find_fiscal_year_containing(
            session=session, company_id=company_id, dt=dt
        )
        if fiscal_year is None:
            raise JournalEntryCreationError(
                f"Das Geschäftsjahr {label} konnte nicht angelegt werden (Bezeichnung "
                "bereits vergeben). Bitte das Geschäftsjahr manuell anlegen."
            ) from None
        return fiscal_year
    session.flush()
    return fiscal_year


def _find_fiscal_year_containing(
    *, session: Session, company_id: int, dt: date
) -> FiscalYear | None:
    """Das Geschäftsjahr, dessen Zeitraum ``dt`` enthält (eindeutig oder Fehler)."""
    matches = (
        session.execute(
            select(FiscalYear)
            .where(
                FiscalYear.company_id == company_id,
                FiscalYear.start_date <= dt,
                FiscalYear.end_date >= dt,
            )
            .order_by(FiscalYear.start_date, FiscalYear.id)
        )
        .scalars()
        .all()
    )
    if len(matches) > 1:
        labels = ", ".join(match.label for match in matches)
        raise JournalEntryCreationError(
            f"Mehrere Geschäftsjahre enthalten das Buchungsdatum {dt.isoformat()} "
            f"({labels}). Bitte die Geschäftsjahre in der Periodenverwaltung korrigieren."
        )
    return matches[0] if matches else None


def _get_or_create_period(
    *,
    session: Session,
    tenant_id: int,
    fiscal_year_id: int,
    dt: date,
    closing: bool = False,
) -> Period:
    if closing:
        period = (
            session.execute(
                select(Period).where(
                    Period.fiscal_year_id == fiscal_year_id,
                    Period.is_closing.is_(True),
                )
            )
            .scalars()
            .first()
        )
        if period:
            return period
        fiscal_year = session.get(FiscalYear, fiscal_year_id)
        # Altbestände können die Nummer 13 versehentlich als reguläre Periode
        # belegen; dann würde der Insert am UNIQUE-Constraint
        # uq_period_fiscal_year_number scheitern.
        number_taken = session.execute(
            select(Period.id).where(
                Period.fiscal_year_id == fiscal_year_id,
                Period.period_number == CLOSING_PERIOD_NUMBER,
            )
        ).first()
        if number_taken:
            raise JournalEntryCreationError(
                "Die Abschlussperiode kann nicht angelegt werden: Die Periodennummer "
                f"{CLOSING_PERIOD_NUMBER} ist bereits durch eine reguläre Periode belegt. "
                "Bitte die Perioden des Wirtschaftsjahres korrigieren."
            )
        period = Period(
            tenant_id=tenant_id,
            fiscal_year_id=fiscal_year_id,
            period_number=CLOSING_PERIOD_NUMBER,
            start_date=fiscal_year.end_date,
            end_date=fiscal_year.end_date,
            status="open",
            is_closing=True,
        )
        if _insert_period(session=session, period=period):
            return period
        # Wettlauf: Abschlussperiode wurde parallel angelegt — erneut nachschlagen.
        period = (
            session.execute(
                select(Period).where(
                    Period.fiscal_year_id == fiscal_year_id,
                    Period.is_closing.is_(True),
                )
            )
            .scalars()
            .first()
        )
        if period is None:
            raise JournalEntryCreationError(
                "Die Abschlussperiode konnte nicht angelegt werden. Bitte erneut versuchen."
            )
        return period

    # Reguläre Periode, deren Zeitraum das Buchungsdatum enthält.
    period = (
        session.execute(
            select(Period).where(
                Period.fiscal_year_id == fiscal_year_id,
                Period.is_closing.is_(False),
                Period.start_date <= dt,
                Period.end_date >= dt,
            )
        )
        .scalars()
        .first()
    )
    if period:
        return period

    # Fallback für Altbestände ohne vollständig generierte Perioden: fehlenden
    # (Teil-)Monat als reguläre Periode ergänzen. Bevorzugt wird – wie in
    # build_periods_for_fiscal_year – die deterministische Nummer aus dem
    # Monatsabstand zum WJ-Beginn. Bei Altbeständen kann diese Nummer jedoch
    # bereits durch eine anders zugeschnittene Periode belegt sein (frühere
    # Versionen nummerierten in Buchungsreihenfolge per max + 1); dann wird die
    # kleinste freie Nummer 1..12 verwendet, damit der UNIQUE-Constraint
    # uq_period_fiscal_year_number nicht verletzt wird.
    fiscal_year = session.get(FiscalYear, fiscal_year_id)
    taken_numbers = set(
        session.execute(
            select(Period.period_number).where(Period.fiscal_year_id == fiscal_year_id)
        ).scalars()
    )
    preferred_number = (
        (dt.year - fiscal_year.start_date.year) * 12
        + (dt.month - fiscal_year.start_date.month)
        + 1
    )
    period_number = next(
        (
            number
            for number in [preferred_number, *range(1, MAX_REGULAR_PERIODS + 1)]
            if 1 <= number <= MAX_REGULAR_PERIODS and number not in taken_numbers
        ),
        None,
    )
    if period_number is None:
        raise JournalEntryCreationError(
            "Für das Buchungsdatum existiert keine passende Periode und alle "
            "Periodennummern 1–12 sind bereits vergeben. Bitte die Perioden des "
            "Wirtschaftsjahres in der Periodenverwaltung prüfen."
        )
    month_end = date(dt.year, dt.month, _last_day_of_month(dt.year, dt.month))
    period = Period(
        tenant_id=tenant_id,
        fiscal_year_id=fiscal_year_id,
        period_number=period_number,
        start_date=max(date(dt.year, dt.month, 1), fiscal_year.start_date),
        end_date=min(month_end, fiscal_year.end_date),
        status="open",
        is_closing=False,
    )
    if _insert_period(session=session, period=period):
        return period
    # Wettlauf: Eine parallele Buchung hat die Periode inzwischen angelegt —
    # erneut nach dem Zeitraum suchen.
    period = (
        session.execute(
            select(Period).where(
                Period.fiscal_year_id == fiscal_year_id,
                Period.is_closing.is_(False),
                Period.start_date <= dt,
                Period.end_date >= dt,
            )
        )
        .scalars()
        .first()
    )
    if period is None:
        raise JournalEntryCreationError(
            "Die Buchungsperiode konnte nicht angelegt werden. Bitte erneut versuchen."
        )
    return period


def _insert_period(*, session: Session, period: Period) -> bool:
    """Legt eine Periode über einen Savepoint an.

    Gibt ``False`` zurück, wenn der UNIQUE-Constraint verletzt wurde (die Periode
    wurde parallel angelegt); die Session bleibt dabei benutzbar.
    """
    try:
        with session.begin_nested():
            session.add(period)
    except IntegrityError:
        return False
    return True


def posting_number_prefix(fiscal_year: FiscalYear) -> str:
    """Präfix der Buchungsnummern eines Geschäftsjahres (z. B. ``2026``, ``2026/2027``).

    Freie Bezeichnungen werden auf Ziffern, Buchstaben und ``/`` reduziert
    (``2026 (Rumpf)`` → ``2026-Rumpf``), damit die Nummer DATEV-tauglich bleibt.
    """
    label = re.sub(r"[^0-9A-Za-z/]+", "-", fiscal_year.label.strip()).strip("-")
    return label or str(fiscal_year.end_date.year)


def _max_existing_posting_number(*, session: Session, company_id: int, prefix: str) -> int:
    """Höchste bereits vergebene laufende Nummer mit diesem Präfix (Altbestand).

    Vor Einführung des Nummernkreises je Geschäftsjahr wurde gesellschaftsweit
    gezählt; der neue Zähler startet oberhalb der vorhandenen Nummern.
    """
    posting_numbers = session.execute(
        select(JournalEntry.posting_number).where(
            JournalEntry.company_id == company_id,
            JournalEntry.posting_number.like(f"{prefix}-%"),
        )
    ).scalars()
    highest = 0
    for posting_number in posting_numbers:
        suffix = posting_number[len(prefix) + 1 :]
        if suffix.isdigit():
            highest = max(highest, int(suffix))
    return highest


def _resolve_foreign_amounts(
    *, company: Company, lines: list[JournalLineInput]
) -> list[JournalLineInput]:
    """Prüft Fremdbeträge und ergänzt einen fehlenden Kurs aus den beiden Beträgen.

    Fremdbetrag und Betrag in Firmenwährung müssen zum Kurs passen (ein Cent Rundung und was die
    sechs Stellen des Kurses bei großen Beträgen ausmachen), sonst stünde auf der festgeschriebenen
    Zeile ein Kurs, der nicht gerechnet wurde.
    """
    resolved = []
    for number, line in enumerate(lines, start=1):
        has_foreign = line.foreign_currency_code or line.foreign_amount is not None
        if not has_foreign:
            if line.exchange_rate is not None:
                raise JournalEntryCreationError(
                    f"Zeile {number}: Ein Kurs braucht Fremdwährung und Fremdbetrag."
                )
            resolved.append(line)
            continue
        code = (line.foreign_currency_code or "").strip().upper()
        if len(code) != 3 or not code.isalpha():
            raise JournalEntryCreationError(
                f"Zeile {number}: Die Fremdwährung braucht einen Code aus drei Buchstaben."
            )
        if code == company.currency_code:
            raise JournalEntryCreationError(
                f"Zeile {number}: {code} ist die Firmenwährung, nicht eine Fremdwährung."
            )
        amount = line.debit_amount if line.debit_amount > 0 else line.credit_amount
        if line.foreign_amount is None or line.foreign_amount <= 0 or amount <= 0:
            raise JournalEntryCreationError(
                f"Zeile {number}: Fremdbetrag und Betrag in {company.currency_code} müssen größer "
                "0 sein."
            )
        rate = line.exchange_rate
        if rate is None:
            rate = (line.foreign_amount / amount).quantize(Decimal("0.000001"))
        elif rate <= 0:
            raise JournalEntryCreationError(f"Zeile {number}: Der Kurs muss größer 0 sein.")
        else:
            # So genau wie die Spalte: Das Siegel entsteht vor dem Speichern.
            rate = rate.quantize(Decimal("0.000001"), rounding=ROUND_HALF_UP)
        if rate <= 0:
            raise JournalEntryCreationError(f"Zeile {number}: Der Kurs muss größer 0 sein.")
        tolerance = Decimal("0.01") + line.foreign_amount / (rate * rate) * Decimal("0.0000005")
        if line.exchange_rate is not None and abs(line.foreign_amount / rate - amount) > tolerance:
            raise JournalEntryCreationError(
                f"Zeile {number}: {line.foreign_amount} {code} ergeben zum Kurs {rate} nicht "
                f"{amount} {company.currency_code}."
            )
        resolved.append(
            replace(
                line,
                foreign_currency_code=code,
                foreign_amount=line.foreign_amount.quantize(Decimal("0.01")),
                exchange_rate=rate,
            )
        )
    return resolved


def _next_posting_number(*, session: Session, fiscal_year: FiscalYear) -> str:
    """Zieht die nächste Buchungsnummer aus dem Nummernkreis des Geschäftsjahres.

    Die Sequenzzeile wird mit ``FOR UPDATE`` gesperrt (PostgreSQL), sodass
    parallele Buchungen nacheinander nummeriert werden. Fehlt die Zeile noch,
    wird sie oberhalb vorhandener Altnummern angelegt; legt eine parallele
    Transaktion sie gleichzeitig an, gewinnt der UNIQUE-Constraint und die
    Zeile wird erneut gesperrt gelesen.
    """
    sequence = lock_posting_numbers(session, fiscal_year)
    sequence.last_number += 1
    session.flush()
    return f"{posting_number_prefix(fiscal_year)}-{sequence.last_number:04d}"


def lock_posting_numbers(session: Session, fiscal_year: FiscalYear) -> PostingNumberSequence:
    """Sperrt den Nummernkreis des Geschäftsjahres.

    Wer in einer Transaktion mehrmals bucht oder vorher anderes ins Audit-Log schreibt, ruft das
    zuerst auf: Jede Buchung sperrt erst den Nummernkreis und dann das Audit-Log.
    """
    prefix = posting_number_prefix(fiscal_year)
    sequence_stmt = (
        select(PostingNumberSequence)
        .where(PostingNumberSequence.fiscal_year_id == fiscal_year.id)
        .with_for_update()
    )
    sequence = session.execute(sequence_stmt).scalar_one_or_none()
    if sequence is None:
        sequence = PostingNumberSequence(
            tenant_id=fiscal_year.tenant_id,
            company_id=fiscal_year.company_id,
            fiscal_year_id=fiscal_year.id,
            last_number=_max_existing_posting_number(
                session=session, company_id=fiscal_year.company_id, prefix=prefix
            ),
        )
        try:
            with session.begin_nested():
                session.add(sequence)
        except IntegrityError:
            sequence = session.execute(sequence_stmt).scalar_one()
    return sequence


def _is_posting_number_conflict(exc: IntegrityError) -> bool:
    message = str(exc.orig if exc.orig is not None else exc)
    return "posting_number" in message or "uq_journal_entry_company_no" in message


def first_open_posting_date(*, session: Session, company_id: int, on: date) -> date:
    """``on`` oder der erste Tag danach außerhalb gesperrter Perioden und abgeschlossener Jahre."""
    locked_periods = session.execute(
        select(Period.start_date, Period.end_date)
        .join(FiscalYear, FiscalYear.id == Period.fiscal_year_id)
        .join(PeriodLock, PeriodLock.period_id == Period.id)
        .where(
            FiscalYear.company_id == company_id,
            Period.is_closing.is_(False),
            Period.end_date >= on,
        )
    ).all()
    closed_years = session.execute(
        select(FiscalYear.start_date, FiscalYear.end_date).where(
            FiscalYear.company_id == company_id,
            FiscalYear.is_closed.is_(True),
            FiscalYear.end_date >= on,
        )
    ).all()
    day = on
    for start, end in sorted((*locked_periods, *closed_years)):
        if start <= day <= end:
            day = end + timedelta(days=1)
    return day


def _reported_periods(session: Session, item: OpenItem, on: date) -> list:
    """Festgehaltene Zeiträume bis ``on`` und danach, nur für Forderungen bei Istversteuerung."""
    company = session.get(Company, item.company_id)
    if item.item_type != "receivable" or company is None or company.vat_cash_basis_from is None:
        return []
    return session.execute(
        select(VatReturn.date_from, VatReturn.date_to, VatReturn.created_at)
        .where(VatReturn.company_id == item.company_id, VatReturn.date_to >= on)
        .order_by(VatReturn.date_from, VatReturn.date_to)
    ).all()


def lock_cash_basis_company(session: Session, company_id: int) -> None:
    """Festhalten, Ausgleich und Storno laufen bei Istversteuerung je Gesellschaft nacheinander.

    Das Festhalten rechnet aus Zahlungen, und Ausgleich und Storno lesen die festgehaltenen
    Zeiträume; gleichzeitig ginge eine Zahlung oder ein Storno in keiner Meldung auf. Als Erstes zu
    nehmen, noch vor dem Umsatz. Ohne Schlüsselsperre: Neue Verweise auf die Gesellschaft warten
    nicht.
    """
    session.execute(
        select(Company.id)
        .where(Company.id == company_id, Company.vat_cash_basis_from.is_not(None))
        .with_for_update(key_share=True)
    )


def first_unreported_day(*, session: Session, item: OpenItem, on: date) -> date:
    """``on`` oder der erste Tag danach außerhalb festgehaltener Umsatzsteuer-Zeiträume."""
    day = on
    for start, end, _ in _reported_periods(session, item, on):
        if start <= day <= end:
            day = end + timedelta(days=1)
    return day


def _vat_reversal_day(
    session: Session, item: OpenItem, settlement: OpenItemSettlement
) -> date | None:
    """Tag des Stornos für die UStVA, wenn er nicht der echte sein kann (ADR-010).

    War die Zahlung gemeldet, steht die Korrektur im nächsten offenen Zeitraum: Der gemeldete
    bleibt, wie er ist. Fehlt die Zahlung in der Meldung ihres Zeitraums, weil sie erst danach
    zugeordnet wurde, gibt es nichts zu korrigieren: Der Storno hebt sie an ihrem Tag auf.
    """
    payment_day = settlement.vat_payment_date
    covering = [
        created_at
        for start, end, created_at in _reported_periods(session, item, payment_day)
        if start <= payment_day <= end
    ]
    if covering and all(created_at < settlement.created_at for created_at in covering):
        return payment_day
    day = first_unreported_day(session=session, item=item, on=settlement.reversed_on)
    return day if day != settlement.reversed_on else None


def cash_basis_invoice_items(session: Session, entry: JournalEntry) -> list[OpenItem]:
    """Die Forderungen einer Buchung, die als Rechnung nach vereinnahmten Entgelten zählt.

    Entspricht dem, was die UStVA aufschiebt: Buchung im Zeitraum der Istversteuerung, mit
    Umsatzsteuer und verknüpftem Posten.
    """
    company = session.get(Company, entry.company_id)
    if (
        company is None
        or company.vat_cash_basis_from is None
        or entry.entry_date < company.vat_cash_basis_from
        or (
            company.vat_cash_basis_until is not None
            and entry.entry_date > company.vat_cash_basis_until
        )
    ):
        return []
    tax_accounts = company_tax_accounts(session=session, company_id=entry.company_id)

    def is_output_tax(line: JournalEntryLine) -> bool:
        if line.debit_amount == line.credit_amount:
            return False
        if line.tax_code_id is None:
            account = tax_accounts.get(line.account_id)
            return account is not None and account.kind == TAX_KIND_OUTPUT
        tax_code = session.get(TaxCode, line.tax_code_id)
        return tax_code.vat_account_id == line.account_id and tax_code.kind != TAX_KIND_INPUT

    if not any(is_output_tax(line) for line in entry.lines):
        return []
    return list(
        session.execute(
            select(OpenItem).where(
                OpenItem.journal_entry_id == entry.id, OpenItem.item_type == "receivable"
            )
        ).scalars()
    )


def _ensure_period_is_open(*, session: Session, period_id: int) -> None:
    locked = session.execute(select(PeriodLock.id).where(PeriodLock.period_id == period_id)).first()
    if locked:
        raise JournalEntryCreationError("Die Periode ist gesperrt. Buchung nicht möglich.")


def finalize_journal_entry(
    *,
    session: Session,
    journal_entry_id: int,
    changed_by: str,
) -> JournalEntry:
    """Schreibt eine Buchung fest (GoBD): danach ist sie unveränderbar.

    Korrekturen an festgeschriebenen Buchungen sind nur noch über
    ``reverse_journal_entry`` (Stornobuchung) möglich.
    """
    entry = session.execute(
        select(JournalEntry)
        .where(JournalEntry.id == journal_entry_id)
        .options(selectinload(JournalEntry.lines))
        .with_for_update()
    ).scalar_one_or_none()
    if entry is None:
        raise JournalEntryCreationError("Buchung nicht gefunden.")
    if entry.is_finalized:
        raise JournalEntryCreationError(
            f"Buchung {entry.posting_number} ist bereits festgeschrieben."
        )

    seal_journal_entry(
        entry,
        finalized_at=datetime.now(timezone.utc),
        finalized_by=changed_by,
    )

    log_audit_event(
        session=session,
        tenant_id=entry.tenant_id,
        company_id=entry.company_id,
        entity_type="journal_entry",
        entity_id=str(entry.id),
        action="finalized",
        changed_by=changed_by,
        payload={"posting_number": entry.posting_number},
    )
    session.commit()
    session.refresh(entry)
    return entry


def finalize_journal_entries_until(
    *,
    session: Session,
    company_id: int,
    up_to_date: date,
    changed_by: str,
) -> int:
    """Festschreibelauf: schreibt alle offenen Buchungen bis einschließlich Datum fest.

    Gibt die Anzahl der festgeschriebenen Buchungen zurück.
    """
    entries = (
        session.execute(
            select(JournalEntry)
            .where(
                JournalEntry.company_id == company_id,
                JournalEntry.is_finalized.is_(False),
                JournalEntry.entry_date <= up_to_date,
            )
            .options(selectinload(JournalEntry.lines))
            .order_by(JournalEntry.entry_date, JournalEntry.id)
            .with_for_update()
        )
        .scalars()
        .all()
    )
    if not entries:
        return 0

    finalized_at = datetime.now(timezone.utc)
    for entry in entries:
        seal_journal_entry(entry, finalized_at=finalized_at, finalized_by=changed_by)
        log_audit_event(
            session=session,
            tenant_id=entry.tenant_id,
            company_id=entry.company_id,
            entity_type="journal_entry",
            entity_id=str(entry.id),
            action="finalized",
            changed_by=changed_by,
            payload={
                "posting_number": entry.posting_number,
                "bulk_up_to_date": up_to_date.isoformat(),
            },
        )
    session.commit()
    return len(entries)


# Platzhalter für „Leistungsdatum nicht ändern“ (None entfernt es).
KEEP_SERVICE_DATE = object()
# Platzhalter für „Partner der Buchung nicht ändern“ (None entfernt ihn).
KEEP_PARTNER = object()
# Platzhalter für „Buchungstext nicht ändern“.
KEEP_DESCRIPTION = object()
MAX_DESCRIPTION_LENGTH = 500
# Text importierter E-Rechnungen; daran erkennt ``einvoice_import.find_booked_einvoice`` Dubletten.
_EINVOICE_TEXT = re.compile(r"e-rechnung .*\(", re.IGNORECASE)


def single_line_text(value: str | None) -> str:
    """Buchungstext einzeilig: Umbrüche und Mehrfach-Leerzeichen werden zu einem Leerzeichen."""
    return " ".join((value or "").split())


def description_lock_reason(session: Session, entry: JournalEntry) -> str | None:
    """Warum sich der Text dieser Buchung nicht ändern lässt; None, wenn er änderbar ist.

    Gesperrt ist er, wo ihn ein anderer Datensatz vorgibt oder eine Prüfung darauf aufbaut.
    """
    invoice_number = _sales_invoice_number(session, entry.id)
    if invoice_number is not None:
        return f"Der Buchungstext gehört zur Ausgangsrechnung {invoice_number}."
    cash_entry_number = session.execute(
        select(CashEntry.entry_number).where(CashEntry.journal_entry_id == entry.id)
    ).scalar()
    if cash_entry_number is not None:
        return f"Der Buchungstext gehört zu Eintrag Nr. {cash_entry_number} im Kassenbuch."
    if _EINVOICE_TEXT.match(entry.description or ""):
        return (
            "Am Buchungstext einer E-Rechnung erkennt der Import, dass die Rechnung schon "
            "gebucht ist."
        )
    return None


def amend_journal_entry(
    *,
    session: Session,
    company_id: int,
    journal_entry_id: int,
    changed_by: str,
    service_date: date | None | object = KEEP_SERVICE_DATE,
    line_partners: dict[int, int | None] | None = None,
    partner_id: int | None | object = KEEP_PARTNER,
    line_cost_centers: dict[int, int | None] | None = None,
    line_profit_centers: dict[int, int | None] | None = None,
    description: str | object = KEEP_DESCRIPTION,
) -> JournalEntry:
    """Ergänzt eine offene Buchung um Leistungsdatum, Geschäftspartner und Kontierung und
    berichtigt ihren Buchungstext.

    Vor der Festschreibung dürfen Buchungen berichtigt werden (GoBD, Katalog
    BOOK-001); jede Änderung steht mit altem und neuem Wert im Audit-Log.
    Beträge, Konten und Buchungsdatum bleiben unberührt. Partner gelten wie beim
    Buchen (``line_partners``: Zeilennummer → Partner-ID, None entfernt den
    Partner); ``partner_id`` setzt den Partner der Buchung auf alle übrigen Zeilen
    außer Steuerzeilen (None entfernt ihn dort). ``line_cost_centers`` und
    ``line_profit_centers`` (Zeilennummer → Einheit-ID, None entfernt sie) prüfen die
    Einheit wie beim Buchen (aktiv, gültig am Buchungsdatum). ``description`` ersetzt den
    Buchungstext, außer ``description_lock_reason`` nennt einen Grund dagegen; die Zeilentexte
    bleiben. Festgeschriebene, stornierte und
    Vortragsbuchungen, gesperrte Perioden und abgeschlossene Geschäftsjahre lehnt
    die Funktion ab – das festgeschriebene Storno spiegelt den alten Stand, ein
    Nachtrag am Original verschöbe Partnersaldo und Meldezeitraum.
    """
    entry = session.execute(
        select(JournalEntry)
        .where(JournalEntry.id == journal_entry_id, JournalEntry.company_id == company_id)
        .options(selectinload(JournalEntry.lines))
    ).scalar_one_or_none()
    if entry is None:
        raise JournalEntryCreationError("Buchung nicht gefunden.")
    if entry.is_finalized:
        raise JournalEntryCreationError(
            f"Buchung {entry.posting_number} ist festgeschrieben und unveränderbar; "
            "Korrekturen nur per Storno und Neubuchung."
        )
    if entry.source in CARRYFORWARD_SOURCES:
        raise JournalEntryCreationError(
            f"Buchung {entry.posting_number} ist eine Vortragsbuchung des Jahresabschlusses "
            "und kann nicht ergänzt werden."
        )
    if entry.source == SOURCE_VAT_FX_DIFFERENCE:
        raise JournalEntryCreationError(
            f"Buchung {entry.posting_number} gleicht die gemeldete Umsatzsteuer an und kann nicht "
            "ergänzt werden."
        )
    reversal_number = session.execute(
        select(JournalEntry.posting_number).where(JournalEntry.reversal_of_id == entry.id)
    ).scalar_one_or_none()
    if reversal_number is not None:
        raise JournalEntryCreationError(
            f"Buchung {entry.posting_number} ist storniert ({reversal_number}); ein Nachtrag "
            "würde nur das Original ändern, nicht das festgeschriebene Storno."
        )
    fiscal_year = session.get(FiscalYear, entry.fiscal_year_id)
    if fiscal_year is not None and fiscal_year.is_closed:
        raise JournalEntryCreationError(
            "Das Geschäftsjahr ist abgeschlossen. Ergänzung nicht möglich."
        )
    _ensure_period_is_open(session=session, period_id=entry.period_id)

    new_description = None
    if description is not KEEP_DESCRIPTION:
        new_description = single_line_text(description)
        if not new_description:
            raise JournalEntryCreationError("Der Buchungstext darf nicht leer sein.")
        if new_description == single_line_text(entry.description):
            new_description = None
        elif len(new_description) > MAX_DESCRIPTION_LENGTH:
            raise JournalEntryCreationError(
                f"Der Buchungstext darf höchstens {MAX_DESCRIPTION_LENGTH} Zeichen lang sein."
            )
        else:
            lock_reason = description_lock_reason(session, entry)
            if lock_reason is not None:
                raise JournalEntryCreationError(
                    f"Buchung {entry.posting_number}: {lock_reason} Er lässt sich nicht ändern."
                )

    changes: dict[str, object] = {}
    if service_date is not KEEP_SERVICE_DATE and service_date != entry.service_date:
        changes["service_date"] = {
            "old": entry.service_date.isoformat() if entry.service_date else None,
            "new": service_date.isoformat() if service_date else None,
        }
        entry.service_date = service_date

    lines_by_number = {line.line_number: line for line in entry.lines}
    requested = dict(line_partners or {})
    if partner_id is not KEEP_PARTNER:
        if partner_id is not None:
            resolve_partner_reference(
                session=session,
                company_id=entry.company_id,
                partner_id=partner_id,
                partner_number=None,
            )
        tax_accounts = tax_account_ids(session, entry.company_id)
        for line in entry.lines:
            if line.line_number not in requested and line.account_id not in tax_accounts:
                requested[line.line_number] = partner_id
    line_changes = []
    for line_number, line_partner_id in sorted(requested.items()):
        line = lines_by_number.get(line_number)
        if line is None:
            raise JournalEntryCreationError(
                f"Buchung {entry.posting_number} hat keine Zeile {line_number}."
            )
        if line_partner_id == line.partner_id:
            continue
        account = session.get(Account, line.account_id)
        try:
            validate_partner_assignment(
                session=session,
                company_id=entry.company_id,
                partner_id=line_partner_id,
                account=account,
            )
        except PartnerError as exc:
            raise JournalEntryCreationError(f"Zeile {line_number}: {exc}") from exc
        line_changes.append(
            {
                "line_number": line_number,
                "account_code": account.code,
                "old_partner_id": line.partner_id,
                "new_partner_id": line_partner_id,
            }
        )
        line.partner_id = line_partner_id
    if line_changes:
        changes["partners"] = line_changes

    # Leistungsdatum und Partner stehen auf der Rechnung; die Kontierung darf ergänzt werden.
    if changes:
        invoice_number = _sales_invoice_number(session, entry.id)
        if invoice_number is not None:
            raise JournalEntryCreationError(
                f"Buchung {entry.posting_number} gehört zur Ausgangsrechnung {invoice_number}; "
                "Leistungsdatum und Partner sind dort festgelegt."
            )

    for unit_type, requested_units in (
        ("cost_center", line_cost_centers),
        ("profit_center", line_profit_centers),
    ):
        unit_changes = []
        for line_number, unit_id in sorted((requested_units or {}).items()):
            line = lines_by_number.get(line_number)
            if line is None:
                raise JournalEntryCreationError(
                    f"Buchung {entry.posting_number} hat keine Zeile {line_number}."
                )
            field = f"{unit_type}_id"
            old_id = getattr(line, field)
            if unit_id == old_id:
                continue
            try:
                unit = validate_controlling_assignment(
                    session=session,
                    company_id=entry.company_id,
                    entry_date=entry.entry_date,
                    unit_id=unit_id,
                    expected_type=unit_type,
                )
            except ControllingError as exc:
                raise JournalEntryCreationError(f"Zeile {line_number}: {exc}") from exc
            old_unit = session.get(ControllingUnit, old_id) if old_id is not None else None
            unit_changes.append(
                {
                    "line_number": line_number,
                    "account_code": session.get(Account, line.account_id).code,
                    "old_id": old_id,
                    "old_code": old_unit.code if old_unit else None,
                    "new_id": unit_id,
                    "new_code": unit.code if unit else None,
                }
            )
            setattr(line, field, unit_id)
        if unit_changes:
            changes[f"{unit_type}s"] = unit_changes

    if new_description is not None:
        changes["description"] = {"old": entry.description, "new": new_description}
        entry.description = new_description

    if not changes:
        return entry
    log_audit_event(
        session=session,
        tenant_id=entry.tenant_id,
        company_id=entry.company_id,
        entity_type="journal_entry",
        entity_id=str(entry.id),
        action="amended",
        changed_by=changed_by,
        payload={"posting_number": entry.posting_number, **changes},
    )
    session.commit()
    session.refresh(entry)
    return entry


def reverse_journal_entry(
    *,
    session: Session,
    journal_entry_id: int,
    reversal_date: date,
    changed_by: str,
    commit: bool = True,
    from_sales_invoice: bool = False,
    from_cash_book: bool = False,
    from_settlement: bool = False,
) -> JournalEntry:
    """Storniert eine Buchung über eine Gegenbuchung (GoBD-Storno-Prinzip).

    Die Originalbuchung bleibt unverändert; die Stornobuchung spiegelt alle
    Zeilen (Soll/Haben vertauscht) und verweist über ``reversal_of_id`` auf das
    Original. Die Stornobuchung wird sofort festgeschrieben. Das geht auch, wenn ein Konto
    der Buchung inzwischen inaktiv ist.

    Nebenbücher werden mitgezogen (Storno-Hooks): ein aus der Buchung
    entstandener Bankumsatz geht zurück auf „open“, ein AfA-Satz wird
    zurückgenommen (Buchwert und Anlagenstatus folgen dem Hauptbuch, der Satz im
    Steuerbuch fällt für das Jahr des Stornos weg), ein
    gebuchter Lohnlauf wird wieder zum Entwurf und ein mit dieser Buchung
    ausgeglichener offener Posten lebt wieder auf. Alles in einer Transaktion.

    Mit ``commit=False`` wird nur geflusht, der Aufrufer committet selbst. Die Buchung einer
    Ausgangsrechnung lässt sich nur über deren Storno zurücknehmen (``from_sales_invoice``),
    sonst liefen Rechnung und offener Posten auseinander. Die Buchung eines Kassenbuch-Eintrags
    storniert nur das Kassenbuch (``from_cash_book=True``), sonst liefen Kassenbestand und
    Konto auseinander. Die Kursdifferenz einer Zahlung fällt nur mit dem Storno der Zahlung weg
    (``from_settlement``), sonst stünde am Ausgleich eine Differenz ohne Buchung.
    """
    original = session.get(JournalEntry, journal_entry_id)
    if original is None:
        raise JournalEntryCreationError("Buchung nicht gefunden.")
    if not from_sales_invoice:
        invoice_number = _sales_invoice_number(session, original.id)
        if invoice_number is not None:
            raise JournalEntryCreationError(
                f"Buchung {original.posting_number} gehört zur Ausgangsrechnung "
                f"{invoice_number}; bitte die Rechnung stornieren."
            )
    if not from_cash_book:
        cash_entry_number = session.execute(
            select(CashEntry.entry_number).where(CashEntry.journal_entry_id == original.id)
        ).scalar()
        if cash_entry_number is not None:
            raise JournalEntryCreationError(
                f"Buchung {original.posting_number} gehört zu Eintrag Nr. {cash_entry_number} "
                "im Kassenbuch und kann nur dort storniert werden."
            )
    if original.source == SOURCE_FX_DIFFERENCE and not from_settlement:
        raise JournalEntryCreationError(
            f"Buchung {original.posting_number} ist die Kursdifferenz einer Zahlung und fällt "
            "mit dem Storno dieser Zahlung weg."
        )
    if original.source == SOURCE_VAT_FX_DIFFERENCE:
        raise JournalEntryCreationError(
            f"Buchung {original.posting_number} gleicht die gemeldete Umsatzsteuer an. Wird eine "
            "Zahlung storniert, bucht der Zeitraum des Stornos die Differenz zurück."
        )
    if original.reversal_of_id is not None:
        raise JournalEntryCreationError(
            f"Buchung {original.posting_number} ist selbst eine Stornobuchung "
            "und kann nicht storniert werden."
        )
    if reversal_date < original.entry_date:
        raise JournalEntryCreationError(
            f"Das Stornodatum {reversal_date.isoformat()} darf nicht vor dem "
            f"Buchungsdatum {original.entry_date.isoformat()} der Buchung "
            f"{original.posting_number} liegen."
        )
    if original.source in CARRYFORWARD_SOURCES:
        raise JournalEntryCreationError(
            f"Buchung {original.posting_number} ist eine Vortragsbuchung des "
            "Jahresabschlusses und kann nicht storniert werden."
        )
    # Nur auf oberster Ebene: Wer hier mit commit=False ankommt, hat womöglich schon ins Audit
    # geschrieben, und die Gesellschaft kommt in der Sperrreihenfolge vor dem Audit.
    if commit:
        lock_cash_basis_company(session, original.company_id)
    if blocked := depreciation_reversal_block(session, original.id, lock=commit):
        raise JournalEntryCreationError(blocked)
    # Die Zahlung sperren, bevor der Storno etwas anlegt, in derselben Reihenfolge wie der
    # Ausgleich offener Posten: erst die Umsätze dieser Buchung, dann sie selbst (ohne
    # Schlüsselsperre, siehe settle_open_item). Ein gleichzeitiger Ausgleich mit ihr wartet so auf
    # den Storno und sieht ihn, oder der Storno wartet und nimmt den Ausgleich mit zurück. Ohne
    # die Sperre blieb ein solcher Ausgleich an der stornierten Buchung hängen, oder beide
    # warteten aufeinander (Umsatz gegen Audit-Protokoll). Auch ein zweiter Storno wartet hier.
    # Bei einer Rechnung nach Ist auch die Umsätze ihrer Ausgleiche und danach ihre Posten, damit
    # die Prüfung auf Zahlungen weiter unten nicht gegen einen neuen Ausgleich läuft.
    invoice_item_ids = [item.id for item in cash_basis_invoice_items(session, original)]
    session.execute(
        select(BankTransaction.id)
        .where(
            or_(
                BankTransaction.journal_entry_id == original.id,
                BankTransaction.id.in_(
                    select(OpenItemSettlement.bank_transaction_id).where(
                        OpenItemSettlement.open_item_id.in_(invoice_item_ids),
                        OpenItemSettlement.reversed_on.is_(None),
                    )
                ),
            )
        )
        .order_by(BankTransaction.id)
        .with_for_update()
    )
    session.execute(
        select(JournalEntry.id)
        .where(JournalEntry.id == original.id)
        .with_for_update(key_share=True)
    )
    if invoice_item_ids:
        session.execute(
            select(OpenItem.id)
            .where(OpenItem.id.in_(invoice_item_ids))
            .order_by(OpenItem.id)
            .with_for_update()
        )
    already_reversed = session.execute(
        select(JournalEntry.posting_number).where(
            JournalEntry.reversal_of_id == original.id
        )
    ).first()
    if already_reversed:
        raise JournalEntryCreationError(
            f"Buchung {original.posting_number} wurde bereits storniert "
            f"({already_reversed.posting_number})."
        )
    _refuse_paid_cash_basis_invoice(session, original)

    original_period = session.get(Period, original.period_id)

    # Zeilen gespiegelt übernehmen (inkl. Steuercode als Kennzeichnung).
    # Die Steuerzeilen des Originals sind bereits enthalten; die Auto-Expansion
    # wird deshalb über expand_tax_lines=False abgeschaltet.
    mirrored_lines = [
        JournalLineInput(
            account_id=line.account_id,
            debit_amount=line.credit_amount,
            credit_amount=line.debit_amount,
            description=line.description,
            tax_code_id=line.tax_code_id,
            cost_center_id=line.cost_center_id,
            profit_center_id=line.profit_center_id,
            partner_id=line.partner_id,
            foreign_currency_code=line.foreign_currency_code,
            foreign_amount=line.foreign_amount,
            exchange_rate=line.exchange_rate,
        )
        for line in sorted(original.lines, key=lambda line: line.line_number)
    ]

    reversal = create_journal_entry(
        session=session,
        payload=JournalEntryInput(
            company_id=original.company_id,
            entry_date=reversal_date,
            description=f"Storno {original.posting_number}: {original.description}",
            status="posted",
            changed_by=changed_by,
            lines=mirrored_lines,
            post_to_closing_period=bool(original_period and original_period.is_closing),
            source="storno",
            reversal_of_id=original.id,
            expand_tax_lines=False,
            # Das Storno übernimmt das Leistungsdatum und neutralisiert die
            # Umsatzsteuer damit im Meldezeitraum der Originalbuchung.
            service_date=original.service_date,
        ),
        # Stornobuchung, Festschreibung und Audit werden gemeinsam committet.
        commit=False,
    )

    # Stornobuchungen sind Korrekturbelege und werden sofort festgeschrieben.
    seal_journal_entry(
        reversal,
        finalized_at=datetime.now(timezone.utc),
        finalized_by=changed_by,
    )

    released = _release_subledgers(
        session=session, original=original, reversal=reversal, changed_by=changed_by
    )

    log_audit_event(
        session=session,
        tenant_id=original.tenant_id,
        company_id=original.company_id,
        entity_type="journal_entry",
        entity_id=str(original.id),
        action="reversed",
        changed_by=changed_by,
        payload={
            "posting_number": original.posting_number,
            "reversal_posting_number": reversal.posting_number,
            "reversal_entry_id": reversal.id,
            "reversal_date": reversal_date.isoformat(),
            "subledgers": released,
        },
    )
    if commit:
        session.commit()
        session.refresh(reversal)
    else:
        session.flush()
    return reversal


def _standing_settlements(session: Session, item: OpenItem) -> list[OpenItemSettlement]:
    return list(
        session.execute(
            select(OpenItemSettlement).where(
                OpenItemSettlement.open_item_id == item.id,
                OpenItemSettlement.reversed_on.is_(None),
            )
        ).scalars()
    )


def _refuse_paid_cash_basis_invoice(session: Session, original: JournalEntry) -> None:
    """Bei Istversteuerung bleibt eine Rechnung stehen, solange eine gebuchte Zahlung auf ihr steht.

    Die Zahlung zählt weiter; ohne Rechnung wiche das Steuerkonto dauerhaft von den Meldungen ab.
    Sie lässt sich zuerst stornieren. Ein Ausgleich ohne eigene Buchung bewegt nichts im Hauptbuch
    und fällt mit der Rechnung (``_release_subledgers``), ebenso die Zahlung auf dieser Buchung.
    """
    for item in cash_basis_invoice_items(session, original):
        for settlement in _standing_settlements(session, item):
            payment_entry_id = settlement.journal_entry_id
            if payment_entry_id is None and settlement.bank_transaction_id is not None:
                payment_entry_id = session.get(
                    BankTransaction, settlement.bank_transaction_id
                ).journal_entry_id
            if payment_entry_id is not None and payment_entry_id != original.id:
                raise JournalEntryCreationError(
                    f"Auf Posten {item.reference} steht eine Zahlung, die bei Istversteuerung "
                    "schon zählt. Bitte zuerst die Zahlung stornieren, dann Buchung "
                    f"{original.posting_number}."
                )


def _sales_invoice_number(session: Session, journal_entry_id: int) -> str | None:
    """Nummer der Ausgangsrechnung (keine Stornorechnung), die auf dieser Buchung beruht."""
    row = session.execute(
        select(SalesInvoice.invoice_number).where(
            SalesInvoice.journal_entry_id == journal_entry_id,
            SalesInvoice.invoice_type == "invoice",
        )
    ).first()
    return row[0] if row else None


def _payable_invoice_reversed(session: Session, item: OpenItem) -> bool:
    """Ob die Buchung, aus der eine Verbindlichkeit stammt, storniert ist."""
    if item.item_type != "payable" or item.journal_entry_id is None:
        return False
    return (
        session.execute(
            select(JournalEntry.id).where(JournalEntry.reversal_of_id == item.journal_entry_id)
        ).first()
        is not None
    )


def _release_subledgers(
    *, session: Session, original: JournalEntry, reversal: JournalEntry, changed_by: str
) -> dict[str, list[int]]:
    """Storno-Hooks: Nebenbücher an den Storno der Originalbuchung anpassen.

    Gibt je Nebenbuch die IDs der angepassten Datensätze zurück (für das
    Audit-Payload). Kein eigener Commit — läuft in der Storno-Transaktion.
    """
    released: dict[str, list[int]] = {}
    audit_common = {
        "session": session,
        "tenant_id": original.tenant_id,
        "company_id": original.company_id,
        "changed_by": changed_by,
    }
    link = {
        "journal_entry_id": original.id,
        "posting_number": original.posting_number,
        "reversal_entry_id": reversal.id,
        "reversal_posting_number": reversal.posting_number,
    }

    # Bank: verbuchter (oder per OPOS zugeordneter) Umsatz wieder offen.
    transactions = (
        session.execute(
            select(BankTransaction).where(BankTransaction.journal_entry_id == original.id)
        )
        .scalars()
        .all()
    )
    for transaction in transactions:
        previous_status = transaction.status
        transaction.status = "open"
        transaction.journal_entry_id = None
        log_audit_event(
            **audit_common,
            entity_type="bank_transaction",
            entity_id=str(transaction.id),
            action="unbooked",
            payload={**link, "previous_status": previous_status},
        )
        released.setdefault("bank_transactions", []).append(transaction.id)

    # Anlagen: AfA-/Abgangssatz zurücknehmen, damit Buchwert = Hauptbuch.
    depreciation_entries = (
        session.execute(
            select(DepreciationEntry).where(DepreciationEntry.journal_entry_id == original.id)
        )
        .scalars()
        .all()
    )
    for depreciation in depreciation_entries:
        asset = session.get(FixedAsset, depreciation.fixed_asset_id)
        payload = {
            **link,
            "depreciation_entry_id": depreciation.id,
            "fiscal_year": depreciation.fiscal_year,
            "kind": depreciation.kind,
            "amount": str(depreciation.amount),
        }
        session.delete(depreciation)
        session.add(
            DepreciationReversal(
                tenant_id=original.tenant_id,
                company_id=original.company_id,
                fixed_asset_id=depreciation.fixed_asset_id,
                journal_entry_id=original.id,
                reversal_journal_entry_id=reversal.id,
                kind=depreciation.kind,
                amount=depreciation.amount,
                booked_on=depreciation.depreciation_date,
                reversed_on=reversal.entry_date,
                created_by=changed_by,
            )
        )
        if asset is not None:
            if depreciation.kind == "abgang":
                asset.disposal_date = None
                asset.disposal_proceeds = None
            if asset.status in {"fully_depreciated", "disposed"}:
                asset.status = "active"
            log_audit_event(
                **audit_common,
                entity_type="fixed_asset",
                entity_id=str(asset.id),
                action="depreciation_reversed",
                payload={**payload, "status": asset.status},
            )
        released.setdefault("depreciation_entries", []).append(depreciation.id)

    if depreciation_entries:
        # Erst hier importiert: Die Anlagenbuchhaltung nutzt dieses Modul.
        from app.services.asset_tax import release_tax_year

        session.flush()
        for asset_id in sorted({item.fixed_asset_id for item in depreciation_entries}):
            asset = session.get(FixedAsset, asset_id)
            if asset is None:
                continue
            session.expire(asset, ["depreciation_entries", "depreciation_reversals"])
            if release_tax_year(session, asset, reversal.entry_date, changed_by):
                released.setdefault("asset_tax_years", []).append(asset_id)

    # Lohn: gebuchter Lauf zurück auf Entwurf (kann erneut gebucht werden).
    payroll_runs = (
        session.execute(select(PayrollRun).where(PayrollRun.journal_entry_id == original.id))
        .scalars()
        .all()
    )
    for run in payroll_runs:
        run.status = "draft"
        run.journal_entry_id = None
        run.posted_at = None
        log_audit_event(
            **audit_common,
            entity_type="payroll_run",
            entity_id=str(run.id),
            action="unposted",
            payload={**link, "period_label": run.period_label},
        )
        released.setdefault("payroll_runs", []).append(run.id)

    # OPOS: mit dieser Buchung ausgeglichene Posten leben wieder auf. Die Zeile der Zahlung bleibt
    # mit Stornodatum stehen: Bei Istversteuerung korrigiert das den Zeitraum des Stornos.
    # Ältere Zeilen kennen nur den Bankumsatz, nicht dessen Buchung.
    settlements = (
        session.execute(
            select(OpenItemSettlement).where(
                or_(
                    OpenItemSettlement.journal_entry_id == original.id,
                    and_(
                        OpenItemSettlement.journal_entry_id.is_(None),
                        OpenItemSettlement.bank_transaction_id.in_(
                            [transaction.id for transaction in transactions]
                        ),
                    ),
                ),
                OpenItemSettlement.reversed_on.is_(None),
            )
        )
        .scalars()
        .all()
    )
    restored_by_item: dict[int, Decimal] = {}
    restored_foreign: dict[int, Decimal] = {}
    for settlement in settlements:
        # Nie vor dem Ausgleich selbst: Sonst bliebe die Zahlung im Zeitraum dazwischen stehen.
        settlement.reversed_on = max(reversal.entry_date, settlement.settlement_date)
        settlement.vat_reversed_on = _vat_reversal_day(
            session, session.get(OpenItem, settlement.open_item_id), settlement
        )
        settlement.reversal_journal_entry_id = reversal.id
        restored_by_item[settlement.open_item_id] = (
            restored_by_item.get(settlement.open_item_id, Decimal("0.00")) + settlement.amount
        )
        if settlement.foreign_amount is not None:
            restored_foreign[settlement.open_item_id] = (
                restored_foreign.get(settlement.open_item_id, Decimal("0.00"))
                + settlement.foreign_amount
            )
        # Die Kursdifferenz dieser Zahlung fällt mit ihr weg.
        if settlement.fx_journal_entry_id is not None:
            # Die Differenz kann später gebucht sein als die Zahlung (gesperrter Monat).
            difference_date = session.get(JournalEntry, settlement.fx_journal_entry_id).entry_date
            reverse_journal_entry(
                session=session,
                journal_entry_id=settlement.fx_journal_entry_id,
                reversal_date=max(reversal.entry_date, difference_date),
                changed_by=changed_by,
                commit=False,
                from_settlement=True,
            )
    for item_id, restored in restored_by_item.items():
        item = session.get(OpenItem, item_id)
        # Eine stornierte Eingangsrechnung schuldet nichts mehr, auch wenn die Zahlung wegfällt.
        if _payable_invoice_reversed(session, item):
            continue
        item.open_amount = min(
            item.original_amount, (item.open_amount + restored).quantize(Decimal("0.01"))
        )
        if item_id in restored_foreign:
            item.foreign_open_amount = min(
                item.foreign_original_amount,
                (item.foreign_open_amount + restored_foreign[item_id]).quantize(Decimal("0.01")),
            )
        item.status = "open"
        item.settled_at = None
        item.settled_by = None
        if item.settlement_journal_entry_id == original.id:
            item.settlement_journal_entry_id = None
            item.settlement_amount = None
        log_audit_event(
            **audit_common,
            entity_type="open_item",
            entity_id=str(item.id),
            action="reopened",
            payload={
                **link,
                "restored_amount": str(restored),
                "open_amount": str(item.open_amount),
            },
        )
        released.setdefault("open_items", []).append(item.id)

    # Erst hier importiert: open_items nutzt dieses Modul.
    from app.services.open_items import close_open_item_by_cancellation

    # Rechnung nach Ist storniert: Was jetzt noch auf ihr steht, hat keine eigene Buchung und nichts
    # im Hauptbuch (siehe ``_refuse_paid_cash_basis_invoice``). Es fällt mit ihr, sonst zählte es
    # weiter, und ihr Posten schließt, sonst bliebe er offen und ginge in die Bewertung ein. Die
    # Ausgangsrechnung schließt ihren Posten selbst.
    is_sales_invoice = _sales_invoice_number(session, original.id) is not None
    for item in cash_basis_invoice_items(session, original):
        for settlement in _standing_settlements(session, item):
            settlement.reversed_on = max(reversal.entry_date, settlement.settlement_date)
            settlement.reversal_journal_entry_id = reversal.id
            settlement.vat_reversed_on = _vat_reversal_day(session, item, settlement)
            transaction = (
                session.get(BankTransaction, settlement.bank_transaction_id)
                if settlement.bank_transaction_id is not None
                else None
            )
            # Bleibt ein anderer Ausgleich mit diesem Umsatz stehen, bleibt er zugeordnet.
            if (
                transaction is not None
                and transaction.status == "matched"
                and session.execute(
                    select(OpenItemSettlement.id).where(
                        OpenItemSettlement.bank_transaction_id == transaction.id,
                        OpenItemSettlement.reversed_on.is_(None),
                    )
                ).first()
                is None
            ):
                transaction.status = "open"
                if item.bank_transaction_id == transaction.id:
                    item.bank_transaction_id = None
            log_audit_event(
                **audit_common,
                entity_type="open_item",
                entity_id=str(item.id),
                action="settlement_voided",
                payload={**link, "settlement_id": settlement.id},
            )
            released.setdefault("open_item_settlements", []).append(settlement.id)
        if not is_sales_invoice:
            close_open_item_by_cancellation(
                session=session, item=item, reversal_entry=reversal, changed_by=changed_by
            )
            released.setdefault("cancelled_open_items", []).append(item.id)

    # OPOS: Mit der Eingangsrechnung entfällt ihre Schuld, sonst stünde sie weiter im Zahllauf.
    # Forderungen schließt das Storno der Ausgangsrechnung selbst.
    invoice_items = (
        session.execute(
            select(OpenItem).where(
                OpenItem.journal_entry_id == original.id,
                OpenItem.item_type == "payable",
                OpenItem.status == "open",
            )
        )
        .scalars()
        .all()
    )
    for item in invoice_items:
        close_open_item_by_cancellation(
            session=session, item=item, reversal_entry=reversal, changed_by=changed_by
        )
        released.setdefault("cancelled_open_items", []).append(item.id)

    session.flush()
    return released
