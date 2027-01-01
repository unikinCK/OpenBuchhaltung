"""Lohnsteuerbescheinigung als PDF über die API."""

from __future__ import annotations

import base64
from io import BytesIO

from flask import current_app, jsonify, send_file

from app.api.blueprint import api_bp
from app.api.downloads import download_link_payload, linkable_download
from app.api.helpers import api_scoped_company, bool_arg, get_session_factory, validation_error
from app.services.download_links import DOWNLOAD_LINK_ARG
from app.services.payroll import PayrollError
from app.services.payroll_pdf import PDF_MIME_TYPE
from app.services.wage_tax_certificate import (
    WageTaxCertificateNotFoundError,
    build_wage_tax_certificate_pdf,
    load_wage_tax_certificate,
)
from domain.models import PayrollEmployee

_PATH = "/payroll/employees/<int:employee_id>/wage-tax-certificates/<period>"


def _certificate_file(session, employee_id: int, period: str):
    """Bescheinigung und PDF; sonst ``(None, None, Fehlerantwort)``."""
    employee = session.get(PayrollEmployee, employee_id)
    if employee is None or api_scoped_company(session, employee.company_id) is None:
        return None, None, (jsonify({"error": "Employee not found."}), 404)
    try:
        certificate = load_wage_tax_certificate(
            session=session, employee=employee, period=period, config=current_app.config
        )
    except WageTaxCertificateNotFoundError as exc:
        return None, None, (jsonify({"error": str(exc)}), 404)
    except PayrollError as exc:
        return None, None, validation_error(str(exc))
    return certificate, build_wage_tax_certificate_pdf(certificate), None


@api_bp.get(_PATH)
@linkable_download
def download_wage_tax_certificate_via_api(employee_id: int, period: str):
    with get_session_factory()() as session:
        certificate, pdf_bytes, error = _certificate_file(session, employee_id, period)
        if error is not None:
            return error
        return send_file(
            BytesIO(pdf_bytes),
            mimetype=PDF_MIME_TYPE,
            as_attachment=True,
            download_name=certificate.file_name,
        )


@api_bp.get(f"{_PATH}/content")
def get_wage_tax_certificate_content_via_api(employee_id: int, period: str):
    """PDF als Base64 plus Download-Link; ``download_link=1`` nur den Link."""
    with get_session_factory()() as session:
        certificate, pdf_bytes, error = _certificate_file(session, employee_id, period)
        if error is not None:
            return error
        payload = {
            "employee_id": employee_id,
            "period": period,
            "months": [line.payroll_run.period_label for line in certificate.lines],
            "is_draft": certificate.is_draft,
            "transmitted": False,
            "file_name": certificate.file_name,
            "mime_type": PDF_MIME_TYPE,
            "file_size_bytes": len(pdf_bytes),
            "notices": certificate.notices,
            **download_link_payload(
                f"/payroll/employees/{employee_id}/wage-tax-certificates/{period}"
            ),
        }
        if not bool_arg(DOWNLOAD_LINK_ARG):
            payload["content_base64"] = base64.b64encode(pdf_bytes).decode("ascii")
        return jsonify(payload)
