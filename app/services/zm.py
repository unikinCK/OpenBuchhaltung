"""Zusammenfassende Meldung (ZM): EU-Umsätze je Kunden-USt-IdNr.

Grundlage sind dieselben Erlöszeilen wie in der UStVA (DATEV-Kontenfunktion des
Erlöskontos, ``revenue_kennzahl``):

* Kz 41 (steuerfreie innergemeinschaftliche Lieferungen) → Art „L“,
* Kz 42 (Lieferungen des ersten Abnehmers im Dreiecksgeschäft) → Art „D“,
* Kz 21 (sonstige Leistungen an EU-Unternehmer, § 18b) → Art „S“.

Den Kunden liefert der Geschäftspartner der Buchung (in der Regel auf der
Debitorenzeile); gemeldet werden Ländercode, USt-IdNr. und die Summe je Art,
Gutschriften mindern sie. Wie in der UStVA entfallen Centbeträge. Fehlt der
Partner oder seine gültige EU-USt-IdNr., erscheint die Zeile unter ``missing`` – außer
Buchung und Storno liegen beide im Zeitraum und heben sich auf.

``save_zm_return`` hält die Zeilen unveränderlich fest; geprüft und über ELSTER gesendet wird nur
ein festgehaltener Stand (``app.services.elster``, ADR-011).

Meldezeitraum (§ 18a Abs. 8 UStG): sonstige Leistungen nach dem Leistungsdatum
der Buchung, Lieferungen nach der Rechnung (Buchungsdatum), spätestens im Monat
nach der Lieferung (``app.services.tax_period``).
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from datetime import date
from decimal import ROUND_DOWN, Decimal

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.services.account_chart_check import detect_company_chart
from app.services.audit_log import log_audit_event
from app.services.elster_xml import ElsterXmlError
from app.services.elster_zm_xml import zm_period, zm_reportable_rows
from app.services.vat_returns import (
    EU_COUNTRY_CODES,
    VatReturnError,
    partner_vat_country,
    period_bounds,
    revenue_kennzahl,
    revenue_tax_rule,
    vat_entries,
)
from domain.models import BusinessPartner, Company, ZmReturn

ZERO = Decimal("0.00")
ZM_KINDS = {"41": "L", "42": "D", "21": "S"}
ZM_KIND_LABELS = {
    "L": "Innergemeinschaftliche Lieferung",
    "D": "Dreiecksgeschäft (erster Abnehmer)",
    "S": "Sonstige Leistung",
}
# Aufbau laut ZM-Schema; ob die Prüfziffer stimmt, meldet ERiC als Hinweis.
_VAT_ID_RE = re.compile(r"^[A-Z]{2}[A-Z0-9+*]{2,12}$")


class ZmReturnError(ValueError):
    """Die Zusammenfassende Meldung lässt sich so nicht festhalten."""


@dataclass(slots=True)
class ZmResult:
    rows: list[dict[str, object]] = field(default_factory=list)
    # Erlöszeilen ohne zuordenbare gültige EU-USt-IdNr. des Kunden.
    missing: list[dict[str, object]] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)


def _normalized_vat_id(vat_id: str | None) -> str:
    return re.sub(r"[\s.-]", "", vat_id or "").upper()


def _reported_vat_id(country: str | None, vat_id: str) -> str:
    """USt-IdNr. mit Länderkennzeichen, wie die ZM sie verlangt (Griechenland EL statt GR)."""
    number = vat_id[2:] if vat_id[:2].isalpha() else vat_id
    return f"{'EL' if country == 'GR' else country}{number}"


def compute_zm(
    *, session: Session, company_id: int, date_from: date, date_to: date
) -> ZmResult:
    """ZM-Zeilen (Land, USt-IdNr., Art, Betrag) für den Meldezeitraum."""
    chart = detect_company_chart(session=session, company_id=company_id)
    partners = {
        partner.id: partner
        for partner in session.execute(
            select(BusinessPartner).where(BusinessPartner.company_id == company_id)
        ).scalars()
    }
    totals: dict[tuple[str, str, str], Decimal] = {}
    names: dict[tuple[str, str, str], str] = {}
    result = ZmResult()

    entries = vat_entries(session, company_id, date_from, date_to, False)
    missing_by_entry: dict[int, list[dict[str, object]]] = {}

    for entry_id, entry in entries.items():
        partner_ids = {row.partner_id for row in entry.rows if row.partner_id is not None}
        partner = partners.get(next(iter(partner_ids))) if len(partner_ids) == 1 else None
        for row in entry.rows:
            if row.line_account_type not in {"revenue", "income"}:
                continue
            if row.tax_code_id is not None and row.rate != ZERO:
                continue
            kennzahl = revenue_kennzahl(chart, row.account_code)
            kind = ZM_KINDS.get(kennzahl or "")
            if kind is None:
                continue
            if not date_from <= entry.tax_point(revenue_tax_rule(kennzahl)) <= date_to:
                continue
            amount = row.credit_amount - row.debit_amount
            vat_id = _normalized_vat_id(partner.vat_id if partner else None)
            country = (
                partner_vat_country(partner.country_code, vat_id) if partner is not None else None
            )
            if len(partner_ids) > 1:
                reason = "mehrere Geschäftspartner in der Buchung"
            elif partner is None:
                reason = "kein Geschäftspartner zugeordnet"
            elif not vat_id:
                reason = "Geschäftspartner ohne USt-IdNr."
            elif country == "DE" or country not in EU_COUNTRY_CODES:
                reason = "USt-IdNr. nicht aus einem anderen EU-Mitgliedstaat"
            else:
                vat_id = _reported_vat_id(country, vat_id)
                country = vat_id[:2]
                if not _VAT_ID_RE.match(vat_id):
                    reason = "USt-IdNr. ungültig aufgebaut"
                elif country == "XI" and kind == "S":
                    reason = "nordirische USt-IdNr. (XI) gilt nicht für sonstige Leistungen"
                else:
                    reason = None
            if reason is not None:
                missing_by_entry.setdefault(entry_id, []).append(
                    {
                        "posting_number": entry.posting_number,
                        "entry_date": entry.entry_date.isoformat(),
                        "account_code": row.account_code,
                        "kind": kind,
                        "amount": str(amount.quantize(ZERO)),
                        "partner_name": partner.name if partner is not None else None,
                        "reason": reason,
                    }
                )
                continue
            key = (country, vat_id, kind)
            totals[key] = totals.get(key, ZERO) + amount
            names.setdefault(key, partner.name)

    # Buchung und Storno im selben Zeitraum heben sich auf: nicht als fehlend melden.
    for entry_id, entry in entries.items():
        if entry.reversal_of_id in missing_by_entry and entry_id in missing_by_entry:
            missing_by_entry.pop(entry.reversal_of_id)
            missing_by_entry.pop(entry_id)
    result.missing = [item for items in missing_by_entry.values() for item in items]

    for (country, vat_id, kind), amount in sorted(totals.items()):
        result.rows.append(
            {
                "country_code": country,
                "vat_id": vat_id,
                "kind": kind,
                "kind_label": ZM_KIND_LABELS[kind],
                "partner_name": names[(country, vat_id, kind)],
                "amount": str(amount.quantize(ZERO)),
                "amount_euro": str(amount.quantize(Decimal("1"), rounding=ROUND_DOWN)),
            }
        )
    if result.missing:
        result.warnings.append(
            f"{len(result.missing)} ZM-relevante Erlöszeile(n) ohne gültige EU-USt-IdNr. des "
            "Kunden: Geschäftspartner mit USt-IdNr. auf der Debitorenzeile der Buchung zuordnen."
        )
    if chart is None:
        result.warnings.append(
            "Kontenrahmen nicht erkannt: ZM-relevante Erlöskonten (8125/4125, 8336/4336 …) "
            "lassen sich nicht zuordnen."
        )
    return result


def list_zm_returns(
    *, session: Session, company_id: int, period_label: str | None = None
) -> list[ZmReturn]:
    """Festgehaltene Meldungen, neueste zuerst."""
    stmt = select(ZmReturn).where(ZmReturn.company_id == company_id)
    if period_label is not None:
        stmt = stmt.where(ZmReturn.period_label == period_label)
    return list(
        session.scalars(
            stmt.order_by(ZmReturn.date_from.desc(), ZmReturn.period_label, ZmReturn.version.desc())
        )
    )


def _latest_version(session: Session, company_id: int, period_label: str, *, lock: bool = False):
    stmt = (
        select(ZmReturn)
        .where(ZmReturn.company_id == company_id, ZmReturn.period_label == period_label)
        .order_by(ZmReturn.version.desc())
        .limit(1)
    )
    if lock:
        stmt = stmt.with_for_update().execution_options(populate_existing=True)
    return session.scalars(stmt).first()


def _filed_overlap(
    session: Session, company_id: int, date_from: date, date_to: date
) -> ZmReturn | None:
    return session.scalars(
        select(ZmReturn)
        .where(
            ZmReturn.company_id == company_id,
            ZmReturn.status == "uebermittelt",
            ZmReturn.date_from <= date_to,
            ZmReturn.date_to >= date_from,
        )
        .limit(1)
    ).first()


def zm_filing_problem(session: Session, zm_return: ZmReturn) -> str | None:
    """Warum dieser Stand nicht verbindlich abgegeben werden darf (sonst ``None``)."""
    latest = _latest_version(session, zm_return.company_id, zm_return.period_label)
    if latest is not None and latest.id != zm_return.id:
        return "Für diesen Zeitraum gibt es eine neuere Fassung der Zusammenfassenden Meldung."
    filed = _filed_overlap(
        session, zm_return.company_id, zm_return.date_from, zm_return.date_to
    )
    if filed is not None and filed.id != zm_return.id:
        return (
            f"Für {filed.period_label} ist schon eine Zusammenfassende Meldung abgegeben, deren "
            f"Zeitraum sich mit {zm_return.period_label} überschneidet."
        )
    return None


def zm_rows_changed(zm_return: ZmReturn, rows: list[dict[str, object]]) -> bool:
    """Ob die Buchungen inzwischen etwas anderes ergeben als festgehalten (volle Euro)."""

    def values(items):
        return {
            (row["vat_id"], row["kind"], row["amount_euro"]) for row in zm_reportable_rows(items)
        }

    return values(zm_return.rows) != values(rows)


def save_zm_return(
    *, session: Session, company_id: int, period_label: str, changed_by: str
) -> ZmReturn:
    """Hält die ZM eines Zeitraums fest; vor der Abgabe ersetzt eine neue Fassung die alte.

    Festgehalten wird nur eine vollständige Meldung: Umsätze ohne gültige USt-IdNr. fehlten sonst
    unbemerkt beim Bundeszentralamt.
    """
    # Festhalten läuft je Gesellschaft nacheinander, sonst bekämen zwei dieselbe Fassungsnummer.
    session.execute(
        select(Company.id).where(Company.id == company_id).with_for_update(key_share=True)
    )
    company = session.get(Company, company_id)
    if company is None:
        raise ZmReturnError("Gesellschaft nicht gefunden.")
    try:
        date_from, date_to, period_label = period_bounds(period_label)
        zm_period(period_label)
    except (VatReturnError, ElsterXmlError) as exc:
        raise ZmReturnError(str(exc)) from exc

    # Wartet auf eine laufende Abgabe der letzten Fassung und sieht danach ihr Ergebnis.
    previous = _latest_version(session, company_id, period_label, lock=True)
    if filed := _filed_overlap(session, company_id, date_from, date_to):
        raise ZmReturnError(
            f"Für {filed.period_label} ist schon eine Zusammenfassende Meldung abgegeben. "
            "Eine berichtigte Meldung geben Sie in Mein ELSTER ab."
        )

    result = compute_zm(
        session=session, company_id=company_id, date_from=date_from, date_to=date_to
    )
    if result.missing:
        reasons = "; ".join(
            f"{item['posting_number']}: {item['reason']}"
            + (f" ({item['partner_name']})" if item["partner_name"] else "")
            for item in result.missing[:5]
        )
        more = f" und {len(result.missing) - 5} weitere" if len(result.missing) > 5 else ""
        raise ZmReturnError(
            "Die Zusammenfassende Meldung ist noch nicht vollständig. Bitte zuerst klären: "
            f"{reasons}{more}."
        )
    if not zm_reportable_rows(result.rows):
        raise ZmReturnError(
            " ".join(result.warnings)
            or f"Für {period_label} gibt es keine meldepflichtigen EU-Umsätze; "
            "Nullmeldungen sind nicht abzugeben."
        )
    if previous is not None and previous.rows == result.rows:
        raise ZmReturnError(
            f"Die Zusammenfassende Meldung {period_label} ist mit genau diesen Werten schon "
            "festgehalten."
        )

    zm_return = ZmReturn(
        tenant_id=company.tenant_id,
        company_id=company.id,
        period_label=period_label,
        version=previous.version + 1 if previous is not None else 1,
        date_from=date_from,
        date_to=date_to,
        rows=result.rows,
        status="erstellt",
        created_by=changed_by,
    )
    session.add(zm_return)
    session.flush()
    log_audit_event(
        session=session,
        tenant_id=company.tenant_id,
        company_id=company.id,
        entity_type="zm_return",
        entity_id=str(zm_return.id),
        action="created",
        changed_by=changed_by,
        payload={
            "period_label": period_label,
            "version": zm_return.version,
            "date_from": date_from.isoformat(),
            "date_to": date_to.isoformat(),
            "rows": zm_return.rows,
        },
    )
    session.commit()
    session.refresh(zm_return)
    return zm_return
