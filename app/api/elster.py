"""ELSTER-Übermittlungen über die API."""

from __future__ import annotations

import base64
import binascii
from datetime import date
from functools import partial

from flask import current_app, jsonify, make_response, request

from app.api.blueprint import api_bp
from app.api.downloads import linkable_download
from app.api.helpers import api_can_write, api_scoped_company, forbidden, get_session_factory
from app.auth import current_api_user
from app.services.elster import (
    ElsterError,
    elster_payload_filename,
    elster_payload_hash_matches,
    elster_readiness,
    elster_submission_summary,
    get_elster_submission,
    list_elster_submissions,
    preflight_corporate_tax_return,
    preflight_e_balance_sheet,
    preflight_tax_office_message,
    preflight_trade_tax_return,
    preflight_vat_return,
    preflight_wage_tax_return,
    preflight_zm_return,
    retry_elster_submission,
    submit_corporate_tax_return,
    submit_e_balance_sheet,
    submit_tax_office_message,
    submit_trade_tax_return,
    submit_vat_return,
    submit_wage_tax_return,
    submit_zm_return,
)
from app.services.elster_certificates import (
    MAX_CERTIFICATE_BYTES,
    ElsterCertificateError,
    clear_company_elster_certificate,
    get_company_elster_certificate,
    serialize_company_elster_certificate,
    set_company_elster_certificate,
)
from app.services.elster_notices import (
    ElsterNoticeError,
    acknowledge_notices,
    elster_notices,
    get_acknowledgement,
    serialize_notice_status,
)
from app.services.elster_postbox import (
    confirm_postbox,
    fetch_postbox,
    list_postbox_items,
    mark_postbox_items_seen,
    serialize_postbox_item,
    serialize_postbox_result,
)
from app.services.elster_postbox_auto import (
    auto_fetch_status,
    disable_postbox_auto_fetch,
    enable_postbox_auto_fetch,
)
from app.services.elster_postbox_deadlines import notice_deadlines
from app.services.elster_tax_account import fetch_tax_account, serialize_tax_account
from app.services.vat_returns import VAT_RETURN_KIND_ANNUAL, vat_return_kind_from_label
from domain.models import (
    EBalanceSheet,
    ElsterSubmission,
    IncomeTaxReturn,
    TaxOfficeMessage,
    VatReturn,
    WageTaxReturn,
    ZmReturn,
)


def _api_changed_by() -> str:
    return (current_api_user() or {}).get("username", "api")


def _submission_dict(
    submission: ElsterSubmission, *, include_payload: bool = False
) -> dict[str, object]:
    payload = {
        "id": submission.id,
        "tenant_id": submission.tenant_id,
        "company_id": submission.company_id,
        "vat_return_id": submission.vat_return_id,
        "zm_return_id": submission.zm_return_id,
        "wage_tax_return_id": submission.wage_tax_return_id,
        "income_tax_return_id": submission.income_tax_return_id,
        "e_balance_sheet_id": submission.e_balance_sheet_id,
        "tax_office_message_id": submission.tax_office_message_id,
        "procedure": submission.procedure,
        "environment": submission.environment,
        "status": submission.status,
        "transport": submission.transport,
        "certificate_alias": submission.certificate_alias,
        "annual_inputs": submission.annual_inputs,
        "payload_hash": submission.payload_hash,
        "payload_hash_valid": elster_payload_hash_matches(submission),
        "response_protocol": submission.response_protocol,
        "transfer_ticket": submission.transfer_ticket,
        "created_at": submission.created_at.isoformat(),
        "submitted_at": submission.submitted_at.isoformat()
        if submission.submitted_at is not None
        else None,
        "created_by": submission.created_by,
    }
    if include_payload:
        payload["payload_xml"] = submission.payload_xml
    return payload


def _is_annual_vat_return(vat_return: VatReturn) -> bool:
    return vat_return_kind_from_label(vat_return.period_label) == VAT_RETURN_KIND_ANNUAL


def _parse_submission_payload(
    reference: str,
) -> tuple[int, str, str, str | None] | tuple[None, None, None, None]:
    """ID der Meldung (Feld ``reference``), Umgebung, Transport und Zertifikats-Alias."""
    payload = request.get_json(silent=True) or {}
    try:
        record_id = int(payload.get(reference))
    except (TypeError, ValueError):
        return None, None, None, None

    environment = (payload.get("environment") or "test").strip()
    transport = (payload.get("transport") or "mock").strip()
    certificate_alias = (payload.get("certificate_alias") or "").strip() or None
    return record_id, environment, transport, certificate_alias


def _parse_annual_inputs() -> dict[str, object]:
    """Zusatzangaben der USt-Jahreserklärung; die Prüfung übernimmt der Dienst."""
    payload = request.get_json(silent=True) or {}
    return {
        key: payload.get(key) for key in ("advance_payments", "export_sales", "tax_free_rule")
    }


def _get_scoped_vat_return(session, vat_return_id: int) -> VatReturn | None:
    vat_return = session.get(VatReturn, vat_return_id)
    if vat_return is None or api_scoped_company(session, vat_return.company_id) is None:
        return None
    return vat_return


def _submit_vat_return_elster_response(*, require_annual: bool = False):
    if not api_can_write():
        return forbidden()

    vat_return_id, environment, transport, certificate_alias = _parse_submission_payload(
        "vat_return_id"
    )
    if vat_return_id is None:
        return jsonify({"error": "vat_return_id is required."}), 400

    session_factory = get_session_factory()
    with session_factory() as session:
        vat_return = _get_scoped_vat_return(session, vat_return_id)
        if vat_return is None:
            return jsonify({"error": "VAT return not found."}), 404
        if require_annual and not _is_annual_vat_return(vat_return):
            return jsonify({"error": "USt-Jahreserklärung requires period JJJJ."}), 422
        try:
            submission = submit_vat_return(
                session=session,
                vat_return_id=vat_return.id,
                environment=environment,
                transport=transport,
                certificate_alias=certificate_alias,
                changed_by=_api_changed_by(),
                config=current_app.config,
                annual_inputs=_parse_annual_inputs() if require_annual else None,
            )
        except ElsterError as exc:
            return jsonify({"error": str(exc)}), 422
        return jsonify(_submission_dict(submission)), 201


def _preflight_vat_return_elster_response(*, require_annual: bool = False):
    vat_return_id, environment, transport, certificate_alias = _parse_submission_payload(
        "vat_return_id"
    )
    if vat_return_id is None:
        return jsonify({"error": "vat_return_id is required."}), 400

    session_factory = get_session_factory()
    with session_factory() as session:
        vat_return = _get_scoped_vat_return(session, vat_return_id)
        if vat_return is None:
            return jsonify({"error": "VAT return not found."}), 404
        if require_annual and not _is_annual_vat_return(vat_return):
            return jsonify({"error": "USt-Jahreserklärung requires period JJJJ."}), 422
        result = preflight_vat_return(
            session=session,
            vat_return_id=vat_return.id,
            environment=environment,
            transport=transport,
            certificate_alias=certificate_alias,
            requested_by=_api_changed_by(),
            config=current_app.config,
            annual_inputs=_parse_annual_inputs() if require_annual else None,
        )
        return jsonify(result), 200 if result["ok"] else 422


@api_bp.get("/elster/readiness")
def get_elster_readiness_via_api():
    company_id = request.args.get("company_id", type=int)
    if not company_id:
        return jsonify(elster_readiness(current_app.config)), 200
    session_factory = get_session_factory()
    with session_factory() as session:
        if api_scoped_company(session, company_id) is None:
            return jsonify({"error": "Company not found."}), 404
        certificate = get_company_elster_certificate(session, company_id)
        status = serialize_company_elster_certificate(certificate, company_id=company_id)
        return jsonify(elster_readiness(current_app.config, status)), 200


@api_bp.get("/elster/submissions")
def list_elster_submissions_via_api():
    company_id = request.args.get("company_id", type=int)
    if not company_id:
        return jsonify({"error": "company_id is required."}), 400
    vat_return_id = request.args.get("vat_return_id", type=int)
    zm_return_id = request.args.get("zm_return_id", type=int)
    wage_tax_return_id = request.args.get("wage_tax_return_id", type=int)
    income_tax_return_id = request.args.get("income_tax_return_id", type=int)
    e_balance_sheet_id = request.args.get("e_balance_sheet_id", type=int)
    tax_office_message_id = request.args.get("tax_office_message_id", type=int)
    status = (request.args.get("status") or "").strip() or None
    transport = (request.args.get("transport") or "").strip() or None
    environment = (request.args.get("environment") or "").strip() or None

    session_factory = get_session_factory()
    with session_factory() as session:
        if api_scoped_company(session, company_id) is None:
            return jsonify({"error": "Company not found."}), 404
        try:
            submissions = list_elster_submissions(
                session=session,
                company_id=company_id,
                vat_return_id=vat_return_id,
                zm_return_id=zm_return_id,
                wage_tax_return_id=wage_tax_return_id,
                income_tax_return_id=income_tax_return_id,
                e_balance_sheet_id=e_balance_sheet_id,
                tax_office_message_id=tax_office_message_id,
                status=status,
                transport=transport,
                environment=environment,
            )
        except ElsterError as exc:
            return jsonify({"error": str(exc)}), 400
        return (
            jsonify(
                {
                    "company_id": company_id,
                    "filters": {
                        "vat_return_id": vat_return_id,
                        "zm_return_id": zm_return_id,
                        "wage_tax_return_id": wage_tax_return_id,
                        "income_tax_return_id": income_tax_return_id,
                        "e_balance_sheet_id": e_balance_sheet_id,
                        "tax_office_message_id": tax_office_message_id,
                        "status": status,
                        "transport": transport,
                        "environment": environment,
                    },
                    "submissions": [_submission_dict(item) for item in submissions],
                }
            ),
            200,
        )


@api_bp.get("/elster/submissions/summary")
def get_elster_submission_summary_via_api():
    company_id = request.args.get("company_id", type=int)
    if not company_id:
        return jsonify({"error": "company_id is required."}), 400

    session_factory = get_session_factory()
    with session_factory() as session:
        if api_scoped_company(session, company_id) is None:
            return jsonify({"error": "Company not found."}), 404
        return jsonify(elster_submission_summary(session=session, company_id=company_id)), 200


@api_bp.get("/elster/submissions/<int:submission_id>")
def get_elster_submission_via_api(submission_id: int):
    session_factory = get_session_factory()
    with session_factory() as session:
        submission = get_elster_submission(
            session=session, submission_id=submission_id
        )
        if (
            submission is None
            or api_scoped_company(session, submission.company_id) is None
        ):
            return jsonify({"error": "ELSTER submission not found."}), 404
        return jsonify(_submission_dict(submission, include_payload=True)), 200


@api_bp.get("/elster/submissions/<int:submission_id>/payload.xml")
@linkable_download
def download_elster_payload_via_api(submission_id: int):
    session_factory = get_session_factory()
    with session_factory() as session:
        submission = get_elster_submission(
            session=session, submission_id=submission_id
        )
        if (
            submission is None
            or api_scoped_company(session, submission.company_id) is None
        ):
            return jsonify({"error": "ELSTER submission not found."}), 404
        response = make_response(submission.payload_xml)
        response.headers["Content-Type"] = "application/xml; charset=utf-8"
        response.headers["Content-Disposition"] = (
            f'attachment; filename="{elster_payload_filename(submission)}"'
        )
        return response


@api_bp.post("/elster/submissions/<int:submission_id>/retry")
def retry_elster_submission_via_api(submission_id: int):
    if not api_can_write():
        return forbidden()

    session_factory = get_session_factory()
    with session_factory() as session:
        submission = get_elster_submission(
            session=session, submission_id=submission_id
        )
        if (
            submission is None
            or api_scoped_company(session, submission.company_id) is None
        ):
            return jsonify({"error": "ELSTER submission not found."}), 404
        if (
            submission.income_tax_return_id or submission.e_balance_sheet_id
        ) and _unconfirmed_filing(submission.environment):
            return jsonify({"error": CONFIRMATION_REQUIRED}), 422
        try:
            retry = retry_elster_submission(
                session=session,
                submission_id=submission.id,
                changed_by=_api_changed_by(),
                config=current_app.config,
            )
        except ElsterError as exc:
            return jsonify({"error": str(exc)}), 422
        return jsonify(_submission_dict(retry)), 201


@api_bp.post("/elster/ustva/submit")
def submit_vat_return_elster_via_api():
    return _submit_vat_return_elster_response()


@api_bp.post("/elster/ustva/preflight")
def preflight_vat_return_elster_via_api():
    return _preflight_vat_return_elster_response()


@api_bp.post("/elster/ust-jahreserklaerung/submit")
def submit_vat_annual_return_elster_via_api():
    return _submit_vat_return_elster_response(require_annual=True)


@api_bp.post("/elster/ust-jahreserklaerung/preflight")
def preflight_vat_annual_return_elster_via_api():
    return _preflight_vat_return_elster_response(require_annual=True)


CONFIRMATION_REQUIRED = (
    "Verbindlich senden geht nur mit confirmed=true, also nachdem der Benutzer die geprüften Werte "
    "ausdrücklich bestätigt hat."
)


def _unconfirmed_filing(environment: str | None) -> bool:
    """Ob eine verbindliche Abgabe ohne Bestätigung verlangt wird."""
    if str(environment or "").strip().lower() != "production":
        return False
    return (request.get_json(silent=True) or {}).get("confirmed") is not True


def _return_elster_response(model, reference: str, name: str, *, check=None, submit=None):
    """Prüft oder (mit ``submit``) übermittelt eine festgehaltene Meldung außer der USt."""
    if submit is not None and not api_can_write():
        return forbidden()
    record_id, environment, transport, certificate_alias = _parse_submission_payload(reference)
    if record_id is None:
        return jsonify({"error": f"{reference} is required."}), 400
    with get_session_factory()() as session:
        record = session.get(model, record_id)
        if record is None or api_scoped_company(session, record.company_id) is None:
            return jsonify({"error": f"{name} not found."}), 404
        if (
            submit is not None
            and model in (IncomeTaxReturn, EBalanceSheet)
            and _unconfirmed_filing(environment)
        ):
            return jsonify({"error": CONFIRMATION_REQUIRED}), 422
        arguments = {
            "session": session,
            reference: record.id,
            "environment": environment,
            "transport": transport,
            "certificate_alias": certificate_alias,
            "config": current_app.config,
        }
        try:
            if submit is None:
                result = check(requested_by=_api_changed_by(), **arguments)
                return jsonify(result), 200 if result["ok"] else 422
            submission = submit(changed_by=_api_changed_by(), **arguments)
        except ElsterError as exc:
            return jsonify({"error": str(exc)}), 422
        return jsonify(_submission_dict(submission)), 201


@api_bp.post("/elster/zm/submit")
def submit_zm_return_elster_via_api():
    return _return_elster_response(ZmReturn, "zm_return_id", "ZM return", submit=submit_zm_return)


@api_bp.post("/elster/zm/preflight")
def preflight_zm_return_elster_via_api():
    return _return_elster_response(
        ZmReturn, "zm_return_id", "ZM return", check=preflight_zm_return
    )


@api_bp.post("/elster/lsta/submit")
def submit_wage_tax_return_elster_via_api():
    return _return_elster_response(
        WageTaxReturn, "wage_tax_return_id", "Wage tax return", submit=submit_wage_tax_return
    )


@api_bp.post("/elster/lsta/preflight")
def preflight_wage_tax_return_elster_via_api():
    return _return_elster_response(
        WageTaxReturn, "wage_tax_return_id", "Wage tax return", check=preflight_wage_tax_return
    )


@api_bp.post("/elster/gewst/submit")
def submit_trade_tax_return_elster_via_api():
    return _return_elster_response(
        IncomeTaxReturn,
        "income_tax_return_id",
        "Income tax return",
        submit=submit_trade_tax_return,
    )


@api_bp.post("/elster/gewst/preflight")
def preflight_trade_tax_return_elster_via_api():
    return _return_elster_response(
        IncomeTaxReturn,
        "income_tax_return_id",
        "Income tax return",
        check=preflight_trade_tax_return,
    )


@api_bp.post("/elster/kst/submit")
def submit_corporate_tax_return_elster_via_api():
    return _return_elster_response(
        IncomeTaxReturn,
        "income_tax_return_id",
        "Income tax return",
        submit=submit_corporate_tax_return,
    )


@api_bp.post("/elster/kst/preflight")
def preflight_corporate_tax_return_elster_via_api():
    return _return_elster_response(
        IncomeTaxReturn,
        "income_tax_return_id",
        "Income tax return",
        check=preflight_corporate_tax_return,
    )


@api_bp.post("/elster/ebilanz/submit")
def submit_e_balance_sheet_elster_via_api():
    return _return_elster_response(
        EBalanceSheet, "e_balance_sheet_id", "E-balance sheet", submit=submit_e_balance_sheet
    )


@api_bp.post("/elster/ebilanz/preflight")
def preflight_e_balance_sheet_elster_via_api():
    return _return_elster_response(
        EBalanceSheet, "e_balance_sheet_id", "E-balance sheet", check=preflight_e_balance_sheet
    )


@api_bp.post("/elster/nachrichten/submit")
def submit_tax_office_message_elster_via_api():
    payload = request.get_json(silent=True)
    payload = payload if isinstance(payload, dict) else {}
    return _return_elster_response(
        TaxOfficeMessage,
        "tax_office_message_id",
        "Tax office message",
        # Verbindlich nur mit der Bestätigung zu genau dem Datensatz aus der Vorschau.
        submit=partial(
            submit_tax_office_message,
            confirmed=payload.get("confirmed") is True,
            payload_hash=payload.get("payload_hash"),
        ),
    )


@api_bp.post("/elster/nachrichten/preflight")
def preflight_tax_office_message_elster_via_api():
    return _return_elster_response(
        TaxOfficeMessage,
        "tax_office_message_id",
        "Tax office message",
        check=preflight_tax_office_message,
    )


# --- Pflichthinweise zu Datenschutz und Protokolldateien --------------------------


@api_bp.get("/elster/notices")
def get_elster_notices_via_api():
    with get_session_factory()() as session:
        username = (current_api_user() or {}).get("username")
        status = serialize_notice_status(get_acknowledgement(session, username))
    return jsonify({**status, "username": username, "notices": list(elster_notices())}), 200


@api_bp.post("/elster/notices/acknowledge")
def acknowledge_elster_notices_via_api():
    if not api_can_write():
        return forbidden()
    user = current_api_user()
    if user is None:
        return jsonify({"error": "Die Bestätigung braucht einen persönlichen Zugang."}), 422
    payload = request.get_json(silent=True) or {}
    with get_session_factory()() as session:
        try:
            acknowledgement = acknowledge_notices(
                session=session,
                user_id=user["id"],
                version=str(payload.get("version") or ""),
                confirmed=payload.get("confirmed") is True,
            )
        except ElsterNoticeError as exc:
            session.rollback()
            return jsonify({"error": str(exc)}), 422
        session.commit()
        status = serialize_notice_status(acknowledgement)
    return jsonify({**status, "username": user["username"]}), 200


# --- Zertifikat und PIN je Gesellschaft -------------------------------------------


def _certificate_upload_from_request() -> (
    tuple[bytes | None, str, str | None, str | None, str | None]
):
    """Datei, PIN, Anzeigename, Dateiname aus multipart (``file``) oder JSON; plus Fehler."""
    if request.files.get("file") is not None:
        upload = request.files["file"]
        content = upload.read(MAX_CERTIFICATE_BYTES + 1)
        form = request.form
        return content, form.get("pin") or "", form.get("alias"), upload.filename, None
    payload = request.get_json(silent=True) or {}
    encoded = str(payload.get("content_base64") or "").strip()
    if not encoded:
        return None, "", None, None, "Provide file (multipart) or content_base64."
    try:
        content = base64.b64decode(encoded, validate=True)
    except (binascii.Error, ValueError):
        return None, "", None, None, "content_base64 must be valid base64."
    return (
        content,
        str(payload.get("pin") or ""),
        payload.get("alias"),
        payload.get("file_name"),
        None,
    )


@api_bp.get("/companies/<int:company_id>/elster-certificate")
def get_company_elster_certificate_via_api(company_id: int):
    session_factory = get_session_factory()
    with session_factory() as session:
        if api_scoped_company(session, company_id) is None:
            return jsonify({"error": "Company not found."}), 404
        certificate = get_company_elster_certificate(session, company_id)
        return jsonify(serialize_company_elster_certificate(certificate, company_id=company_id))


@api_bp.post("/companies/<int:company_id>/elster-certificate")
def set_company_elster_certificate_via_api(company_id: int):
    if not api_can_write():
        return forbidden()
    content, pin, alias, file_name, error = _certificate_upload_from_request()
    if error:
        return jsonify({"error": error}), 400
    session_factory = get_session_factory()
    with session_factory() as session:
        company = api_scoped_company(session, company_id)
        if company is None:
            return jsonify({"error": "Company not found."}), 404
        try:
            certificate = set_company_elster_certificate(
                session=session,
                company=company,
                content=content or b"",
                pin=pin,
                alias=alias if isinstance(alias, str) else None,
                file_name=file_name if isinstance(file_name, str) else None,
                changed_by=_api_changed_by(),
                secret_key=current_app.config.get("SECRET_KEY"),
            )
        except ElsterCertificateError as exc:
            session.rollback()
            return jsonify({"error": str(exc)}), 422
        session.commit()
        return jsonify(serialize_company_elster_certificate(certificate)), 200


@api_bp.post("/companies/<int:company_id>/elster-certificate/delete")
def clear_company_elster_certificate_via_api(company_id: int):
    if not api_can_write():
        return forbidden()
    session_factory = get_session_factory()
    with session_factory() as session:
        company = api_scoped_company(session, company_id)
        if company is None:
            return jsonify({"error": "Company not found."}), 404
        deleted = clear_company_elster_certificate(
            session=session, company=company, changed_by=_api_changed_by()
        )
        session.commit()
        return jsonify({"company_id": company_id, "configured": False, "deleted": deleted})


@api_bp.get("/companies/<int:company_id>/elster-postbox")
def list_elster_postbox_via_api(company_id: int):
    with get_session_factory()() as session:
        if api_scoped_company(session, company_id) is None:
            return jsonify({"error": "Company not found."}), 404
        items = list_postbox_items(session, company_id=company_id)
        deadlines = {
            entry.item_id: entry.as_dict()
            for entry in notice_deadlines(session, company_id, items=items)
        }
        return jsonify(
            {
                "company_id": company_id,
                "items": [serialize_postbox_item(item, deadlines.get(item.id)) for item in items],
                "unseen": sum(item.seen_at is None for item in items),
                "auto_fetch": auto_fetch_status(session, company_id, current_app.config),
            }
        )


@api_bp.get("/companies/<int:company_id>/elster-postbox/auto-fetch")
def get_elster_postbox_auto_fetch_via_api(company_id: int):
    with get_session_factory()() as session:
        if api_scoped_company(session, company_id) is None:
            return jsonify({"error": "Company not found."}), 404
        return jsonify(auto_fetch_status(session, company_id, current_app.config))


@api_bp.post("/companies/<int:company_id>/elster-postbox/auto-fetch")
def set_elster_postbox_auto_fetch_via_api(company_id: int):
    """Täglichen automatischen Abruf ein- oder ausschalten (``enabled``)."""
    if not api_can_write():
        return forbidden()
    enabled = (request.get_json(silent=True) or {}).get("enabled")
    if not isinstance(enabled, bool):
        return jsonify({"error": "enabled must be a boolean."}), 400
    with get_session_factory()() as session:
        if api_scoped_company(session, company_id) is None:
            return jsonify({"error": "Company not found."}), 404
        try:
            if enabled:
                enable_postbox_auto_fetch(
                    session=session,
                    company_id=company_id,
                    user_id=(current_api_user() or {}).get("id"),
                    changed_by=_api_changed_by(),
                    config=current_app.config,
                )
            else:
                disable_postbox_auto_fetch(
                    session=session, company_id=company_id, changed_by=_api_changed_by()
                )
        except ElsterError as exc:
            return jsonify({"error": str(exc)}), 422
        return jsonify(auto_fetch_status(session, company_id, current_app.config))


@api_bp.post("/companies/<int:company_id>/elster-postbox/seen")
def mark_elster_postbox_seen_via_api(company_id: int):
    """Dokumente als gelesen markieren (``item_ids``; ohne Angabe alle neuen)."""
    if not api_can_write():
        return forbidden()
    item_ids = (request.get_json(silent=True) or {}).get("item_ids")
    if item_ids is not None and (
        not isinstance(item_ids, list)
        or not item_ids
        or not all(type(item) is int for item in item_ids)
    ):
        return jsonify({"error": "item_ids must be a non-empty list of integers."}), 400
    with get_session_factory()() as session:
        if api_scoped_company(session, company_id) is None:
            return jsonify({"error": "Company not found."}), 404
        marked = mark_postbox_items_seen(
            session=session,
            company_id=company_id,
            changed_by=_api_changed_by(),
            item_ids=item_ids,
        )
        return jsonify({"company_id": company_id, "marked": marked})


@api_bp.post("/companies/<int:company_id>/elster-postbox/fetch")
def fetch_elster_postbox_via_api(company_id: int):
    if not api_can_write():
        return forbidden()
    payload = request.get_json(silent=True) or {}
    include_fetched = payload.get("include_fetched", False)
    take_over_ids = payload.get("take_over_ids")
    if not isinstance(include_fetched, bool):
        return jsonify({"error": "include_fetched must be a boolean."}), 400
    if take_over_ids is not None and (
        not isinstance(take_over_ids, list)
        or not take_over_ids
        or not all(type(item) is int for item in take_over_ids)
    ):
        # Eine leere Auswahl darf nicht den ganzen Abruf auslösen.
        return jsonify({"error": "take_over_ids must be a non-empty list of integers."}), 400
    with get_session_factory()() as session:
        if api_scoped_company(session, company_id) is None:
            return jsonify({"error": "Company not found."}), 404
        try:
            result = fetch_postbox(
                session=session,
                company_id=company_id,
                changed_by=_api_changed_by(),
                config=current_app.config,
                include_fetched=include_fetched,
                take_over_ids=take_over_ids or (),
            )
        except ElsterError as exc:
            return jsonify({"error": str(exc)}), 422
        return jsonify(serialize_postbox_result(result))


@api_bp.post("/companies/<int:company_id>/elster-postbox/confirm")
def confirm_elster_postbox_via_api(company_id: int):
    if not api_can_write():
        return forbidden()
    with get_session_factory()() as session:
        if api_scoped_company(session, company_id) is None:
            return jsonify({"error": "Company not found."}), 404
        try:
            result = confirm_postbox(
                session=session,
                company_id=company_id,
                changed_by=_api_changed_by(),
                config=current_app.config,
            )
        except ElsterError as exc:
            return jsonify({"error": str(exc)}), 422
        return jsonify(serialize_postbox_result(result))


def _tax_account_response(session, company):
    return jsonify(
        serialize_tax_account(
            session,
            company=company,
            environment=str(elster_readiness(current_app.config)["environment"]),
            today=date.today(),
        )
    )


@api_bp.get("/companies/<int:company_id>/elster-tax-account")
def get_elster_tax_account_via_api(company_id: int):
    with get_session_factory()() as session:
        company = api_scoped_company(session, company_id)
        if company is None:
            return jsonify({"error": "Company not found."}), 404
        return _tax_account_response(session, company)


@api_bp.post("/companies/<int:company_id>/elster-tax-account/fetch")
def fetch_elster_tax_account_via_api(company_id: int):
    if not api_can_write():
        return forbidden()
    payload = request.get_json(silent=True) or {}
    year_from = payload.get("year_from")
    if year_from is not None and type(year_from) is not int:
        return jsonify({"error": "year_from must be an integer."}), 400
    with get_session_factory()() as session:
        company = api_scoped_company(session, company_id)
        if company is None:
            return jsonify({"error": "Company not found."}), 404
        try:
            fetch_tax_account(
                session=session,
                company_id=company_id,
                changed_by=_api_changed_by(),
                config=current_app.config,
                year_from=year_from,
            )
        except ElsterError as exc:
            return jsonify({"error": str(exc)}), 422
        return _tax_account_response(session, company)
