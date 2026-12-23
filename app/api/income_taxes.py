"""Ertragsteuern: Körperschaftsteuer und Gewerbesteuer über die API."""

from __future__ import annotations

from collections.abc import Callable

from flask import jsonify, request

from app.api.blueprint import api_bp
from app.api.helpers import (
    api_can_write,
    api_scoped_company,
    bool_payload,
    forbidden,
    get_session_factory,
)
from app.auth import current_api_user
from app.services.corporate_tax import (
    compute_corporate_tax_declaration,
    corporate_tax_declaration_proposal,
    corporate_tax_inputs_json,
    save_corporate_tax_declaration,
)
from app.services.income_taxes import (
    DECLARATION_TYPE_DECLARATION,
    IncomeTaxConflict,
    IncomeTaxError,
    compute_income_tax_return,
    display_declaration_type,
    display_tax_type,
    list_income_tax_returns,
    save_income_tax_return,
)
from app.services.trade_tax import (
    compute_trade_tax_declaration,
    save_trade_tax_declaration,
    trade_tax_declaration_proposal,
    trade_tax_inputs_json,
)


def _payload() -> dict[str, object]:
    return request.get_json(silent=True) or {}


def _income_tax_return_payload(item) -> dict[str, object]:
    return {
        "id": item.id,
        "company_id": item.company_id,
        "fiscal_year_id": item.fiscal_year_id,
        "tax_type": item.tax_type,
        "tax_type_label": display_tax_type(item.tax_type),
        "declaration_type": item.declaration_type,
        "declaration_type_label": display_declaration_type(item.declaration_type),
        "period_label": item.period_label,
        "date_from": item.date_from.isoformat(),
        "date_to": item.date_to.isoformat(),
        "version": item.version,
        "status": item.status,
        # Nur eine ausgefüllte Erklärung lässt sich über ELSTER senden, keine Schätzung.
        "elster_ready": (trade_tax_inputs_json(item) or corporate_tax_inputs_json(item))
        is not None,
        "calculation": item.calculation,
        "created_at": item.created_at.isoformat(),
        "created_by": item.created_by,
    }


@api_bp.post("/income-tax-returns/preview")
def preview_income_tax_return_via_api():
    payload = _payload()
    try:
        company_id = int(payload.get("company_id"))
        year = payload.get("year")
        fiscal_year_id = (
            int(payload["fiscal_year_id"])
            if payload.get("fiscal_year_id") not in (None, "")
            else None
        )
        tax_type = str(payload.get("tax_type") or "")
    except (TypeError, ValueError):
        return jsonify({"error": "company_id, year/fiscal_year_id and tax_type are required."}), 400
    if (year is None or year == "") and fiscal_year_id is None:
        return jsonify({"error": "year or fiscal_year_id is required."}), 400
    declaration_type = str(payload.get("declaration_type") or DECLARATION_TYPE_DECLARATION)

    session_factory = get_session_factory()
    with session_factory() as session:
        if api_scoped_company(session, company_id) is None:
            return jsonify({"error": "Company not found."}), 404
        try:
            result = compute_income_tax_return(
                session=session,
                company_id=company_id,
                year=year,
                tax_type=tax_type,
                declaration_type=declaration_type,
                fiscal_year_id=fiscal_year_id,
                additions=payload.get("additions"),
                reductions=payload.get("reductions"),
                loss_carryforward=payload.get("loss_carryforward") or "0",
                prepayments=payload.get("prepayments") or "0",
                municipality_multiplier=payload.get("municipality_multiplier"),
                trade_tax_allowance=payload.get("trade_tax_allowance") or "0",
                include_closing_entries=bool_payload(payload.get("include_closing_entries")),
            )
        except IncomeTaxError as exc:
            return jsonify({"error": str(exc)}), 400
        return jsonify(result), 200


@api_bp.get("/income-tax-returns")
def list_income_tax_returns_via_api():
    company_id = request.args.get("company_id", type=int)
    if not company_id:
        return jsonify({"error": "company_id is required."}), 400
    tax_type = (request.args.get("tax_type") or "").strip() or None

    session_factory = get_session_factory()
    with session_factory() as session:
        if api_scoped_company(session, company_id) is None:
            return jsonify({"error": "Company not found."}), 404
        try:
            items = list_income_tax_returns(
                session=session, company_id=company_id, tax_type=tax_type
            )
        except IncomeTaxError as exc:
            return jsonify({"error": str(exc)}), 400
        return (
            jsonify(
                {
                    "company_id": company_id,
                    "income_tax_returns": [
                        _income_tax_return_payload(item) for item in items
                    ],
                }
            ),
            200,
        )


@api_bp.post("/income-tax-returns")
def create_income_tax_return_via_api():
    if not api_can_write():
        return forbidden()

    payload = _payload()
    try:
        company_id = int(payload.get("company_id"))
        year = payload.get("year")
        fiscal_year_id = (
            int(payload["fiscal_year_id"])
            if payload.get("fiscal_year_id") not in (None, "")
            else None
        )
        tax_type = str(payload.get("tax_type") or "")
    except (TypeError, ValueError):
        return jsonify({"error": "company_id, year/fiscal_year_id and tax_type are required."}), 400
    if (year is None or year == "") and fiscal_year_id is None:
        return jsonify({"error": "year or fiscal_year_id is required."}), 400
    declaration_type = str(payload.get("declaration_type") or DECLARATION_TYPE_DECLARATION)

    session_factory = get_session_factory()
    with session_factory() as session:
        if api_scoped_company(session, company_id) is None:
            return jsonify({"error": "Company not found."}), 404
        try:
            item = save_income_tax_return(
                session=session,
                company_id=company_id,
                year=year,
                tax_type=tax_type,
                declaration_type=declaration_type,
                fiscal_year_id=fiscal_year_id,
                additions=payload.get("additions"),
                reductions=payload.get("reductions"),
                loss_carryforward=payload.get("loss_carryforward") or "0",
                prepayments=payload.get("prepayments") or "0",
                municipality_multiplier=payload.get("municipality_multiplier"),
                trade_tax_allowance=payload.get("trade_tax_allowance") or "0",
                include_closing_entries=bool_payload(payload.get("include_closing_entries")),
                changed_by=(current_api_user() or {}).get("username", "api"),
            )
        except IncomeTaxConflict as exc:
            return jsonify({"error": str(exc)}), 409
        except IncomeTaxError as exc:
            return jsonify({"error": str(exc)}), 422
        return jsonify(_income_tax_return_payload(item)), 201


# --- Gewerbesteuererklärung mit den Angaben des amtlichen Vordrucks -----------------


def _declaration_response(values, handle: Callable, *, status: int = 200):
    """Liest Gesellschaft und Zeitraum, prüft den Zugriff und übersetzt Fehler."""
    try:
        company_id = int(values.get("company_id"))
        fiscal_year_id = int(values.get("fiscal_year_id") or 0) or None
    except (TypeError, ValueError):
        return jsonify({"error": "company_id and year/fiscal_year_id are required."}), 400
    year = values.get("year")
    if year in (None, "") and fiscal_year_id is None:
        return jsonify({"error": "year or fiscal_year_id is required."}), 400
    with get_session_factory()() as session:
        if api_scoped_company(session, company_id) is None:
            return jsonify({"error": "Company not found."}), 404
        try:
            result = handle(
                session=session, company_id=company_id, year=year, fiscal_year_id=fiscal_year_id
            )
        except IncomeTaxConflict as exc:
            return jsonify({"error": str(exc)}), 409
        except IncomeTaxError as exc:
            return jsonify({"error": str(exc)}), 422
        return jsonify(result), status


def _declaration_inputs() -> dict[str, object]:
    inputs = _payload().get("inputs")
    return inputs if isinstance(inputs, dict) else {}


@api_bp.get("/income-tax-returns/trade-tax-declaration")
def get_trade_tax_declaration_proposal_via_api():
    return _declaration_response(request.args, trade_tax_declaration_proposal)


@api_bp.post("/income-tax-returns/trade-tax-declaration/preview")
def preview_trade_tax_declaration_via_api():
    inputs = _declaration_inputs()
    return _declaration_response(
        _payload(), lambda **scope: compute_trade_tax_declaration(values=inputs, **scope)
    )


@api_bp.post("/income-tax-returns/trade-tax-declaration")
def create_trade_tax_declaration_via_api():
    if not api_can_write():
        return forbidden()
    inputs = _declaration_inputs()
    return _declaration_response(
        _payload(),
        lambda **scope: _income_tax_return_payload(
            save_trade_tax_declaration(
                values=inputs,
                confirmed=_payload().get("confirmed") is True,
                changed_by=(current_api_user() or {}).get("username", "api"),
                **scope,
            )
        ),
        status=201,
    )


@api_bp.get("/income-tax-returns/corporate-tax-declaration")
def get_corporate_tax_declaration_proposal_via_api():
    return _declaration_response(request.args, corporate_tax_declaration_proposal)


@api_bp.post("/income-tax-returns/corporate-tax-declaration/preview")
def preview_corporate_tax_declaration_via_api():
    inputs = _declaration_inputs()
    return _declaration_response(
        _payload(), lambda **scope: compute_corporate_tax_declaration(values=inputs, **scope)
    )


@api_bp.post("/income-tax-returns/corporate-tax-declaration")
def create_corporate_tax_declaration_via_api():
    if not api_can_write():
        return forbidden()
    inputs = _declaration_inputs()
    return _declaration_response(
        _payload(),
        lambda **scope: _income_tax_return_payload(
            save_corporate_tax_declaration(
                values=inputs,
                confirmed=_payload().get("confirmed") is True,
                changed_by=(current_api_user() or {}).get("username", "api"),
                **scope,
            )
        ),
        status=201,
    )
