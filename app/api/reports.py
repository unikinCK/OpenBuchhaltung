"""Berichte: Summen-/Saldenliste, GuV und Bilanz."""

from __future__ import annotations

from datetime import date
from decimal import Decimal
from typing import Any

from flask import jsonify, request

from app.api.blueprint import api_bp
from app.api.helpers import (
    DateArgError,
    api_scoped_company,
    bool_arg,
    date_arg,
    get_session_factory,
    validation_error,
)
from app.services.report_structure import (
    COMMERCIAL,
    ReportStructureError,
    parse_basis,
    structured_balance_sheet,
    structured_income_statement,
)
from app.services.reports import (
    balance_sheet_for_company,
    income_statement_for_company,
    trial_balance_for_company,
)


def _account_ref(row: dict) -> dict:
    """Konto-ID (für das Kontoblatt), Nummer und Bezeichnung einer Berichtszeile."""
    return {"account_id": row["account_id"], "code": row["code"], "name": row["name"]}


def _plain_json(value: Any) -> Any:
    """Beträge als Zeichenkette, wie in den übrigen Berichten."""
    if isinstance(value, Decimal):
        return str(value)
    if isinstance(value, date):
        return value.isoformat()
    if isinstance(value, dict):
        return {key: _plain_json(item) for key, item in value.items()}
    if isinstance(value, list):
        return [_plain_json(item) for item in value]
    return value


def _structure_basis() -> str | None:
    """Gewünschte Gliederung: ``structured=true`` oder ``basis=tax``; sonst ``None``."""
    basis = parse_basis(request.args.get("basis"))
    return basis if basis != COMMERCIAL or bool_arg("structured") else None


@api_bp.get("/trial-balance")
def get_trial_balance():
    company_id = request.args.get("company_id", type=int)
    if not company_id:
        return jsonify({"error": "company_id is required."}), 400

    try:
        date_from = date_arg("date_from")
        date_to = date_arg("date_to")
    except DateArgError as exc:
        return jsonify({"error": str(exc)}), 400

    include_closing_entries = bool_arg("include_closing_entries")
    session_factory = get_session_factory()
    with session_factory() as session:
        company = api_scoped_company(session, company_id)
        if company is None:
            return jsonify({"error": "Company not found."}), 404

        rows = trial_balance_for_company(
            session=session,
            company_id=company_id,
            date_from=date_from,
            date_to=date_to,
            include_closing_entries=include_closing_entries,
        )

    return (
        jsonify(
            {
                "company_id": company_id,
                "period": {
                    "date_from": date_from.isoformat() if date_from else None,
                    "date_to": date_to.isoformat() if date_to else None,
                    "include_closing_entries": include_closing_entries,
                },
                "rows": [
                    {
                        "account_id": row["account_id"],
                        "code": row["code"],
                        "name": row["name"],
                        "debit_total": str(row["debit_total"]),
                        "credit_total": str(row["credit_total"]),
                        "balance": str(row["balance"]),
                    }
                    for row in rows
                ],
            }
        ),
        200,
    )


@api_bp.get("/income-statement")
def get_income_statement():
    company_id = request.args.get("company_id", type=int)
    if not company_id:
        return jsonify({"error": "company_id is required."}), 400

    try:
        date_from = date_arg("date_from")
        date_to = date_arg("date_to")
        basis = _structure_basis()
    except (DateArgError, ReportStructureError) as exc:
        return jsonify({"error": str(exc)}), 400

    session_factory = get_session_factory()
    with session_factory() as session:
        company = api_scoped_company(session, company_id)
        if company is None:
            return jsonify({"error": "Company not found."}), 404

        scope = {
            "session": session,
            "company_id": company_id,
            "date_from": date_from,
            "date_to": date_to,
            "include_closing_entries": bool_arg("include_closing_entries"),
        }
        report = income_statement_for_company(**scope)
        try:
            structure = structured_income_statement(**scope, basis=basis) if basis else None
        except ReportStructureError as exc:
            return validation_error(str(exc))

    return (
        jsonify(
            {
                "company_id": company_id,
                **({"structure": _plain_json(structure)} if structure else {}),
                "period": report["period"],
                "revenues": [
                    {**_account_ref(row), "amount": str(row["amount"])}
                    for row in report["revenues"]
                ],
                "expenses": [
                    {**_account_ref(row), "amount": str(row["amount"])}
                    for row in report["expenses"]
                ],
                "totals": {key: str(value) for key, value in report["totals"].items()},
            }
        ),
        200,
    )


@api_bp.get("/balance-sheet")
def get_balance_sheet():
    company_id = request.args.get("company_id", type=int)
    if not company_id:
        return jsonify({"error": "company_id is required."}), 400

    # Bilanz ist eine Stichtagsbetrachtung: date_to (bzw. Alias as_of) = Stichtag.
    try:
        date_to = date_arg("date_to") or date_arg("as_of")
        basis = _structure_basis()
    except (DateArgError, ReportStructureError) as exc:
        return jsonify({"error": str(exc)}), 400

    session_factory = get_session_factory()
    with session_factory() as session:
        company = api_scoped_company(session, company_id)
        if company is None:
            return jsonify({"error": "Company not found."}), 404

        scope = {
            "session": session,
            "company_id": company_id,
            "date_to": date_to,
            "include_closing_entries": bool_arg("include_closing_entries"),
        }
        report = balance_sheet_for_company(**scope)
        try:
            structure = structured_balance_sheet(**scope, basis=basis) if basis else None
        except ReportStructureError as exc:
            return validation_error(str(exc))

    totals = report["totals"]
    return (
        jsonify(
            {
                "company_id": company_id,
                **({"structure": _plain_json(structure)} if structure else {}),
                "period": report["period"],
                "assets": [
                    {**_account_ref(row), "amount": str(row["amount"])}
                    for row in report["assets"]
                ],
                "liabilities_and_equity": [
                    {
                        **_account_ref(row),
                        "account_type": row["account_type"],
                        "amount": str(row["amount"]),
                    }
                    for row in report["liabilities_and_equity"]
                ],
                "totals": {
                    "total_assets": str(totals["total_assets"]),
                    "total_liabilities_and_equity": str(totals["total_liabilities_and_equity"]),
                    "difference": str(totals["difference"]),
                    "is_balanced": totals["is_balanced"],
                },
            }
        ),
        200,
    )
