"""Fristen der laufenden Steueranmeldungen und Liquiditätsvorschau."""

from __future__ import annotations

from flask import jsonify, request

from app.api.blueprint import api_bp
from app.api.helpers import DateArgError, api_scoped_company, date_arg, get_session_factory
from app.services.liquidity import DEFAULT_WEEKS, LiquidityError, liquidity_forecast
from app.services.tax_deadlines import serialize_tax_deadlines, tax_deadlines


def _company_and_date(session):
    """(Gesellschaft, Stichtag, Fehlerantwort)."""
    company_id = request.args.get("company_id", type=int)
    if not company_id:
        return None, None, (jsonify({"error": "company_id is required."}), 400)
    try:
        as_of = date_arg("as_of")
    except DateArgError as exc:
        return None, None, (jsonify({"error": str(exc)}), 400)
    company = api_scoped_company(session, company_id)
    if company is None:
        return None, None, (jsonify({"error": "Company not found."}), 404)
    return company, as_of, None


@api_bp.get("/tax-deadlines")
def list_tax_deadlines_via_api():
    with get_session_factory()() as session:
        company, as_of, error = _company_and_date(session)
        if error:
            return error
        return jsonify(serialize_tax_deadlines(tax_deadlines(session, company, as_of=as_of)))


@api_bp.get("/liquidity-forecast")
def get_liquidity_forecast_via_api():
    raw = request.args.get("weeks", str(DEFAULT_WEEKS))
    with get_session_factory()() as session:
        company, as_of, error = _company_and_date(session)
        if error:
            return error
        try:
            weeks = int(raw)
        except ValueError:
            return jsonify({"error": "weeks muss eine ganze Zahl sein."}), 400
        try:
            return jsonify(liquidity_forecast(session, company, weeks=weeks, as_of=as_of))
        except LiquidityError as exc:
            return jsonify({"error": str(exc)}), 400
