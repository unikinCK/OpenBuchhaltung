"""Zugang für Abrufe bei ELSTER (Postfach, Steuerkonto): Voraussetzungen und Serveranfrage."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass

from sqlalchemy.orm import Session

from app.services.elster import (
    ElsterError,
    ElsterNoticeRequiredError,
    EricElsterTransport,
    elster_eric_transport,
    elster_readiness,
    elster_xml_options,
)
from app.services.elster_certificates import (
    get_company_elster_certificate,
    serialize_company_elster_certificate,
)
from app.services.elster_notices import NOTICE_REQUIRED_MESSAGE, eric_notice_missing
from domain.models import Company


@dataclass(frozen=True, slots=True)
class ElsterAccess:
    company: Company
    environment: str
    transport: EricElsterTransport
    config: Mapping[str, object]
    changed_by: str

    @property
    def options(self):
        return elster_xml_options(environment=self.environment, config=self.config)

    def request(self, payload_xml: str, *, datenart_version: str, service: str) -> str:
        """Sendet die Anfrage und liefert die Antwort des Servers, auch eine ablehnende."""
        response = self.transport.execute(
            mode="send", payload_xml=payload_xml, datenart_version=datenart_version
        )
        xml = str(response.get("server_response_xml") or "")
        # Bei abgelehnten Anfragen steht der Grund in der Antwort des Servers.
        if response.get("status") != "transmitted" and "<" not in xml:
            raise ElsterError(
                f"{service} nicht erreichbar: {response.get('response_protocol') or 'Fehler'}"
            )
        if not xml:
            raise ElsterError(f"Der ERiC-Aufruf hat keine Antwort geliefert ({service}).")
        return xml


def open_elster_access(
    session: Session,
    company_id: int,
    changed_by: str,
    config: Mapping[str, object],
    *,
    notice_user: str | None = None,
) -> ElsterAccess:
    """``notice_user``: wessen Bestätigung der ELSTER-Hinweise gilt, wenn ``changed_by`` kein
    Benutzername ist (automatischer Abruf im Namen dessen, der ihn eingeschaltet hat)."""
    company = session.get(Company, company_id)
    if company is None:
        raise ElsterError("Gesellschaft nicht gefunden.")
    status = serialize_company_elster_certificate(
        get_company_elster_certificate(session, company_id), company_id=company_id
    )
    readiness = elster_readiness(config, status)
    if not readiness["eric_validation_available"]:
        raise ElsterError(
            "Der Abruf braucht ERiC und die Hersteller-ID; beides richtet der Betreiber ein."
        )
    if eric_notice_missing(session, notice_user or changed_by, config):
        raise ElsterNoticeRequiredError(NOTICE_REQUIRED_MESSAGE)
    if not readiness["certificate_exists"]:
        raise ElsterError("Für diese Gesellschaft fehlt ein gültiges ELSTER-Zertifikat.")
    return ElsterAccess(
        company=company,
        environment=str(readiness["environment"]),
        transport=elster_eric_transport(session, company_id, config),
        config=config,
        changed_by=changed_by,
    )
