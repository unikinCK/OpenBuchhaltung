"""Steuerbuch über die API: Einschalten, Sätze, Überleitungsrechnung und Steuerbilanz (ADR-016)."""

from __future__ import annotations

from collections.abc import Callable, Mapping
from datetime import date

from flask import Response, jsonify, request

from app.api.blueprint import api_bp
from app.api.downloads import linkable_download
from app.api.helpers import (
    api_can_write,
    api_scoped_company,
    forbidden,
    get_session_factory,
    validation_error,
)
from app.auth import current_api_user
from app.services.tax_ledger import (
    OFF_BALANCE_TOPICS,
    TaxLedgerError,
    TaxLedgerNotFound,
    create_tax_adjustment,
    delete_tax_adjustment,
    json_ready,
    list_tax_adjustments,
    serialize_tax_adjustment,
    set_tax_ledger_year,
    tax_ledger_status,
    tax_reconciliation,
    topic_catalog,
    update_tax_adjustment,
)
from app.services.tax_ledger_export import (
    FILE_NAMES,
    RECONCILIATION,
    REPORTS,
    tax_ledger_csv,
    tax_ledger_pdf,
)
from domain.models import TaxAdjustment

CONTENT_FIELDS = {"kind", "description", "reason", "legal_basis", "lines", "tax_value"}


def _changed_by() -> str:
    return (current_api_user() or {}).get("username", "api")


def _payload() -> dict[str, object]:
    payload = request.get_json(silent=True)
    return payload if isinstance(payload, dict) else {}


def _unknown_fields(payload: Mapping[str, object], known: set[str]):
    unknown = sorted(set(payload) - known)
    if unknown:
        return jsonify({"error": f"Unknown fields: {', '.join(unknown)}."}), 400
    return None


def _integer(values: Mapping[str, object], key: str) -> int | None:
    raw = values.get(key)
    if isinstance(raw, bool):
        return None
    try:
        return int(raw or 0) or None
    except (TypeError, ValueError):
        return None


def _with_company(values: Mapping[str, object], required: tuple[str, ...], handle: Callable):
    """Liest die Pflichtangaben, prüft den Zugriff und übersetzt Fehler."""
    numbers = {key: _integer(values, key) for key in ("company_id", *required)}
    if None in numbers.values():
        return jsonify({"error": f"{' and '.join(numbers)} are required."}), 400
    with get_session_factory()() as session:
        if api_scoped_company(session, numbers["company_id"]) is None:
            return jsonify({"error": "Company not found."}), 404
        return _handled(session, lambda: handle(session=session, **numbers))


def _handled(session, handle: Callable):
    try:
        return handle()
    except TaxLedgerNotFound as exc:
        session.rollback()
        return jsonify({"error": str(exc)}), 404
    except TaxLedgerError as exc:
        session.rollback()
        return validation_error(str(exc))


def _with_adjustment(adjustment_id: int, handle: Callable):
    with get_session_factory()() as session:
        item = session.get(TaxAdjustment, adjustment_id)
        if item is None or api_scoped_company(session, item.company_id) is None:
            return jsonify({"error": "Tax adjustment not found."}), 404
        return _handled(
            session,
            lambda: handle(
                session=session, company_id=item.company_id, adjustment_id=adjustment_id
            ),
        )


@api_bp.get("/tax-ledger")
def get_tax_ledger_via_api():
    return _with_company(
        request.args,
        (),
        lambda *, session, company_id: jsonify(
            {
                **tax_ledger_status(session, company_id),
                "kinds": topic_catalog(),
                "not_in_tax_ledger": OFF_BALANCE_TOPICS,
            }
        ),
    )


@api_bp.post("/tax-ledger/years")
def set_tax_ledger_year_via_api():
    if not api_can_write():
        return forbidden()
    payload = _payload()
    if error := _unknown_fields(payload, {"company_id", "fiscal_year_id", "enabled"}):
        return error
    return _with_company(
        payload,
        ("fiscal_year_id",),
        lambda **scope: jsonify(
            set_tax_ledger_year(
                enabled=payload.get("enabled"), changed_by=_changed_by(), **scope
            )
        ),
    )


@api_bp.get("/tax-ledger/adjustments")
def list_tax_adjustments_via_api():
    fiscal_year_id = request.args.get("fiscal_year_id", type=int)

    def listing(*, session, company_id: int):
        items = list_tax_adjustments(session, company_id, fiscal_year_id)
        return jsonify(
            {
                **tax_ledger_status(session, company_id),
                "adjustments": [json_ready(serialize_tax_adjustment(item)) for item in items],
                "kinds": topic_catalog(),
                "not_in_tax_ledger": OFF_BALANCE_TOPICS,
            }
        )

    return _with_company(request.args, (), listing)


@api_bp.post("/tax-ledger/adjustments")
def create_tax_adjustment_via_api():
    if not api_can_write():
        return forbidden()
    payload = _payload()
    if error := _unknown_fields(payload, {"company_id", "fiscal_year_id"} | CONTENT_FIELDS):
        return error
    content = {key: payload[key] for key in CONTENT_FIELDS if key in payload}

    def create(**scope):
        item = create_tax_adjustment(changed_by=_changed_by(), **content, **scope)
        return jsonify(json_ready(serialize_tax_adjustment(item))), 201

    return _with_company(payload, ("fiscal_year_id",), create)


@api_bp.post("/tax-ledger/adjustments/<int:adjustment_id>")
def update_tax_adjustment_via_api(adjustment_id: int):
    if not api_can_write():
        return forbidden()
    payload = _payload()
    if error := _unknown_fields(payload, CONTENT_FIELDS):
        return error

    def update(**scope):
        item, changed = update_tax_adjustment(values=payload, changed_by=_changed_by(), **scope)
        return jsonify({**json_ready(serialize_tax_adjustment(item)), "changed": changed})

    return _with_adjustment(adjustment_id, update)


@api_bp.post("/tax-ledger/adjustments/<int:adjustment_id>/delete")
def delete_tax_adjustment_via_api(adjustment_id: int):
    if not api_can_write():
        return forbidden()
    payload = _payload()
    if error := _unknown_fields(payload, {"reason"}):
        return error

    def delete(**scope):
        delete_tax_adjustment(reason=payload.get("reason"), changed_by=_changed_by(), **scope)
        return jsonify({"deleted": True, "adjustment_id": adjustment_id})

    return _with_adjustment(adjustment_id, delete)


@api_bp.get("/tax-ledger/reconciliation")
def get_tax_reconciliation_via_api():
    return _with_company(
        request.args,
        ("fiscal_year_id",),
        lambda **scope: jsonify(json_ready(tax_reconciliation(**scope))),
    )


def _export(suffix: str, mime_type: str, render: Callable[[dict, str], str | bytes]):
    kind = (request.args.get("report") or RECONCILIATION).strip()
    if kind not in REPORTS:
        return jsonify({"error": f"report must be one of {', '.join(REPORTS)}."}), 400

    def export(**scope):
        report = tax_reconciliation(**scope)
        name = f"{FILE_NAMES[kind]}-{report['company_id']}-{report['date_to'].isoformat()}{suffix}"
        return Response(
            render(report, kind),
            mimetype=mime_type,
            headers={"Content-Disposition": f'attachment; filename="{name}"'},
        )

    return _with_company(request.args, ("fiscal_year_id",), export)


@api_bp.get("/exports/tax-ledger.csv")
@linkable_download
def export_tax_ledger_csv():
    return _export(".csv", "text/csv", tax_ledger_csv)


@api_bp.get("/exports/tax-ledger.pdf")
@linkable_download
def export_tax_ledger_pdf():
    return _export(
        ".pdf",
        "application/pdf",
        lambda report, kind: tax_ledger_pdf(report, kind, created_on=date.today()),
    )
