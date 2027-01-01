"""Anbindung an Documenso einstellen: anzeigen, ändern, prüfen, entfernen (ADR-014).

Instanzweit und deshalb nur für globale Administratoren bzw. den globalen API-Token. Token und
Geheimnis gibt keine Antwort aus; einzig ein hier erzeugtes Webhook-Geheimnis steht einmalig in
der Antwort auf das Speichern.
"""

from __future__ import annotations

from flask import current_app, jsonify, request

from app.api.blueprint import api_bp
from app.api.helpers import api_is_global_admin, forbidden, get_session_factory
from app.auth import current_api_user
from app.services.documenso import DocumensoError
from app.services.documenso_settings import (
    FIELDS,
    DocumensoSettingsError,
    check_connection,
    clear_settings,
    effective_settings,
    settings_summary,
    update_settings,
)


def _actor() -> str:
    return (current_api_user() or {}).get("username", "api-token")


def _summary(session) -> dict:
    # Über den MCP-Zugang trägt die Anfrage die interne Adresse; dann zählt OAUTH_ISSUER.
    issuer = str(current_app.config.get("OAUTH_ISSUER") or "").strip()
    return settings_summary(
        session, current_app.config, public_app_url=issuer or request.url_root
    )


@api_bp.get("/documenso-settings")
def get_documenso_settings():
    if not api_is_global_admin():
        return forbidden()
    with get_session_factory()() as session:
        return jsonify(_summary(session))


@api_bp.patch("/documenso-settings")
def update_documenso_settings():
    if not api_is_global_admin():
        return forbidden()
    payload = request.get_json(silent=True)
    if not isinstance(payload, dict):
        return jsonify({"error": "A JSON object is required."}), 400
    unknown = sorted(set(payload) - {*FIELDS, "generate_webhook_secret"})
    if unknown:
        return jsonify({"error": f"Unknown fields: {', '.join(unknown)}."}), 400
    generate = payload.pop("generate_webhook_secret", False)
    if not isinstance(generate, bool):
        return jsonify({"error": "generate_webhook_secret must be a boolean."}), 400
    with get_session_factory()() as session:
        try:
            generated = update_settings(
                session,
                current_app.config,
                data=payload,
                actor=_actor(),
                generate_webhook_secret=generate,
            )
        except DocumensoSettingsError as exc:
            return jsonify({"error": str(exc)}), 422
        session.commit()
        body = _summary(session)
    if generated:
        body["generated_webhook_secret"] = generated
    response = jsonify(body)
    response.headers["Cache-Control"] = "no-store"
    return response


@api_bp.post("/documenso-settings/check")
def check_documenso_connection():
    if not api_is_global_admin():
        return forbidden()
    with get_session_factory()() as session:
        if not effective_settings(session, current_app.config).enabled:
            return jsonify({"error": "Adresse und API-Token von Documenso fehlen."}), 422
        try:
            check_connection(session, current_app.config)
        except DocumensoError as exc:
            return jsonify({"ok": False, "error": str(exc)}), 502
    return jsonify({"ok": True})


@api_bp.post("/documenso-settings/delete")
def clear_documenso_settings():
    if not api_is_global_admin():
        return forbidden()
    with get_session_factory()() as session:
        removed = clear_settings(session, actor=_actor())
        session.commit()
        return jsonify({**_summary(session), "removed": removed})
