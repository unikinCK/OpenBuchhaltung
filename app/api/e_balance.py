"""E-Bilanz: Vorschlag, Berechnung, Kontenzuordnung und festgehaltene Fassungen über die API."""

from __future__ import annotations

from collections.abc import Callable, Mapping

from flask import jsonify, request

from app.api.blueprint import api_bp
from app.api.helpers import (
    api_can_write,
    api_scoped_company,
    bool_arg,
    forbidden,
    get_session_factory,
)
from app.auth import current_api_user
from app.services.ebilanz import (
    EBalanceBlocked,
    compute_e_balance_sheet,
    e_balance_positions,
    list_e_balance_sheets,
    propose_e_balance_sheet,
    save_e_balance_sheet,
    serialize_e_balance_sheet,
    set_account_position,
)
from app.services.ebilanz_taxonomy import TAXONOMIES, taxonomy_by_version
from app.services.income_taxes import IncomeTaxConflict, IncomeTaxError
from domain.models import EBalanceSheet


def _payload() -> dict[str, object]:
    payload = request.get_json(silent=True)
    return payload if isinstance(payload, dict) else {}


def _changed_by() -> str:
    return (current_api_user() or {}).get("username", "api")


def _integer(values: Mapping[str, object], key: str) -> int | None:
    try:
        return int(values.get(key) or 0) or None
    except (TypeError, ValueError):
        return None


def _response(
    values: Mapping[str, object], required: str, handle: Callable, *, status: int = 200
):
    """Liest Gesellschaft und ``required``, prüft den Zugriff und übersetzt Fehler."""
    company_id, record_id = _integer(values, "company_id"), _integer(values, required)
    if company_id is None or record_id is None:
        return jsonify({"error": f"company_id and {required} are required."}), 400
    with get_session_factory()() as session:
        if api_scoped_company(session, company_id) is None:
            return jsonify({"error": "Company not found."}), 404
        try:
            result = handle(session=session, company_id=company_id, **{required: record_id})
        except EBalanceBlocked as exc:
            return jsonify({"error": str(exc), "problems": exc.problems}), 422
        except IncomeTaxConflict as exc:
            return jsonify({"error": str(exc)}), 409
        except IncomeTaxError as exc:
            return jsonify({"error": str(exc)}), 422
        return jsonify(result), status


def _inputs() -> dict[str, object]:
    inputs = _payload().get("inputs")
    return inputs if isinstance(inputs, dict) else {}


@api_bp.get("/e-balance-sheets")
def list_e_balance_sheets_via_api():
    company_id = request.args.get("company_id", type=int)
    if not company_id:
        return jsonify({"error": "company_id is required."}), 400
    with get_session_factory()() as session:
        if api_scoped_company(session, company_id) is None:
            return jsonify({"error": "Company not found."}), 404
        items = list_e_balance_sheets(
            session, company_id, request.args.get("fiscal_year_id", type=int)
        )
        return jsonify(
            {
                "company_id": company_id,
                "e_balance_sheets": [
                    serialize_e_balance_sheet(item, details=False) for item in items
                ],
            }
        ), 200


@api_bp.get("/e-balance-sheets/<int:e_balance_sheet_id>")
def get_e_balance_sheet_via_api(e_balance_sheet_id: int):
    with get_session_factory()() as session:
        item = session.get(EBalanceSheet, e_balance_sheet_id)
        if item is None or api_scoped_company(session, item.company_id) is None:
            return jsonify({"error": "E-balance sheet not found."}), 404
        return jsonify(serialize_e_balance_sheet(item)), 200


@api_bp.get("/e-balance-sheets/positions")
def list_e_balance_positions_via_api():
    version = (request.args.get("taxonomy") or TAXONOMIES[-1].version).strip()
    if taxonomy_by_version(version) is None:
        known = ", ".join(item.version for item in TAXONOMIES)
        return jsonify({"error": f"taxonomy must be one of {known}."}), 400
    return jsonify({"taxonomy": version, "positions": e_balance_positions(version)}), 200


@api_bp.get("/e-balance-sheets/proposal")
def get_e_balance_sheet_proposal_via_api():
    return _response(
        request.args,
        "fiscal_year_id",
        lambda **scope: propose_e_balance_sheet(
            chart=(request.args.get("chart") or "").strip().lower() or None,
            legal_form=(request.args.get("legal_form") or "").strip().lower() or None,
            founded=bool_arg("founded") if "founded" in request.args else None,
            from_books=bool_arg("from_books"),
            **scope,
        ),
    )


@api_bp.post("/e-balance-sheets/preview")
def preview_e_balance_sheet_via_api():
    inputs = _inputs()
    return _response(
        _payload(),
        "fiscal_year_id",
        lambda **scope: compute_e_balance_sheet(values=inputs, **scope),
    )


@api_bp.post("/e-balance-sheets")
def create_e_balance_sheet_via_api():
    if not api_can_write():
        return forbidden()
    inputs = _inputs()
    return _response(
        _payload(),
        "fiscal_year_id",
        lambda **scope: serialize_e_balance_sheet(
            save_e_balance_sheet(
                values=inputs,
                confirmed=_payload().get("confirmed") is True,
                changed_by=_changed_by(),
                **scope,
            )
        ),
        status=201,
    )


@api_bp.post("/e-balance-sheets/account-position")
def set_e_balance_account_position_via_api():
    if not api_can_write():
        return forbidden()
    payload = _payload()

    def assign(*, session, company_id: int, account_id: int) -> dict[str, object]:
        row = set_account_position(
            session=session,
            company_id=company_id,
            account_id=account_id,
            position=str(payload.get("position") or "").strip() or None,
            side=str(payload.get("side") or "").strip().lower() or None,
            changed_by=_changed_by(),
        )
        return {
            "account_id": account_id,
            "debit_position": row.debit_position if row else None,
            "credit_position": row.credit_position if row else None,
        }

    return _response(payload, "account_id", assign)
