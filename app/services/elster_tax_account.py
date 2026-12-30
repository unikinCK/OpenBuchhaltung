"""Steuerkonto beim Finanzamt abfragen, zeigen und der Buchhaltung gegenüberstellen (ADR-011).

Nur lesend: Hier wird nichts gemeldet, gezahlt, gebucht oder ausgeglichen. Jeder Abruf wird mit
Zeitpunkt, Umgebung und Ergebnis festgehalten, auch ein abgelehnter. Testdaten erscheinen nie neben
Echtdaten und werden nicht mit der Buchhaltung verglichen.
"""

from __future__ import annotations

import re
from collections import Counter
from collections.abc import Mapping
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.services.audit_log import log_audit_event
from app.services.elster import ElsterError
from app.services.elster_access import open_elster_access
from app.services.elster_tax_account_xml import (
    KIND_ASSESSED,
    KIND_OPEN,
    KIND_PAID,
    TAX_ACCOUNT_DATENART_VERSION,
    TAX_TYPES,
    build_tax_account_query_xml,
    parse_tax_account_answers,
    tax_account_parts,
    transfer_ticket,
)
from app.services.elster_xml import ElsterXmlError, elster_tax_number
from domain.models import BankTransaction, Company, ElsterTaxAccountQuery, VatReturn, WageTaxReturn

MAX_YEARS = 10
DUE_SOON_DAYS = 30
# Wertstellung beim Finanzamt und Buchungstag der Bank liegen einige Tage auseinander.
BANK_WINDOW_DAYS = 10
# Der Testmerker gilt nur mit Teststeuernummern; diese gehören zum Testfinanzamt 9198.
TEST_TAX_OFFICE = "9198"
RC_NOT_AUTHORIZED = "230077012"
ACTIVATION_HELP = (
    "Das Steuerkonto ist für dieses ELSTER-Zertifikat nicht freigeschaltet. So geht es in Mein "
    "ELSTER, angemeldet mit dem Zertifikat der Gesellschaft: 1. „Formulare und Leistungen“ → "
    "„Vollmachten verwalten“ → „Registrierung als Vollmachtnehmer“. 2. „Anlegen einer "
    "Abrufvollmacht“ mit der Steuernummer der Gesellschaft. 3. Den Vollmachtcode aus dem Brief "
    "unter „Vollmachtnehmersicht“ mit „Vollmacht freischalten“ eingeben. 4. Warten, bis die "
    "Steuernummer dort als „aktiv“ steht."
)
# Der Echtbetrieb lehnt die Zertifikatsdatei eines Organisationskontos ab (Stand 30.12.2026).
RC_SIGNATURE_NOT_ALLOWED = "130025001"
SIGNATURE_HELP = (
    "ELSTER lässt die hinterlegte Zertifikatsdatei für die Steuerkontoabfrage nicht zu. Ein "
    "späterer Abruf oder eine Abrufvollmacht ändert daran nichts. Für Organisationen erlaubt "
    "ELSTER diese Abfrage nur mit ElsterSecure, Sicherheitsstick oder Signaturkarte; "
    "OpenBuchhaltung kann nur Zertifikatsdateien verwenden. Einsehen lässt sich das Steuerkonto "
    "in Mein ELSTER, angemeldet mit einer dieser Login-Optionen: nach der Freischaltung der "
    "Abrufvollmacht unter „Formulare und Leistungen“ → „Steuerkontoabfrage“."
)


def fetch_tax_account(
    *,
    session: Session,
    company_id: int,
    changed_by: str,
    config: Mapping[str, object],
    year_from: int | None = None,
) -> ElsterTaxAccountQuery:
    """Fragt das Steuerkonto der Gesellschaft ab und hält die Antwort fest. Mit Commit.

    Auch eine Ablehnung durch ELSTER wird festgehalten (``status = rejected``).
    """
    access = open_elster_access(session, company_id, changed_by, config)
    company = access.company
    today = date.today()
    year_from = year_from or today.year - 1
    if not today.year - MAX_YEARS < year_from <= today.year:
        raise ElsterError(
            f"Das erste Jahr muss zwischen {today.year - MAX_YEARS + 1} und {today.year} liegen."
        )
    try:
        tax_number = elster_tax_number(company.tax_number, company.tax_office_number)
        if access.options.test and not tax_number.startswith(TEST_TAX_OFFICE):
            raise ElsterError(
                "Im Testmodus beantwortet ELSTER nur Teststeuernummern (Finanzamt "
                f"{TEST_TAX_OFFICE}). Das echte Steuerkonto lässt sich nur im Echtbetrieb abfragen."
            )
        payload_xml = build_tax_account_query_xml(
            sender=company.name[:100],
            tax_number=tax_number,
            parts=tax_account_parts(year_from=year_from, today=today),
            options=access.options,
        )
        tenant_id = company.tenant_id
        # Beendet die Lesetransaktion, bevor der Netzaufruf beginnt.
        session.commit()
        response_xml = access.request(
            payload_xml,
            datenart_version=TAX_ACCOUNT_DATENART_VERSION,
            service="Steuerkontoabfrage",
        )
        answers = parse_tax_account_answers(response_xml, tax_number)
    except ElsterXmlError as exc:
        raise ElsterError(str(exc)) from exc

    failed = next((item for item in answers if item.error), None)
    rejected = failed is not None and all(item.error for item in answers)
    query = ElsterTaxAccountQuery(
        tenant_id=tenant_id,
        company_id=company_id,
        environment=access.environment,
        tax_number=tax_number,
        date_from=date(year_from, 1, 1),
        status="rejected" if rejected else "answered",
        error_code=failed.error_code[:20] if rejected else None,
        error=failed.error[:300] if rejected else None,
        answers=[] if rejected else [item.as_dict() for item in answers],
        transfer_ticket=transfer_ticket(response_xml),
        queried_at=datetime.now(timezone.utc),
        queried_by=changed_by,
    )
    session.add(query)
    session.flush()
    # Beträge gehören nicht ins Protokoll, nur dass und mit welchem Ergebnis abgefragt wurde.
    log_audit_event(
        session=session,
        tenant_id=tenant_id,
        company_id=company_id,
        entity_type="elster_tax_account_query",
        entity_id=str(query.id),
        action=query.status,
        changed_by=changed_by,
        payload={
            "environment": query.environment,
            "date_from": query.date_from.isoformat(),
            "error_code": query.error_code,
            "transfer_ticket": query.transfer_ticket,
        },
    )
    session.commit()
    return query


def error_help(query: ElsterTaxAccountQuery) -> str:
    """Was der Benutzer nach einer Ablehnung tun kann."""
    if query.error_code == RC_SIGNATURE_NOT_ALLOWED:
        return SIGNATURE_HELP
    if query.error_code == RC_NOT_AUTHORIZED or "berechtigung" in (query.error or "").lower():
        return ACTIVATION_HELP
    return (
        "Bitte später erneut abrufen. Bleibt der Fehler, hilft die ELSTER-Hotline mit Code und "
        "Transferticket weiter."
    )


def list_tax_account_queries(
    session: Session, *, company_id: int, environment: str, limit: int = 20
) -> list[ElsterTaxAccountQuery]:
    """Abrufe einer Umgebung, neueste zuerst."""
    return list(
        session.scalars(
            select(ElsterTaxAccountQuery)
            .where(
                ElsterTaxAccountQuery.company_id == company_id,
                ElsterTaxAccountQuery.environment == environment,
            )
            .order_by(ElsterTaxAccountQuery.id.desc())
            .limit(limit)
        )
    )


def latest_answered_query(
    session: Session, *, company_id: int, environment: str
) -> ElsterTaxAccountQuery | None:
    return session.scalar(
        select(ElsterTaxAccountQuery)
        .where(
            ElsterTaxAccountQuery.company_id == company_id,
            ElsterTaxAccountQuery.environment == environment,
            ElsterTaxAccountQuery.status == "answered",
        )
        .order_by(ElsterTaxAccountQuery.id.desc())
        .limit(1)
    )


# ---------------------------------------------------------------------------
# Übersicht
# ---------------------------------------------------------------------------


def _rows(query: ElsterTaxAccountQuery, kind: str) -> list[dict[str, object]]:
    return [
        {
            **entry,
            "due": date.fromisoformat(entry["due"]) if entry["due"] else None,
            "amount": Decimal(entry["amount"]) if entry["amount"] is not None else None,
            "tax_type": answer["tax_type"],
        }
        for answer in query.answers
        if answer["kind"] == kind
        for entry in answer["entries"]
    ]


def _payable_until(due: date) -> date:
    """Fällt die Fälligkeit auf ein Wochenende, zählt der Montag (§ 108 Abs. 3 AO)."""
    return due + timedelta(days=7 - due.weekday() if due.weekday() >= 5 else 0)


def _open_status(row: dict[str, object], today: date) -> str:
    amount, due = row["amount"], row["due"]
    if amount is None:
        return "notice"
    if amount <= 0:
        return "credit"
    if due is None:
        return "open"
    if _payable_until(due) < today:
        return "overdue"
    return "due_soon" if due <= today + timedelta(days=DUE_SOON_DAYS) else "open"


def tax_account_overview(query: ElsterTaxAccountQuery, *, today: date) -> dict[str, object]:
    open_items = _rows(query, KIND_OPEN)
    for row in open_items:
        row["status"] = _open_status(row, today)
    order = ["overdue", "due_soon", "open", "notice", "credit"]
    open_items.sort(key=lambda row: (order.index(row["status"]), row["due"] or date.max))
    paid = _rows(query, KIND_PAID)
    paid.sort(key=lambda row: row["due"] or date.min, reverse=True)
    assessed = _rows(query, KIND_ASSESSED)
    for row in assessed:
        row["upcoming"] = row["due"] is not None and row["due"] > today
    assessed.sort(key=lambda row: row["due"] or date.min, reverse=True)

    # Was ELSTER nicht oder nicht deutbar geliefert hat, darf nicht als 0 € erscheinen.
    unknown = {
        answer["kind"] for answer in query.answers if answer["error"] or answer["unclassified"]
    }

    def total(kind, rows, condition) -> Decimal | None:
        if kind in unknown:
            return None
        amounts = [r["amount"] for r in rows if r["amount"] is not None and condition(r)]
        return sum(amounts, Decimal(0))

    def open_total(status: str) -> Decimal | None:
        return total(KIND_OPEN, open_items, lambda row: row["status"] == status)

    refunded = total(KIND_PAID, paid, lambda row: row["amount"] < 0)

    return {
        "open_items": open_items,
        "assessed": assessed,
        "paid": paid,
        "totals": {
            **{status: open_total(status) for status in order if status != "notice"},
            "paid": total(KIND_PAID, paid, lambda row: row["amount"] > 0),
            "refunded": None if refunded is None else -refunded,
        },
        "notices": sum(row["status"] == "notice" for row in open_items),
        "errors": [
            {
                "kind": answer["kind"],
                "tax_type": answer["tax_type"],
                "year": answer["year"],
                "code": answer["error_code"],
                "message": answer["error"],
            }
            for answer in query.answers
            if answer["error"]
        ],
        "unknown_kinds": sorted(unknown),
        "unclassified": any(answer["unclassified"] for answer in query.answers),
    }


# ---------------------------------------------------------------------------
# Gegenüberstellung mit der Buchhaltung
# ---------------------------------------------------------------------------

_TAX_OFFICE_RE = re.compile(r"finanzamt|finanzkasse|\bFA\b", re.IGNORECASE)
_TAX_PAYMENT_RE = re.compile(
    r"finanzamt|finanzkasse|\bFA\b|landes(haupt|ober)?kasse"
    r"|(umsatz|lohn|k(ö|oe)rperschaft|kapitalertrag|gewerbe)steuer|\b(USt|LSt|KSt|GewSt|KapESt)\b",
    re.IGNORECASE,
)
_MONTHS = ("jan", "feb", "mär", "apr", "mai", "jun", "jul", "aug", "sep", "okt", "nov", "dez")


def period_label(text: str) -> str | None:
    """``1.Vj.2026`` → ``2026-Q1``, ``05.2026`` oder ``Mai 2026`` → ``2026-05``, sonst ``None``."""
    text = text.strip()
    if match := re.fullmatch(r"([1-4])\.\s*Vj\.?\s*(\d{4})", text):
        return f"{match[2]}-Q{match[1]}"
    if match := re.fullmatch(r"(0?[1-9]|1[0-2])\s*[./]\s*(\d{4})", text):
        return f"{match[2]}-{int(match[1]):02d}"
    if match := re.fullmatch(r"([A-Za-zÄä]{3,9})\.?\s*(\d{4})", text):
        name = match[1].lower().replace("maerz", "märz")[:3]
        if name in _MONTHS:
            return f"{match[2]}-{_MONTHS.index(name) + 1:02d}"
    return None


def _bank_text(transaction: BankTransaction) -> str:
    return f"{transaction.counterparty or ''} {transaction.purpose or ''}"


def _main_tax(tax: str) -> str:
    """„Solidaritätszuschlag zur Körperschaftsteuer“ gehört zur Zahlung der Körperschaftsteuer."""
    return tax.rsplit(" zur ", 1)[-1].casefold()


def compare_payments(
    paid: list[dict[str, object]], transactions: list[BankTransaction]
) -> list[dict[str, object]]:
    """Zahlungen des Steuerkontos und Bankumsätze, nur bei eindeutiger Zuordnung verknüpft.

    Ein Umsatz passt mit gleichem Betrag, höchstens zehn Tagen Abstand und erkennbarem Bezug zum
    Finanzamt. Haben einzelne Zeilen keinen Umsatz, zählt die Summe der Steuer mit Nebenzeilen vom
    selben Tag (Körperschaftsteuer und Solidaritätszuschlag in einer Lastschrift).
    """
    rows = [row for row in paid if row["amount"] and row["due"]]
    unclear = [row for row in paid if not (row["amount"] and row["due"])]
    tax_payments = [item for item in transactions if _TAX_PAYMENT_RE.search(_bank_text(item))]
    window = timedelta(days=BANK_WINDOW_DAYS)

    def candidates(unit: list[dict[str, object]]) -> list[BankTransaction]:
        amount = -sum((row["amount"] for row in unit), Decimal(0))
        return [
            item
            for item in tax_payments
            if item.amount == amount and abs(item.booking_date - unit[0]["due"]) <= window
        ]

    groups: dict[tuple[date, str], list[dict[str, object]]] = {}
    for row in rows:
        groups.setdefault((row["due"], _main_tax(row["tax"])), []).append(row)
    units: list[tuple[list[dict[str, object]], list[BankTransaction]]] = []
    for group in groups.values():
        single = [([row], candidates([row])) for row in group]
        together = candidates(group) if len(group) > 1 else []
        if together and not any(found for _unit, found in single):
            units.append((group, together))
        else:
            units.extend(single)

    used = Counter(item.id for _unit, found in units for item in found)
    result = [
        {
            "state": "unclear",
            "date": row["due"],
            "taxes": [f"{row['tax']} {row['period']}".strip()],
            "amount": row["amount"],
            "note": row["note"],
            "transaction": None,
            "candidate_ids": [],
        }
        for row in unclear
    ]
    for unit, found in units:
        near = any(abs(item.booking_date - unit[0]["due"]) <= window for item in transactions)
        if len(found) == 1 and used[found[0].id] == 1:
            state = "match"
        elif found:
            state = "ambiguous"
        else:
            state = "missing" if near else "no_bank_data"
        result.append(
            {
                "state": state,
                "date": unit[0]["due"],
                "taxes": [f"{row['tax']} {row['period']}".strip() for row in unit],
                "amount": sum((row["amount"] for row in unit), Decimal(0)),
                "note": "; ".join(dict.fromkeys(row["note"] for row in unit if row["note"])),
                "transaction": found[0] if state == "match" else None,
                "candidate_ids": sorted(item.id for item in found),
            }
        )
    return sorted(result, key=lambda item: item["date"] or date.min, reverse=True)


def _reported_amounts(session: Session, company_id: int) -> dict[tuple[str, str], tuple]:
    """Kz 83 der festgehaltenen Anmeldungen je Steuerart und Zeitraum: Betrag und Status."""
    amounts: dict[tuple[str, str], tuple] = {}
    for item in session.scalars(select(VatReturn).where(VatReturn.company_id == company_id)):
        for row in item.kennzahlen:
            if str(row["kennziffer"]) == "83":
                amounts["USt", item.period_label] = (Decimal(str(row["amount"])), item.status)
    # Spätere Fassungen ersetzen frühere, eine abgegebene geht einer nur festgehaltenen vor.
    for item in session.scalars(
        select(WageTaxReturn)
        .where(WageTaxReturn.company_id == company_id)
        .order_by(WageTaxReturn.correction_number)
    ):
        key = ("LSt", item.period_label)
        if item.status != "uebermittelt" and amounts.get(key, (0, ""))[1] == "uebermittelt":
            continue
        for row in item.kennzahlen:
            if str(row["kennzahl"]) == "83":
                amounts[key] = (Decimal(str(row["amount"])), item.status)
    return amounts


def compare_assessments(
    session: Session, company_id: int, assessed: list[dict[str, object]]
) -> list[dict[str, object]]:
    """Sollstellungen je Voranmeldungszeitraum gegen Kz 83 der festgehaltenen Anmeldung."""
    totals: dict[tuple[str, str], Decimal] = {}
    for row in assessed:
        label = period_label(row["period"])
        if row["tax_type"] in ("USt", "LSt") and row["amount"] is not None and label:
            key = (row["tax_type"], label)
            totals[key] = totals.get(key, Decimal(0)) + row["amount"]
    reported = _reported_amounts(session, company_id) if totals else {}
    result = []
    for (tax_type, label), amount in sorted(totals.items(), key=lambda i: i[0][1], reverse=True):
        own, status = reported.get((tax_type, label), (None, None))
        state = "not_recorded" if own is None else "match" if own == amount else "different"
        result.append(
            {
                "state": state,
                "tax_type": tax_type,
                "tax": TAX_TYPES[tax_type],
                "period": label,
                "assessed": amount,
                "reported": own,
                "difference": None if own is None else amount - own,
                "filed": status == "uebermittelt",
            }
        )
    return result


def tax_account_comparison(
    session: Session, query: ElsterTaxAccountQuery, overview: Mapping[str, object]
) -> dict[str, object] | None:
    """Reine Gegenüberstellung; ``None`` bei Testdaten. Ändert und bucht nichts."""
    if query.environment != "production":
        return None
    window = timedelta(days=BANK_WINDOW_DAYS)
    transactions = list(
        session.scalars(
            select(BankTransaction)
            .where(
                BankTransaction.company_id == query.company_id,
                BankTransaction.currency_code == "EUR",
                BankTransaction.booking_date >= query.date_from - window,
            )
            .order_by(BankTransaction.booking_date.desc(), BankTransaction.id.desc())
        )
    )
    payments = compare_payments(overview["paid"], transactions)
    known = {item_id for row in payments for item_id in row["candidate_ids"]}
    # Ohne auswertbare Istbuchungen wäre jede Bankzahlung eine falsche Abweichung.
    readable = KIND_PAID not in overview["unknown_kinds"]
    return {
        "payments": payments,
        "assessments": compare_assessments(session, query.company_id, overview["assessed"]),
        "bank_only": [
            item
            for item in transactions
            if readable
            and item.id not in known
            and query.date_from <= item.booking_date <= query.queried_at.date()
            and _TAX_OFFICE_RE.search(_bank_text(item))
        ],
    }


# ---------------------------------------------------------------------------
# REST und MCP
# ---------------------------------------------------------------------------


def _plain(value: object) -> object:
    if isinstance(value, Decimal):
        return f"{value:.2f}"
    if isinstance(value, (date, datetime)):
        return value.isoformat()
    if isinstance(value, BankTransaction):
        return {
            "id": value.id,
            "booking_date": value.booking_date.isoformat(),
            "amount": f"{value.amount:.2f}",
            "counterparty": value.counterparty,
            "purpose": value.purpose,
            "status": value.status,
            "journal_entry_id": value.journal_entry_id,
        }
    if isinstance(value, Mapping):
        return {key: _plain(item) for key, item in value.items()}
    if isinstance(value, list):
        return [_plain(item) for item in value]
    return value


def serialize_tax_account_query(query: ElsterTaxAccountQuery) -> dict[str, object]:
    rejected = query.status == "rejected"
    return {
        "id": query.id,
        "company_id": query.company_id,
        "environment": query.environment,
        "status": query.status,
        "queried_at": query.queried_at.isoformat(),
        "queried_by": query.queried_by,
        "date_from": query.date_from.isoformat(),
        "transfer_ticket": query.transfer_ticket,
        "error_code": query.error_code,
        "error": query.error,
        "help": error_help(query) if rejected else None,
    }


def serialize_tax_account(
    session: Session, *, company: Company, environment: str, today: date
) -> dict[str, object]:
    """Letzter Stand des Steuerkontos mit Gegenüberstellung, ohne ELSTER abzufragen."""
    latest = next(
        iter(
            list_tax_account_queries(
                session, company_id=company.id, environment=environment, limit=1
            )
        ),
        None,
    )
    answered = latest_answered_query(session, company_id=company.id, environment=environment)
    overview = tax_account_overview(answered, today=today) if answered else None
    return {
        "company_id": company.id,
        "environment": environment,
        "latest_query": serialize_tax_account_query(latest) if latest else None,
        "account_query": serialize_tax_account_query(answered) if answered else None,
        "account": _plain(overview) if overview else None,
        "comparison": (
            _plain(tax_account_comparison(session, answered, overview)) if answered else None
        ),
    }
