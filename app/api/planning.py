"""Fristen der laufenden Steueranmeldungen und Liquiditätsvorschau."""

from __future__ import annotations

from flask import current_app, jsonify, request

from app.api.blueprint import api_bp
from app.api.helpers import DateArgError, api_scoped_company, date_arg, get_session_factory
from app.services.elster import elster_readiness
from app.services.elster_postbox_deadlines import NOTE as NOTICE_NOTE
from app.services.elster_postbox_deadlines import recent_notice_deadlines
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
        result = serialize_tax_deadlines(tax_deadlines(session, company, as_of=as_of))
        # Einspruchsfristen der Bescheide aus dem ELSTER-Postfach (§ 122a Abs. 4 AO).
        result["notice_deadlines"] = [
            entry.as_dict()
            for entry in recent_notice_deadlines(
                session,
                company.id,
                as_of=as_of,
                environment=str(elster_readiness(current_app.config)["environment"]),
            )
        ]
        result["notes"] = [*result["notes"], NOTICE_NOTE]
        return jsonify(result)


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
