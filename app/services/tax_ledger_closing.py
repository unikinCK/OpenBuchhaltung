"""Steuerbuch eines Wirtschaftsjahres festschreiben und wieder öffnen (ADR-016).

Festschreiben setzt ein abgeschlossenes Wirtschaftsjahr und eine Steuerbilanz voraus, die aufgeht.
Es versiegelt jeden Satz und das ganze Jahr und legt Überleitungsrechnung, Steuerbilanz und
Verzeichnis als Belege ab. Wiederöffnen geht nur, solange für das Jahr nichts verbindlich abgegeben
ist. Es entfernt kein Siegel: Festgeschriebene Sätze lassen sich danach nur stornieren.
"""

from __future__ import annotations

from datetime import date, datetime, timezone
from pathlib import Path
from typing import Any
from uuid import uuid4

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.services.asset_tax_register import tax_asset_register
from app.services.audit_log import log_audit_event
from app.services.company_lock import lock_company_for_snapshot
from app.services.content_hash import canonical_hash
from app.services.documents import CAPTURE_SOURCE_TAX_LEDGER, document_file_metadata
from app.services.tax_ledger import (
    REASON_LIMIT,
    TaxLedgerNotFound,
    _adjustments,
    _company,
    _fiscal_year,
    _text,
    adjustment_asset,
    filed_labels,
    json_ready,
    tax_reconciliation,
)
from app.services.tax_ledger_export import (
    ASSET_REGISTER,
    BALANCE_SHEET,
    FILE_NAMES,
    RECONCILIATION,
    tax_ledger_pdf,
)
from app.services.tax_ledger_rules import TaxLedgerError, span_for
from app.services.tax_ledger_seal import (
    SEAL_VERSION,
    active_closing,
    closed_fiscal_years,
    closing_hash,
    closing_problems,
    movement_list,
    record_list,
    seal_tax_adjustment,
)
from app.services.tax_result import tax_result_with_report
from domain.models import (
    Company,
    Document,
    EBalanceSheet,
    ElsterSubmission,
    FiscalYear,
    IncomeTaxReturn,
    TaxAdjustment,
    TaxAdjustmentAsset,
    TaxLedgerClosing,
)

STALE = (
    "Der Stand hat sich seit der Anzeige geändert oder die Prüfsumme fehlt. Bitte die Werte noch "
    "einmal ansehen und dann bestätigen."
)
SEAL_BROKEN = (
    "passt nicht mehr zu seinem Siegel. Bitte zuerst die Integritätsprüfung ausführen und klären, "
    "was geändert wurde."
)


def _closings(session: Session, fiscal_year_id: int) -> list[TaxLedgerClosing]:
    return list(
        session.scalars(
            select(TaxLedgerClosing)
            .where(TaxLedgerClosing.fiscal_year_id == fiscal_year_id)
            .order_by(TaxLedgerClosing.version.desc())
        )
    )


def _year_adjustments(session: Session, fiscal_year: FiscalYear) -> list[TaxAdjustment]:
    return [
        item
        for item in _adjustments(session, fiscal_year.company_id, until=fiscal_year)
        if item.fiscal_year_id == fiscal_year.id
    ]


def _open_earlier_years(session: Session, fiscal_year: FiscalYear) -> list[str]:
    """Frühere Jahre desselben Steuerbuchs, die noch nicht festgeschrieben sind."""
    span = span_for(
        session, fiscal_year.company_id, fiscal_year.start_date, fiscal_year.start_date
    )
    closed = {item.id for item in closed_fiscal_years(session, fiscal_year.company_id)}
    earlier = session.scalars(
        select(FiscalYear)
        .where(
            FiscalYear.company_id == fiscal_year.company_id,
            FiscalYear.start_date >= span.start.start_date,
            FiscalYear.start_date < fiscal_year.start_date,
        )
        .order_by(FiscalYear.start_date)
    )
    return [item.label for item in earlier if item.id not in closed]


def _year_result(session: Session, fiscal_year: FiscalYear):
    """Ergebnis und Überleitung des Jahres; ``TaxLedgerError``, wenn etwas nicht aufgeht."""
    return tax_result_with_report(
        session,
        fiscal_year.company_id,
        fiscal_year_id=fiscal_year.id,
        date_from=fiscal_year.start_date,
        date_to=fiscal_year.end_date,
    )


def _obstacles(session: Session, fiscal_year: FiscalYear) -> list[str]:
    """Warum sich das Steuerbuch des Jahres noch nicht festschreiben lässt."""
    label = fiscal_year.label
    obstacles = []
    if not fiscal_year.is_closed:
        obstacles.append(
            f"Das Wirtschaftsjahr {label} ist noch nicht abgeschlossen (Buchhaltung → Perioden)."
        )
    if earlier := _open_earlier_years(session, fiscal_year):
        obstacles.append(
            f"Bitte die Jahre der Reihe nach festschreiben, noch offen: {', '.join(earlier)}."
        )
    broken = [
        item.fiscal_year.label
        for item in session.scalars(
            select(TaxLedgerClosing)
            .join(FiscalYear, FiscalYear.id == TaxLedgerClosing.fiscal_year_id)
            .where(
                TaxLedgerClosing.company_id == fiscal_year.company_id,
                FiscalYear.start_date <= fiscal_year.start_date,
            )
            .order_by(FiscalYear.start_date, TaxLedgerClosing.version)
        )
        if closing_problems(session, item)
    ]
    if broken:
        obstacles.append(f"Das Steuerbuch {', '.join(dict.fromkeys(broken))} {SEAL_BROKEN}")
    return obstacles


def _checksum(session: Session, fiscal_year: FiscalYear, fingerprint: str) -> str:
    """Genau der Stand, den der Benutzer vor dem Festschreiben gesehen hat."""
    return canonical_hash(
        json_ready(
            {
                "fingerprint": fingerprint,
                "movements": movement_list(session, fiscal_year.company_id, fiscal_year.id),
                "records": [
                    (item.id, item.updated_at.replace(tzinfo=None), item.content_hash)
                    for item in _year_adjustments(session, fiscal_year)
                ],
                "version": len(_closings(session, fiscal_year.id)) + 1,
            }
        )
    )


def _serialize(closing: TaxLedgerClosing) -> dict[str, Any]:
    return {
        "id": closing.id,
        "version": closing.version,
        "closed_at": closing.closed_at,
        "closed_by": closing.closed_by,
        "content_hash": closing.content_hash,
        "records": len(closing.content["records"]),
        "result": closing.content["result"],
        "documents": closing.content["documents"],
        "reopened_at": closing.reopened_at,
        "reopened_by": closing.reopened_by,
        "reopen_reason": closing.reopen_reason,
    }


def closing_status(session: Session, company_id: int, fiscal_year_id: int) -> dict[str, Any]:
    """Stand des Festschreibens samt Hindernissen und dem Ergebnis, das versiegelt würde.

    ``checksum`` bestätigt beim Festschreiben und beim Wiederöffnen genau diesen Stand.
    """
    company = _company(session, company_id)
    fiscal_year = _fiscal_year(session, company, fiscal_year_id)
    enabled = (
        span_for(session, company.id, fiscal_year.start_date, fiscal_year.start_date) is not None
    )
    closings = _closings(session, fiscal_year.id)
    closing = next((item for item in closings if item.reopened_at is None), None)
    status: dict[str, Any] = {
        "company_id": company.id,
        "fiscal_year_id": fiscal_year.id,
        "period_label": fiscal_year.label,
        "enabled": enabled,
        "fiscal_year_closed": fiscal_year.is_closed,
        "is_closed": closing is not None,
        "can_close": False,
        "obstacles": [],
        "notices": [],
        "checksum": None,
        "result": None,
        "can_reopen": False,
        "reopen_obstacles": [],
        "reopen_notices": [],
        "closings": [_serialize(item) for item in closings],
    }
    if not enabled:
        return status
    if closing is not None:
        status["result"] = closing.content["result"]
        status["checksum"] = closing.content_hash
        status["reopen_obstacles"] = _reopen_obstacles(session, fiscal_year)
        status["can_reopen"] = not status["reopen_obstacles"]
        status["reopen_notices"] = _uncertain_filings(session, fiscal_year)
        return status
    obstacles = _obstacles(session, fiscal_year)
    try:
        result, report = _year_result(session, fiscal_year)
    except TaxLedgerError as exc:
        obstacles.append(str(exc))
    else:
        status["result"] = _result_content(result, report)
        register = tax_asset_register(session, company.id, fiscal_year.id)
        status["notices"] = register["problems"]
        if not obstacles:
            status["checksum"] = _checksum(session, fiscal_year, result.fingerprint)
    return {**status, "obstacles": obstacles, "can_close": not obstacles}


def _result_content(result: Any, report: dict[str, Any]) -> dict[str, Any]:
    return json_ready(
        {
            "commercial_net_income": result.commercial_net_income,
            "difference": result.difference,
            "tax_net_income": result.net_income,
            "balancing_item": report["balancing_item"],
            "tax_assets": report["balance_sheet"]["totals"]["tax"]["assets"],
            "tax_equity": report["balance_sheet"]["totals"]["tax"]["equity"],
        }
    )


def _audit(
    session: Session, closing: TaxLedgerClosing, action: str, changed_by: str, payload: dict
) -> None:
    log_audit_event(
        session=session,
        tenant_id=closing.tenant_id,
        company_id=closing.company_id,
        entity_type="tax_ledger_closing",
        entity_id=str(closing.id),
        action=action,
        changed_by=changed_by,
        payload=json_ready(payload),
    )


def ledger_drift(session: Session, closing: TaxLedgerClosing) -> bool:
    """Ob Hauptbuch oder Steuerbuch heute andere Werte ergeben als beim Festschreiben."""
    try:
        result, _ = _year_result(session, closing.fiscal_year)
    except (TaxLedgerError, TypeError):
        return True  # Geht nicht mehr auf oder ist gar nicht mehr eingeschaltet.
    return result.fingerprint != closing.content.get("fingerprint")


def close_tax_ledger_year(
    *,
    session: Session,
    company_id: int,
    fiscal_year_id: int,
    changed_by: str,
    confirmed: bool,
    checksum: str | None,
    upload_dir: str | Path,
) -> dict[str, Any]:
    """Schreibt das Steuerbuch eines Jahres fest, wenn alles aufgeht und bestätigt ist.

    ``checksum`` aus ``closing_status`` belegt, dass genau der gezeigte Stand versiegelt wird.
    """
    lock_company_for_snapshot(session, company_id)
    company = _company(session, company_id)
    fiscal_year = _fiscal_year(session, company, fiscal_year_id)
    # Der Abschluss kann gerade erst in einem anderen Vorgang gebucht worden sein.
    session.refresh(fiscal_year)
    label = fiscal_year.label
    status = closing_status(session, company_id, fiscal_year_id)
    if not status["enabled"]:
        raise TaxLedgerError(f"Für {label} ist kein Steuerbuch eingeschaltet.")
    if status["is_closed"]:
        raise TaxLedgerError(f"Das Steuerbuch {label} ist schon festgeschrieben.")
    if status["obstacles"]:
        raise TaxLedgerError(" ".join(status["obstacles"]))
    if confirmed is not True:
        raise TaxLedgerError(
            "Bitte ausdrücklich bestätigen, dass das Steuerbuch geprüft ist und festgeschrieben "
            "werden soll."
        )
    if not checksum or checksum != status["checksum"]:
        raise TaxLedgerError(STALE)

    now = datetime.now(timezone.utc)
    items = _year_adjustments(session, fiscal_year)
    for item in items:
        # Gebildete Sätze nennen ihr Anlagegut dauerhaft, auch nach einem späteren Storno.
        if item.asset_link is None and (asset := adjustment_asset(item)) is not None:
            item.asset_link = TaxAdjustmentAsset(fixed_asset=asset)
    session.flush()
    for item in items:
        if item.content_hash is None:
            seal_tax_adjustment(item, sealed_at=now, sealed_by=changed_by)
    session.flush()

    result, report = _year_result(session, fiscal_year)
    note = {"version": len(status["closings"]) + 1, "closed_at": now, "closed_by": changed_by}
    written: list[Path] = []
    try:
        documents = _store_reports(session, company, fiscal_year, note, Path(upload_dir), written)
        closing = TaxLedgerClosing(
            tenant_id=company.tenant_id,
            company_id=company.id,
            fiscal_year_id=fiscal_year.id,
            version=note["version"],
            content={
                "period_label": label,
                "fingerprint": result.fingerprint,
                "result": _result_content(result, report),
                "records": record_list(items),
                "movements": movement_list(session, company.id, fiscal_year.id),
                "documents": documents,
            },
            content_hash_version=SEAL_VERSION,
            closed_at=now,
            closed_by=changed_by,
        )
        closing.content_hash = closing_hash(closing)
        session.add(closing)
        session.flush()
        _audit(
            session,
            closing,
            "closed",
            changed_by,
            {
                "period_label": label,
                "version": closing.version,
                "content_hash": closing.content_hash,
                "result": closing.content["result"],
                "sealed_adjustments": len(items),
                "document_ids": [item["id"] for item in documents],
            },
        )
        session.commit()
    except BaseException:
        session.rollback()
        for path in written:
            path.unlink(missing_ok=True)
        raise
    return closing_status(session, company_id, fiscal_year_id)


def _store_reports(
    session: Session,
    company: Company,
    fiscal_year: FiscalYear,
    note: dict[str, Any],
    upload_dir: Path,
    written: list[Path],
) -> list[dict[str, Any]]:
    """Legt die Berichte des Jahres als PDF bei den Belegen ab."""
    reconciliation = tax_reconciliation(session, company.id, fiscal_year.id)
    register = tax_asset_register(session, company.id, fiscal_year.id)
    target_dir = upload_dir / str(company.tenant_id) / str(company.id)
    target_dir.mkdir(parents=True, exist_ok=True)
    result = []
    for kind, report in (
        (RECONCILIATION, reconciliation),
        (BALANCE_SHEET, reconciliation),
        (ASSET_REGISTER, register),
    ):
        content = tax_ledger_pdf({**report, "closing": note}, kind, created_on=date.today())
        path = target_dir / f"{uuid4().hex}.pdf"
        written.append(path)
        path.write_bytes(content)
        metadata = document_file_metadata(content)
        document = Document(
            tenant_id=company.tenant_id,
            company_id=company.id,
            file_name=f"{FILE_NAMES[kind]}-{fiscal_year.end_date.year}-v{note['version']}.pdf",
            storage_key=str(path),
            mime_type="application/pdf",
            file_sha256=metadata.file_sha256,
            file_size_bytes=metadata.file_size_bytes,
            document_date=fiscal_year.end_date,
            capture_source=CAPTURE_SOURCE_TAX_LEDGER,
        )
        session.add(document)
        session.flush()
        result.append(
            {
                "id": document.id,
                "report": kind,
                "file_name": document.file_name,
                "file_sha256": document.file_sha256,
            }
        )
    return result


def _reopen_obstacles(session: Session, fiscal_year: FiscalYear) -> list[str]:
    obstacles = []
    if filed := filed_labels(session, fiscal_year.company_id, fiscal_year):
        obstacles.append(
            f"Schon verbindlich abgegeben: {', '.join(filed)}. Das Steuerbuch {fiscal_year.label} "
            "bleibt deshalb festgeschrieben. Eine Berichtigung bildet OpenBuchhaltung noch nicht "
            "ab; bitte mit der Steuerberatung klären."
        )
    later = [
        item.label
        for item in closed_fiscal_years(session, fiscal_year.company_id)
        if item.start_date > fiscal_year.start_date
    ]
    if later:
        obstacles.append(
            f"Bitte zuerst die späteren Jahre wieder öffnen: {', '.join(reversed(later))}."
        )
    return obstacles


def _uncertain_filings(session: Session, fiscal_year: FiscalYear) -> list[str]:
    """Gescheiterte verbindliche Versuche: Manche können trotzdem angekommen sein."""
    notices = []
    for model, key in (
        (IncomeTaxReturn, ElsterSubmission.income_tax_return_id),
        (EBalanceSheet, ElsterSubmission.e_balance_sheet_id),
    ):
        for submission in session.scalars(
            select(ElsterSubmission)
            .join(model, model.id == key)
            .where(
                model.company_id == fiscal_year.company_id,
                model.date_to >= fiscal_year.start_date,
                model.status != "uebermittelt",
                ElsterSubmission.status != "transmitted",
                ElsterSubmission.transport == "eric",
                ElsterSubmission.environment == "production",
            )
            .order_by(ElsterSubmission.id)
        ):
            notices.append(
                f"Die verbindliche Übermittlung {submission.id} für {submission.period_label} vom "
                f"{submission.created_at:%d.%m.%Y} ist gescheitert. Bitte vor dem Öffnen in Mein "
                "ELSTER prüfen, ob sie trotzdem angekommen ist."
            )
    return notices


def _lock_filings(session: Session, fiscal_year: FiscalYear) -> None:
    """Wartet auf laufende Übermittlungen; sie sperren ihre Fassung bis zum Ergebnis."""
    for model in (IncomeTaxReturn, EBalanceSheet):
        session.execute(
            select(model.id)
            .where(
                model.company_id == fiscal_year.company_id,
                model.date_to >= fiscal_year.start_date,
            )
            .order_by(model.id)
            .with_for_update()
        )


def reopen_tax_ledger_year(
    *,
    session: Session,
    company_id: int,
    fiscal_year_id: int,
    changed_by: str,
    confirmed: bool,
    checksum: str | None,
    reason: object,
) -> dict[str, Any]:
    """Öffnet ein festgeschriebenes Jahr wieder, solange nichts verbindlich abgegeben ist."""
    lock_company_for_snapshot(session, company_id)
    company = _company(session, company_id)
    fiscal_year = _fiscal_year(session, company, fiscal_year_id)
    closing = active_closing(session, fiscal_year.id)
    if closing is None:
        raise TaxLedgerNotFound(f"Das Steuerbuch {fiscal_year.label} ist nicht festgeschrieben.")
    _lock_filings(session, fiscal_year)
    if obstacles := _reopen_obstacles(session, fiscal_year):
        raise TaxLedgerError(" ".join(obstacles))
    if confirmed is not True:
        raise TaxLedgerError(
            "Bitte ausdrücklich bestätigen, dass für das Jahr noch nichts verbindlich abgegeben "
            "ist, auch nicht über Mein ELSTER oder eine Kanzlei."
        )
    if checksum != closing.content_hash:
        raise TaxLedgerError(STALE)
    closing.reopen_reason = _text(reason, "Der Grund", REASON_LIMIT)
    closing.reopened_at, closing.reopened_by = datetime.now(timezone.utc), changed_by
    session.flush()
    _audit(
        session,
        closing,
        "reopened",
        changed_by,
        {
            "period_label": fiscal_year.label,
            "version": closing.version,
            "content_hash": closing.content_hash,
            "reason": closing.reopen_reason,
        },
    )
    session.commit()
    return closing_status(session, company_id, fiscal_year_id)
