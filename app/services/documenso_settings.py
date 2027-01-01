"""Einstellungen der Documenso-Anbindung: Umgebungsvariablen vor Datenbank (ADR-014).

Der globale Administrator pflegt Adressen, API-Token und Webhook-Geheimnis in der Verwaltung, per
REST oder MCP. Sie gelten für die ganze Installation; Mandanten-Administratoren haben deshalb
keinen Zugriff. Gelesen wird bei jeder Anfrage aus der Datenbank – eine Änderung wirkt sofort in
allen Gunicorn-Workern.

Rangfolge, je Feld: Eine gesetzte ``DOCUMENSO_*``-Variable geht vor, das Feld ist dann in der
Oberfläche gesperrt. Ausnahme: ``DOCUMENSO_API_TOKEN`` zählt nur zusammen mit ``DOCUMENSO_URL``.
Sonst ginge ein Token des Betreibers an eine Adresse, die jemand in der Oberfläche eingetragen hat.
Aus demselben Grund verlangt eine neue Adresse auch den Token neu.

Token und Geheimnis liegen Fernet-verschlüsselt vor (Schlüssel aus ``SECRET_KEY`` abgeleitet) und
werden nie wieder ausgegeben; ein erzeugtes Webhook-Geheimnis liefert :func:`update_settings`
genau einmal zurück.
"""

from __future__ import annotations

import base64
import logging
import secrets
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any
from urllib.parse import urlsplit

from cryptography.fernet import Fernet, InvalidToken
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.kdf.hkdf import HKDF
from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.services import documenso
from app.services.audit_log import log_audit_event
from app.services.documenso import DocumensoConfig, DocumensoError, checked_base_url
from app.services.documents import OPEN_SIGNATURE_STATUSES
from app.services.mcp_client import McpClientError, check_outbound_url, is_internal_url, origin
from domain.models import DocumensoSettings, DocumentSignature, Tenant

security_logger = logging.getLogger("openbuchhaltung.security")
logger = logging.getLogger(__name__)

SETTINGS_ID = 1
SOURCE_ENVIRONMENT = "environment"
SOURCE_DATABASE = "database"

ENV_BASE_URL = "DOCUMENSO_URL"
ENV_PUBLIC_URL = "DOCUMENSO_PUBLIC_URL"
ENV_API_TOKEN = "DOCUMENSO_API_TOKEN"
ENV_WEBHOOK_SECRET = "DOCUMENSO_WEBHOOK_SECRET"

FIELDS = ("base_url", "public_url", "api_token", "webhook_secret")
FIELD_LABELS = {
    "base_url": "Die interne Adresse",
    "public_url": "Die öffentliche Adresse",
    "api_token": "Der API-Token",
    "webhook_secret": "Das Webhook-Geheimnis",
}
_ENV_NAMES = {
    "base_url": ENV_BASE_URL,
    "public_url": ENV_PUBLIC_URL,
    "api_token": ENV_API_TOKEN,
    "webhook_secret": ENV_WEBHOOK_SECRET,
}

MAX_URL_LENGTH = 500
MAX_SECRET_LENGTH = 1000
MIN_WEBHOOK_SECRET_LENGTH = 16

WEBHOOK_PATH = "/api/v1/document-signatures/webhook"
# Dienstnamen und Port aus docker-compose.production.yml und docker-compose.documenso.yml.
COMPOSE_DOCUMENSO_HOST = "documenso"
COMPOSE_WEBHOOK_URL = f"http://app:8000{WEBHOOK_PATH}"
WEBHOOK_EVENTS = (
    "document.sent",
    "document.recipient.completed",
    "document.completed",
    "document.rejected",
    "document.cancelled",
)

_HKDF_INFO = b"openbuchhaltung:documenso-settings:v1"


class DocumensoSettingsError(ValueError):
    """Ungültige oder durch die Umgebung vorgegebene Einstellung."""


# ---------------------------------------------------------------------------
# Verschlüsselung
# ---------------------------------------------------------------------------


def _fernet(app_config: Mapping[str, Any]) -> Fernet:
    secret = app_config.get("SECRET_KEY")
    if not secret:
        raise DocumensoSettingsError(
            "SECRET_KEY fehlt – Zugangsdaten können nicht verschlüsselt werden."
        )
    derived = HKDF(algorithm=hashes.SHA256(), length=32, salt=None, info=_HKDF_INFO).derive(
        str(secret).encode("utf-8")
    )
    return Fernet(base64.urlsafe_b64encode(derived))


def _encrypt(app_config: Mapping[str, Any], value: str) -> str:
    return _fernet(app_config).encrypt(value.encode("utf-8")).decode("ascii")


def _decrypt(app_config: Mapping[str, Any], token: str | None) -> str:
    """Klartext; leer, wenn nichts hinterlegt oder nicht lesbar (``SECRET_KEY`` geändert)."""
    if not token:
        return ""
    try:
        return _fernet(app_config).decrypt(token.encode("ascii")).decode("utf-8")
    except (InvalidToken, ValueError):
        logger.warning("Documenso-Zugangsdaten sind nicht entschlüsselbar (SECRET_KEY geändert?).")
        return ""


# ---------------------------------------------------------------------------
# Wirksame Einstellungen
# ---------------------------------------------------------------------------


def _env(app_config: Mapping[str, Any], name: str) -> str:
    return str(app_config.get(name) or "").strip()


def environment_values(app_config: Mapping[str, Any]) -> dict[str, str]:
    """Durch Umgebungsvariablen vorgegebene Felder."""
    values = {field: _env(app_config, name) for field, name in _ENV_NAMES.items()}
    if not values["base_url"]:
        values["api_token"] = ""
    return {field: value for field, value in values.items() if value}


@dataclass(frozen=True, slots=True)
class EffectiveSettings:
    base_url: str
    public_url: str
    api_token: str
    webhook_secret: str
    sources: dict[str, str]

    @property
    def enabled(self) -> bool:
        return bool(self.base_url and self.api_token)


def _load_row(session: Session, *, lock: bool = False) -> DocumensoSettings | None:
    query = select(DocumensoSettings).where(DocumensoSettings.id == SETTINGS_ID)
    if lock:
        query = query.with_for_update().execution_options(populate_existing=True)
    return session.scalar(query)


def _resolve(row: DocumensoSettings | None, app_config: Mapping[str, Any]) -> EffectiveSettings:
    environment = environment_values(app_config)
    stored = {} if row is None else {
        "base_url": row.base_url or "",
        "public_url": row.public_url or "",
        "api_token": "" if "api_token" in environment else _decrypt(
            app_config, row.api_token_encrypted
        ),
        "webhook_secret": "" if "webhook_secret" in environment else _decrypt(
            app_config, row.webhook_secret_encrypted
        ),
    }
    sources = {field: SOURCE_DATABASE for field, value in stored.items() if value}
    sources |= dict.fromkeys(environment, SOURCE_ENVIRONMENT)
    values = dict.fromkeys(FIELDS, "") | stored | environment
    return EffectiveSettings(**values, sources=sources)


def effective_settings(session: Session, app_config: Mapping[str, Any]) -> EffectiveSettings:
    return _resolve(_load_row(session), app_config)


def signing_enabled(session: Session, app_config: Mapping[str, Any]) -> bool:
    """Ob Unterschriften eingerichtet sind; ohne Datenbankabfrage, wenn die Umgebung genügt."""
    environment = environment_values(app_config)
    if "base_url" in environment and "api_token" in environment:
        return True
    return effective_settings(session, app_config).enabled


def webhook_secret(session: Session, app_config: Mapping[str, Any]) -> str:
    return _env(app_config, ENV_WEBHOOK_SECRET) or effective_settings(
        session, app_config
    ).webhook_secret


def _config(settings: EffectiveSettings) -> DocumensoConfig:
    if not settings.enabled:
        raise DocumensoError(
            "Unterschriften sind nicht eingerichtet: Adresse und API-Token unter Verwaltung → "
            f"Documenso eintragen oder {ENV_BASE_URL} und {ENV_API_TOKEN} setzen."
        )

    def label(field: str) -> str:
        if settings.sources.get(field) == SOURCE_ENVIRONMENT:
            return _ENV_NAMES[field]
        return FIELD_LABELS[field]

    base_url = checked_base_url(settings.base_url, label("base_url"))
    if settings.sources["base_url"] == SOURCE_DATABASE:
        # Erneut prüfen: Der Name kann seit dem Speichern auf ein anderes Ziel zeigen.
        try:
            check_outbound_url(base_url)
        except McpClientError as exc:
            raise DocumensoError("Die Adresse von Documenso ist nicht zulässig.") from exc
    return DocumensoConfig(
        base_url=base_url,
        public_url=checked_base_url(settings.public_url, label("public_url"))
        if settings.public_url
        else base_url,
        api_token=settings.api_token,
    )


def load_client(session: Session, app_config: Mapping[str, Any]) -> documenso.DocumensoClient:
    """Client mit den wirksamen Einstellungen; :class:`DocumensoError`, wenn sie nicht genügen."""
    return documenso.build_client(_config(effective_settings(session, app_config)))


def check_connection(session: Session, app_config: Mapping[str, Any]) -> None:
    """Prüft die wirksamen Einstellungen mit einem lesenden Aufruf."""
    client = load_client(session, app_config)
    session.rollback()  # Verbindung zur Datenbank nicht über den HTTP-Aufruf hinweg halten
    client.check()


# ---------------------------------------------------------------------------
# Anzeige
# ---------------------------------------------------------------------------


def _iso(value: datetime) -> str:
    return (value if value.tzinfo else value.replace(tzinfo=timezone.utc)).isoformat()


def open_signature_count(session: Session) -> int:
    return session.scalar(
        select(func.count())
        .select_from(DocumentSignature)
        .where(DocumentSignature.status.in_(OPEN_SIGNATURE_STATUSES))
    )


def _shown_url(url: str) -> str | None:
    """Adresse für die Anzeige; Zugangsdaten aus einer fehlerhaften Variable bleiben verborgen."""
    if not url:
        return None
    try:
        return origin(url) + urlsplit(url).path.rstrip("/")
    except ValueError:
        return None


def settings_summary(
    session: Session, app_config: Mapping[str, Any], *, public_app_url: str
) -> dict[str, Any]:
    """Öffentliche Sicht ohne Geheimnisse; ``public_app_url`` ist die Adresse dieser Instanz."""
    row = _load_row(session)
    settings = _resolve(row, app_config)
    environment = environment_values(app_config)
    warnings = []
    stored = {
        "api_token": row.api_token_encrypted if row else None,
        "webhook_secret": row.webhook_secret_encrypted if row else None,
    }
    if _env(app_config, ENV_API_TOKEN) and "api_token" not in environment:
        warnings.append(
            f"{ENV_API_TOKEN} ist gesetzt, {ENV_BASE_URL} aber nicht. Der Token aus der Umgebung "
            "wird deshalb nicht verwendet: Er gilt nur für die Adresse aus der Umgebung."
        )
    for field, encrypted in stored.items():
        if encrypted and field not in environment and not getattr(settings, field):
            warnings.append(
                f"{FIELD_LABELS[field]} ist gespeichert, aber nicht lesbar (SECRET_KEY "
                "geändert?) – bitte neu eintragen."
            )
    if settings.enabled:
        try:
            _config(settings)
        except DocumensoError as exc:
            warnings.append(str(exc))
    public_webhook = public_app_url.rstrip("/") + WEBHOOK_PATH
    try:
        in_compose = urlsplit(settings.base_url).hostname == COMPOSE_DOCUMENSO_HOST
    except ValueError:
        in_compose = False
    return {
        "enabled": settings.enabled,
        "base_url": _shown_url(settings.base_url),
        "public_url": _shown_url(settings.public_url),
        "api_token_set": bool(settings.api_token),
        "webhook_secret_set": bool(settings.webhook_secret),
        "sources": {field: settings.sources.get(field) for field in FIELDS},
        "environment_variables": {
            field: _ENV_NAMES[field] if field in environment else None for field in FIELDS
        },
        "stored_in_database": row is not None,
        "updated_by": row.updated_by if row else None,
        "updated_at": _iso(row.updated_at) if row else None,
        "open_signatures": open_signature_count(session),
        "warnings": warnings,
        "webhook": {
            # Im gemeinsamen Compose-Netz erreicht Documenso die App direkt; private Adressen
            # lässt es sonst nicht zu (NEXT_PRIVATE_WEBHOOK_SSRF_BYPASS_HOSTS im Overlay).
            "url": COMPOSE_WEBHOOK_URL if in_compose else public_webhook,
            "alternative_url": public_webhook if in_compose else COMPOSE_WEBHOOK_URL,
            "same_network": in_compose,
            "events": list(WEBHOOK_EVENTS),
        },
    }


# ---------------------------------------------------------------------------
# Pflege durch den Administrator
# ---------------------------------------------------------------------------


def _clean_url(raw: object, field: str) -> str | None:
    label = FIELD_LABELS[field]
    if raw is not None and not isinstance(raw, str):
        raise DocumensoSettingsError(f"{label} muss ein Text sein.")
    if not (raw or "").strip():
        return None
    if len(raw.strip()) > MAX_URL_LENGTH:
        raise DocumensoSettingsError(f"{label} ist zu lang (höchstens {MAX_URL_LENGTH} Zeichen).")
    try:
        url = checked_base_url(raw, label)
    except DocumensoError as exc:
        raise DocumensoSettingsError(str(exc)) from exc
    parts = urlsplit(url)
    if parts.query or parts.fragment or any(char.isspace() for char in url):
        raise DocumensoSettingsError(
            f"{label} darf weder Leerzeichen noch Parameter (?…) oder ein Fragment (#…) enthalten."
        )
    return url


def _check_target(url: str) -> None:
    """Interne Ziele sind erlaubt (die Pflege ist globalen Administratoren vorbehalten),
    gesperrt bleiben Cloud-Metadaten und Ähnliches. Unverschlüsselt nur im eigenen Netz."""
    try:
        check_outbound_url(url)
        internal = is_internal_url(url)
    except (McpClientError, ValueError) as exc:
        raise DocumensoSettingsError("Die interne Adresse ist nicht zulässig.") from exc
    parts = urlsplit(url)
    # Ein Name ohne Punkt ist ein Dienst im Compose-Netz und muss noch nicht laufen.
    if parts.scheme == "http" and not internal and not (
        internal is None and "." not in parts.hostname and ":" not in parts.hostname
    ):
        raise DocumensoSettingsError(
            "Außerhalb des eigenen Netzes ist für die interne Adresse HTTPS nötig, sonst ginge "
            "der API-Token unverschlüsselt über das Netz."
            if internal is False
            else f"Der Host {parts.hostname} ist nicht auflösbar."
        )


def _clean_secret(raw: object, field: str) -> str | None:
    """Neuer Wert oder ``None`` zum Entfernen."""
    if raw is None:
        return None
    label = FIELD_LABELS[field]
    if not isinstance(raw, str) or not raw.strip():
        raise DocumensoSettingsError(f"{label} darf nicht leer sein.")
    value = raw.strip()
    if len(value) > MAX_SECRET_LENGTH:
        raise DocumensoSettingsError(f"{label} ist zu lang.")
    if not value.isascii() or not value.isprintable() or any(char.isspace() for char in value):
        raise DocumensoSettingsError(f"{label} enthält unzulässige Zeichen.")
    if field == "webhook_secret" and len(value) < MIN_WEBHOOK_SECRET_LENGTH:
        raise DocumensoSettingsError(
            f"{label} muss mindestens {MIN_WEBHOOK_SECRET_LENGTH} Zeichen haben."
        )
    return value


def _audit(session: Session, *, action: str, actor: str, payload: dict[str, Any]) -> None:
    """Anwendungslog und Hashkette jedes Mandanten: Die Anbindung bestimmt, wohin die Belege
    aller Mandanten gehen. Feste Reihenfolge, damit sich zwei Änderungen nicht verklemmen."""
    security_logger.info("action=documenso_settings_%s actor=%s payload=%s", action, actor, payload)
    for tenant_id in session.scalars(select(Tenant.id).order_by(Tenant.id)).all():
        log_audit_event(
            session=session,
            tenant_id=tenant_id,
            company_id=None,
            entity_type="documenso_settings",
            entity_id=str(SETTINGS_ID),
            action=action,
            changed_by=actor,
            payload=payload,
        )


def _stored_payload(row: DocumensoSettings) -> dict[str, Any]:
    return {
        "base_url": row.base_url,
        "public_url": row.public_url,
        "api_token_set": row.api_token_encrypted is not None,
        "webhook_secret_set": row.webhook_secret_encrypted is not None,
    }


def update_settings(
    session: Session,
    app_config: Mapping[str, Any],
    *,
    data: Mapping[str, Any],
    actor: str,
    generate_webhook_secret: bool = False,
) -> str | None:
    """Übernimmt die in ``data`` enthaltenen Felder (Aufrufer committet).

    ``None`` entfernt einen Wert; bei den Adressen auch ein leerer Text. Liefert das mit
    ``generate_webhook_secret`` erzeugte Geheimnis – danach ist es nicht mehr abrufbar.
    """
    values = {field: data[field] for field in FIELDS if field in data}
    generated = None
    if generate_webhook_secret:
        if "webhook_secret" in values:
            raise DocumensoSettingsError(
                "Das Webhook-Geheimnis entweder eintragen oder erzeugen, nicht beides."
            )
        generated = values["webhook_secret"] = secrets.token_hex(32)
    if not values:
        raise DocumensoSettingsError("Keine Einstellung zum Speichern angegeben.")
    environment = environment_values(app_config)
    for field in values:
        if field in environment:
            raise DocumensoSettingsError(
                f"{FIELD_LABELS[field]} ist durch die Umgebungsvariable {_ENV_NAMES[field]} "
                "vorgegeben und lässt sich hier nicht ändern."
            )

    cleaned = {
        field: _clean_url(value, field) if field.endswith("_url") else _clean_secret(value, field)
        for field, value in values.items()
    }
    row = _load_row(session, lock=True)
    before = {} if row is None else _stored_payload(row)
    if row is None:
        row = DocumensoSettings(id=SETTINGS_ID)
    if "base_url" in cleaned and cleaned["base_url"] != row.base_url:
        if cleaned["base_url"]:
            _check_target(cleaned["base_url"])
        if row.api_token_encrypted and "api_token" not in cleaned:
            raise DocumensoSettingsError(
                "Bei einer anderen internen Adresse bitte auch den API-Token neu eintragen: Der "
                "gespeicherte geht nur an die Adresse, für die er hinterlegt wurde."
            )
    changed = sorted(
        field
        for field, value in cleaned.items()
        if not field.endswith("_url") or value != getattr(row, field)
    )
    for field, value in cleaned.items():
        if field.endswith("_url"):
            setattr(row, field, value)
        else:
            setattr(row, f"{field}_encrypted", _encrypt(app_config, value) if value else None)
    row.updated_by = actor[:120]
    row.updated_at = datetime.now(timezone.utc)
    session.add(row)
    try:
        session.flush()
    except IntegrityError as exc:
        session.rollback()
        raise DocumensoSettingsError(
            "Die Einstellungen wurden gerade an anderer Stelle angelegt – bitte erneut speichern."
        ) from exc
    _audit(
        session,
        action="updated",
        actor=actor,
        payload={
            **_stored_payload(row),
            "previous_base_url": before.get("base_url"),
            "changed": changed,
            "webhook_secret_generated": generated is not None,
        },
    )
    return generated


def clear_settings(session: Session, *, actor: str) -> bool:
    """Entfernt alle gespeicherten Einstellungen (Aufrufer committet); Umgebungswerte bleiben."""
    row = _load_row(session, lock=True)
    if row is None:
        return False
    payload = {"previous_base_url": row.base_url, "open_signatures": open_signature_count(session)}
    session.delete(row)
    session.flush()
    _audit(session, action="cleared", actor=actor, payload=payload)
    return True
