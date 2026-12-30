"""Steuerbuch über die API: Sätze, Überleitung, Festschreiben und Abschluss-Checkliste (ADR-016)."""

from __future__ import annotations

from collections.abc import Callable, Mapping
from datetime import date

from flask import Response, current_app, jsonify, request

from app.api.blueprint import api_bp
from app.api.downloads import linkable_download
from app.api.helpers import (
    api_can_write,
    api_scoped_company,
    forbidden,
    get_session_factory,
    validation_error,
)
from app.auth import ROLE_ADMIN, current_api_user
from app.services.asset_conversion import convert_assets, list_conversion_candidates
from app.services.asset_tax import (
    VALUE_FIELDS,
    delete_tax_valuation,
    post_tax_depreciation,
    set_tax_valuation,
    set_tax_value_change,
    tax_valuation_detail,
)
from app.services.asset_tax_register import tax_asset_register
from app.services.tax_ledger import (
    OFF_BALANCE_TOPICS,
    TaxLedgerError,
    TaxLedgerNotFound,
    create_tax_adjustment,
    delete_tax_adjustment,
    json_ready,
    list_tax_adjustments,
    reverse_tax_adjustment,
    serialize_tax_adjustment,
    set_tax_ledger_year,
    tax_ledger_status,
    tax_reconciliation,
    topic_catalog,
    update_tax_adjustment,
)
from app.services.tax_ledger_closing import (
    close_tax_ledger_year,
    closing_status,
    reopen_tax_ledger_year,
)
from app.services.tax_ledger_export import (
    ASSET_REGISTER,
    FILE_NAMES,
    RECONCILIATION,
    REPORTS,
    tax_ledger_csv,
    tax_ledger_pdf,
)
from app.services.year_end_checklist import year_end_checklist
from domain.models import FixedAsset, TaxAdjustment

CONTENT_FIELDS = {
    "kind",
    "description",
    "reason",
    "legal_basis",
    "lines",
    "tax_value",
    "fixed_asset_id",
    "no_fixed_asset",
}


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


@api_bp.post("/tax-ledger/adjustments/<int:adjustment_id>/reverse")
def reverse_tax_adjustment_via_api(adjustment_id: int):
    if not api_can_write():
        return forbidden()
    payload = _payload()
    if error := _unknown_fields(payload, {"reason"}):
        return error

    def reverse(**scope):
        item = reverse_tax_adjustment(
            reason=payload.get("reason"), changed_by=_changed_by(), **scope
        )
        return jsonify(json_ready(serialize_tax_adjustment(item))), 201

    return _with_adjustment(adjustment_id, reverse)


# --- Festschreiben und Abschluss-Checkliste -----------------------------------------------------


@api_bp.get("/year-end-checklist")
def get_year_end_checklist_via_api():
    return _with_company(
        request.args,
        ("fiscal_year_id",),
        lambda **scope: jsonify(json_ready(year_end_checklist(**scope))),
    )


@api_bp.get("/tax-ledger/closing")
def get_tax_ledger_closing_via_api():
    return _with_company(
        request.args,
        ("fiscal_year_id",),
        lambda **scope: jsonify(json_ready(closing_status(**scope))),
    )


def _closing_action(action: Callable, *more: str, **options: object):
    """Festschreiben und Wiederöffnen: nur Administratoren, nur mit bestätigtem Stand."""
    user = current_api_user()
    if user is not None and user["role"] != ROLE_ADMIN:
        return forbidden()
    payload = _payload()
    known = {"company_id", "fiscal_year_id", "confirmed", "checksum", *more}
    if error := _unknown_fields(payload, known):
        return error
    content = {key: payload.get(key) for key in ("confirmed", "checksum", *more)}
    return _with_company(
        payload,
        ("fiscal_year_id",),
        lambda **scope: jsonify(
            json_ready(action(changed_by=_changed_by(), **content, **options, **scope))
        ),
    )


@api_bp.post("/tax-ledger/close")
def close_tax_ledger_year_via_api():
    return _closing_action(
        close_tax_ledger_year, upload_dir=current_app.config["DOCUMENT_UPLOAD_DIR"]
    )


@api_bp.post("/tax-ledger/reopen")
def reopen_tax_ledger_year_via_api():
    return _closing_action(reopen_tax_ledger_year, "reason")


@api_bp.get("/tax-ledger/reconciliation")
def get_tax_reconciliation_via_api():
    return _with_company(
        request.args,
        ("fiscal_year_id",),
        lambda **scope: jsonify(json_ready(tax_reconciliation(**scope))),
    )


# --- Steuerliche Werte je Anlagegut -------------------------------------------------------------


def _with_asset(asset_id: int, handle: Callable):
    with get_session_factory()() as session:
        asset = session.get(FixedAsset, asset_id)
        if asset is None or api_scoped_company(session, asset.company_id) is None:
            return jsonify({"error": "Fixed asset not found."}), 404
        return _handled(session, lambda: handle(session, asset))


@api_bp.get("/fixed-assets/<int:asset_id>/tax-valuation")
def get_fixed_asset_tax_valuation_via_api(asset_id: int):
    return _with_asset(
        asset_id,
        lambda session, asset: jsonify(json_ready(tax_valuation_detail(session, asset))),
    )


@api_bp.post("/fixed-assets/<int:asset_id>/tax-valuation")
def set_fixed_asset_tax_valuation_via_api(asset_id: int):
    if not api_can_write():
        return forbidden()
    payload = _payload()
    if error := _unknown_fields(payload, {*VALUE_FIELDS, "create_accounts", "preview"}):
        return error
    options = {key: payload.get(key, False) for key in ("create_accounts", "preview")}
    if not all(isinstance(value, bool) for value in options.values()):
        return jsonify({"error": "create_accounts and preview must be true or false."}), 400
    values = {key: payload[key] for key in VALUE_FIELDS if key in payload}
    return _with_asset(
        asset_id,
        lambda session, asset: jsonify(
            json_ready(
                set_tax_valuation(
                    session=session,
                    company_id=asset.company_id,
                    asset_id=asset_id,
                    values=values,
                    changed_by=_changed_by(),
                    **options,
                )
            )
        ),
    )


@api_bp.post("/fixed-assets/<int:asset_id>/tax-valuation/delete")
def delete_fixed_asset_tax_valuation_via_api(asset_id: int):
    if not api_can_write():
        return forbidden()
    payload = _payload()
    if error := _unknown_fields(payload, {"reason"}):
        return error
    return _with_asset(
        asset_id,
        lambda session, asset: jsonify(
            {
                "deleted": True,
                "asset_id": asset_id,
                "removed_years": delete_tax_valuation(
                    session=session,
                    company_id=asset.company_id,
                    asset_id=asset_id,
                    reason=payload.get("reason"),
                    changed_by=_changed_by(),
                ),
            }
        ),
    )


@api_bp.post("/fixed-assets/<int:asset_id>/tax-value-change")
def set_fixed_asset_tax_value_change_via_api(asset_id: int):
    if not api_can_write():
        return forbidden()
    payload = _payload()
    flags = ("permanent_confirmed", "create_accounts", "preview")
    known = {"fiscal_year_id", "kind", "amount", "reason", "account_code", *flags}
    if error := _unknown_fields(payload, known):
        return error
    options = {key: payload.get(key, False) for key in flags}
    if not all(isinstance(value, bool) for value in options.values()):
        return jsonify({"error": f"{', '.join(flags)} must be true or false."}), 400
    fiscal_year_id = _integer(payload, "fiscal_year_id")
    if fiscal_year_id is None or "kind" not in payload or "amount" not in payload:
        return jsonify({"error": "fiscal_year_id, kind and amount are required."}), 400
    code = payload.get("account_code")
    return _with_asset(
        asset_id,
        lambda session, asset: jsonify(
            json_ready(
                set_tax_value_change(
                    session=session,
                    company_id=asset.company_id,
                    asset_id=asset_id,
                    fiscal_year_id=fiscal_year_id,
                    kind=str(payload["kind"]),
                    amount=payload["amount"],
                    reason=payload.get("reason"),
                    account_code=str(code) if code else None,
                    changed_by=_changed_by(),
                    **options,
                )
            )
        ),
    )


# --- Bestehende Güter umstellen -----------------------------------------------------------------


@api_bp.get("/fixed-assets/conversion")
def list_fixed_asset_conversions_via_api():
    return _with_company(
        request.args,
        (),
        lambda **scope: jsonify(json_ready(list_conversion_candidates(**scope))),
    )


def _convert(*, preview: bool):
    if not api_can_write():
        return forbidden()
    payload = _payload()
    known = {"company_id", "assets"} | (set() if preview else {"checksum", "create_accounts"})
    if error := _unknown_fields(payload, known):
        return error
    create_accounts = payload.get("create_accounts", False)
    if not isinstance(create_accounts, bool):
        return jsonify({"error": "create_accounts must be true or false."}), 400
    return _with_company(
        payload,
        (),
        lambda **scope: jsonify(
            json_ready(
                convert_assets(
                    items=payload.get("assets"),
                    changed_by=_changed_by(),
                    preview=preview,
                    checksum=str(payload.get("checksum") or "") or None,
                    create_accounts=create_accounts,
                    **scope,
                )
            )
        ),
    )


@api_bp.post("/fixed-assets/conversion/preview")
def preview_fixed_asset_conversion_via_api():
    return _convert(preview=True)


@api_bp.post("/fixed-assets/conversion")
def convert_fixed_assets_via_api():
    return _convert(preview=False)


@api_bp.post("/tax-ledger/depreciation")
def post_tax_depreciation_via_api():
    if not api_can_write():
        return forbidden()
    payload = _payload()
    if error := _unknown_fields(payload, {"company_id", "fiscal_year_id", "asset_id"}):
        return error
    asset_id = _integer(payload, "asset_id")
    if payload.get("asset_id") is not None and asset_id is None:
        return jsonify({"error": "asset_id must be an integer."}), 400
    return _with_company(
        payload,
        ("fiscal_year_id",),
        lambda **scope: jsonify(
            json_ready(
                post_tax_depreciation(asset_id=asset_id, changed_by=_changed_by(), **scope)
            )
        ),
    )


@api_bp.get("/tax-ledger/asset-register")
def get_tax_asset_register_via_api():
    return _with_company(
        request.args,
        ("fiscal_year_id",),
        lambda **scope: jsonify(json_ready(tax_asset_register(**scope))),
    )


def _export(suffix: str, mime_type: str, render: Callable[[dict, str], str | bytes]):
    kind = (request.args.get("report") or RECONCILIATION).strip()
    if kind not in REPORTS:
        return jsonify({"error": f"report must be one of {', '.join(REPORTS)}."}), 400

    def export(**scope):
        build = tax_asset_register if kind == ASSET_REGISTER else tax_reconciliation
        report = build(**scope)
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
