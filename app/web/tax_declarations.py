"""Gemeinsame Teile der Formulare für Ertragsteuererklärungen: Beträge, Spenden, Seitenablauf."""

from __future__ import annotations

import re
from collections.abc import Callable, Mapping

from flask import abort, flash, redirect, render_template, request, url_for
from sqlalchemy import select

from app.services.annual_declaration import DeclarationKind, declared_inputs
from app.services.income_taxes import IncomeTaxError
from app.web.helpers import (
    changed_by,
    company_context,
    get_session_factory,
    parse_form_amount,
    require_company_access,
)
from domain.formatting import format_amount
from domain.models import FiscalYear, IncomeTaxReturn

EMPTY_ROWS = 3
# „300.000“ sind hier dreihunderttausend Euro; Beträge mit drei Nachkommastellen gibt es nicht.
_GROUPED_WHOLE_AMOUNT = re.compile(r"[-−+]?\d{1,3}(\.\d{3})+")


def service_amount(raw: str, label: str) -> str:
    """Deutscher Betrag für den Service; ein leeres Feld bleibt leer und gilt nicht als 0."""
    if not raw:
        return ""
    if _GROUPED_WHOLE_AMOUNT.fullmatch(raw):
        raw = raw.replace(".", "")
    try:
        return str(parse_form_amount(raw))
    except ValueError as exc:
        raise IncomeTaxError(f"{label}: {exc}") from exc


def shown_amount(raw: object, *, keep_zero: bool = False) -> str:
    """Gespeicherter Betrag im Eingabefeld; 0 bleibt nur bei Pflichtangaben stehen."""
    if raw in (None, "") or (not keep_zero and float(str(raw)) == 0):
        return ""
    return format_amount(raw)


def shown_donations(inputs: Mapping[str, object]) -> list[dict[str, object]]:
    return [
        {**item, "amount": format_amount(item["amount"])} for item in inputs.get("donations") or []
    ]


def submitted_donations() -> list[dict[str, object]]:
    form = request.form
    abroad = set(form.getlist("donation_abroad"))
    return [
        {"recipient": recipient.strip(), "amount": amount.strip(), "abroad": str(index) in abroad}
        for index, (recipient, amount) in enumerate(
            zip(form.getlist("donation_recipient"), form.getlist("donation_amount"), strict=False)
        )
        if recipient.strip() or amount.strip()
    ]


def service_donations(values: Mapping[str, object]) -> list[dict[str, object]]:
    return [
        {**item, "amount": service_amount(item["amount"], f"Spende an {item['recipient'] or '…'}")}
        for item in values["donations"]
    ]


def declaration_page(
    *,
    kind: DeclarationKind,
    endpoint: str,
    template: str,
    proposal_for: Callable[..., dict[str, object]],
    compute: Callable[..., dict[str, object]],
    save: Callable[..., IncomeTaxReturn],
    form_values: Callable[[Mapping[str, object]], dict[str, object]],
    submitted_values: Callable[[], dict[str, object]],
    service_values: Callable[[Mapping[str, object]], dict[str, object]],
    context: Callable[[Mapping[str, object]], dict[str, object]],
):
    """Formular mit Vorschlag; ``action=save`` hält fest, sonst wird nur gerechnet."""
    source = request.form if request.method == "POST" else request.args
    with get_session_factory()() as session:
        companies, company_id = company_context(session)
        if not company_id:
            return redirect(url_for("main.income_taxes_page"))
        require_company_access(session, company_id)
        fiscal_years = session.scalars(
            select(FiscalYear)
            .where(FiscalYear.company_id == company_id)
            .order_by(FiscalYear.end_date.desc())
        ).all()
        fiscal_year_id = source.get("fiscal_year_id", type=int)
        if fiscal_year_id is None and fiscal_years and not source.get("year"):
            fiscal_year_id = fiscal_years[0].id
        scope = {
            "company_id": company_id,
            "fiscal_year_id": fiscal_year_id,
            "year": source.get("year"),
        }
        try:
            proposal = proposal_for(session=session, **scope)
        except IncomeTaxError as exc:
            flash(str(exc), "error")
            return redirect(url_for("main.income_taxes_page", company_id=company_id))

        error = preview = None
        values = form_values(proposal["inputs"])
        if request.method == "POST":
            values = submitted_values()
            try:
                if request.form.get("action") == "save":
                    item = save(
                        session=session,
                        values=service_values(values),
                        confirmed=request.form.get("confirmed") == "1",
                        changed_by=changed_by(),
                        **scope,
                    )
                    flash(
                        f"{kind.name} {item.period_label} festgehalten "
                        f"(Fassung {item.version}). Abgegeben ist noch nichts.",
                        "success",
                    )
                    return redirect(
                        url_for(
                            endpoint,
                            company_id=company_id,
                            fiscal_year_id=fiscal_year_id,
                            year=scope["year"],
                        )
                    )
                preview = compute(session=session, values=service_values(values), **scope)
            except IncomeTaxError as exc:
                session.rollback()
                error = str(exc)
        elif proposal["latest_return_id"]:
            preview = session.get(IncomeTaxReturn, proposal["latest_return_id"]).calculation

        return render_template(
            template,
            companies=companies,
            selected_company_id=company_id,
            fiscal_years=fiscal_years,
            fiscal_year_id=fiscal_year_id,
            year=scope["year"] or proposal["assessment_year"],
            proposal=proposal,
            values=values,
            error=error,
            preview=preview,
            empty_rows=EMPTY_ROWS,
            **context(proposal),
        )


def scoped_declaration(
    session, income_tax_return_id: int, kind: DeclarationKind
) -> IncomeTaxReturn:
    """Festgehaltene Erklärung dieser Steuerart, auf die der Benutzer Zugriff hat."""
    item = session.get(IncomeTaxReturn, income_tax_return_id)
    if item is None:
        abort(404)
    require_company_access(session, item.company_id)
    if declared_inputs(item, kind) is None:
        abort(404)
    return item
