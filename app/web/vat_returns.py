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

from app.auth import WRITE_ROLES, current_user
from app.services.elster import (
    ALREADY_FILED_MESSAGE,
    ElsterError,
    ElsterNoticeRequiredError,
    elster_payload_filename,
    elster_payload_hash_matches,
    elster_readiness,
    elster_submission_summary,
    filed_submission,
    get_elster_submission,
    list_elster_submissions,
    preflight_vat_return,
    retry_elster_submission,
    submit_vat_return,
)
from app.services.elster_certificates import (
    get_company_elster_certificate,
    serialize_company_elster_certificate,
)
from app.services.elster_notices import (
    NOTICE_REQUIRED_MESSAGE,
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
from app.services.zm import compute_zm
from app.web.blueprint import main_bp
from app.web.helpers import (
    changed_by,
    company_context,
    get_session_factory,
    parse_form_amount,
    require_company_access,
)
from domain.models import VatReturn

# Meldungen des ELSTER-Dienstes, die ein Benutzer der Oberfläche verstehen muss.
ELSTER_ERROR_TEXTS = {
    "Production ELSTER is not ready.": (
        "Für echte Meldungen fehlt noch etwas, siehe Umsatzsteuer → ELSTER-Konfiguration."
    ),
    "Production submissions require ELSTER_ENVIRONMENT=production.": (
        "Diese Instanz läuft im Testmodus und gibt keine echten Meldungen ab."
    ),
    "ERiC library is not configured.": "ERiC ist auf dieser Instanz nicht eingerichtet.",
    "ERiC command is not configured.": "ERiC ist auf dieser Instanz nicht eingerichtet.",
    "ELSTER certificate is not configured.": "Es ist kein ELSTER-Zertifikat hinterlegt.",
    "The company's ELSTER certificate has expired.": (
        "Das ELSTER-Zertifikat der Gesellschaft ist abgelaufen."
    ),
    "ERiC command timed out.": (
        "ERiC hat nicht rechtzeitig geantwortet. Ob die Meldung angekommen ist, ist offen: "
        "Bitte vor einem neuen Versuch in Mein ELSTER nachsehen."
    ),
}
# Flash-Meldungen liegen im Session-Cookie; das vollständige Protokoll steht auf der Seite.
MAX_FLASH_LENGTH = 400


def _elster_error_text(message: str) -> str:
    text = ELSTER_ERROR_TEXTS.get(message, message)
    return text if len(text) <= MAX_FLASH_LENGTH else text[:MAX_FLASH_LENGTH] + " …"


def _flash_submission_result(submission) -> None:
    """Ergebnis eines Versuchs; ELSTER kann ablehnen, ohne dass ein Fehler geworfen wird."""
    if submission.status != "transmitted":
        flash(
            "ELSTER hat die Meldung nicht angenommen: "
            f"{_elster_error_text(submission.response_protocol or '')}",
            "error",
        )
    elif submission.transport != "eric":
        flash(f"ELSTER-Testübermittlung protokolliert: {submission.transfer_ticket}", "success")
    elif submission.environment == "production":
        flash(
            f"Das Finanzamt hat die Meldung erhalten. Transferticket: {submission.transfer_ticket}",
            "success",
        )
    else:
        flash(
            "ELSTER hat die Testmeldung angenommen. Beim Finanzamt gilt sie nicht als abgegeben. "
            f"Transferticket: {submission.transfer_ticket}",
            "success",
        )


def _transmission_label(status: str, submissions) -> str:
    """Was mit dem Snapshot passiert ist; Tests zählen nicht als Abgabe."""
    accepted = [item for item in submissions if item.status == "transmitted"]
    if any(item.environment == "production" for item in accepted):
        return "übermittelt"
    if accepted:
        return "nur getestet"
    return "übermittelt" if status == "uebermittelt" else "erstellt"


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
            for submission in list_elster_submissions(
                session=session, company_id=selected_company_id
            ):
                all_by_return.setdefault(submission.vat_return_id, []).append(submission)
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
                    "status_label": _transmission_label(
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

    _flash_submission_result(submission)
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


@main_bp.get("/ustva/<int:vat_return_id>/elster-senden")
def elster_send_page(vat_return_id: int):
    """Prüft den Snapshot mit ERiC (lokal, ohne Senden) und bietet das Senden an."""
    with get_session_factory()() as session:
        vat_return = _scoped_vat_return(session, vat_return_id)
        if eric_notice_missing(session, changed_by(), current_app.config):
            flash(NOTICE_REQUIRED_MESSAGE, "warning")
            return redirect(
                url_for("main.elster_notices_page", company_id=vat_return.company_id)
            )
        environment = elster_readiness(current_app.config)["environment"]
        result = preflight_vat_return(
            session=session,
            vat_return_id=vat_return.id,
            environment=environment,
            transport="eric",
            requested_by=changed_by(),
            config=current_app.config,
            annual_inputs=_annual_form_inputs(request.args),
        )
        readiness = result["readiness"]
        validation = result["eric_validation"] or {}
        findings = validation.get("findings") or []
        already_sent = filed_submission(session, vat_return)
        # Fehlendes Zertifikat und frühere Abgabe haben auf der Seite einen eigenen Platz.
        own_place = {"ERiC transport is not configured.", ALREADY_FILED_MESSAGE}
        problems = [
            ELSTER_ERROR_TEXTS.get(error, error)
            for error in result["errors"]
            if error not in own_place
            and not (findings and error.startswith("ERiC-Prüfung fehlgeschlagen"))
        ] + findings
        if not readiness["eric_validation_available"]:
            problems.append(ELSTER_ERROR_TEXTS["ERiC library is not configured."])
        user = current_user()
        return render_template(
            "elster_senden.html",
            vat_return=vat_return,
            company=vat_return.company,
            display_name=vat_return_display_name(vat_return.period_label),
            environment=environment,
            production=environment == "production",
            validated=validation.get("status") == "validated",
            problems=problems,
            certificate_missing=not readiness["certificate_exists"],
            certificate_name=readiness["certificate_alias"] or "Zertifikat der Instanz",
            can_send=result["ok"] and validation.get("status") == "validated",
            # Der Testversand braucht nur einen gültigen Datensatz und ein Zertifikat, nicht das
            # Ende des Jahres. Nach der Abgabe hätte er keinen Zweck mehr.
            can_test=environment == "production"
            and validation.get("status") == "validated"
            and readiness["eric_transport_available"]
            and already_sent is None,
            can_write=user is None or user["role"] in WRITE_ROLES,
            already_sent=already_sent,
            annual=result.get("annual"),
            is_annual=vat_return_kind_from_label(vat_return.period_label)
            == VAT_RETURN_KIND_ANNUAL,
            tax_free_codes={
                row["kennziffer"]
                for row in vat_return.kennzahlen
                if row["kennziffer"] in ("43", "48") and Decimal(str(row["amount"])) != 0
            },
            submissions=[
                item
                for item in list_elster_submissions(
                    session=session,
                    company_id=vat_return.company_id,
                    vat_return_id=vat_return.id,
                )
                if item.transport == "eric"
            ],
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
        environment = elster_readiness(current_app.config)["environment"]
        if request.form.get("confirmed") != "1":
            flash("Bitte bestätigen Sie das Senden.", "error")
            return page
        if request.form.get("environment") == "test":
            # Mit Testmerker geht es auch im Echtbetrieb; eine Abgabe wird daraus nie.
            environment = "test"
        if request.form.get("environment") != environment:
            # Bestätigt wurde Test oder Echtbetrieb; dazwischen darf nichts wechseln.
            flash("Die ELSTER-Umgebung hat sich geändert. Bitte erneut bestätigen.", "error")
            return page
        try:
            submission = submit_vat_return(
                session=session,
                vat_return_id=vat_return.id,
                environment=environment,
                transport="eric",
                changed_by=changed_by(),
                config=current_app.config,
                annual_inputs=annual_inputs,
            )
        except ElsterNoticeRequiredError as exc:
            flash(str(exc), "warning")
            return redirect(
                url_for("main.elster_notices_page", company_id=vat_return.company_id)
            )
        except ElsterError as exc:
            # Protokollierte Versuche tragen den eigentlichen Fehler als Ursache.
            flash(f"Nicht übermittelt: {_elster_error_text(str(exc.__cause__ or exc))}", "error")
            return page
        _flash_submission_result(submission)
    return page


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
        period_label = submission.vat_return.period_label
        if submission.status != "failed":
            flash(
                "Nur fehlgeschlagene ELSTER-Übermittlungen können erneut versucht werden.",
                "error",
            )
            return redirect(
                url_for("main.vat_returns_page", company_id=company_id, period=period_label)
            )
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

        _flash_submission_result(retry)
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
