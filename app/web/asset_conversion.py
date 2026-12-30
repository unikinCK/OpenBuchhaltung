"""Assistent: vorhandene Anlagegüter auf getrennte Handels- und Steuerbilanz umstellen (ADR-016)."""

from __future__ import annotations

from flask import abort, flash, redirect, render_template, request, url_for

from app.services.asset_conversion import convert_assets, list_conversion_candidates
from app.services.asset_tax_rules import COMMERCIAL_METHODS, METHOD_LABELS, METHOD_LEGAL_BASIS
from app.services.tax_ledger import TaxLedgerError, TaxLedgerNotFound, tax_ledger_status
from app.web.blueprint import main_bp
from app.web.helpers import (
    changed_by,
    company_context,
    get_session_factory,
    require_company_access,
)
from app.web.tax_ledger import can_write
from domain.formatting import plain_number

TEXTS = ("method", "life", "rate", "acquisition_date", "depreciation", "account", "reason")
FLAGS = ("selected", "special", "profit_limit", "business_use")


def _submitted(asset_ids: list[int]) -> dict[int, dict[str, object]]:
    """Eingaben je Gut unverändert, damit bei einem Fehler nichts verloren geht."""
    form = request.form
    return {
        asset_id: {
            **{key: (form.get(f"{key}-{asset_id}") or "").strip() for key in TEXTS},
            **{key: form.get(f"{key}-{asset_id}") == "1" for key in FLAGS},
        }
        for asset_id in asset_ids
    }


def _items(values: dict[int, dict[str, object]]) -> list[dict[str, object]]:
    return [
        {
            "asset_id": asset_id,
            "commercial_method": row["method"],
            "commercial_useful_life_months": row["life"],
            "commercial_degressive_rate": plain_number(row["rate"]),
            "impairment_is_special_7g": row["special"],
            "profit_limit_confirmed": row["profit_limit"],
            "business_use_confirmed": row["business_use"],
            "acquisition_date": row["acquisition_date"],
            # Aus der Vorschlagsliste kann „Nummer Name“ kommen.
            "depreciation_account_code": (row["depreciation"].split() or [""])[0],
            "special_account_code": (row["account"].split() or [""])[0],
            "reason": row["reason"],
        }
        for asset_id, row in values.items()
        if row["selected"]
    ]


def _render(session, company_id, *, values=None, report=None, error=None):
    companies, _ = company_context(session)
    candidates = list_conversion_candidates(session, company_id)["assets"] if company_id else []
    groups = {
        state: [item for item in candidates if item["state"] == state]
        for state in ("ready", "separate_values", "blocked")
    }
    empty = {**dict.fromkeys(TEXTS, ""), **dict.fromkeys(FLAGS, False)}
    values = values or {}
    return render_template(
        "anlagen_umstellung.html",
        companies=companies,
        selected_company_id=company_id,
        groups=groups,
        values={
            item["asset_id"]: values.get(
                item["asset_id"], {**empty, "reason": item["asset_notes"] or ""}
            )
            for item in groups["ready"]
        },
        create_accounts=request.form.get("create_accounts") == "1",
        report=report,
        error=error,
        method_labels={**METHOD_LABELS, "manuell": "von Hand"},
        legal_basis=METHOD_LEGAL_BASIS,
        commercial_methods=COMMERCIAL_METHODS,
        ledger_enabled=bool(company_id and tax_ledger_status(session, company_id)["spans"]),
        can_write=can_write(),
    )


@main_bp.get("/anlagen/umstellung")
def asset_conversion_page():
    with get_session_factory()() as session:
        _, company_id = company_context(session)
        return _render(session, company_id)


@main_bp.post("/anlagen/umstellung")
def convert_assets_action():
    """Rechnet die Vorschau oder stellt genau das um, was sie gezeigt hat (``action=convert``)."""
    company_id = request.form.get("company_id", type=int)
    if not company_id:
        abort(400)
    values = _submitted(request.form.getlist("asset_id", type=int))
    preview = request.form.get("action") != "convert"
    with get_session_factory()() as session:
        require_company_access(session, company_id)
        try:
            report = convert_assets(
                session,
                company_id,
                _items(values),
                changed_by(),
                preview=preview,
                checksum=request.form.get("checksum"),
                create_accounts=request.form.get("create_accounts") == "1",
            )
        except TaxLedgerNotFound:
            abort(404)
        except TaxLedgerError as exc:
            return _render(session, company_id, values=values, error=str(exc))
        if preview:
            return _render(session, company_id, values=values, report=report)
    names = ", ".join(
        item["asset_number"] for item in report["assets"] if item["state"] == "converted"
    )
    if names:
        flash(f"Umgestellt: {names}. Die steuerlichen Buchwerte sind unverändert.", "success")
    else:
        flash("Die ausgewählten Güter sind schon umgestellt. Es wurde nichts geändert.", "success")
    return redirect(url_for("main.asset_conversion_page", company_id=company_id))
