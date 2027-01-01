"""Lohnbuchhaltung UI."""

from __future__ import annotations

from datetime import date
from io import BytesIO

from flask import (
    abort,
    current_app,
    flash,
    redirect,
    render_template,
    request,
    send_file,
    url_for,
)
from sqlalchemy.exc import IntegrityError

from app.services.elster import elster_readiness
from app.services.payroll import (
    PayrollEmployeeInput,
    PayrollError,
    PayrollRunInput,
    calculate_wage_tax_preview,
    create_payroll_employee,
    create_payroll_run,
    decimal_from_payload,
    delete_payroll_run,
    list_payroll_employees,
    list_payroll_runs,
    payroll_run_notices,
    post_payroll_run,
    update_payroll_employee,
    update_payroll_run,
)
from app.services.payroll_benefit_values import BENEFIT_KINDS, benefit_value
from app.services.payroll_benefits import list_payroll_benefits
from app.services.payroll_pap import (
    CHURCH_DENOMINATIONS,
    FEDERAL_STATES,
    payroll_scope,
)
from app.services.payroll_pdf import PDF_MIME_TYPE
from app.services.payslip import build_payslip_pdf, load_payslip
from app.services.scoping import scoped_select
from app.services.wage_tax_certificate import (
    build_wage_tax_certificate_pdf,
    certificate_years,
    load_wage_tax_certificate,
)
from app.services.wage_tax_returns import (
    WageTaxReturnError,
    compute_wage_tax_return,
    elster_period_code,
    list_wage_tax_returns,
    save_wage_tax_return,
    wage_tax_values_changed,
)
from app.web.blueprint import main_bp
from app.web.elster_sending import transmission_label
from app.web.helpers import (
    changed_by,
    company_context,
    get_session_factory,
    require_company_access,
)
from domain.formatting import plain_number
from domain.models import Account, ControllingUnit, PayrollEmployee, PayrollRun


def _form_decimal(name: str, default: str = "0.00"):
    """Dezimalwert aus dem Formular; deutsches Komma ist erlaubt (``0,912``, ``1.234,56``)."""
    raw = (request.form.get(name) or "").strip()
    if "," in raw:
        raw = raw.replace(".", "").replace(",", ".")
    return decimal_from_payload(raw, default)


def _form_amount(name: str):
    """Betrag; anders als bei Sätzen ist ``4.500`` hier viertausendfünfhundert."""
    return decimal_from_payload(plain_number(request.form.get(name)))


def _form_salary():
    """Bruttogehalt; leer bleibt ``None``, damit es nicht als 0 € gespeichert wird."""
    if not (request.form.get("gross_monthly_salary") or "").strip():
        return None
    return _form_amount("gross_monthly_salary")


def _form_flag(name: str, default: bool) -> bool:
    raw = request.form.get(name)
    if raw is None:
        return default
    return raw == "1"


def _form_date(name: str):
    raw = (request.form.get(name) or "").strip()
    return date.fromisoformat(raw) if raw else None


def _pap_form_values() -> dict[str, object]:
    factor = (request.form.get("tax_factor") or "").strip()
    return {
        "tax_calculation": request.form.get("tax_calculation", "manual").strip() or "manual",
        "church_denomination": request.form.get("church_denomination", "").strip() or None,
        "health_insurance_additional_rate": _form_decimal(
            "health_insurance_additional_rate", "2.90"
        ),
        "private_health_insurance": _form_flag("private_health_insurance", False),
        "private_health_premium": _form_amount("private_health_premium"),
        "private_health_employer_subsidy": _form_amount("private_health_employer_subsidy"),
        "care_insurance_children": int(request.form.get("care_insurance_children") or 0),
        "pension_insurance_compulsory": _form_flag("pension_insurance_compulsory", True),
        "unemployment_insurance_compulsory": _form_flag(
            "unemployment_insurance_compulsory", True
        ),
        "monthly_tax_allowance": _form_amount("monthly_tax_allowance"),
        "monthly_tax_addition": _form_amount("monthly_tax_addition"),
        "tax_factor": _form_decimal("tax_factor") if factor else None,
    }


def _wage_tax_return_views(items, preview) -> list[dict]:
    """Festgehaltene Anmeldungen (neueste Fassung zuerst) mit Stand der Abgabe."""
    views = []
    seen: set[str] = set()
    for item in items:
        latest = item.period_label not in seen
        seen.add(item.period_label)
        filed = item.status == "uebermittelt"
        views.append(
            {
                "id": item.id,
                "period_label": item.period_label,
                "version": item.correction_number + 1,
                "is_correction": item.is_correction,
                "employee_count": item.employee_count,
                "total": next(
                    (row["amount"] for row in item.kennzahlen if row["kennzahl"] == "83"), None
                ),
                "created_at": item.created_at,
                "created_by": item.created_by,
                "filed": filed,
                "status_label": transmission_label(item.status, item.elster_submissions)
                if latest or filed
                else "ersetzt",
                "sendable": latest or filed,
                # Verglichen wird nur mit dem Zeitraum, für den gerade gerechnet wurde.
                "changed": latest
                and preview is not None
                and preview.period_label == item.period_label
                and wage_tax_values_changed(item, preview),
            }
        )
    return views


def _period_options(today: date) -> list[str]:
    options = []
    for year in (today.year, today.year - 1):
        options.extend(f"{year}-{month:02d}" for month in range(1, 13))
        options.extend(f"{year}-Q{quarter}" for quarter in range(1, 5))
        options.append(str(year))
    return options


@main_bp.get("/lohn")
def payroll_page():
    return _render_payroll_page()


def _render_payroll_page(
    *, calc_result: dict | None = None, calc_values: dict | None = None, calc_error=None
):
    session_factory = get_session_factory()
    lsta_period = (request.args.get("lsta_period") or "").strip()
    with session_factory() as session:
        companies, selected_company_id = company_context(session)
        accounts = []
        employees = []
        runs = []
        cost_centers = []
        profit_centers = []
        wage_tax_returns = []
        lsta_preview = None
        lsta_error = None
        if selected_company_id:
            wage_tax_returns = list_wage_tax_returns(
                session=session, company_id=selected_company_id
            )
            if lsta_period:
                try:
                    lsta_preview = compute_wage_tax_return(
                        session=session,
                        company_id=selected_company_id,
                        period_label=lsta_period,
                    )
                except WageTaxReturnError as exc:
                    lsta_error = str(exc)
            accounts = (
                session.execute(
                    scoped_select(Account, company_id=selected_company_id)
                    .where(Account.is_active.is_(True))
                    .order_by(Account.code)
                )
                .scalars()
                .all()
            )
            employees = list_payroll_employees(
                session=session, company_id=selected_company_id
            )
            runs = list_payroll_runs(session=session, company_id=selected_company_id)
            controlling_units = (
                session.execute(
                    scoped_select(ControllingUnit, company_id=selected_company_id)
                    .where(ControllingUnit.is_active.is_(True))
                    .order_by(ControllingUnit.code)
                )
                .scalars()
                .all()
            )
            cost_centers = [u for u in controlling_units if u.unit_type == "cost_center"]
            profit_centers = [u for u in controlling_units if u.unit_type == "profit_center"]

        wage_tax_views = _wage_tax_return_views(wage_tax_returns, lsta_preview)

    today = date.today()
    eric_available = elster_readiness(current_app.config)["eric_validation_available"]
    return render_template(
        "lohn.html",
        companies=companies,
        selected_company_id=selected_company_id,
        accounts=accounts,
        employees=employees,
        runs=runs,
        cost_centers=cost_centers,
        profit_centers=profit_centers,
        payroll_scope=payroll_scope(current_app.config, eric_available=eric_available),
        payroll_run_notices=payroll_run_notices,
        default_period=f"{today.year}-{today.month:02d}",
        today=today.isoformat(),
        church_denominations=CHURCH_DENOMINATIONS,
        federal_states=FEDERAL_STATES,
        wage_tax_returns=wage_tax_views,
        lsta_filed=lsta_preview is not None
        and any(
            view["filed"] and view["period_label"] == lsta_preview.period_label
            for view in wage_tax_views
        ),
        eric_available=eric_available,
        lsta_period=lsta_period,
        lsta_preview=lsta_preview,
        lsta_error=lsta_error,
        lsta_period_options=_period_options(today),
        elster_period_code=elster_period_code,
        calc_result=calc_result,
        calc_values=calc_values or {},
        calc_error=calc_error,
        employee=None,
    )


@main_bp.post("/lohn/mitarbeiter")
def create_payroll_employee_action():
    company_id = request.form.get("company_id", type=int)
    if not company_id:
        flash("Gesellschaft ist Pflicht.", "error")
        return redirect(url_for("main.payroll_page"))

    try:
        employee_input = PayrollEmployeeInput(
            company_id=company_id,
            employee_number=request.form.get("employee_number", "").strip(),
            first_name=request.form.get("first_name", "").strip(),
            last_name=request.form.get("last_name", "").strip(),
            employment_start=date.fromisoformat(
                request.form.get("employment_start", "").strip()
            ),
            gross_monthly_salary=_form_salary(),
            birth_date=(
                date.fromisoformat(request.form.get("birth_date", "").strip())
                if request.form.get("birth_date", "").strip()
                else None
            ),
            tax_class=int(request.form.get("tax_class", "1")),
            child_allowances=_form_decimal("child_allowances", "0.0"),
            federal_state=request.form.get("federal_state", "").strip() or None,
            main_employment=request.form.get("main_employment", "1") == "1",
            wage_tax_rate=_form_decimal("wage_tax_rate"),
            church_tax_rate=_form_decimal("church_tax_rate"),
            solidarity_surcharge_rate=_form_decimal("solidarity_surcharge_rate"),
            employee_social_security_rate=_form_decimal("employee_social_security_rate"),
            employer_social_security_rate=_form_decimal("employer_social_security_rate"),
            wage_expense_account_id=request.form.get("wage_expense_account_id", type=int),
            employer_social_security_expense_account_id=request.form.get(
                "employer_social_security_expense_account_id", type=int
            ),
            payroll_liability_account_id=request.form.get(
                "payroll_liability_account_id", type=int
            ),
            wage_tax_liability_account_id=request.form.get(
                "wage_tax_liability_account_id", type=int
            ),
            social_security_liability_account_id=request.form.get(
                "social_security_liability_account_id", type=int
            ),
            tax_id=request.form.get("tax_id", "").strip() or None,
            social_security_number=request.form.get(
                "social_security_number", ""
            ).strip()
            or None,
            cost_center_id=request.form.get("cost_center_id", type=int),
            profit_center_id=request.form.get("profit_center_id", type=int),
            changed_by=changed_by(),
            **_pap_form_values(),
        )
    except ValueError:
        flash("Mitarbeiterdaten enthalten ungültige Datums-, Betrags- oder Ratenwerte.", "error")
        return redirect(url_for("main.payroll_page", company_id=company_id))

    session_factory = get_session_factory()
    with session_factory() as session:
        require_company_access(session, company_id)
        try:
            employee = create_payroll_employee(session=session, payload=employee_input)
        except PayrollError as exc:
            flash(str(exc), "error")
            return redirect(url_for("main.payroll_page", company_id=company_id))
        except IntegrityError:
            session.rollback()
            flash("Diese Personalnummer existiert bereits.", "error")
            return redirect(url_for("main.payroll_page", company_id=company_id))

    flash(f"Mitarbeiter {employee.employee_number} wurde angelegt.", "success")
    return redirect(url_for("main.payroll_page", company_id=company_id))


@main_bp.post("/lohn/laeufe")
def create_payroll_run_action():
    company_id = request.form.get("company_id", type=int)
    if not company_id:
        flash("Gesellschaft ist Pflicht.", "error")
        return redirect(url_for("main.payroll_page"))

    try:
        run_input = PayrollRunInput(
            company_id=company_id,
            period_label=request.form.get("period_label", "").strip(),
            payment_date=date.fromisoformat(request.form.get("payment_date", "").strip()),
            changed_by=changed_by(),
            config=current_app.config,
        )
    except ValueError:
        flash("Zeitraum oder Zahlungsdatum ist ungültig.", "error")
        return redirect(url_for("main.payroll_page", company_id=company_id))

    session_factory = get_session_factory()
    with session_factory() as session:
        require_company_access(session, company_id)
        try:
            run = create_payroll_run(session=session, payload=run_input)
        except PayrollError as exc:
            flash(str(exc), "error")
            return redirect(url_for("main.payroll_page", company_id=company_id))
        except IntegrityError:
            session.rollback()
            flash("Für diesen Zeitraum existiert bereits ein Lohnlauf.", "error")
            return redirect(url_for("main.payroll_page", company_id=company_id))

    flash(f"Lohnlauf {run.period_label} wurde als Entwurf erstellt.", "success")
    return redirect(url_for("main.payroll_page", company_id=company_id))


@main_bp.post("/lohn/laeufe/<int:payroll_run_id>/buchen")
def post_payroll_run_action(payroll_run_id: int):
    session_factory = get_session_factory()
    with session_factory() as session:
        run = session.get(PayrollRun, payroll_run_id)
        if run is None:
            flash("Lohnlauf wurde nicht gefunden.", "error")
            return redirect(url_for("main.payroll_page"))
        require_company_access(session, run.company_id)
        company_id = run.company_id
        try:
            posted = post_payroll_run(
                session=session,
                payroll_run_id=payroll_run_id,
                changed_by=changed_by(),
            )
        except PayrollError as exc:
            flash(str(exc), "error")
            return redirect(url_for("main.payroll_page", company_id=company_id))

    flash(
        f"Lohnlauf {posted.period_label} wurde als Buchung #{posted.journal_entry_id} gebucht.",
        "success",
    )
    return redirect(url_for("main.payroll_page", company_id=company_id))


@main_bp.post("/lohn/laeufe/<int:payroll_run_id>/zahlungsdatum")
def update_payroll_run_action(payroll_run_id: int):
    session_factory = get_session_factory()
    with session_factory() as session:
        run = session.get(PayrollRun, payroll_run_id)
        if run is None:
            flash("Lohnlauf wurde nicht gefunden.", "error")
            return redirect(url_for("main.payroll_page"))
        require_company_access(session, run.company_id)
        company_id = run.company_id
        target = url_for("main.payroll_page", company_id=company_id, _anchor="lohnlaeufe")
        try:
            payment_date = date.fromisoformat(request.form.get("payment_date", "").strip())
        except ValueError:
            flash("Zahlungsdatum ist ungültig.", "error")
            return redirect(target)
        try:
            updated = update_payroll_run(
                session=session,
                payroll_run_id=payroll_run_id,
                payment_date=payment_date,
                changed_by=changed_by(),
            )
        except PayrollError as exc:
            session.rollback()
            flash(str(exc), "error")
            return redirect(target)
        period_label = updated.period_label

    flash(
        f"Zahlungsdatum des Lohnlaufs {period_label} ist jetzt {payment_date:%d.%m.%Y}.",
        "success",
    )
    return redirect(target)


@main_bp.post("/lohn/laeufe/<int:payroll_run_id>/loeschen")
def delete_payroll_run_action(payroll_run_id: int):
    session_factory = get_session_factory()
    with session_factory() as session:
        run = session.get(PayrollRun, payroll_run_id)
        if run is None:
            flash("Lohnlauf wurde nicht gefunden.", "error")
            return redirect(url_for("main.payroll_page"))
        require_company_access(session, run.company_id)
        company_id, period_label = run.company_id, run.period_label
        target = url_for("main.payroll_page", company_id=company_id, _anchor="lohnlaeufe")
        try:
            delete_payroll_run(
                session=session, payroll_run_id=payroll_run_id, changed_by=changed_by()
            )
        except PayrollError as exc:
            session.rollback()
            flash(str(exc), "error")
            return redirect(target)

    flash(f"Lohnlauf-Entwurf {period_label} wurde gelöscht.", "success")
    return redirect(target)


@main_bp.get("/lohn/laeufe/<int:payroll_run_id>/mitarbeiter/<int:employee_id>/abrechnung")
def download_payslip(payroll_run_id: int, employee_id: int):
    session_factory = get_session_factory()
    with session_factory() as session:
        run = session.get(PayrollRun, payroll_run_id)
        if run is None:
            abort(404)
        require_company_access(session, run.company_id)
        try:
            payslip = load_payslip(
                session=session, run=run, employee_id=employee_id, config=current_app.config
            )
        except PayrollError:
            abort(404)
        return send_file(
            BytesIO(build_payslip_pdf(payslip)),
            mimetype=PDF_MIME_TYPE,
            as_attachment=True,
            download_name=payslip.file_name,
        )


@main_bp.get("/lohn/mitarbeiter/<int:employee_id>/lohnsteuerbescheinigung/<period>")
def download_wage_tax_certificate(employee_id: int, period: str):
    with get_session_factory()() as session:
        employee = session.get(PayrollEmployee, employee_id)
        if employee is None:
            abort(404)
        require_company_access(session, employee.company_id)
        try:
            certificate = load_wage_tax_certificate(
                session=session, employee=employee, period=period, config=current_app.config
            )
        except PayrollError:
            abort(404)
        return send_file(
            BytesIO(build_wage_tax_certificate_pdf(certificate)),
            mimetype=PDF_MIME_TYPE,
            as_attachment=True,
            download_name=certificate.file_name,
        )


@main_bp.get("/lohn/mitarbeiter/<int:employee_id>")
def payroll_employee_page(employee_id: int):
    session_factory = get_session_factory()
    with session_factory() as session:
        employee = session.get(PayrollEmployee, employee_id)
        if employee is None:
            flash("Mitarbeiter wurde nicht gefunden.", "error")
            return redirect(url_for("main.payroll_page"))
        require_company_access(session, employee.company_id)
        accounts = (
            session.execute(
                scoped_select(Account, company_id=employee.company_id)
                .where(Account.is_active.is_(True))
                .order_by(Account.code)
            )
            .scalars()
            .all()
        )
        controlling_units = (
            session.execute(
                scoped_select(ControllingUnit, company_id=employee.company_id)
                .where(ControllingUnit.is_active.is_(True))
                .order_by(ControllingUnit.code)
            )
            .scalars()
            .all()
        )
        benefits = [
            (item, benefit_value(item))
            for item in list_payroll_benefits(session=session, employee_id=employee.id)
        ]
        years = certificate_years(session=session, employee_id=employee.id)
        session.expunge_all()
    return render_template(
        "lohn_mitarbeiter.html",
        certificate_years=years,
        employee=employee,
        benefits=benefits,
        benefit_kinds=BENEFIT_KINDS,
        accounts=accounts,
        cost_centers=[u for u in controlling_units if u.unit_type == "cost_center"],
        profit_centers=[u for u in controlling_units if u.unit_type == "profit_center"],
        church_denominations=CHURCH_DENOMINATIONS,
        federal_states=FEDERAL_STATES,
        selected_company_id=employee.company_id,
    )


@main_bp.post("/lohn/mitarbeiter/<int:employee_id>")
def update_payroll_employee_action(employee_id: int):
    try:
        changes: dict[str, object] = {
            "first_name": request.form.get("first_name", "").strip(),
            "last_name": request.form.get("last_name", "").strip(),
            "employment_start": _form_date("employment_start"),
            "employment_end": _form_date("employment_end"),
            "status": request.form.get("status", "active"),
            "birth_date": _form_date("birth_date"),
            "tax_id": request.form.get("tax_id"),
            "social_security_number": request.form.get("social_security_number"),
            "tax_class": int(request.form.get("tax_class", "1")),
            "child_allowances": _form_decimal("child_allowances", "0.0"),
            "federal_state": request.form.get("federal_state", "").strip() or None,
            "main_employment": _form_flag("main_employment", True),
            "gross_monthly_salary": _form_salary(),
            "wage_tax_rate": _form_decimal("wage_tax_rate"),
            "church_tax_rate": _form_decimal("church_tax_rate"),
            "solidarity_surcharge_rate": _form_decimal("solidarity_surcharge_rate"),
            "employee_social_security_rate": _form_decimal("employee_social_security_rate"),
            "employer_social_security_rate": _form_decimal("employer_social_security_rate"),
            "cost_center_id": request.form.get("cost_center_id", type=int),
            "profit_center_id": request.form.get("profit_center_id", type=int),
            **_pap_form_values(),
        }
        for field in (
            "wage_expense_account_id",
            "employer_social_security_expense_account_id",
            "payroll_liability_account_id",
            "wage_tax_liability_account_id",
            "social_security_liability_account_id",
        ):
            if request.form.get(field):
                changes[field] = request.form.get(field, type=int)
    except ValueError:
        flash("Mitarbeiterdaten enthalten ungültige Datums-, Betrags- oder Ratenwerte.", "error")
        return redirect(url_for("main.payroll_employee_page", employee_id=employee_id))

    session_factory = get_session_factory()
    with session_factory() as session:
        employee = session.get(PayrollEmployee, employee_id)
        if employee is None:
            flash("Mitarbeiter wurde nicht gefunden.", "error")
            return redirect(url_for("main.payroll_page"))
        require_company_access(session, employee.company_id)
        company_id = employee.company_id
        try:
            updated = update_payroll_employee(
                session=session,
                employee_id=employee_id,
                changes=changes,
                changed_by=changed_by(),
            )
        except PayrollError as exc:
            session.rollback()
            flash(str(exc), "error")
            return redirect(url_for("main.payroll_employee_page", employee_id=employee_id))
        number = updated.employee_number

    flash(f"Mitarbeiter {number} wurde gespeichert.", "success")
    return redirect(url_for("main.payroll_page", company_id=company_id))


@main_bp.post("/lohn/lohnsteuer-rechner")
def calculate_wage_tax_action():
    values: dict[str, object] = {}
    error = None
    try:
        values = {
            "gross_monthly_salary": _form_amount("gross_monthly_salary"),
            "tax_class": int(request.form.get("tax_class", "1")),
            "child_allowances": _form_decimal("child_allowances", "0.0"),
            "birth_date": _form_date("birth_date"),
            "federal_state": request.form.get("federal_state", "").strip() or None,
            **_pap_form_values(),
        }
        values.pop("tax_calculation", None)
    except ValueError:
        error = "Eingaben enthalten ungültige Datums- oder Betragswerte."
    period_label = request.form.get("period_label", "").strip()
    result = None
    if error is None:
        try:
            result = calculate_wage_tax_preview(values=values, period_label=period_label)
        except PayrollError as exc:
            error = str(exc)
    values["period_label"] = period_label
    return _render_payroll_page(calc_result=result, calc_values=values, calc_error=error)


@main_bp.post("/lohn/lohnsteuer-anmeldung")
def create_wage_tax_return_action():
    company_id = request.form.get("company_id", type=int)
    period_label = request.form.get("period_label", "").strip()
    if not company_id:
        flash("Gesellschaft ist Pflicht.", "error")
        return redirect(url_for("main.payroll_page"))
    session_factory = get_session_factory()
    with session_factory() as session:
        require_company_access(session, company_id)
        try:
            item = save_wage_tax_return(
                session=session,
                company_id=company_id,
                period_label=period_label,
                changed_by=changed_by(),
                correction=request.form.get("correction") == "1",
            )
        except WageTaxReturnError as exc:
            session.rollback()
            flash(str(exc), "error")
            return redirect(
                url_for("main.payroll_page", company_id=company_id, lsta_period=period_label)
                + "#lohnsteuer-anmeldung"
            )
        label = item.period_label
        suffix = " als Berichtigung" if item.is_correction else ""
    flash(f"Lohnsteuer-Anmeldung {label} wurde{suffix} festgehalten.", "success")
    return redirect(
        url_for("main.payroll_page", company_id=company_id, lsta_period=label)
        + "#lohnsteuer-anmeldung"
    )
