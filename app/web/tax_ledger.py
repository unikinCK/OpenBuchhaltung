"""Steuerbilanz: Steuerbuch einschalten, Unterschiede erfassen, Überleitung zeigen (ADR-016)."""

from __future__ import annotations

from collections.abc import Mapping
from datetime import date

from flask import abort, flash, redirect, render_template, request, url_for
from sqlalchemy import select

from app.auth import WRITE_ROLES, current_user
from app.services.tax_ledger import (
    OFF_BALANCE_TOPICS,
    TaxLedgerError,
    TaxLedgerNotFound,
    changed_accounts,
    create_tax_adjustment,
    delete_tax_adjustment,
    reverse_tax_adjustment,
    serialize_tax_adjustment,
    set_tax_ledger_year,
    tax_ledger_status,
    tax_reconciliation,
    topic_catalog,
    update_tax_adjustment,
)
from app.services.tax_ledger_rules import ASSET_KIND
from app.web.blueprint import main_bp
from app.web.helpers import (
    changed_by,
    company_context,
    get_session_factory,
    require_company_access,
)
from domain.formatting import format_amount, plain_number
from domain.models import Account, AssetTaxValuation, FiscalYear, FixedAsset, TaxAdjustment

LINE_KEYS = ("account_code", "debit_amount", "credit_amount")
VALUE_KEYS = ("account_code", "amount", "counter_account_code")
FORM_LINES = 4
# Auswahl „betrifft kein Anlagegut“ im Formular.
NO_ASSET = "none"


def can_write() -> bool:
    user = current_user()
    return bool(user and user["role"] in WRITE_ROLES)


def company_fiscal_years(session, company_id: int) -> list[FiscalYear]:
    return list(
        session.scalars(
            select(FiscalYear)
            .where(FiscalYear.company_id == company_id)
            .order_by(FiscalYear.start_date.desc())
        )
    )


def pick_fiscal_year(fiscal_years: list[FiscalYear], wanted: int | None) -> int | None:
    """Das gewünschte Jahr der Gesellschaft, sonst das jüngste schon begonnene."""
    if wanted in {item.id for item in fiscal_years}:
        return wanted
    started = [item for item in fiscal_years if item.start_date <= date.today()]
    return next((item.id for item in started or fiscal_years), None)


def _page_url(company_id: int | None, fiscal_year_id: int | None = None, **more: object) -> str:
    return url_for(
        "main.tax_ledger_page", company_id=company_id, fiscal_year_id=fiscal_year_id, **more
    )


def _code(raw: str) -> str:
    """Die Kontonummer; der Browser kann aus der Vorschlagsliste auch „Nummer Name“ einsetzen."""
    return (raw.split() or [""])[0]


def _submitted_values() -> dict[str, object]:
    """Eingaben unverändert, damit bei einem Fehler nichts verloren geht."""
    form = request.form
    rows = zip(*(form.getlist(f"line_{key}") for key in LINE_KEYS), strict=False)
    return {
        **{
            key: (form.get(key) or "").strip()
            for key in ("kind", "description", "legal_basis", "reason", "asset")
        },
        "tax_value": {key: (form.get(f"value_{key}") or "").strip() for key in VALUE_KEYS},
        "lines": [
            dict(zip(LINE_KEYS, (cell.strip() for cell in row), strict=True))
            for row in rows
            if any(cell.strip() for cell in row)
        ],
    }


def _service_values(values: Mapping[str, object], *, editing: bool) -> dict[str, object]:
    """Angaben für den Service: Beträge technisch, unbenutzter Eingabeweg weggelassen.

    Beim Ändern stehen die bisherigen Zeilen im Formular; ein neuer steuerlicher Wert ersetzt sie.
    """
    result = {key: values[key] for key in ("kind", "description", "legal_basis", "reason")}
    asset = values["asset"]
    result["fixed_asset_id"] = asset if asset != NO_ASSET else None
    result["no_fixed_asset"] = asset == NO_ASSET
    tax_value = values["tax_value"]
    if any(tax_value.values()):
        result["tax_value"] = {
            "account_code": _code(tax_value["account_code"]),
            "amount": plain_number(tax_value["amount"]),
            "counter_account_code": _code(tax_value["counter_account_code"]),
        }
    if values["lines"] and not (editing and "tax_value" in result):
        result["lines"] = [
            {
                "account_code": _code(line["account_code"]),
                "debit_amount": plain_number(line["debit_amount"]),
                "credit_amount": plain_number(line["credit_amount"]),
            }
            for line in values["lines"]
        ]
    return result


def _stored_values(item: TaxAdjustment) -> dict[str, object]:
    data = serialize_tax_adjustment(item)
    return {
        **{key: data[key] for key in ("kind", "description", "legal_basis", "reason")},
        "asset": NO_ASSET if data["no_fixed_asset"] else str(data["fixed_asset_id"] or ""),
        "tax_value": dict.fromkeys(VALUE_KEYS, ""),
        "lines": [
            {
                "account_code": line["account_code"],
                **{
                    key: format_amount(line[key]) if line[key] else ""
                    for key in ("debit_amount", "credit_amount")
                },
            }
            for line in data["lines"]
        ],
    }


def _render(
    session,
    *,
    fiscal_year_id: int | None,
    edit_id: int | None = None,
    values: Mapping[str, object] | None = None,
    error: str | None = None,
    company_id: int | None = None,
):
    companies, selected = company_context(session)
    company_id = company_id or selected
    fiscal_years: list[FiscalYear] = []
    if company_id:
        require_company_access(session, company_id)
        fiscal_years = company_fiscal_years(session, company_id)
    context = {
        "companies": companies,
        "selected_company_id": company_id,
        "fiscal_years": fiscal_years,
        "can_write": can_write(),
        "can_edit": False,
        "error": error,
    }
    if not fiscal_years:
        return render_template("steuerbilanz.html", report=None, **context)
    fiscal_year_id = pick_fiscal_year(fiscal_years, fiscal_year_id)
    # Bei veralteten Sätzen zeigt die Seite statt der Werte, was zu tun ist.
    report = tax_reconciliation(session, company_id, fiscal_year_id, allow_stale=True)
    context["can_edit"] = context["can_write"] and report["closing"] is None
    if edit_id is not None and values is None:
        item = session.get(TaxAdjustment, edit_id)
        if (
            item is None
            or item.company_id != company_id
            or item.fiscal_year_id != fiscal_year_id
            or item.kind == ASSET_KIND
            or item.content_hash is not None
            or item.reversal_of_id is not None
            or report["closing"] is not None
        ):
            abort(404)
        values = _stored_values(item)
    values = values or {
        **dict.fromkeys(("kind", "description", "legal_basis", "reason", "asset"), ""),
        "tax_value": dict.fromkeys(VALUE_KEYS, ""),
        "lines": [],
    }
    empty = dict.fromkeys(LINE_KEYS, "")
    lines = list(values["lines"])
    lines += [empty] * max(FORM_LINES - len(lines), 1)
    return render_template(
        "steuerbilanz.html",
        report=report,
        fiscal_year_id=fiscal_year_id,
        status=tax_ledger_status(session, company_id),
        changed=changed_accounts(report),
        kinds=topic_catalog(),
        off_balance=list(OFF_BALANCE_TOPICS.values()),
        accounts=session.execute(
            select(Account.code, Account.name)
            .where(
                Account.company_id == company_id,
                Account.is_active.is_(True),
                Account.account_type != "equity",
            )
            .order_by(Account.code)
        ).all(),
        assets=session.execute(
            select(FixedAsset.id, FixedAsset.asset_number, FixedAsset.name)
            .outerjoin(AssetTaxValuation, AssetTaxValuation.fixed_asset_id == FixedAsset.id)
            .where(
                FixedAsset.company_id == company_id,
                FixedAsset.status != "cancelled",
                AssetTaxValuation.id.is_(None),
            )
            .order_by(FixedAsset.asset_number, FixedAsset.id)
        ).all(),
        values=values,
        form_lines=lines,
        edit_id=edit_id,
        form_open=bool(error or edit_id),
        **context,
    )


@main_bp.get("/steuerbilanz")
def tax_ledger_page():
    with get_session_factory()() as session:
        return _render(
            session,
            fiscal_year_id=request.args.get("fiscal_year_id", type=int),
            edit_id=request.args.get("edit", type=int),
        )


@main_bp.post("/steuerbilanz/einschalten")
def set_tax_ledger_year_action():
    company_id = request.form.get("company_id", type=int)
    fiscal_year_id = request.form.get("fiscal_year_id", type=int)
    enabled = request.form.get("enabled") == "1"
    if not company_id or not fiscal_year_id:
        flash("Bitte ein Wirtschaftsjahr auswählen.", "error")
        return redirect(_page_url(company_id))
    if enabled and request.form.get("confirmed") != "1":
        flash("Bitte bestätigen, dass ab diesem Jahr die Steuerbilanz gilt.", "error")
        return redirect(_page_url(company_id, fiscal_year_id))
    with get_session_factory()() as session:
        require_company_access(session, company_id)
        try:
            set_tax_ledger_year(
                session=session,
                company_id=company_id,
                fiscal_year_id=fiscal_year_id,
                enabled=enabled,
                changed_by=changed_by(),
            )
        except TaxLedgerError as exc:
            session.rollback()
            flash(str(exc), "error")
        else:
            state = "eingeschaltet" if enabled else "ausgeschaltet"
            flash(f"Das Steuerbuch ist {state}.", "success")
    return redirect(_page_url(company_id, fiscal_year_id))


@main_bp.post("/steuerbilanz/saetze")
def save_tax_adjustment_action():
    """Legt einen Satz an oder ändert ihn (``adjustment_id``)."""
    company_id = request.form.get("company_id", type=int)
    fiscal_year_id = request.form.get("fiscal_year_id", type=int)
    adjustment_id = request.form.get("adjustment_id", type=int)
    if not company_id or not fiscal_year_id:
        abort(400)
    values = _submitted_values()
    with get_session_factory()() as session:
        require_company_access(session, company_id)
        scope = {"session": session, "company_id": company_id, "changed_by": changed_by()}
        content = _service_values(values, editing=bool(adjustment_id))
        try:
            if adjustment_id:
                update_tax_adjustment(adjustment_id=adjustment_id, values=content, **scope)
            else:
                create_tax_adjustment(fiscal_year_id=fiscal_year_id, **content, **scope)
        except TaxLedgerNotFound:
            abort(404)
        except TaxLedgerError as exc:
            session.rollback()
            return _render(
                session,
                company_id=company_id,
                fiscal_year_id=fiscal_year_id,
                edit_id=adjustment_id,
                values=values,
                error=str(exc),
            )
    flash("Der Satz im Steuerbuch ist gespeichert.", "success")
    return redirect(_page_url(company_id, fiscal_year_id, _anchor="saetze"))


@main_bp.post("/steuerbilanz/saetze/<int:adjustment_id>/loeschen")
def delete_tax_adjustment_action(adjustment_id: int):
    company_id = request.form.get("company_id", type=int)
    if not company_id:
        abort(400)
    with get_session_factory()() as session:
        require_company_access(session, company_id)
        try:
            delete_tax_adjustment(
                session=session,
                company_id=company_id,
                adjustment_id=adjustment_id,
                changed_by=changed_by(),
            )
        except TaxLedgerNotFound:
            abort(404)
        except TaxLedgerError as exc:
            session.rollback()
            flash(str(exc), "error")
            return redirect(_page_url(company_id, request.form.get("fiscal_year_id", type=int)))
    flash("Der Satz ist gelöscht; sein Inhalt steht im Audit-Log.", "success")
    return redirect(
        _page_url(company_id, request.form.get("fiscal_year_id", type=int), _anchor="saetze")
    )


@main_bp.post("/steuerbilanz/saetze/<int:adjustment_id>/stornieren")
def reverse_tax_adjustment_action(adjustment_id: int):
    company_id = request.form.get("company_id", type=int)
    if not company_id:
        abort(400)
    with get_session_factory()() as session:
        require_company_access(session, company_id)
        try:
            reverse_tax_adjustment(
                session=session,
                company_id=company_id,
                adjustment_id=adjustment_id,
                changed_by=changed_by(),
                reason=request.form.get("reason"),
            )
        except TaxLedgerNotFound:
            abort(404)
        except TaxLedgerError as exc:
            session.rollback()
            flash(str(exc), "error")
        else:
            flash("Der Satz ist storniert.", "success")
    return redirect(
        _page_url(company_id, request.form.get("fiscal_year_id", type=int), _anchor="saetze")
    )
