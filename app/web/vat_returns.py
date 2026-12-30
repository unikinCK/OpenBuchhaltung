"""UStVA: Kennziffern-Vorschau je Zeitraum und Festhalten von Voranmeldungen."""

from __future__ import annotations

from datetime import date
from decimal import Decimal

from flask import (
    abort,
    current_app,
    flash,
    make_response,
    redirect,
    render_template,
    request,
    url_for,
)

from app.auth import current_user
from app.services.elster import (
    ElsterError,
    ElsterNoticeRequiredError,
    elster_payload_filename,
    elster_payload_hash_matches,
    elster_readiness,
    elster_submission_summary,
    get_elster_submission,
    list_elster_submissions,
    preflight_vat_return,
    retry_elster_submission,
    submit_vat_return,
    vat_return_elster_procedure,
)
from app.services.elster_certificates import (
    get_company_elster_certificate,
    serialize_company_elster_certificate,
)
from app.services.elster_notices import (
    ElsterNoticeError,
    acknowledge_notices,
    elster_notices,
    eric_notice_missing,
    get_acknowledgement,
    notice_blocks,
    serialize_notice_status,
)
from app.services.vat_returns import (
    VAT_RETURN_KIND_ANNUAL,
    VatReturnError,
    company_vat_method,
    compute_vat_return_details,
    list_vat_returns,
    period_bounds,
    save_vat_return,
    set_company_vat_method,
    vat_return_display_name,
    vat_return_kind_from_label,
)
from app.services.zm import compute_zm, list_zm_returns, zm_rows_changed
from app.web.blueprint import main_bp
from app.web.elster_sending import (
    flash_submission_result,
    handle_send,
    instance_environment,
    notices_redirect,
    render_send_page,
    transmission_label,
)
from app.web.formatting import format_amount
from app.web.helpers import (
    changed_by,
    company_context,
    get_session_factory,
    parse_form_amount,
    require_company_access,
)
from domain.models import VatReturn


def _selected_period_label() -> str:
    """Zeitraum aus den Query-Parametern; Default: Vormonat."""
    raw = request.args.get("period", "").strip()
    if raw:
        return raw
    today = date.today()
    if today.month == 1:
        return f"{today.year - 1}-12"
    return f"{today.year}-{today.month - 1:02d}"


def _include_closing_entries(source) -> bool:
    raw = (source.get("include_closing_entries") or "").strip().lower()
    return raw in {"1", "true", "on", "yes", "ja"}


def _selected_elster_filters() -> dict[str, str | None]:
    return {
        "status": (request.args.get("elster_status") or "").strip() or None,
        "transport": (request.args.get("elster_transport") or "").strip() or None,
        "environment": (request.args.get("elster_environment") or "").strip() or None,
    }


@main_bp.get("/ustva")
def vat_returns_page():
    session_factory = get_session_factory()
    with session_factory() as session:
        companies, selected_company_id = company_context(session)

        rows = []
        vat_warnings: list[str] = []
        unassigned: list[dict] = []
        foreign_payments = []
        zm = None
        zm_returns: list[dict] = []
        saved_returns = []
        period_label = _selected_period_label()
        include_closing_entries = _include_closing_entries(request.args)
        period_error = None
        elster_filter_error = None
        elster_filters = _selected_elster_filters()
        elster_summary = None
        company_certificate = None
        vat_method = None
        date_from = date_to = None
        if selected_company_id:
            company = require_company_access(session, selected_company_id)
            company_certificate = serialize_company_elster_certificate(
                get_company_elster_certificate(session, selected_company_id),
                company_id=selected_company_id,
            )
            vat_method = {
                **company_vat_method(company),
                "from_date": company.vat_cash_basis_from,
                "until_date": company.vat_cash_basis_until,
            }
            try:
                date_from, date_to, period_label = period_bounds(period_label)
                details = compute_vat_return_details(
                    session=session,
                    company_id=selected_company_id,
                    date_from=date_from,
                    date_to=date_to,
                    include_closing_entries=include_closing_entries,
                )
                rows = details.rows
                vat_warnings = details.warnings
                foreign_payments = details.foreign_payments
                unassigned = details.unassigned
                zm = compute_zm(
                    session=session,
                    company_id=selected_company_id,
                    date_from=date_from,
                    date_to=date_to,
                )
            except VatReturnError as exc:
                period_error = str(exc)
            saved_returns = list_vat_returns(session=session, company_id=selected_company_id)
            elster_summary = elster_submission_summary(
                session=session, company_id=selected_company_id
            )
            try:
                submissions = list_elster_submissions(
                    session=session,
                    company_id=selected_company_id,
                    status=elster_filters["status"],
                    transport=elster_filters["transport"],
                    environment=elster_filters["environment"],
                )
            except ElsterError as exc:
                elster_filter_error = str(exc)
                submissions = []
            all_by_return = {}
            all_by_zm_return = {}
            for submission in list_elster_submissions(
                session=session, company_id=selected_company_id
            ):
                if submission.zm_return_id is not None:
                    all_by_zm_return.setdefault(submission.zm_return_id, []).append(submission)
                else:
                    all_by_return.setdefault(submission.vat_return_id, []).append(submission)
            current_periods = set()
            for item in list_zm_returns(session=session, company_id=selected_company_id):
                # Neueste Fassung zuerst; ältere sind durch sie ersetzt.
                replaced = item.period_label in current_periods
                current_periods.add(item.period_label)
                zm_returns.append(
                    {
                        "id": item.id,
                        "period_label": item.period_label,
                        "version": item.version,
                        "status_label": "ersetzt"
                        if replaced
                        else transmission_label(item.status, all_by_zm_return.get(item.id, [])),
                        "replaced": replaced,
                        "filed": item.status == "uebermittelt",
                        "rows": item.rows,
                        "created_at": item.created_at,
                        "created_by": item.created_by,
                        # Weicht nur für den angezeigten Zeitraum ab, für den gerechnet wurde.
                        "changed": zm is not None
                        and not replaced
                        and item.period_label == period_label
                        and zm_rows_changed(item, zm.rows),
                    }
                )
            submissions_by_return = {}
            for submission in submissions:
                submission.payload_hash_valid = elster_payload_hash_matches(submission)
                submissions_by_return.setdefault(submission.vat_return_id, []).append(
                    submission
                )
            # Kennzahlen der Snapshots für die Anzeige vorab laden.
            saved_views = [
                {
                    "id": item.id,
                    "period_label": item.period_label,
                    "declaration_display_name": vat_return_display_name(
                        item.period_label
                    ),
                    "declaration_type": vat_return_kind_from_label(item.period_label),
                    "date_from": item.date_from,
                    "date_to": item.date_to,
                    "status_label": transmission_label(
                        item.status, all_by_return.get(item.id, [])
                    ),
                    "created_at": item.created_at,
                    "created_by": item.created_by,
                    "kennzahlen": item.kennzahlen,
                    "elster_submissions": submissions_by_return.get(item.id, []),
                }
                for item in saved_returns
            ]
        else:
            saved_views = []
        notice_missing = eric_notice_missing(session, changed_by(), current_app.config)

    return render_template(
        "ustva.html",
        companies=companies,
        selected_company_id=selected_company_id,
        company_name=next(
            (item.name for item in companies if item.id == selected_company_id), None
        ),
        vat_method=vat_method,
        period_label=period_label,
        include_closing_entries=include_closing_entries,
        declaration_display_name=vat_return_display_name(period_label),
        period_error=period_error,
        date_from=date_from,
        date_to=date_to,
        rows=rows,
        vat_warnings=vat_warnings,
        unassigned=unassigned,
        foreign_payments=foreign_payments,
        zm=zm,
        zm_returns=zm_returns,
        # Unveränderte oder schon abgegebene Meldungen lassen sich nicht erneut festhalten.
        zm_savable=not any(
            item["period_label"] == period_label
            and not item["replaced"]
            and (item["filed"] or not item["changed"])
            for item in zm_returns
        ),
        saved_returns=saved_views,
        current_year=date.today().year,
        elster_readiness=elster_readiness(current_app.config, company_certificate),
        elster_notice_missing=notice_missing,
        elster_summary=elster_summary,
        elster_filters=elster_filters,
        elster_filter_error=elster_filter_error,
    )


@main_bp.post("/ustva/festhalten")
def save_vat_return_action():
    company_id = request.form.get("company_id", type=int)
    period_label = request.form.get("period", "").strip()

    if not company_id or not period_label:
        flash("Gesellschaft und Zeitraum sind Pflichtfelder.", "error")
        return redirect(url_for("main.vat_returns_page", company_id=company_id))

    session_factory = get_session_factory()
    with session_factory() as session:
        require_company_access(session, company_id)
        try:
            vat_return = save_vat_return(
                session=session,
                company_id=company_id,
                period_label=period_label,
                changed_by=changed_by(),
                include_closing_entries=_include_closing_entries(request.form),
            )
        except VatReturnError as exc:
            flash(str(exc), "error")
            return redirect(
                url_for("main.vat_returns_page", company_id=company_id, period=period_label)
            )

    display_name = vat_return_display_name(vat_return.period_label)
    flash(f"{display_name} {vat_return.period_label} wurde festgehalten.", "success")
    if vat_return.fx_journal_entry_id is not None:
        flash(
            "Die Differenz der Umsatzsteuer zum Kurs der Rechnung wurde auf dem Steuerkonto "
            "gebucht.",
            "success",
        )
    return redirect(
        url_for("main.vat_returns_page", company_id=company_id, period=vat_return.period_label)
    )


@main_bp.post("/ustva/<int:vat_return_id>/elster-test")
def submit_vat_return_elster_test_action(vat_return_id: int):
    session_factory = get_session_factory()
    with session_factory() as session:
        vat_return = session.get(VatReturn, vat_return_id)
        if vat_return is None:
            flash("UStVA wurde nicht gefunden.", "error")
            return redirect(url_for("main.vat_returns_page"))
        require_company_access(session, vat_return.company_id)
        company_id = vat_return.company_id
        period_label = vat_return.period_label
        try:
            submission = submit_vat_return(
                session=session,
                vat_return_id=vat_return.id,
                environment="test",
                transport="mock",
                changed_by=changed_by(),
            )
        except ElsterError as exc:
            flash(f"ELSTER-Testübermittlung fehlgeschlagen: {exc}", "error")
            return redirect(
                url_for("main.vat_returns_page", company_id=company_id, period=period_label)
            )

    flash_submission_result(submission)
    return redirect(url_for("main.vat_returns_page", company_id=company_id, period=period_label))


def _scoped_vat_return(session, vat_return_id: int) -> VatReturn:
    vat_return = session.get(VatReturn, vat_return_id)
    if vat_return is None:
        abort(404)
    require_company_access(session, vat_return.company_id)
    return vat_return


def _annual_form_inputs(values) -> dict[str, str]:
    """Zusatzangaben der Jahreserklärung aus Prüf- oder Sendeformular (deutsches Zahlenformat)."""
    inputs = {}
    for name in ("advance_payments", "export_sales"):
        raw = (values.get(name) or "").strip()
        if not raw:
            continue
        try:
            inputs[name] = str(parse_form_amount(raw))
        except (ArithmeticError, ValueError):
            # Unverändert weitergeben: Der Dienst nennt das Feld in seiner Meldung.
            inputs[name] = raw
    if rule := (values.get("tax_free_rule") or "").strip():
        inputs["tax_free_rule"] = rule
    return inputs


def _hidden_annual_inputs(annual) -> dict[str, str]:
    """Geprüfte Angaben für die Sendeformulare, Beträge in deutscher Schreibweise."""
    return {
        name: value if name == "tax_free_rule" else format_amount(value)
        for name, value in (annual["inputs"] if annual else {}).items()
    }


@main_bp.get("/ustva/<int:vat_return_id>/elster-senden")
def elster_send_page(vat_return_id: int):
    """Prüft den Snapshot mit ERiC (lokal, ohne Senden) und bietet das Senden an."""
    with get_session_factory()() as session:
        vat_return = _scoped_vat_return(session, vat_return_id)
        if redirection := notices_redirect(session, vat_return.company_id):
            return redirection
        result = preflight_vat_return(
            session=session,
            vat_return_id=vat_return.id,
            environment=instance_environment(),
            transport="eric",
            requested_by=changed_by(),
            config=current_app.config,
            annual_inputs=_annual_form_inputs(request.args),
        )
        annual = result["annual"]
        is_annual = (
            vat_return_kind_from_label(vat_return.period_label) == VAT_RETURN_KIND_ANNUAL
        )
        return render_send_page(
            session,
            "elster_senden_ust.html",
            record=vat_return,
            result=result,
            display_name=vat_return_display_name(vat_return.period_label),
            procedure=vat_return_elster_procedure(vat_return),
            send_url=url_for("main.elster_send_page", vat_return_id=vat_return.id),
            hidden_inputs=_hidden_annual_inputs(annual),
            open_input=(
                "Bitte bestätigen Sie zuerst oben das Vorauszahlungssoll mit „Übernehmen und "
                "prüfen“."
                if annual and not annual["advance_payments_given"]
                else None
            ),
            annual=annual,
            is_annual=is_annual,
            tax_free_codes={
                row["kennziffer"]
                for row in vat_return.kennzahlen
                if row["kennziffer"] in ("43", "48") and Decimal(str(row["amount"])) != 0
            },
        )


@main_bp.post("/ustva/<int:vat_return_id>/elster-senden")
def elster_send_action(vat_return_id: int):
    annual_inputs = _annual_form_inputs(request.form)
    page = redirect(
        url_for(
            "main.elster_send_page",
            vat_return_id=vat_return_id,
            **{name: value.replace(".", ",") for name, value in annual_inputs.items()},
        )
    )
    with get_session_factory()() as session:
        vat_return = _scoped_vat_return(session, vat_return_id)
        return handle_send(
            page,
            company_id=vat_return.company_id,
            submit=lambda environment: submit_vat_return(
                session=session,
                vat_return_id=vat_return.id,
                environment=environment,
                transport="eric",
                changed_by=changed_by(),
                config=current_app.config,
                annual_inputs=annual_inputs,
            ),
        )


@main_bp.post("/ustva/<int:vat_return_id>/elster-preflight")
def preflight_vat_return_elster_action(vat_return_id: int):
    session_factory = get_session_factory()
    with session_factory() as session:
        vat_return = session.get(VatReturn, vat_return_id)
        if vat_return is None:
            flash("UStVA wurde nicht gefunden.", "error")
            return redirect(url_for("main.vat_returns_page"))
        require_company_access(session, vat_return.company_id)
        company_id = vat_return.company_id
        period_label = vat_return.period_label
        result = preflight_vat_return(
            session=session,
            vat_return_id=vat_return.id,
            environment="test",
            transport="mock",
            requested_by=changed_by(),
            config=current_app.config,
        )

    if result["ok"]:
        flash(
            "ELSTER-Preflight ok: "
            f"{result['period_label']}, Hash {str(result['payload_hash'])[:12]}",
            "success",
        )
    else:
        flash(f"ELSTER-Preflight fehlgeschlagen: {', '.join(result['errors'])}", "error")
    return redirect(url_for("main.vat_returns_page", company_id=company_id, period=period_label))


@main_bp.post("/ustva/elster-submissions/<int:submission_id>/retry")
def retry_elster_submission_action(submission_id: int):
    session_factory = get_session_factory()
    with session_factory() as session:
        submission = get_elster_submission(
            session=session, submission_id=submission_id
        )
        if submission is None:
            abort(404)
        require_company_access(session, submission.company_id)
        company_id = submission.company_id
        period_label = submission.period_label
        if submission.status != "failed":
            flash(
                "Nur fehlgeschlagene ELSTER-Übermittlungen können erneut versucht werden.",
                "error",
            )
            return redirect(
                url_for("main.vat_returns_page", company_id=company_id, period=period_label)
            )
        if submission.income_tax_return_id or submission.e_balance_sheet_id:
            flash("Bitte auf der Seite der Meldung erneut prüfen und dort senden.", "error")
            return redirect(url_for("main.year_end_page", company_id=company_id))
        try:
            retry = retry_elster_submission(
                session=session,
                submission_id=submission.id,
                changed_by=changed_by(),
                config=current_app.config,
            )
        except ElsterNoticeRequiredError as exc:
            flash(str(exc), "error")
            return redirect(
                url_for("main.elster_notices_page", company_id=company_id)
            )
        except ElsterError as exc:
            flash(f"ELSTER-Retry fehlgeschlagen: {exc}", "error")
            return redirect(
                url_for("main.vat_returns_page", company_id=company_id, period=period_label)
            )

        flash_submission_result(retry)
    return redirect(url_for("main.vat_returns_page", company_id=company_id, period=period_label))


@main_bp.get("/ustva/elster-submissions/<int:submission_id>/payload.xml")
def download_elster_payload_action(submission_id: int):
    session_factory = get_session_factory()
    with session_factory() as session:
        submission = get_elster_submission(
            session=session, submission_id=submission_id
        )
        if submission is None:
            abort(404)
        require_company_access(session, submission.company_id)
        response = make_response(submission.payload_xml)
        response.headers["Content-Type"] = "application/xml; charset=utf-8"
        response.headers["Content-Disposition"] = (
            f'attachment; filename="{elster_payload_filename(submission)}"'
        )
        return response


@main_bp.post("/ustva/versteuerungsart")
def set_company_vat_method_action():
    company_id = request.form.get("company_id", type=int)
    session_factory = get_session_factory()
    with session_factory() as session:
        company = require_company_access(session, company_id)
        try:
            hints = set_company_vat_method(
                session=session,
                company=company,
                method=request.form.get("method", ""),
                valid_from=date.fromisoformat(request.form.get("valid_from", "")),
                changed_by=changed_by(),
            )
        except ValueError as exc:
            # VatReturnError ist ein ValueError, ebenso ein ungültiges Datum.
            flash(str(exc), "error")
            return redirect(url_for("main.vat_returns_page", company_id=company_id))
    flash("Die Versteuerungsart wurde gespeichert.", "success")
    for hint in hints:
        flash(hint, "warning")
    return redirect(url_for("main.vat_returns_page", company_id=company_id))


@main_bp.get("/ustva/elster-hinweise")
def elster_notices_page():
    """Pflichthinweise zu Datenschutz und Protokolldateien, mit Bestätigung je Benutzer."""
    with get_session_factory()() as session:
        companies, selected_company_id = company_context(session)
        acknowledgement = get_acknowledgement(session, changed_by())
        status = serialize_notice_status(acknowledgement)
        acknowledged_at = acknowledgement.acknowledged_at if acknowledgement else None
    return render_template(
        "elster_hinweise.html",
        companies=companies,
        selected_company_id=selected_company_id,
        status=status,
        acknowledged_at=acknowledged_at,
        notices=[{**item, "blocks": notice_blocks(item["text"])} for item in elster_notices()],
    )


@main_bp.post("/ustva/elster-hinweise")
def acknowledge_elster_notices_action():
    user = current_user()
    if user is None:
        abort(403)
    with get_session_factory()() as session:
        _, company_id = company_context(session)
        try:
            acknowledge_notices(
                session=session,
                user_id=user["id"],
                version=request.form.get("version", ""),
                confirmed=request.form.get("confirmed") == "1",
            )
        except ElsterNoticeError as exc:
            session.rollback()
            flash(str(exc), "error")
            return redirect(url_for("main.elster_notices_page", company_id=company_id))
        session.commit()
    flash("Ihre Kenntnisnahme der ELSTER-Hinweise ist gespeichert.", "success")
    return redirect(url_for("main.vat_returns_page", company_id=company_id))
