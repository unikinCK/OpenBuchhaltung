"""Steuerliche Werte je Anlagegut und ihr Verzeichnis (ADR-016)."""

from __future__ import annotations

from collections.abc import Mapping
from decimal import Decimal

from flask import abort, flash, redirect, render_template, request, url_for
from sqlalchemy import select

from app.services.asset_tax import (
    FLAGS,
    SEVEN_G_ACCOUNTS,
    delete_tax_valuation,
    post_tax_depreciation,
    set_tax_valuation,
    set_tax_value_change,
    tax_valuation_detail,
)
from app.services.asset_tax_register import tax_asset_register
from app.services.asset_tax_rules import (
    METHOD_LABELS,
    METHOD_LEGAL_BASIS,
    MOVEMENT_LABELS,
    VALUE_CHANGE_LEGAL_BASIS,
)
from app.services.tax_ledger import TaxLedgerError, TaxLedgerNotFound, tax_ledger_status
from app.services.tax_ledger_rules import span_for
from app.web.blueprint import main_bp
from app.web.helpers import (
    changed_by,
    company_context,
    get_session_factory,
    require_company_access,
)
from app.web.tax_ledger import can_write, company_fiscal_years, pick_fiscal_year
from domain.formatting import format_amount, plain_number
from domain.models import Account, FixedAsset
from domain.services.tax_depreciation import special_window

NUMBER_FIELDS = (
    "degressive_rate",
    "total_units",
    "cost_reduction",
    "income_addition",
    "residual_value",
)
TEXT_FIELDS = ("acquisition_date", "method", "useful_life_months", "reason")
UNIT_ROWS = 3


def _asset(session, asset_id: int) -> FixedAsset:
    asset = session.get(FixedAsset, asset_id)
    if asset is None:
        abort(404)
    require_company_access(session, asset.company_id)
    return asset


def _asset_url(asset_id: int, **more: object) -> str:
    return url_for("main.asset_tax_page", asset_id=asset_id, **more)


def _submitted() -> dict[str, object]:
    """Eingaben unverändert, damit bei einem Fehler nichts verloren geht."""
    form = request.form
    texts = (*TEXT_FIELDS, *NUMBER_FIELDS, *(f"{key}_account_code" for key in SEVEN_G_ACCOUNTS))

    def per_year(name: str) -> dict[str, str]:
        rows = zip(form.getlist(f"{name}_year"), form.getlist(f"{name}_amount"), strict=False)
        return {
            year.strip(): amount.strip() for year, amount in rows if year.strip() and amount.strip()
        }

    return {
        **{key: (form.get(key) or "").strip() for key in texts},
        **{key: form.get(key) == "1" for key in FLAGS},
        "special_per_year": per_year("special"),
        "units_per_year": per_year("units"),
    }


def _service_values(values: Mapping[str, object]) -> dict[str, object]:
    """Beträge technisch; aus der Vorschlagsliste kann „Nummer Name“ kommen."""
    result = dict(values)
    for key in NUMBER_FIELDS:
        result[key] = plain_number(values[key])
    for key in ("special_per_year", "units_per_year"):
        result[key] = {year: plain_number(amount) for year, amount in values[key].items()}
    for purpose in SEVEN_G_ACCOUNTS:
        key = f"{purpose}_account_code"
        result[key] = (str(values[key]).split() or [""])[0]
    return result


def _rate(value) -> str:
    return "" if value is None else format(value.normalize(), "f").replace(".", ",")


def _form_values(stored: Mapping[str, object]) -> dict[str, object]:
    """Gespeicherte Werte oder Vorgaben, wie sie im Formular stehen."""

    def amount(value) -> str:
        return format_amount(value) if value else ""

    day = stored["acquisition_date"]
    return {
        **stored,
        "acquisition_date": day.isoformat() if day else "",
        "degressive_rate": _rate(stored["degressive_rate"]),
        **{key: amount(stored[key]) for key in NUMBER_FIELDS if key != "degressive_rate"},
        **{
            key: {year: format_amount(number) for year, number in _numbers(stored[key])}
            for key in ("special_per_year", "units_per_year")
        },
    }


def _numbers(values: Mapping[str, str]) -> list[tuple[str, Decimal]]:
    return [(year, Decimal(amount)) for year, amount in values.items()]


def _accounts(session, company_id: int, *types: str):
    return session.execute(
        select(Account.code, Account.name)
        .where(
            Account.company_id == company_id,
            Account.is_active.is_(True),
            Account.account_type.in_(types),
        )
        .order_by(Account.code)
    ).all()


def _render(
    session,
    asset: FixedAsset,
    *,
    values: Mapping[str, object] | None = None,
    preview: Mapping[str, object] | None = None,
    change: Mapping[str, object] | None = None,
    error: str | None = None,
):
    companies, _ = company_context(session)
    stored = tax_valuation_detail(session, asset)
    detail = preview or stored
    if values is None:
        values = _form_values(stored["valuation"] or stored["defaults"])
    acquired = asset.acquisition_date
    if preview:
        acquired = preview["valuation"]["acquisition_date"]
    elif stored["valuation"]:
        acquired = stored["valuation"]["acquisition_date"]
    years = company_fiscal_years(session, asset.company_id)
    open_years = [
        item
        for item in years
        if item.start_date.year >= acquired.year
        and span_for(session, asset.company_id, item.start_date, item.start_date)
    ]
    units = list(values["units_per_year"].items())
    next_year = max((int(year) for year, _ in units), default=acquired.year - 1) + 1
    units += [(str(next_year + offset), "") for offset in range(UNIT_ROWS)]
    return render_template(
        "anlage_steuerrecht.html",
        companies=companies,
        selected_company_id=asset.company_id,
        asset=asset,
        stored=stored,
        detail=detail,
        is_preview=preview is not None,
        values={**values, "create_accounts": request.form.get("create_accounts") == "1"},
        special_years=[str(year) for year in special_window(acquired)],
        unit_rows=units,
        methods=METHOD_LABELS,
        change=change or {},
        change_kinds={
            key: f"{MOVEMENT_LABELS[key]} ({basis})"
            for key, basis in VALUE_CHANGE_LEGAL_BASIS.items()
        },
        legal_basis=METHOD_LEGAL_BASIS,
        fiscal_years=open_years,
        accounts=_accounts(session, asset.company_id, "expense"),
        income_accounts=_accounts(session, asset.company_id, "revenue", "income"),
        ledger_enabled=bool(tax_ledger_status(session, asset.company_id)["spans"]),
        can_write=can_write(),
        error=error,
    )


@main_bp.get("/anlagen/<int:asset_id>/steuerrecht")
def asset_tax_page(asset_id: int):
    with get_session_factory()() as session:
        return _render(session, _asset(session, asset_id))


@main_bp.post("/anlagen/<int:asset_id>/steuerrecht")
def save_asset_tax_action(asset_id: int):
    """Rechnet die Angaben zur Vorschau oder speichert sie (``action=save``)."""
    values = _submitted()
    preview = request.form.get("action") != "save"
    with get_session_factory()() as session:
        asset = _asset(session, asset_id)
        try:
            detail = set_tax_valuation(
                session=session,
                company_id=asset.company_id,
                asset_id=asset_id,
                values=_service_values(values),
                changed_by=changed_by(),
                create_accounts=request.form.get("create_accounts") == "1",
                preview=preview,
            )
        except TaxLedgerError as exc:
            session.rollback()
            return _render(session, _asset(session, asset_id), values=values, error=str(exc))
        if preview:
            return _render(session, _asset(session, asset_id), values=values, preview=detail)
    text = "Die steuerlichen Werte sind gespeichert."
    if detail["accounts_created"]:
        codes = ", ".join(f"{item['code']} {item['name']}" for item in detail["accounts_created"])
        text += f" Angelegt: {codes}."
    if detail["renewed_years"]:
        text += f" Neu berechnet: {', '.join(map(str, detail['renewed_years']))}."
    flash(text, "success")
    return redirect(_asset_url(asset_id))


@main_bp.post("/anlagen/<int:asset_id>/steuerrecht/wertaenderung")
def change_asset_tax_value_action(asset_id: int):
    """Vorschau, Speichern oder Entfernen (``action``) einer Abwertung oder Zuschreibung."""
    form = request.form
    fiscal_year_id = form.get("fiscal_year_id", type=int)
    if not fiscal_year_id:
        abort(400)
    action = form.get("action")
    change = {
        "fiscal_year_id": fiscal_year_id,
        "permanent_confirmed": form.get("permanent_confirmed") == "1",
        "create_accounts": form.get("create_accounts") == "1",
        **{
            key: (form.get(key) or "").strip()
            for key in ("kind", "amount", "reason", "account_code")
        },
    }
    amount = "0" if action == "remove" else plain_number(change["amount"])
    with get_session_factory()() as session:
        asset = _asset(session, asset_id)
        try:
            if action != "remove" and not amount:
                raise TaxLedgerError("Bitte einen Betrag angeben.")
            detail = set_tax_value_change(
                session=session,
                company_id=asset.company_id,
                asset_id=asset_id,
                changed_by=changed_by(),
                preview=action == "preview",
                **{
                    **change,
                    "amount": amount,
                    "account_code": (change["account_code"].split() or [None])[0],
                },
            )
        except TaxLedgerError as exc:
            session.rollback()
            return _render(session, _asset(session, asset_id), change=change, error=str(exc))
        if action == "preview":
            return _render(session, _asset(session, asset_id), change=change, preview=detail)
    text = "Die Wertänderung ist " + ("entfernt." if action == "remove" else "gespeichert.")
    if detail["accounts_created"]:
        codes = ", ".join(f"{item['code']} {item['name']}" for item in detail["accounts_created"])
        text += f" Angelegt: {codes}."
    if detail["renewed_years"]:
        text += f" Neu berechnet: {', '.join(map(str, detail['renewed_years']))}."
    flash(text, "success")
    return redirect(_asset_url(asset_id, _anchor="wertaenderung"))


@main_bp.post("/anlagen/<int:asset_id>/steuerrecht/buchen")
def post_asset_tax_action(asset_id: int):
    fiscal_year_id = request.form.get("fiscal_year_id", type=int)
    if not fiscal_year_id:
        abort(400)
    with get_session_factory()() as session:
        asset = _asset(session, asset_id)
        _post(session, asset.company_id, fiscal_year_id, asset_id)
    return redirect(_asset_url(asset_id, _anchor="plan"))


def _post(session, company_id: int, fiscal_year_id: int, asset_id: int | None) -> None:
    try:
        result = post_tax_depreciation(
            session=session,
            company_id=company_id,
            fiscal_year_id=fiscal_year_id,
            asset_id=asset_id,
            changed_by=changed_by(),
        )
    except TaxLedgerNotFound:
        abort(404)
    except TaxLedgerError as exc:
        session.rollback()
        flash(str(exc), "error")
        return
    changed = [item["asset_number"] for item in result["assets"] if item["changed_years"]]
    if changed:
        flash(
            f"Steuerliche Abschreibung {result['period_label']} gebucht: {', '.join(changed)}.",
            "success",
        )
    else:
        flash(f"{result['period_label']}: Alles ist schon auf dem aktuellen Stand.", "success")


@main_bp.post("/anlagen/<int:asset_id>/steuerrecht/entfernen")
def delete_asset_tax_action(asset_id: int):
    with get_session_factory()() as session:
        asset = _asset(session, asset_id)
        try:
            delete_tax_valuation(
                session=session,
                company_id=asset.company_id,
                asset_id=asset_id,
                changed_by=changed_by(),
            )
        except TaxLedgerError as exc:
            session.rollback()
            flash(str(exc), "error")
        else:
            flash(
                "Die steuerlichen Werte sind entfernt; ihr Inhalt steht im Audit-Log. Es gilt "
                "wieder der handelsrechtliche Wert.",
                "success",
            )
    return redirect(_asset_url(asset_id))


@main_bp.get("/steuerbilanz/anlagen")
def asset_tax_register_page():
    with get_session_factory()() as session:
        companies, company_id = company_context(session)
        years = company_fiscal_years(session, company_id) if company_id else []
        fiscal_year_id = pick_fiscal_year(years, request.args.get("fiscal_year_id", type=int))
        register = (
            tax_asset_register(session, company_id, fiscal_year_id, allow_stale=True)
            if fiscal_year_id
            else None
        )
        return render_template(
            "anlagen_steuerverzeichnis.html",
            companies=companies,
            selected_company_id=company_id,
            fiscal_years=years,
            fiscal_year_id=fiscal_year_id,
            register=register,
            can_write=can_write(),
        )


@main_bp.post("/steuerbilanz/anlagen/buchen")
def post_all_asset_tax_action():
    company_id = request.form.get("company_id", type=int)
    fiscal_year_id = request.form.get("fiscal_year_id", type=int)
    if not company_id or not fiscal_year_id:
        abort(400)
    with get_session_factory()() as session:
        require_company_access(session, company_id)
        _post(session, company_id, fiscal_year_id, None)
    return redirect(
        url_for(
            "main.asset_tax_register_page", company_id=company_id, fiscal_year_id=fiscal_year_id
        )
    )
