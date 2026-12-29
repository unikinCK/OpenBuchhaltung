"""ELSTER-Grundlage: Payloads, Transportkante und Übermittlungsprotokolle.

Der Mock-Transport ist deterministisch und nur für die Testumgebung. Der ERiC-Transport übergibt
den amtlichen ElsterXML-Datensatz (``app.services.elster_xml``) an einen eigenen Prozess – den
integrierten Runner ``app.services.eric_runner`` oder einen Befehl aus ``ELSTER_ERIC_COMMAND`` –,
damit die ERiC-Bibliothek außerhalb der Webprozesse läuft (ADR-011).
"""

from __future__ import annotations

import hashlib
import json
import os
import subprocess
import sys
import tempfile
from dataclasses import dataclass, replace
from datetime import date, datetime, timezone
from decimal import Decimal
from pathlib import Path
from typing import Callable, Mapping, Protocol, TypeVar
from xml.etree import ElementTree as ET

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.services.audit_log import log_audit_event
from app.services.corporate_tax import (
    corporate_tax_filing_problem,
    corporate_tax_inputs_json,
    corporate_tax_ledger_problem,
)
from app.services.ebilanz import e_balance_filing_problem, e_balance_ledger_problem
from app.services.elster_annual_xml import (
    AnnualInputs,
    annual_datenart_version,
    annual_figures,
    annual_year,
    build_annual_elster_xml,
)
from app.services.elster_certificates import (
    CertificateMaterial,
    ElsterCertificateError,
    company_certificate_material,
    get_company_elster_certificate,
    serialize_company_elster_certificate,
)
from app.services.elster_ebilanz_xml import build_ebilanz_elster_xml, ebilanz_datenart_version
from app.services.elster_gewst_xml import build_gewst_elster_xml, gewst_datenart_version
from app.services.elster_kst_xml import build_kst_elster_xml, kst_datenart_version
from app.services.elster_lsta_xml import build_lsta_elster_xml, lsta_datenart_version
from app.services.elster_nachricht_xml import (
    MESSAGE_KINDS,
    archived_message_xml,
    build_message_elster_xml,
)
from app.services.elster_notices import NOTICE_REQUIRED_MESSAGE, eric_notice_missing
from app.services.elster_xml import (
    ElsterXmlError,
    ElsterXmlOptions,
    build_ustva_elster_xml,
    ustva_datenart_version,
    ustva_period,
)
from app.services.elster_zm_xml import ZM_DATENART_VERSION, build_zm_elster_xml
from app.services.income_taxes import (
    DECLARATION_TYPE_DECLARATION,
    TAX_TYPE_CORPORATE_INCOME,
    TAX_TYPE_TRADE_TAX,
)
from app.services.push import notify_elster_submission
from app.services.tax_office_messages import (
    ENTITY_TYPE as MESSAGE_ENTITY_TYPE,
)
from app.services.tax_office_messages import (
    TaxOfficeMessageError,
    load_message_files,
    message_notices,
    message_problems,
)
from app.services.trade_tax import (
    trade_tax_filing_problem,
    trade_tax_inputs_json,
    trade_tax_ledger_problem,
)
from app.services.vat_returns import (
    VAT_RETURN_KIND_ANNUAL,
    vat_return_display_name,
    vat_return_kind_from_label,
)
from app.services.wage_tax_returns import wage_tax_filing_problem
from app.services.zm import zm_filing_problem
from app.version import get_version
from domain.models import (
    EBalanceSheet,
    ElsterSubmission,
    IncomeTaxReturn,
    TaxOfficeMessage,
    VatReturn,
    WageTaxReturn,
    ZmReturn,
)

ELSTER_ENVIRONMENTS = {"test", "production"}
ELSTER_PAYLOAD_ROOT = "OpenBuchhaltungElster"
ELSTER_PAYLOAD_VERSION = "1"
ELSTER_PROCEDURE_USTVA = "ustva"
ELSTER_PROCEDURE_VAT_ANNUAL = "ust_jahreserklaerung"
ELSTER_PROCEDURE_ZM = "zm"
ELSTER_PROCEDURE_LSTA = "lsta"
ELSTER_PROCEDURE_GEWST = "gewst"
ELSTER_PROCEDURE_KST = "kst"
ELSTER_PROCEDURE_EBILANZ = "ebilanz"
ZM_DISPLAY_NAME = "Zusammenfassende Meldung"
LSTA_DISPLAY_NAME = "Lohnsteuer-Anmeldung"
GEWST_DISPLAY_NAME = "Gewerbesteuererklärung"
KST_DISPLAY_NAME = "Körperschaftsteuererklärung"
EBILANZ_DISPLAY_NAME = "E-Bilanz"
ELSTER_STATUSES = {"created", "transmitted", "failed"}
ELSTER_TRANSPORTS = {"mock", "eric"}
PROJECT_ROOT = Path(__file__).resolve().parents[2]
BUILTIN_ERIC_RUNNER = "app.services.eric_runner"
ALREADY_FILED = "Diese Meldung ist bereits übermittelt."
CORRECTION_NOTE = "Eine Berichtigung geben Sie in Mein ELSTER ab."
LSTA_CORRECTION_NOTE = (
    "Eine Änderung halten Sie unter „Lohn“ als Berichtigung (Kz 10) fest und senden sie."
)
EBILANZ_CORRECTION_NOTE = (
    "Eine berichtigte E-Bilanz übermitteln Sie mit einem anderen Programm oder über Ihre "
    "Steuerberatung."
)
MESSAGE_CORRECTION_NOTE = (
    "Sie lässt sich nicht zurückholen. Bei Bedarf schreiben Sie dem Finanzamt erneut."
)
MESSAGE_CONFIRMATION_REQUIRED = (
    "Eine Nachricht ans Finanzamt hat rechtliche Wirkung. Verbindlich senden braucht "
    "confirmed=true und payload_hash aus der Vorschau (preflight, elster_xml.payload_hash), "
    "nachdem der Benutzer Text und Anhänge gesehen und zugestimmt hat."
)
MESSAGE_CHANGED = (
    "Inhalt oder Anhänge haben sich seit der Vorschau geändert. Bitte erneut prüfen und bestätigen."
)
# Ab dieser Größe (Anhänge) dauern Prüfung und Versand länger.
LARGE_PAYLOAD_CHARS = 2_000_000
LARGE_PAYLOAD_TIMEOUT_SECONDS = 150
ALREADY_FILED_MESSAGE = f"{ALREADY_FILED} {CORRECTION_NOTE}"


class ElsterError(ValueError):
    """Raised when an ELSTER submission cannot be created or transmitted."""


class ElsterNoticeRequiredError(ElsterError):
    """Der Benutzer hat die ELSTER-Hinweise noch nicht bestätigt."""


@dataclass(frozen=True, slots=True)
class ElsterDeclaration:
    """Eine festgehaltene Meldung, wie Prüfung, Versand und Protokoll sie brauchen.

    Jede Steuerart beschreibt sich mit einer eigenen Funktion (``vat_declaration``,
    ``zm_declaration``, ``wage_tax_declaration``, ``trade_tax_declaration``,
    ``corporate_tax_declaration``, ``e_balance_declaration``, ``message_declaration``);
    alles Weitere ist für alle Meldungen gleich.
    """

    record: (
        VatReturn | ZmReturn | WageTaxReturn | IncomeTaxReturn | EBalanceSheet | TaxOfficeMessage
    )
    # Audit-Objekt; mit ``_id`` zugleich der Verweis an ``ElsterSubmission``.
    entity_type: str
    procedure: str
    display_name: str
    datenart_version: str
    ticket_prefix: str
    # Amtlicher Datensatz und interne Nutzlast (Mock, gescheiterte Versuche).
    build_xml: Callable[[ElsterXmlOptions], str]
    build_internal: Callable[[], str]
    # Grund, warum die Meldung (noch) nicht verbindlich abgegeben werden darf.
    filing_error: str | None = None
    # Grund, warum die Meldung gar nicht erst geprüft oder gesendet wird, auch nicht als Testfall.
    blocked: str | None = None
    # Angaben des Benutzers, die ein erneuter Versuch wieder braucht.
    inputs: dict[str, str] | None = None
    # Hinweise der Plausibilitätsprüfung anzeigen; sie verhindern das Senden nicht.
    with_hints: bool = False
    # Wie eine abgegebene Meldung berichtigt wird.
    correction_note: str = CORRECTION_NOTE
    # Fassung fürs Protokoll aus Datensatz und Hash, falls er selbst zu groß ist (Anhänge).
    archive: Callable[[str, str], str] | None = None

    @property
    def already_filed_message(self) -> str:
        return f"{ALREADY_FILED} {self.correction_note}"

    @property
    def reference(self) -> str:
        return f"{self.entity_type}_id"

    @property
    def period_label(self) -> str:
        return self.record.period_label


@dataclass(frozen=True, slots=True)
class ElsterTransportResult:
    status: str
    transfer_ticket: str
    response_protocol: str


class ElsterTransport(Protocol):
    name: str

    def transmit(
        self, *, payload_xml: str, payload_hash: str, declaration: ElsterDeclaration
    ) -> ElsterTransportResult:
        """Transmit a prepared payload and return the normalized protocol result."""


@dataclass(frozen=True, slots=True)
class MockElsterTransport:
    name: str = "mock"

    def transmit(
        self, *, payload_xml: str, payload_hash: str, declaration: ElsterDeclaration
    ) -> ElsterTransportResult:
        del payload_xml
        period_label = declaration.period_label
        ticket = f"{declaration.ticket_prefix}-{period_label}-{payload_hash[:12].upper()}"
        protocol = (
            f"ELSTER mock transport accepted {declaration.display_name} "
            f"{period_label}; payload_sha256={payload_hash}; ticket={ticket}"
        )
        return ElsterTransportResult(
            status="transmitted",
            transfer_ticket=ticket,
            response_protocol=protocol,
        )


@dataclass(frozen=True, slots=True)
class EricElsterTransport:
    eric_library_path: str | None
    certificate_path: str | None
    certificate_alias: str | None = None
    eric_command: str | None = None
    timeout_seconds: int = 60
    certificate_pin: str | None = None
    log_dir: str | None = None
    # Zertifikat der Gesellschaft (entschlüsselt); hat Vorrang vor ``certificate_path``.
    certificate_content: bytes | None = None
    name: str = "eric"

    def transmit(
        self, *, payload_xml: str, payload_hash: str, declaration: ElsterDeclaration
    ) -> ElsterTransportResult:
        if not self.eric_library_path or not Path(self.eric_library_path).exists():
            raise ElsterError("ERiC library is not configured.")
        if not self.certificate_content and (
            not self.certificate_path or not Path(self.certificate_path).exists()
        ):
            raise ElsterError("ELSTER certificate is not configured.")
        response = self.run(
            payload_xml=payload_xml,
            payload_hash=payload_hash,
            declaration=declaration,
            mode="send",
        )
        status = str(response.get("status") or "transmitted")
        transfer_ticket = str(response.get("transfer_ticket") or "").strip()
        if status not in {"transmitted", "failed"}:
            raise ElsterError("ERiC command returned invalid status.")
        if status == "transmitted" and not transfer_ticket:
            raise ElsterError("ERiC command returned no transfer ticket.")
        return ElsterTransportResult(
            status=status,
            transfer_ticket=transfer_ticket,
            response_protocol=str(response.get("response_protocol") or "ERiC command completed."),
        )

    def validate(
        self, *, payload_xml: str, payload_hash: str, declaration: ElsterDeclaration
    ) -> dict[str, object]:
        """Prüft den Datensatz lokal mit ERiC, ohne zu senden."""
        return self.run(
            payload_xml=payload_xml,
            payload_hash=payload_hash,
            declaration=declaration,
            mode="validate",
        )

    def command(self) -> list[str]:
        if self.eric_command:
            return [self.eric_command]
        return [sys.executable, "-m", BUILTIN_ERIC_RUNNER]

    def run(
        self, *, payload_xml: str, payload_hash: str, declaration: ElsterDeclaration, mode: str
    ) -> dict[str, object]:
        return self.execute(
            mode=mode,
            payload_xml=payload_xml,
            datenart_version=declaration.datenart_version,
            extra_env={
                "ELSTER_PAYLOAD_SHA256": payload_hash,
                # ELSTER_VAT_RETURN_ID, ELSTER_ZM_RETURN_ID …
                f"ELSTER_{declaration.reference.upper()}": str(declaration.record.id),
                "ELSTER_PERIOD_LABEL": declaration.period_label,
                "ELSTER_ERIC_HINTS": "1" if declaration.with_hints else "",
            },
        )

    def fetch(self, objects: list[tuple[str, int]], *, hersteller_id: str) -> list[bytes]:
        """Lädt Dokumente (Objekt-ID, ungefähre Größe) vom OTTER-Server der Finanzverwaltung."""
        with tempfile.TemporaryDirectory(prefix="openbuchhaltung-elster-") as tmp_dir:
            request_path = Path(tmp_dir) / "objects.json"
            request_path.write_text(json.dumps(objects), encoding="utf-8")
            self.execute(
                mode="fetch",
                extra_env={
                    "ELSTER_FETCH_JSON": str(request_path),
                    "ELSTER_FETCH_DIR": tmp_dir,
                    "ELSTER_HERSTELLER_ID": hersteller_id,
                },
            )
            files = [Path(tmp_dir) / f"object-{index}" for index in range(len(objects))]
            if not all(file.exists() for file in files):
                raise ElsterError("ERiC command did not produce the requested documents.")
            return [file.read_bytes() for file in files]

    def execute(
        self,
        *,
        mode: str,
        payload_xml: str = "",
        datenart_version: str = "",
        extra_env: Mapping[str, str] | None = None,
    ) -> dict[str, object]:
        """Ruft den Runner in einem eigenen Prozess auf und liefert seine JSON-Antwort."""
        if not self.eric_library_path or not Path(self.eric_library_path).exists():
            raise ElsterError("ERiC library is not configured.")
        if self.eric_command and not Path(self.eric_command).exists():
            raise ElsterError("ERiC command is not configured.")

        with tempfile.TemporaryDirectory(prefix="openbuchhaltung-elster-") as tmp_dir:
            payload_path = Path(tmp_dir) / "payload.xml"
            response_path = Path(tmp_dir) / "response.json"
            payload_path.write_text(payload_xml, encoding="utf-8")
            certificate_path = self.certificate_path or ""
            if self.certificate_content and mode != "validate":
                certificate_file = Path(tmp_dir) / "certificate.pfx"
                descriptor = os.open(certificate_file, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
                with os.fdopen(descriptor, "wb") as handle:
                    handle.write(self.certificate_content)
                certificate_path = str(certificate_file)

            env = os.environ.copy()
            env.update(
                {
                    "ELSTER_PAYLOAD_XML": str(payload_path),
                    "ELSTER_RESPONSE_JSON": str(response_path),
                    "ELSTER_ERIC_MODE": mode,
                    "ELSTER_DATENART_VERSION": datenart_version,
                    "ELSTER_ERIC_LIBRARY_PATH": self.eric_library_path,
                    "ELSTER_ERIC_LOG_DIR": self.log_dir or tmp_dir,
                    "ELSTER_CERTIFICATE_PATH": certificate_path,
                    "ELSTER_CERTIFICATE_PIN": self.certificate_pin or "",
                    "ELSTER_CERTIFICATE_ALIAS": self.certificate_alias or "",
                    **(extra_env or {}),
                }
            )
            if not self.eric_command:
                env["PYTHONPATH"] = os.pathsep.join(
                    filter(None, [str(PROJECT_ROOT), env.get("PYTHONPATH")])
                )
            timeout = self.timeout_seconds
            if len(payload_xml) > LARGE_PAYLOAD_CHARS:
                timeout = max(timeout, LARGE_PAYLOAD_TIMEOUT_SECONDS)
            try:
                completed = subprocess.run(
                    self.command(),
                    cwd=tmp_dir,
                    env=env,
                    capture_output=True,
                    text=True,
                    timeout=timeout,
                    check=False,
                )
            except subprocess.TimeoutExpired as exc:
                raise ElsterError("ERiC command timed out.") from exc

            if completed.returncode != 0:
                output = (completed.stderr or completed.stdout).strip()
                detail = f": {output}" if output else ""
                raise ElsterError(
                    f"ERiC command failed with exit code {completed.returncode}{detail}"
                )
            if not response_path.exists():
                raise ElsterError("ERiC command did not produce a response.")

            try:
                response = json.loads(response_path.read_text(encoding="utf-8"))
            except json.JSONDecodeError as exc:
                raise ElsterError("ERiC command produced invalid JSON.") from exc
        if not isinstance(response, dict):
            raise ElsterError("ERiC command produced invalid JSON.")
        if not response.get("response_protocol") and completed.stdout:
            response["response_protocol"] = completed.stdout
        return response


def _vat_datenart_version(vat_return: VatReturn) -> str:
    try:
        if vat_return_elster_procedure(vat_return) == ELSTER_PROCEDURE_VAT_ANNUAL:
            return annual_datenart_version(annual_year(vat_return))
        return ustva_datenart_version(ustva_period(vat_return.period_label).year)
    except ElsterXmlError:
        return ""


def elster_readiness(
    config: Mapping[str, object],
    company_certificate: Mapping[str, object] | None = None,
) -> dict[str, object]:
    """Bereitschaft der Instanz; mit ``company_certificate`` (Status ohne Geheimnisse) zählt das
    Zertifikat der Gesellschaft vor dem Instanz-Zertifikat aus der Umgebung."""
    environment = str(config.get("ELSTER_ENVIRONMENT") or "test").strip().lower()
    hersteller_id = str(config.get("ELSTER_HERSTELLER_ID") or "").strip()
    eric_library_path = str(config.get("ELSTER_ERIC_LIBRARY_PATH") or "").strip()
    certificate_path = str(config.get("ELSTER_CERTIFICATE_PATH") or "").strip()
    certificate_pin_set = bool(str(config.get("ELSTER_CERTIFICATE_PIN") or ""))
    certificate_alias = str(config.get("ELSTER_CERTIFICATE_ALIAS") or "").strip()
    eric_command = str(config.get("ELSTER_ERIC_COMMAND") or "").strip()

    hersteller_id_ok = len(hersteller_id) == 5 and hersteller_id.isdigit()
    eric_library_exists = bool(eric_library_path and Path(eric_library_path).exists())
    certificate_exists = bool(certificate_path and Path(certificate_path).exists())
    certificate_detail = certificate_path or "not configured"
    certificate_source = "instance" if certificate_exists else None
    if company_certificate and company_certificate.get("configured"):
        # Das Zertifikat der Gesellschaft bringt seine PIN mit.
        expired = bool(company_certificate.get("expired"))
        certificate_exists = not expired
        certificate_pin_set = True
        certificate_alias = str(company_certificate.get("display_name") or "")
        valid_until = str(company_certificate.get("valid_until") or "")[:10]
        certificate_detail = (
            f"company: {certificate_alias} "
            f"({'expired' if expired else 'valid until'} {valid_until})"
        )
        certificate_source = "company"
    # Ohne ELSTER_ERIC_COMMAND läuft der integrierte Runner (python -m app.services.eric_runner).
    eric_command_exists = bool(eric_command and Path(eric_command).exists())
    eric_runner_ok = eric_command_exists if eric_command else True
    eric_validation_available = eric_library_exists and eric_runner_ok and hersteller_id_ok
    eric_configured = eric_validation_available and certificate_exists
    warnings: list[str] = []
    if environment not in ELSTER_ENVIRONMENTS:
        warnings.append("ELSTER_ENVIRONMENT must be 'test' or 'production'.")
    if not hersteller_id:
        warnings.append("ELSTER_HERSTELLER_ID is not configured.")
    elif not hersteller_id_ok:
        warnings.append("ELSTER_HERSTELLER_ID must have five digits.")
    if not eric_library_path:
        warnings.append("ELSTER_ERIC_LIBRARY_PATH is not configured.")
    elif not eric_library_exists:
        warnings.append("ELSTER_ERIC_LIBRARY_PATH does not exist.")
    if certificate_source == "company":
        if not certificate_exists:
            warnings.append("The company's ELSTER certificate has expired.")
    elif not certificate_path:
        warnings.append("ELSTER_CERTIFICATE_PATH is not configured.")
    elif not certificate_exists:
        warnings.append("ELSTER_CERTIFICATE_PATH does not exist.")
    if eric_command and not eric_command_exists:
        warnings.append("ELSTER_ERIC_COMMAND does not exist.")
    if environment == "production" and not eric_configured:
        warnings.append(
            "Production ELSTER requires Hersteller-ID, ERiC library and certificate."
        )
    if environment == "production" and not certificate_pin_set:
        warnings.append("ELSTER_CERTIFICATE_PIN is not configured.")
    missing_production_requirements = []
    if environment != "production":
        missing_production_requirements.append("ELSTER_ENVIRONMENT=production")
    if not hersteller_id_ok:
        missing_production_requirements.append("ELSTER_HERSTELLER_ID")
    if not eric_library_exists:
        missing_production_requirements.append("ELSTER_ERIC_LIBRARY_PATH")
    if not certificate_exists:
        missing_production_requirements.append("ELSTER_CERTIFICATE_PATH")
    if not certificate_pin_set:
        missing_production_requirements.append("ELSTER_CERTIFICATE_PIN")
    if not eric_runner_ok:
        missing_production_requirements.append("ELSTER_ERIC_COMMAND")
    checks = [
        {
            "id": "environment",
            "label": "ELSTER environment",
            "ok": environment in ELSTER_ENVIRONMENTS,
            "required_for_production": True,
            "detail": environment,
        },
        {
            "id": "mock_transport",
            "label": "Mock transport",
            "ok": True,
            "required_for_production": False,
            "detail": "available for test submissions",
        },
        {
            "id": "hersteller_id",
            "label": "Hersteller-ID",
            "ok": hersteller_id_ok,
            "required_for_production": True,
            "detail": hersteller_id or "not configured",
        },
        {
            "id": "eric_library",
            "label": "ERiC library",
            "ok": eric_library_exists,
            "required_for_production": True,
            "detail": eric_library_path or "not configured",
        },
        {
            "id": "certificate",
            "label": "ELSTER certificate",
            "ok": certificate_exists,
            "required_for_production": True,
            "detail": certificate_detail,
        },
        {
            "id": "certificate_pin",
            "label": "Certificate PIN",
            "ok": certificate_pin_set,
            "required_for_production": True,
            # Die PIN selbst wird nie ausgegeben.
            "detail": "configured" if certificate_pin_set else "not configured",
        },
        {
            "id": "eric_command",
            "label": "ERiC command runner",
            "ok": eric_runner_ok,
            "required_for_production": True,
            "detail": eric_command or f"built-in ({BUILTIN_ERIC_RUNNER})",
        },
        {
            "id": "certificate_alias",
            "label": "Certificate alias",
            "ok": bool(certificate_alias),
            "required_for_production": False,
            "detail": certificate_alias or "not configured",
        },
    ]

    return {
        "environment": environment,
        "mock_transport_available": True,
        "eric_transport_available": eric_configured,
        "eric_validation_available": eric_validation_available,
        "production_ready": environment == "production"
        and eric_configured
        and certificate_pin_set,
        "checks": checks,
        "missing_production_requirements": missing_production_requirements,
        "hersteller_id": hersteller_id or None,
        "eric_library_path": eric_library_path or None,
        "eric_library_exists": eric_library_exists,
        "certificate_path": certificate_path or None,
        "certificate_exists": certificate_exists,
        "certificate_source": certificate_source,
        "company_certificate": dict(company_certificate) if company_certificate else None,
        "certificate_pin_configured": certificate_pin_set,
        "certificate_alias": certificate_alias or None,
        "eric_command": eric_command or None,
        "eric_command_exists": eric_command_exists,
        "warnings": warnings,
    }


def vat_return_elster_procedure(vat_return: VatReturn) -> str:
    return (
        ELSTER_PROCEDURE_VAT_ANNUAL
        if vat_return_kind_from_label(vat_return.period_label) == VAT_RETURN_KIND_ANNUAL
        else ELSTER_PROCEDURE_USTVA
    )


def build_ustva_payload(vat_return: VatReturn) -> str:
    """Erzeugt eine interne, versionierte Umsatzsteuer-XML-Nutzlast.

    Diese XML ist noch kein amtliches ELSTER-ERiC-Transferformat. Sie ist der
    stabile Übergabepunkt für den späteren ERiC-Adapter.
    """
    procedure = vat_return_elster_procedure(vat_return)
    declaration_type = vat_return_kind_from_label(vat_return.period_label)

    root = ET.Element(
        ELSTER_PAYLOAD_ROOT,
        {
            "version": ELSTER_PAYLOAD_VERSION,
            "procedure": procedure,
        },
    )
    declaration = ET.SubElement(root, "VatReturn")
    ET.SubElement(declaration, "DeclarationType").text = declaration_type
    ET.SubElement(declaration, "TenantId").text = str(vat_return.tenant_id)
    ET.SubElement(declaration, "CompanyId").text = str(vat_return.company_id)
    ET.SubElement(declaration, "VatReturnId").text = str(vat_return.id)
    ET.SubElement(declaration, "Period").text = vat_return.period_label
    ET.SubElement(declaration, "DateFrom").text = vat_return.date_from.isoformat()
    ET.SubElement(declaration, "DateTo").text = vat_return.date_to.isoformat()

    values = ET.SubElement(declaration, "Kennzahlen")
    for row in vat_return.kennzahlen:
        item = ET.SubElement(values, "Kennzahl", {"code": str(row["kennziffer"])})
        ET.SubElement(item, "Label").text = str(row["label"])
        ET.SubElement(item, "Amount").text = str(row["amount"])

    ET.indent(root)
    return ET.tostring(root, encoding="unicode", xml_declaration=True)


def build_zm_payload(zm_return: ZmReturn) -> str:
    """Interne Nutzlast der ZM für den Mock und für Versuche ohne amtlichen Datensatz."""
    root = ET.Element(
        ELSTER_PAYLOAD_ROOT,
        {"version": ELSTER_PAYLOAD_VERSION, "procedure": ELSTER_PROCEDURE_ZM},
    )
    declaration = ET.SubElement(root, "ZmReturn")
    for tag, value in (
        ("TenantId", zm_return.tenant_id),
        ("CompanyId", zm_return.company_id),
        ("ZmReturnId", zm_return.id),
        ("Period", zm_return.period_label),
        ("Version", zm_return.version),
        ("DateFrom", zm_return.date_from.isoformat()),
        ("DateTo", zm_return.date_to.isoformat()),
    ):
        ET.SubElement(declaration, tag).text = str(value)
    rows = ET.SubElement(declaration, "Rows")
    for row in zm_return.rows:
        item = ET.SubElement(rows, "Row", {"kind": str(row["kind"]), "vatId": str(row["vat_id"])})
        item.text = str(row["amount_euro"])
    ET.indent(root)
    return ET.tostring(root, encoding="unicode", xml_declaration=True)


def build_lsta_payload(wage_tax_return: WageTaxReturn) -> str:
    """Interne Nutzlast der Lohnsteuer-Anmeldung für den Mock und gescheiterte Versuche."""
    root = ET.Element(
        ELSTER_PAYLOAD_ROOT,
        {"version": ELSTER_PAYLOAD_VERSION, "procedure": ELSTER_PROCEDURE_LSTA},
    )
    declaration = ET.SubElement(root, "WageTaxReturn")
    for tag, value in (
        ("TenantId", wage_tax_return.tenant_id),
        ("CompanyId", wage_tax_return.company_id),
        ("WageTaxReturnId", wage_tax_return.id),
        ("Period", wage_tax_return.period_label),
        ("CorrectionNumber", wage_tax_return.correction_number),
        ("IsCorrection", str(wage_tax_return.is_correction).lower()),
        ("DateFrom", wage_tax_return.date_from.isoformat()),
        ("DateTo", wage_tax_return.date_to.isoformat()),
    ):
        ET.SubElement(declaration, tag).text = str(value)
    values = ET.SubElement(declaration, "Kennzahlen")
    for row in wage_tax_return.kennzahlen:
        item = ET.SubElement(values, "Kennzahl", {"code": str(row["kennzahl"])})
        ET.SubElement(item, "Label").text = str(row["label"])
        ET.SubElement(item, "Amount").text = str(row["amount"])
    ET.indent(root)
    return ET.tostring(root, encoding="unicode", xml_declaration=True)


def build_income_tax_payload(
    income_tax_return: IncomeTaxReturn, procedure: str, inputs: Mapping[str, object] | None
) -> str:
    """Interne Nutzlast einer Ertragsteuererklärung für den Mock und gescheiterte Versuche."""
    root = ET.Element(
        ELSTER_PAYLOAD_ROOT,
        {"version": ELSTER_PAYLOAD_VERSION, "procedure": procedure},
    )
    declaration = ET.SubElement(root, "IncomeTaxReturn")
    for tag, value in (
        ("TenantId", income_tax_return.tenant_id),
        ("CompanyId", income_tax_return.company_id),
        ("IncomeTaxReturnId", income_tax_return.id),
        ("TaxType", income_tax_return.tax_type),
        ("Period", income_tax_return.period_label),
        ("Version", income_tax_return.version),
        ("DateFrom", income_tax_return.date_from.isoformat()),
        ("DateTo", income_tax_return.date_to.isoformat()),
        # Angaben für den Vordruck; leer, wenn der Stand nur eine Berechnung ist.
        (
            "Inputs",
            json.dumps(inputs or {}, ensure_ascii=False, sort_keys=True),
        ),
    ):
        ET.SubElement(declaration, tag).text = str(value)
    ET.indent(root)
    return ET.tostring(root, encoding="unicode", xml_declaration=True)


def build_ebilanz_payload(sheet: EBalanceSheet) -> str:
    """Interne Nutzlast einer E-Bilanz für den Mock und gescheiterte Versuche."""
    root = ET.Element(
        ELSTER_PAYLOAD_ROOT,
        {"version": ELSTER_PAYLOAD_VERSION, "procedure": ELSTER_PROCEDURE_EBILANZ},
    )
    declaration = ET.SubElement(root, "EBalanceSheet")
    for tag, value in (
        ("TenantId", sheet.tenant_id),
        ("CompanyId", sheet.company_id),
        ("EBalanceSheetId", sheet.id),
        ("Taxonomy", sheet.calculation["taxonomy"]),
        ("Period", sheet.period_label),
        ("Version", sheet.version),
        ("DateFrom", sheet.date_from.isoformat()),
        ("DateTo", sheet.date_to.isoformat()),
    ):
        ET.SubElement(declaration, tag).text = str(value)
    values = ET.SubElement(declaration, "Values")
    for position, amount in sheet.calculation["values"].items():
        ET.SubElement(values, "Value", {"position": position}).text = str(amount)
    ET.indent(root)
    return ET.tostring(root, encoding="unicode", xml_declaration=True)


def build_message_payload(message: TaxOfficeMessage) -> str:
    """Interne Nutzlast einer Nachricht für den Mock und gescheiterte Versuche."""
    root = ET.Element(
        ELSTER_PAYLOAD_ROOT, {"version": ELSTER_PAYLOAD_VERSION, "procedure": message.kind}
    )
    declaration = ET.SubElement(root, "TaxOfficeMessage")
    for tag, value in (
        ("TenantId", message.tenant_id),
        ("CompanyId", message.company_id),
        ("TaxOfficeMessageId", message.id),
        ("Content", json.dumps(message.content, ensure_ascii=False, sort_keys=True)),
    ):
        ET.SubElement(declaration, tag).text = str(value)
    for item in message.attachments:
        ET.SubElement(
            declaration,
            "Attachment",
            {"document_id": str(item.document_id), "sha256": item.file_sha256},
        ).text = item.name
    ET.indent(root)
    return ET.tostring(root, encoding="unicode", xml_declaration=True)


def elster_xml_options(*, environment: str, config: Mapping[str, object]) -> ElsterXmlOptions:
    return ElsterXmlOptions(
        hersteller_id=str(config.get("ELSTER_HERSTELLER_ID") or "").strip(),
        test=environment != "production",
        product_version=get_version(),
    )


def is_annual_vat_return(vat_return: VatReturn) -> bool:
    return vat_return_kind_from_label(vat_return.period_label) == VAT_RETURN_KIND_ANNUAL


def advance_payments_proposal(session: Session, vat_return: VatReturn) -> dict[str, object]:
    """Vorauszahlungssoll laut den festgehaltenen Voranmeldungen des Jahres, nur als Vorschlag.

    Welche Voranmeldungen wirklich abgegeben wurden (auch außerhalb von OpenBuchhaltung), weiß nur
    der Benutzer. Ein festgehaltenes Quartal ersetzt seine Monate.
    """
    year = vat_return.period_label
    returns = {
        item.period_label: item
        for item in session.scalars(
            select(VatReturn).where(
                VatReturn.company_id == vat_return.company_id,
                VatReturn.period_label.like(f"{year}-%"),
            )
        )
    }
    quarter_months = {
        f"{year}-{month:02d}"
        for quarter in range(1, 5)
        if f"{year}-Q{quarter}" in returns
        for month in range(quarter * 3 - 2, quarter * 3 + 1)
    }
    periods = sorted(set(returns) - quarter_months)
    covered = quarter_months | {label for label in periods if "Q" not in label}
    amount = sum(
        (
            Decimal(str(row["amount"]))
            for label in periods
            for row in returns[label].kennzahlen
            if row["kennziffer"] == "83"
        ),
        Decimal("0.00"),
    )
    return {
        "amount": str(amount),
        "periods": periods,
        "complete": not periods or len(covered) == 12,
    }


def _annual_inputs(values: Mapping[str, object] | None) -> AnnualInputs:
    try:
        return AnnualInputs.parse(dict(values or {}))
    except ElsterXmlError as exc:
        raise ElsterError(str(exc)) from exc


def _not_over(record: VatReturn | ZmReturn | WageTaxReturn, text: str) -> str | None:
    return text if record.date_to >= date.today() else None


def vat_declaration(
    vat_return: VatReturn, inputs: AnnualInputs | None = None
) -> ElsterDeclaration:
    """UStVA oder USt-Jahreserklärung; ``inputs`` ergänzt nur die Jahreserklärung."""
    procedure = vat_return_elster_procedure(vat_return)
    if procedure == ELSTER_PROCEDURE_VAT_ANNUAL:
        annual_inputs = inputs or AnnualInputs()
        return ElsterDeclaration(
            record=vat_return,
            entity_type="vat_return",
            procedure=procedure,
            display_name=vat_return_display_name(vat_return.period_label),
            datenart_version=_vat_datenart_version(vat_return),
            ticket_prefix="MOCK-UST-JAHR",
            build_xml=lambda options: build_annual_elster_xml(
                vat_return=vat_return,
                company=vat_return.company,
                options=options,
                inputs=annual_inputs,
            ),
            build_internal=lambda: build_ustva_payload(vat_return),
            filing_error=_not_over(
                vat_return,
                f"Das Jahr {vat_return.period_label} ist noch nicht zu Ende; die "
                "Jahreserklärung lässt sich erst danach abgeben.",
            ),
            inputs=annual_inputs.as_json(),
        )
    return ElsterDeclaration(
        record=vat_return,
        entity_type="vat_return",
        procedure=procedure,
        display_name=vat_return_display_name(vat_return.period_label),
        datenart_version=_vat_datenart_version(vat_return),
        ticket_prefix="MOCK-USTVA",
        build_xml=lambda options: build_ustva_elster_xml(
            vat_return=vat_return, company=vat_return.company, options=options
        ),
        build_internal=lambda: build_ustva_payload(vat_return),
    )


def zm_declaration(session: Session, zm_return: ZmReturn) -> ElsterDeclaration:
    """Zusammenfassende Meldung an das Bundeszentralamt für Steuern."""
    return ElsterDeclaration(
        record=zm_return,
        entity_type="zm_return",
        procedure=ELSTER_PROCEDURE_ZM,
        display_name=ZM_DISPLAY_NAME,
        datenart_version=ZM_DATENART_VERSION,
        ticket_prefix="MOCK-ZM",
        build_xml=lambda options: build_zm_elster_xml(
            zm_return=zm_return, company=zm_return.company, options=options
        ),
        build_internal=lambda: build_zm_payload(zm_return),
        filing_error=zm_filing_problem(session, zm_return)
        or _not_over(
            zm_return,
            f"Der Meldezeitraum {zm_return.period_label} ist noch nicht zu Ende; die Meldung "
            "lässt sich erst danach abgeben.",
        ),
        # Eine unschlüssige USt-IdNr. meldet ERiC nur als Hinweis.
        with_hints=True,
    )


def wage_tax_declaration(
    session: Session, wage_tax_return: WageTaxReturn
) -> ElsterDeclaration:
    """Lohnsteuer-Anmeldung, auch als Nullmeldung oder berichtigte Anmeldung (Kz 10)."""
    return ElsterDeclaration(
        record=wage_tax_return,
        entity_type="wage_tax_return",
        procedure=ELSTER_PROCEDURE_LSTA,
        display_name=LSTA_DISPLAY_NAME,
        datenart_version=lsta_datenart_version(wage_tax_return.date_to.year),
        ticket_prefix="MOCK-LSTA",
        build_xml=lambda options: build_lsta_elster_xml(
            wage_tax_return=wage_tax_return, company=wage_tax_return.company, options=options
        ),
        build_internal=lambda: build_lsta_payload(wage_tax_return),
        filing_error=wage_tax_filing_problem(session, wage_tax_return)
        or _not_over(
            wage_tax_return,
            f"Der Anmeldungszeitraum {wage_tax_return.period_label} ist noch nicht zu Ende; die "
            "Anmeldung lässt sich erst danach abgeben.",
        ),
        # Zum Beispiel bei einer Nullmeldung.
        with_hints=True,
        correction_note=LSTA_CORRECTION_NOTE,
    )


def trade_tax_declaration(
    session: Session, income_tax_return: IncomeTaxReturn
) -> ElsterDeclaration:
    """Gewerbesteuererklärung einer Kapitalgesellschaft mit einer Betriebsstättengemeinde."""
    return _income_tax_declaration(
        income_tax_return,
        procedure=ELSTER_PROCEDURE_GEWST,
        display_name=GEWST_DISPLAY_NAME,
        datenart_version=gewst_datenart_version(income_tax_return.date_to.year),
        build_record=build_gewst_elster_xml,
        inputs=trade_tax_inputs_json(income_tax_return),
        filing_error=trade_tax_filing_problem(session, income_tax_return),
        blocked=trade_tax_ledger_problem(session, income_tax_return),
    )


def corporate_tax_declaration(
    session: Session, income_tax_return: IncomeTaxReturn
) -> ElsterDeclaration:
    """Körperschaftsteuererklärung einer unbeschränkt steuerpflichtigen Kapitalgesellschaft."""
    return _income_tax_declaration(
        income_tax_return,
        procedure=ELSTER_PROCEDURE_KST,
        display_name=KST_DISPLAY_NAME,
        datenart_version=kst_datenart_version(income_tax_return.date_to.year),
        build_record=build_kst_elster_xml,
        inputs=corporate_tax_inputs_json(income_tax_return),
        filing_error=corporate_tax_filing_problem(session, income_tax_return),
        blocked=corporate_tax_ledger_problem(session, income_tax_return),
    )


def _income_tax_declaration(
    income_tax_return: IncomeTaxReturn,
    *,
    procedure: str,
    display_name: str,
    datenart_version: str,
    build_record: Callable[..., str],
    inputs: Mapping[str, object] | None,
    filing_error: str | None,
    blocked: str | None,
) -> ElsterDeclaration:
    year = income_tax_return.date_to.year
    # Maßgeblich ist das Kalenderjahr, auch wenn das Wirtschaftsjahr früher endet.
    year_open = date(year, 12, 31) >= date.today()
    return ElsterDeclaration(
        record=income_tax_return,
        entity_type="income_tax_return",
        procedure=procedure,
        display_name=display_name,
        datenart_version=datenart_version,
        ticket_prefix=f"MOCK-{procedure.upper()}",
        build_xml=lambda options: build_record(
            income_tax_return=income_tax_return,
            company=income_tax_return.company,
            options=options,
        ),
        build_internal=lambda: build_income_tax_payload(income_tax_return, procedure, inputs),
        filing_error=filing_error
        or (
            f"Das Kalenderjahr {year} ist noch nicht zu Ende; die {display_name} lässt "
            "sich erst danach abgeben."
            if year_open
            else None
        ),
        blocked=blocked,
        with_hints=True,
    )


def e_balance_declaration(session: Session, sheet: EBalanceSheet) -> ElsterDeclaration:
    """E-Bilanz einer Kapitalgesellschaft; verbindlich erst nach dem Jahresabschluss."""
    return ElsterDeclaration(
        record=sheet,
        entity_type="e_balance_sheet",
        procedure=ELSTER_PROCEDURE_EBILANZ,
        display_name=EBILANZ_DISPLAY_NAME,
        datenart_version=ebilanz_datenart_version(sheet),
        ticket_prefix="MOCK-EBILANZ",
        build_xml=lambda options: build_ebilanz_elster_xml(
            sheet=sheet, company=sheet.company, options=options, created_on=date.today()
        ),
        build_internal=lambda: build_ebilanz_payload(sheet),
        filing_error=e_balance_filing_problem(session, sheet),
        blocked=e_balance_ledger_problem(
            session, sheet.company_id, sheet.date_from, sheet.date_to
        ),
        with_hints=True,
        correction_note=EBILANZ_CORRECTION_NOTE,
    )


def message_declaration(message: TaxOfficeMessage) -> ElsterDeclaration:
    """Nachricht ans Finanzamt; unvollständige Angaben ergeben keinen Datensatz."""
    kind = MESSAGE_KINDS[message.kind]

    def build_xml(options: ElsterXmlOptions) -> str:
        if problems := message_problems(message):
            raise ElsterXmlError(" ".join(problems))
        try:
            files = load_message_files(message)
        except TaxOfficeMessageError as exc:
            raise ElsterXmlError(str(exc)) from exc
        return build_message_elster_xml(
            kind=kind,
            message_id=message.id,
            content=message.content,
            files=files,
            company=message.company,
            options=options,
        )

    return ElsterDeclaration(
        record=message,
        entity_type=MESSAGE_ENTITY_TYPE,
        procedure=kind.key,
        display_name=kind.label,
        datenart_version=kind.datenart_version,
        ticket_prefix="MOCK-NACHRICHT",
        build_xml=build_xml,
        build_internal=lambda: build_message_payload(message),
        with_hints=True,
        correction_note=MESSAGE_CORRECTION_NOTE,
        archive=lambda payload_xml, payload_hash: archived_message_xml(
            payload_xml,
            payload_hash,
            [(item.file_sha256, item.document_id) for item in message.attachments],
        ),
    )


def _company_certificate_status(session: Session, company_id: int) -> dict[str, object]:
    return serialize_company_elster_certificate(
        get_company_elster_certificate(session, company_id), company_id=company_id
    )


def _company_certificate_material(
    session: Session, company_id: int, config: Mapping[str, object]
) -> CertificateMaterial | None:
    """Entschlüsseltes Gesellschafts-Zertifikat; ``None`` ohne (dann gilt das der Instanz)."""
    certificate = get_company_elster_certificate(session, company_id)
    if certificate is None:
        return None
    status = serialize_company_elster_certificate(certificate)
    if status["expired"]:
        raise ElsterError("The company's ELSTER certificate has expired.")
    secret_key = str(config.get("SECRET_KEY") or "") or None
    try:
        return company_certificate_material(certificate, secret_key=secret_key)
    except ElsterCertificateError as exc:
        raise ElsterError(str(exc)) from exc


_Record = TypeVar(
    "_Record",
    VatReturn,
    ZmReturn,
    WageTaxReturn,
    IncomeTaxReturn,
    EBalanceSheet,
    TaxOfficeMessage,
)


def _checked_mode(environment: str, transport: str) -> tuple[str, str, list[str]]:
    """Normalisierte Umgebung und Transport samt Fehlern."""
    environment = environment.strip().lower()
    transport = transport.strip().lower()
    errors: list[str] = []
    if environment not in ELSTER_ENVIRONMENTS:
        errors.append("environment must be 'test' or 'production'.")
    if transport not in ELSTER_TRANSPORTS:
        errors.append("transport must be 'mock' or 'eric'.")
    if transport == "mock" and environment != "test":
        errors.append("Mock transport is only allowed for the test environment.")
    return environment, transport, errors


def _record_for_submission(
    session: Session, model: type[_Record], record_id: int, environment: str, transport: str
) -> _Record | None:
    environment, transport, errors = _checked_mode(environment, transport)
    if errors:
        raise ElsterError(errors[0])
    # Echte Meldungen sperren den Snapshot bis zum Ergebnis: Ein zweiter, gleichzeitiger
    # Aufruf wartet und sieht danach die erste Übermittlung.
    is_filing = transport == "eric" and environment == "production"
    return session.get(
        model, record_id, with_for_update=is_filing, populate_existing=is_filing
    )


def submit_vat_return(
    *,
    session: Session,
    vat_return_id: int,
    environment: str,
    transport: str,
    changed_by: str,
    certificate_alias: str | None = None,
    config: Mapping[str, object] | None = None,
    annual_inputs: Mapping[str, object] | None = None,
) -> ElsterSubmission:
    """Übermittelt den Snapshot; ``annual_inputs`` ergänzt nur die Jahreserklärung über ERiC."""
    inputs = _annual_inputs(annual_inputs)
    vat_return = _record_for_submission(session, VatReturn, vat_return_id, environment, transport)
    if vat_return is None:
        raise ElsterError("VAT return not found.")
    return _submit(
        session=session,
        declaration=vat_declaration(vat_return, inputs),
        environment=environment,
        transport=transport,
        changed_by=changed_by,
        certificate_alias=certificate_alias,
        config=config,
    )


def submit_zm_return(
    *,
    session: Session,
    zm_return_id: int,
    environment: str,
    transport: str,
    changed_by: str,
    certificate_alias: str | None = None,
    config: Mapping[str, object] | None = None,
) -> ElsterSubmission:
    """Übermittelt eine festgehaltene Zusammenfassende Meldung."""
    zm_return = _record_for_submission(session, ZmReturn, zm_return_id, environment, transport)
    if zm_return is None:
        raise ElsterError("ZM return not found.")
    return _submit(
        session=session,
        declaration=zm_declaration(session, zm_return),
        environment=environment,
        transport=transport,
        changed_by=changed_by,
        certificate_alias=certificate_alias,
        config=config,
    )


def submit_wage_tax_return(
    *,
    session: Session,
    wage_tax_return_id: int,
    environment: str,
    transport: str,
    changed_by: str,
    certificate_alias: str | None = None,
    config: Mapping[str, object] | None = None,
) -> ElsterSubmission:
    """Übermittelt eine festgehaltene Lohnsteuer-Anmeldung."""
    wage_tax_return = _record_for_submission(
        session, WageTaxReturn, wage_tax_return_id, environment, transport
    )
    if wage_tax_return is None:
        raise ElsterError("Wage tax return not found.")
    return _submit(
        session=session,
        declaration=wage_tax_declaration(session, wage_tax_return),
        environment=environment,
        transport=transport,
        changed_by=changed_by,
        certificate_alias=certificate_alias,
        config=config,
    )


def _check_income_tax_return(
    income_tax_return: IncomeTaxReturn | None, tax_type: str, display_name: str
) -> IncomeTaxReturn:
    if income_tax_return is None:
        raise ElsterError("Income tax return not found.")
    if (
        income_tax_return.tax_type != tax_type
        or income_tax_return.declaration_type != DECLARATION_TYPE_DECLARATION
    ):
        raise ElsterError(
            f"Dieser Stand ist keine {display_name}. Eine Anpassung der Vorauszahlungen lässt "
            "sich hier nicht über ELSTER senden."
        )
    return income_tax_return


def submit_trade_tax_return(
    *,
    session: Session,
    income_tax_return_id: int,
    environment: str,
    transport: str,
    changed_by: str,
    certificate_alias: str | None = None,
    config: Mapping[str, object] | None = None,
) -> ElsterSubmission:
    """Übermittelt eine festgehaltene Gewerbesteuererklärung."""
    income_tax_return = _check_income_tax_return(
        _record_for_submission(
            session, IncomeTaxReturn, income_tax_return_id, environment, transport
        ),
        TAX_TYPE_TRADE_TAX,
        GEWST_DISPLAY_NAME,
    )
    return _submit(
        session=session,
        declaration=trade_tax_declaration(session, income_tax_return),
        environment=environment,
        transport=transport,
        changed_by=changed_by,
        certificate_alias=certificate_alias,
        config=config,
    )


def submit_corporate_tax_return(
    *,
    session: Session,
    income_tax_return_id: int,
    environment: str,
    transport: str,
    changed_by: str,
    certificate_alias: str | None = None,
    config: Mapping[str, object] | None = None,
) -> ElsterSubmission:
    """Übermittelt eine festgehaltene Körperschaftsteuererklärung."""
    income_tax_return = _check_income_tax_return(
        _record_for_submission(
            session, IncomeTaxReturn, income_tax_return_id, environment, transport
        ),
        TAX_TYPE_CORPORATE_INCOME,
        KST_DISPLAY_NAME,
    )
    return _submit(
        session=session,
        declaration=corporate_tax_declaration(session, income_tax_return),
        environment=environment,
        transport=transport,
        changed_by=changed_by,
        certificate_alias=certificate_alias,
        config=config,
    )


def submit_e_balance_sheet(
    *,
    session: Session,
    e_balance_sheet_id: int,
    environment: str,
    transport: str,
    changed_by: str,
    certificate_alias: str | None = None,
    config: Mapping[str, object] | None = None,
) -> ElsterSubmission:
    """Übermittelt eine festgehaltene E-Bilanz."""
    sheet = _record_for_submission(
        session, EBalanceSheet, e_balance_sheet_id, environment, transport
    )
    if sheet is None:
        raise ElsterError("E-balance sheet not found.")
    return _submit(
        session=session,
        declaration=e_balance_declaration(session, sheet),
        environment=environment,
        transport=transport,
        changed_by=changed_by,
        certificate_alias=certificate_alias,
        config=config,
    )


def submit_tax_office_message(
    *,
    session: Session,
    tax_office_message_id: int,
    environment: str,
    transport: str,
    changed_by: str,
    confirmed: bool = False,
    payload_hash: str | None = None,
    certificate_alias: str | None = None,
    config: Mapping[str, object] | None = None,
) -> ElsterSubmission:
    """Sendet eine Nachricht ans Finanzamt.

    Verbindlich nur mit ausdrücklicher Bestätigung zu genau dem Datensatz, den die Vorschau
    gezeigt hat (``payload_hash``). Das gilt für Oberfläche, REST und MCP gleichermaßen.
    """
    message = _record_for_submission(
        session, TaxOfficeMessage, tax_office_message_id, environment, transport
    )
    if message is None:
        raise ElsterError("Tax office message not found.")
    declaration = message_declaration(message)
    is_filing = environment.strip().lower() == "production"
    if message.status == "uebermittelt":
        raise ElsterError(declaration.already_filed_message)
    if problems := message_problems(message):
        raise ElsterError(" ".join(problems))
    payload_hash = str(payload_hash or "").strip().lower() or None
    if is_filing and (confirmed is not True or payload_hash is None):
        raise ElsterError(MESSAGE_CONFIRMATION_REQUIRED)
    return _submit(
        session=session,
        declaration=declaration,
        environment=environment,
        transport=transport,
        changed_by=changed_by,
        certificate_alias=certificate_alias,
        config=config,
        confirmed_hash=payload_hash if is_filing else None,
    )


def _submit(
    *,
    session: Session,
    declaration: ElsterDeclaration,
    environment: str,
    transport: str,
    changed_by: str,
    certificate_alias: str | None,
    config: Mapping[str, object] | None,
    confirmed_hash: str | None = None,
) -> ElsterSubmission:
    """Baut, sendet und protokolliert eine Meldung (``_record_for_submission`` geht voraus)."""
    config = config or {}
    environment, transport, _ = _checked_mode(environment, transport)
    is_filing = transport == "eric" and environment == "production"
    record = declaration.record
    if transport == "eric" and eric_notice_missing(session, changed_by, config):
        # Vor jeder Nutzung; es gab keinen Versuch, also wird auch keiner protokolliert.
        raise ElsterNoticeRequiredError(NOTICE_REQUIRED_MESSAGE)
    if is_filing and filed_submission(session, record) is not None:
        raise ElsterError(declaration.already_filed_message)
    if declaration.blocked:
        raise ElsterError(declaration.blocked)
    if is_filing and declaration.filing_error:
        raise ElsterError(declaration.filing_error)

    payload_error: str | None = None
    if transport == "eric":
        try:
            payload_xml = declaration.build_xml(
                elster_xml_options(environment=environment, config=config)
            )
        except ElsterXmlError as exc:
            # Protokolliert wird der Snapshot, der sich nicht in einen Datensatz übersetzen ließ.
            payload_error = str(exc)
            payload_xml = declaration.build_internal()
    else:
        payload_xml = declaration.build_internal()
    payload_hash = hashlib.sha256(payload_xml.encode("utf-8")).hexdigest()
    if confirmed_hash is not None and payload_error is None and payload_hash != confirmed_hash:
        raise ElsterError(MESSAGE_CHANGED)
    # Protokolliert wird, was ins Archiv gehört; Anhänge stehen dort als Verweis auf den Beleg.
    stored_xml, stored_hash = payload_xml, payload_hash
    if declaration.archive is not None and transport == "eric" and payload_error is None:
        stored_xml = declaration.archive(payload_xml, payload_hash)
        stored_hash = hashlib.sha256(stored_xml.encode("utf-8")).hexdigest()
    certificate: CertificateMaterial | None = None
    if transport == "eric" and payload_error is None:
        try:
            certificate = _company_certificate_material(session, record.company_id, config)
        except ElsterError as exc:
            payload_error = str(exc)
    if is_filing and payload_error is None and not _is_production_instance(config):
        # Eine Testinstanz gibt nie eine echte Meldung ab, auch nicht auf Wunsch des Aufrufers.
        payload_error = "Production submissions require ELSTER_ENVIRONMENT=production."
    effective_certificate_alias = (
        certificate_alias
        or (certificate.alias if certificate else None)
        or str(config.get("ELSTER_CERTIFICATE_ALIAS") or "")
        or None
    )
    transport_adapter = _transport_adapter(
        transport=transport,
        certificate_alias=effective_certificate_alias,
        config=config,
        certificate=certificate,
    )
    try:
        if payload_error is not None:
            raise ElsterError(payload_error)
        result = transport_adapter.transmit(
            payload_xml=payload_xml, payload_hash=payload_hash, declaration=declaration
        )
    except ElsterError as exc:
        submission = _record_submission(
            session=session,
            declaration=declaration,
            environment=environment,
            transport=transport,
            certificate_alias=effective_certificate_alias,
            payload_hash=stored_hash,
            payload_xml=stored_xml,
            status="failed",
            response_protocol=str(exc),
            transfer_ticket=None,
            changed_by=changed_by,
        )
        session.commit()
        session.refresh(submission)
        raise ElsterError(f"{exc} Submission {submission.id} was recorded as failed.") from exc

    submission = _record_submission(
        session=session,
        declaration=declaration,
        environment=environment,
        transport=transport,
        certificate_alias=effective_certificate_alias,
        payload_hash=stored_hash,
        payload_xml=stored_xml,
        status=result.status,
        response_protocol=result.response_protocol,
        transfer_ticket=result.transfer_ticket,
        changed_by=changed_by,
    )
    if result.status != "transmitted":
        session.commit()
        session.refresh(submission)
        return submission

    # Testfälle sind nicht abgegeben. Nur der Mock der Umsatzsteuer setzt den Status seit jeher.
    if is_filing or (transport == "mock" and isinstance(record, VatReturn)):
        record.status = "uebermittelt"
        session.flush()

    log_audit_event(
        session=session,
        tenant_id=record.tenant_id,
        company_id=record.company_id,
        entity_type=declaration.entity_type,
        entity_id=str(record.id),
        action="elster_transmitted",
        changed_by=changed_by,
        payload={
            "submission_id": submission.id,
            "environment": submission.environment,
            "transport": submission.transport,
            "transfer_ticket": submission.transfer_ticket,
        },
    )
    session.commit()
    session.refresh(submission)
    return submission


def _is_production_instance(config: Mapping[str, object]) -> bool:
    return str(config.get("ELSTER_ENVIRONMENT") or "").strip().lower() == "production"


def filed_submission(
    session: Session,
    record: VatReturn
    | ZmReturn
    | WageTaxReturn
    | IncomeTaxReturn
    | EBalanceSheet
    | TaxOfficeMessage,
) -> ElsterSubmission | None:
    """Die angenommene echte Übermittlung dieses Snapshots, falls es sie gibt."""
    reference = {
        VatReturn: ElsterSubmission.vat_return_id,
        ZmReturn: ElsterSubmission.zm_return_id,
        WageTaxReturn: ElsterSubmission.wage_tax_return_id,
        IncomeTaxReturn: ElsterSubmission.income_tax_return_id,
        EBalanceSheet: ElsterSubmission.e_balance_sheet_id,
        TaxOfficeMessage: ElsterSubmission.tax_office_message_id,
    }[type(record)]
    return session.scalars(
        select(ElsterSubmission)
        .where(
            reference == record.id,
            ElsterSubmission.transport == "eric",
            ElsterSubmission.environment == "production",
            ElsterSubmission.status == "transmitted",
        )
        .order_by(ElsterSubmission.id)
        .limit(1)
    ).first()


def preflight_vat_return(
    *,
    session: Session,
    vat_return_id: int,
    environment: str,
    transport: str,
    requested_by: str | None = None,
    certificate_alias: str | None = None,
    config: Mapping[str, object] | None = None,
    annual_inputs: Mapping[str, object] | None = None,
) -> dict[str, object]:
    """Prüft ohne zu senden; ERiC läuft nur, wenn ``requested_by`` die Hinweise bestätigt hat.

    Fehlt bei der Jahreserklärung das Vorauszahlungssoll, rechnet die Prüfung mit dem Vorschlag
    aus den festgehaltenen Voranmeldungen; zum Senden muss es angegeben werden.
    """
    vat_return = session.get(VatReturn, vat_return_id)
    if vat_return is None:
        environment, transport, errors = _checked_mode(environment, transport)
        return {
            "ok": False,
            "errors": [*errors, "VAT return not found."],
            "warnings": [],
            "vat_return_id": vat_return_id,
            "environment": environment,
            "transport": transport,
            "certificate_alias": certificate_alias,
            "payload_hash": None,
            "payload_size": 0,
            "period_label": None,
            "readiness": elster_readiness(config or {}),
        }

    payload = _payload_diagnostics(build_ustva_payload(vat_return))
    errors = _vat_payload_errors(vat_return, payload)
    inputs = AnnualInputs()
    annual: dict[str, object] | None = None
    if transport.strip().lower() == "eric" and is_annual_vat_return(vat_return):
        try:
            inputs, annual = _annual_overview(session, vat_return, annual_inputs)
        except ElsterError as exc:
            errors.append(str(exc))
    result = _preflight(
        session=session,
        declaration=vat_declaration(vat_return, inputs),
        environment=environment,
        transport=transport,
        requested_by=requested_by,
        certificate_alias=certificate_alias,
        config=config,
        extra_errors=errors,
    )
    return {
        **result,
        "payload": payload,
        "declaration_type": vat_return_kind_from_label(vat_return.period_label),
        "annual": annual,
    }


def _vat_payload_errors(vat_return: VatReturn, payload: Mapping[str, object]) -> list[str]:
    errors: list[str] = []
    if payload["root_tag"] != ELSTER_PAYLOAD_ROOT:
        errors.append("ELSTER payload root is invalid.")
    if payload["version"] != ELSTER_PAYLOAD_VERSION:
        errors.append("ELSTER payload version is invalid.")
    if payload["procedure"] != vat_return_elster_procedure(vat_return):
        errors.append("ELSTER payload procedure is invalid.")
    if payload["period_label"] != vat_return.period_label:
        errors.append("ELSTER payload period does not match the VAT return.")
    if payload["date_from"] != vat_return.date_from.isoformat():
        errors.append("ELSTER payload start date does not match the UStVA.")
    if payload["date_to"] != vat_return.date_to.isoformat():
        errors.append("ELSTER payload end date does not match the UStVA.")
    if payload["kennzahlen_count"] == 0:
        errors.append("ELSTER payload contains no Kennzahlen.")
    if "83" not in payload["kennzahl_codes"]:
        errors.append("ELSTER payload must contain Kennzahl 83.")
    return errors


def preflight_zm_return(
    *,
    session: Session,
    zm_return_id: int,
    environment: str,
    transport: str,
    requested_by: str | None = None,
    certificate_alias: str | None = None,
    config: Mapping[str, object] | None = None,
) -> dict[str, object]:
    """Prüft eine festgehaltene Zusammenfassende Meldung, ohne zu senden."""
    zm_return = session.get(ZmReturn, zm_return_id)
    if zm_return is None:
        raise ElsterError("ZM return not found.")
    return _preflight(
        session=session,
        declaration=zm_declaration(session, zm_return),
        environment=environment,
        transport=transport,
        requested_by=requested_by,
        certificate_alias=certificate_alias,
        config=config,
    )


def preflight_wage_tax_return(
    *,
    session: Session,
    wage_tax_return_id: int,
    environment: str,
    transport: str,
    requested_by: str | None = None,
    certificate_alias: str | None = None,
    config: Mapping[str, object] | None = None,
) -> dict[str, object]:
    """Prüft eine festgehaltene Lohnsteuer-Anmeldung, ohne zu senden."""
    wage_tax_return = session.get(WageTaxReturn, wage_tax_return_id)
    if wage_tax_return is None:
        raise ElsterError("Wage tax return not found.")
    return _preflight(
        session=session,
        declaration=wage_tax_declaration(session, wage_tax_return),
        environment=environment,
        transport=transport,
        requested_by=requested_by,
        certificate_alias=certificate_alias,
        config=config,
    )


def preflight_trade_tax_return(
    *,
    session: Session,
    income_tax_return_id: int,
    environment: str,
    transport: str,
    requested_by: str | None = None,
    certificate_alias: str | None = None,
    config: Mapping[str, object] | None = None,
) -> dict[str, object]:
    """Prüft eine festgehaltene Gewerbesteuererklärung, ohne zu senden."""
    income_tax_return = _check_income_tax_return(
        session.get(IncomeTaxReturn, income_tax_return_id), TAX_TYPE_TRADE_TAX, GEWST_DISPLAY_NAME
    )
    return _preflight(
        session=session,
        declaration=trade_tax_declaration(session, income_tax_return),
        environment=environment,
        transport=transport,
        requested_by=requested_by,
        certificate_alias=certificate_alias,
        config=config,
    )


def preflight_corporate_tax_return(
    *,
    session: Session,
    income_tax_return_id: int,
    environment: str,
    transport: str,
    requested_by: str | None = None,
    certificate_alias: str | None = None,
    config: Mapping[str, object] | None = None,
) -> dict[str, object]:
    """Prüft eine festgehaltene Körperschaftsteuererklärung, ohne zu senden."""
    income_tax_return = _check_income_tax_return(
        session.get(IncomeTaxReturn, income_tax_return_id),
        TAX_TYPE_CORPORATE_INCOME,
        KST_DISPLAY_NAME,
    )
    return _preflight(
        session=session,
        declaration=corporate_tax_declaration(session, income_tax_return),
        environment=environment,
        transport=transport,
        requested_by=requested_by,
        certificate_alias=certificate_alias,
        config=config,
    )


def preflight_e_balance_sheet(
    *,
    session: Session,
    e_balance_sheet_id: int,
    environment: str,
    transport: str,
    requested_by: str | None = None,
    certificate_alias: str | None = None,
    config: Mapping[str, object] | None = None,
) -> dict[str, object]:
    """Prüft eine festgehaltene E-Bilanz, ohne zu senden."""
    sheet = session.get(EBalanceSheet, e_balance_sheet_id)
    if sheet is None:
        raise ElsterError("E-balance sheet not found.")
    return _preflight(
        session=session,
        declaration=e_balance_declaration(session, sheet),
        environment=environment,
        transport=transport,
        requested_by=requested_by,
        certificate_alias=certificate_alias,
        config=config,
    )


def preflight_tax_office_message(
    *,
    session: Session,
    tax_office_message_id: int,
    environment: str,
    transport: str,
    requested_by: str | None = None,
    certificate_alias: str | None = None,
    config: Mapping[str, object] | None = None,
) -> dict[str, object]:
    """Vorschau einer Nachricht: prüft, was gesendet würde, ohne zu senden."""
    message = session.get(TaxOfficeMessage, tax_office_message_id)
    if message is None:
        raise ElsterError("Tax office message not found.")
    result = _preflight(
        session=session,
        declaration=message_declaration(message),
        environment=environment,
        transport=transport,
        requested_by=requested_by,
        certificate_alias=certificate_alias,
        config=config,
        # Über ERiC meldet sie der Datensatz selbst.
        extra_errors=message_problems(message) if transport.strip().lower() == "mock" else None,
    )
    return {
        **result,
        "content": message.content,
        "attachments": [
            {
                "document_id": item.document_id,
                "name": item.name,
                "file_size_bytes": item.file_size_bytes,
                "file_sha256": item.file_sha256,
            }
            for item in message.attachments
        ],
        "notices": message_notices(session, message),
    }


def _preflight(
    *,
    session: Session,
    declaration: ElsterDeclaration,
    environment: str,
    transport: str,
    requested_by: str | None,
    certificate_alias: str | None,
    config: Mapping[str, object] | None,
    extra_errors: list[str] | None = None,
) -> dict[str, object]:
    """Gemeinsame Prüfung aller Meldungen: Bereitschaft, Abgabe, Datensatz, ERiC."""
    config = config or {}
    environment, transport, errors = _checked_mode(environment, transport)
    record = declaration.record
    is_filing = transport == "eric" and environment == "production"
    payload_bytes = declaration.build_internal().encode("utf-8")
    readiness = elster_readiness(config, _company_certificate_status(session, record.company_id))
    warnings = list(readiness["warnings"])
    if transport == "eric" and not readiness["eric_transport_available"]:
        errors.append("ERiC transport is not configured.")
    if environment == "production" and not readiness["production_ready"]:
        errors.append("Production ELSTER is not ready.")
    if environment != readiness["environment"]:
        warnings.append("Requested ELSTER environment differs from configured environment.")
    if record.status == "uebermittelt":
        warnings.append(f"{declaration.display_name} was already transmitted.")
    if is_filing and filed_submission(session, record) is not None:
        errors.append(declaration.already_filed_message)
    errors.extend(extra_errors or [])
    max_payload_bytes = int(config.get("ELSTER_MAX_PAYLOAD_BYTES") or 0)
    if max_payload_bytes and len(payload_bytes) > max_payload_bytes:
        errors.append("ELSTER payload exceeds ELSTER_MAX_PAYLOAD_BYTES.")
    if declaration.blocked:
        errors.append(declaration.blocked)
    elif is_filing and declaration.filing_error:
        errors.append(declaration.filing_error)
    elster_xml_info: dict[str, object] | None = None
    eric_validation: dict[str, object] | None = None
    if transport == "eric":
        notice_missing = eric_notice_missing(session, requested_by, config)
        if notice_missing:
            errors.append(NOTICE_REQUIRED_MESSAGE)
        elster_xml_info, eric_validation = _preflight_elster_xml(
            declaration=declaration,
            environment=environment,
            certificate_alias=certificate_alias,
            readiness=readiness,
            config=config,
            errors=errors,
            run_eric=not notice_missing and not declaration.blocked,
        )

    return {
        "ok": not errors,
        "errors": errors,
        "warnings": warnings,
        declaration.reference: record.id,
        "environment": environment,
        "transport": transport,
        "certificate_alias": certificate_alias or readiness.get("certificate_alias"),
        "payload_hash": hashlib.sha256(payload_bytes).hexdigest(),
        "payload_size": len(payload_bytes),
        "period_label": declaration.period_label,
        "readiness": readiness,
        "elster_xml": elster_xml_info,
        "eric_validation": eric_validation,
    }


def _annual_overview(
    session: Session, vat_return: VatReturn, values: Mapping[str, object] | None
) -> tuple[AnnualInputs, dict[str, object]]:
    """Angaben und Werte der Jahreserklärung, wie ELSTER sie erhält."""
    given = _annual_inputs(values)
    proposal = advance_payments_proposal(session, vat_return)
    inputs = given
    if given.advance_payments is None:
        inputs = replace(given, advance_payments=Decimal(str(proposal["amount"])))
    overview: dict[str, object] = {
        "inputs": inputs.as_json(),
        "advance_payments_given": given.advance_payments is not None,
        "advance_payments_proposal": proposal,
        "rows": [],
        "tax_deviation": None,
    }
    try:
        figures = annual_figures(vat_return, inputs)
    except ElsterXmlError:
        # Den Grund meldet der Bau des Datensatzes.
        return inputs, overview
    overview["rows"] = figures.rows
    overview["tax_deviation"] = str(figures.tax_deviation)
    return inputs, overview


def _preflight_elster_xml(
    *,
    declaration: ElsterDeclaration,
    environment: str,
    certificate_alias: str | None,
    readiness: Mapping[str, object],
    config: Mapping[str, object],
    errors: list[str],
    run_eric: bool,
) -> tuple[dict[str, object], dict[str, object] | None]:
    """Baut den ElsterXML-Datensatz und prüft ihn – falls ERiC eingebunden ist – lokal."""
    try:
        elster_xml = declaration.build_xml(
            elster_xml_options(environment=environment, config=config)
        )
    except ElsterXmlError as exc:
        errors.append(str(exc))
        return {"ok": False, "error": str(exc)}, None
    elster_bytes = elster_xml.encode("utf-8")
    elster_hash = hashlib.sha256(elster_bytes).hexdigest()
    info: dict[str, object] = {
        "ok": True,
        "datenart_version": declaration.datenart_version,
        "testmerker": environment != "production",
        "payload_hash": elster_hash,
        "payload_size": len(elster_bytes),
    }
    if not run_eric or not readiness.get("eric_validation_available"):
        return info, None
    adapter = _transport_adapter(
        transport="eric", certificate_alias=certificate_alias, config=config
    )
    try:
        response = adapter.validate(
            payload_xml=elster_xml, payload_hash=elster_hash, declaration=declaration
        )
    except ElsterError as exc:
        errors.append(f"ERiC-Prüfung nicht möglich: {exc}")
        return info, {"status": "error", "response_protocol": str(exc), "findings": [], "hints": []}
    findings = [str(item) for item in response.get("findings") or []]
    validation = {
        "status": str(response.get("status") or ""),
        "eric_code": response.get("eric_code"),
        "response_protocol": str(response.get("response_protocol") or ""),
        "findings": findings,
        # Verhindern das Senden nicht, z. B. eine unschlüssige USt-IdNr.
        "hints": [str(item) for item in response.get("hints") or []],
    }
    if validation["status"] != "validated":
        detail = "; ".join(findings) or validation["response_protocol"]
        errors.append(f"ERiC-Prüfung fehlgeschlagen: {detail}")
    return info, validation


def retry_elster_submission(
    *,
    session: Session,
    submission_id: int,
    changed_by: str,
    config: Mapping[str, object] | None = None,
) -> ElsterSubmission:
    """Wiederholt einen gescheiterten Versuch mit denselben Angaben."""
    submission = session.get(ElsterSubmission, submission_id)
    if submission is None:
        raise ElsterError("ELSTER submission not found.")
    if submission.status != "failed":
        raise ElsterError("Only failed ELSTER submissions can be retried.")
    if submission.tax_office_message_id is not None:
        raise ElsterError(
            "Nachrichten ans Finanzamt lassen sich nur über Vorschau und Bestätigung erneut senden."
        )
    repeated = {
        "session": session,
        "environment": submission.environment,
        "transport": submission.transport,
        "certificate_alias": submission.certificate_alias,
        "changed_by": changed_by,
        "config": config,
    }
    if submission.zm_return_id is not None:
        return submit_zm_return(zm_return_id=submission.zm_return_id, **repeated)
    if submission.wage_tax_return_id is not None:
        return submit_wage_tax_return(
            wage_tax_return_id=submission.wage_tax_return_id, **repeated
        )
    if submission.income_tax_return_id is not None:
        submit = (
            submit_corporate_tax_return
            if submission.procedure == ELSTER_PROCEDURE_KST
            else submit_trade_tax_return
        )
        return submit(income_tax_return_id=submission.income_tax_return_id, **repeated)
    if submission.e_balance_sheet_id is not None:
        return submit_e_balance_sheet(
            e_balance_sheet_id=submission.e_balance_sheet_id, **repeated
        )
    return submit_vat_return(
        vat_return_id=submission.vat_return_id,
        annual_inputs=submission.annual_inputs,
        **repeated,
    )


def _record_submission(
    *,
    session: Session,
    declaration: ElsterDeclaration,
    environment: str,
    transport: str,
    certificate_alias: str | None,
    payload_hash: str,
    payload_xml: str,
    status: str,
    response_protocol: str | None,
    transfer_ticket: str | None,
    changed_by: str,
) -> ElsterSubmission:
    record = declaration.record
    submission = ElsterSubmission(
        tenant_id=record.tenant_id,
        company_id=record.company_id,
        procedure=declaration.procedure,
        environment=environment,
        status=status,
        transport=transport,
        certificate_alias=certificate_alias,
        payload_hash=payload_hash,
        payload_xml=payload_xml,
        annual_inputs=declaration.inputs if transport == "eric" else None,
        response_protocol=response_protocol,
        transfer_ticket=transfer_ticket,
        submitted_at=datetime.now(timezone.utc) if status == "transmitted" else None,
        created_by=changed_by,
        **{declaration.reference: record.id},
    )
    session.add(submission)
    session.flush()

    log_audit_event(
        session=session,
        tenant_id=submission.tenant_id,
        company_id=submission.company_id,
        entity_type="elster_submission",
        entity_id=str(submission.id),
        action=status,
        changed_by=changed_by,
        payload={
            "procedure": submission.procedure,
            "environment": submission.environment,
            "transport": submission.transport,
            "status": submission.status,
            declaration.reference: record.id,
            "period_label": declaration.period_label,
            "payload_hash": submission.payload_hash,
            "transfer_ticket": submission.transfer_ticket,
        },
    )
    if status in {"transmitted", "failed"}:
        notify_elster_submission(
            session,
            company_id=submission.company_id,
            document=declaration.display_name,
            period_label=declaration.period_label,
            status=status,
        )
    return submission


def list_elster_submissions(
    *,
    session: Session,
    company_id: int,
    vat_return_id: int | None = None,
    zm_return_id: int | None = None,
    wage_tax_return_id: int | None = None,
    income_tax_return_id: int | None = None,
    e_balance_sheet_id: int | None = None,
    tax_office_message_id: int | None = None,
    status: str | None = None,
    transport: str | None = None,
    environment: str | None = None,
) -> list[ElsterSubmission]:
    status = status.strip().lower() if status else None
    transport = transport.strip().lower() if transport else None
    environment = environment.strip().lower() if environment else None
    if status is not None and status not in ELSTER_STATUSES:
        raise ElsterError("status must be 'created', 'transmitted' or 'failed'.")
    if transport is not None and transport not in ELSTER_TRANSPORTS:
        raise ElsterError("transport must be 'mock' or 'eric'.")
    if environment is not None and environment not in ELSTER_ENVIRONMENTS:
        raise ElsterError("environment must be 'test' or 'production'.")

    stmt = (
        select(ElsterSubmission)
        .where(ElsterSubmission.company_id == company_id)
        .order_by(ElsterSubmission.created_at.desc(), ElsterSubmission.id.desc())
    )
    if vat_return_id is not None:
        stmt = stmt.where(ElsterSubmission.vat_return_id == vat_return_id)
    if zm_return_id is not None:
        stmt = stmt.where(ElsterSubmission.zm_return_id == zm_return_id)
    if wage_tax_return_id is not None:
        stmt = stmt.where(ElsterSubmission.wage_tax_return_id == wage_tax_return_id)
    if income_tax_return_id is not None:
        stmt = stmt.where(ElsterSubmission.income_tax_return_id == income_tax_return_id)
    if e_balance_sheet_id is not None:
        stmt = stmt.where(ElsterSubmission.e_balance_sheet_id == e_balance_sheet_id)
    if tax_office_message_id is not None:
        stmt = stmt.where(ElsterSubmission.tax_office_message_id == tax_office_message_id)
    if status is not None:
        stmt = stmt.where(ElsterSubmission.status == status)
    if transport is not None:
        stmt = stmt.where(ElsterSubmission.transport == transport)
    if environment is not None:
        stmt = stmt.where(ElsterSubmission.environment == environment)
    return session.execute(stmt).scalars().all()


def elster_submission_summary(*, session: Session, company_id: int) -> dict[str, object]:
    submissions = list_elster_submissions(session=session, company_id=company_id)
    by_status = {status: 0 for status in sorted(ELSTER_STATUSES)}
    by_transport = {transport: 0 for transport in sorted(ELSTER_TRANSPORTS)}
    by_environment = {environment: 0 for environment in sorted(ELSTER_ENVIRONMENTS)}
    for submission in submissions:
        by_status[submission.status] = by_status.get(submission.status, 0) + 1
        by_transport[submission.transport] = by_transport.get(submission.transport, 0) + 1
        by_environment[submission.environment] = (
            by_environment.get(submission.environment, 0) + 1
        )

    latest = submissions[0] if submissions else None
    return {
        "company_id": company_id,
        "total": len(submissions),
        "by_status": by_status,
        "by_transport": by_transport,
        "by_environment": by_environment,
        "latest": {
            "id": latest.id,
            "status": latest.status,
            "transport": latest.transport,
            "environment": latest.environment,
            "created_at": latest.created_at.isoformat(),
        }
        if latest is not None
        else None,
    }


def get_elster_submission(
    *, session: Session, submission_id: int
) -> ElsterSubmission | None:
    return session.get(ElsterSubmission, submission_id)


def elster_payload_filename(submission: ElsterSubmission) -> str:
    period_label = submission.period_label.replace("/", "-").replace(" ", "")
    return f"elster-{submission.procedure}-{period_label}-{submission.id}.xml"


def elster_payload_hash_matches(submission: ElsterSubmission) -> bool:
    payload_hash = hashlib.sha256(submission.payload_xml.encode("utf-8")).hexdigest()
    return payload_hash == submission.payload_hash


def _payload_diagnostics(payload_xml: str) -> dict[str, object]:
    root = ET.fromstring(payload_xml)
    declaration = root.find("VatReturn")
    kennzahlen = declaration.find("Kennzahlen") if declaration is not None else None
    kennzahl_items = list(kennzahlen) if kennzahlen is not None else []
    return {
        "root_tag": root.tag,
        "version": root.attrib.get("version"),
        "procedure": root.attrib.get("procedure"),
        "declaration_type": declaration.findtext("DeclarationType")
        if declaration is not None
        else None,
        "period_label": declaration.findtext("Period") if declaration is not None else None,
        "date_from": declaration.findtext("DateFrom") if declaration is not None else None,
        "date_to": declaration.findtext("DateTo") if declaration is not None else None,
        "kennzahlen_count": len(kennzahl_items),
        "kennzahl_codes": [str(item.attrib.get("code")) for item in kennzahl_items],
    }


def elster_eric_transport(
    session: Session, company_id: int, config: Mapping[str, object]
) -> EricElsterTransport:
    """ERiC-Transport mit dem Zertifikat der Gesellschaft, sonst dem der Instanz."""
    certificate = _company_certificate_material(session, company_id, config)
    return _transport_adapter(
        transport="eric",
        certificate_alias=certificate.alias if certificate else None,
        config=config,
        certificate=certificate,
    )


def _transport_adapter(
    *,
    transport: str,
    certificate_alias: str | None,
    config: Mapping[str, object],
    certificate: CertificateMaterial | None = None,
) -> ElsterTransport:
    if transport == "mock":
        return MockElsterTransport()
    return EricElsterTransport(
        eric_library_path=str(config.get("ELSTER_ERIC_LIBRARY_PATH") or "") or None,
        certificate_path=str(config.get("ELSTER_CERTIFICATE_PATH") or "") or None,
        certificate_pin=certificate.pin
        if certificate
        else str(config.get("ELSTER_CERTIFICATE_PIN") or "") or None,
        certificate_content=certificate.content if certificate else None,
        log_dir=str(config.get("ELSTER_ERIC_LOG_DIR") or "") or None,
        certificate_alias=certificate_alias
        or str(config.get("ELSTER_CERTIFICATE_ALIAS") or "")
        or None,
        eric_command=str(config.get("ELSTER_ERIC_COMMAND") or "") or None,
        timeout_seconds=int(config.get("ELSTER_ERIC_TIMEOUT_SECONDS") or 60),
    )
