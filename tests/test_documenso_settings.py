"""Anbindung an Documenso in der Verwaltung, per REST und MCP (ADR-014)."""

from __future__ import annotations

import json
import re
from pathlib import Path

import pytest
from sqlalchemy import select

from app import create_app
from app.auth import hash_api_token, hash_password
from app.services import documenso, mcp_client
from app.services import documenso_settings as settings_service
from app.services.audit_log import verify_audit_log_integrity
from app.services.chat import chat_tool_blocked
from app.services.demo import demo_block_reason
from app.services.documenso import DocumensoClient, DocumensoError
from app.services.mcp_server import TOOLS_BY_NAME
from domain.models import AuditLog, Company, DocumensoSettings, Tenant, User

URL = "http://documenso:3000"
TOKEN = "api_sehr-geheim"
SECRET = "webhook-geheimnis-1234"
ENV = {
    "DOCUMENSO_URL": "http://env.test",
    "DOCUMENSO_API_TOKEN": "api_umgebung",
    "DOCUMENSO_WEBHOOK_SECRET": "umgebung-geheimnis",
}
USERS = (("global", "Admin", False), ("mandant", "Admin", True), ("buch", "Buchhalter", False))


@pytest.fixture(autouse=True)
def offline(monkeypatch):
    """Keine DNS-Abfragen: öffentliche Namen lösen fest auf, alles andere gar nicht."""
    known = {
        "sign.example.de": "93.184.216.34",
        "intern.example.de": "10.0.0.5",
        "metadaten.example.de": "169.254.169.254",
    }

    def resolve(host, port):
        try:
            return [mcp_client.ipaddress.ip_address(known.get(host, host))]
        except ValueError as exc:
            raise OSError("unbekannt") from exc

    monkeypatch.setattr(mcp_client, "resolve_host", resolve)


class Checks:
    """Ersetzt den lesenden Prüfaufruf und merkt sich die verwendete Konfiguration."""

    def __init__(self) -> None:
        self.configs = []
        self.error: DocumensoError | None = None

    def __call__(self, client: DocumensoClient) -> None:
        self.configs.append(client.config)
        if self.error:
            raise self.error


@pytest.fixture
def checks(monkeypatch):
    fake = Checks()
    monkeypatch.setattr(DocumensoClient, "check", lambda self: fake(self))
    return fake


def _app(tmp_path: Path, **overrides):
    app = create_app(
        {
            "TESTING": True,
            "DATABASE_URL": f"sqlite+pysqlite:///{tmp_path / 'documenso.db'}",
            "DOCUMENT_UPLOAD_DIR": str(tmp_path / "uploads"),
            "API_REQUIRE_AUTH": True,
            "DOCUMENSO_URL": "",
            "DOCUMENSO_PUBLIC_URL": "",
            "DOCUMENSO_API_TOKEN": "",
            "DOCUMENSO_WEBHOOK_SECRET": "",
            **overrides,
        }
    )
    with _session(app) as session:
        if session.scalar(select(User)) is None:
            tenants = [Tenant(name="Erster"), Tenant(name="Zweiter")]
            session.add_all(tenants)
            session.flush()
            session.add_all(Company(tenant_id=t.id, name=f"{t.name} GmbH") for t in tenants)
            for name, role, bound in USERS:
                session.add(
                    User(
                        username=name,
                        password_hash=hash_password("admin123"),
                        role=role,
                        tenant_id=tenants[0].id if bound else None,
                        api_token_hash=hash_api_token(f"obk_{name}"),
                    )
                )
            session.commit()
    return app


def _session(app):
    return app.extensions["db_session_factory"]()


def _api(app, method: str, path: str = "", user: str = "global", **kwargs):
    return app.test_client().open(
        f"/api/v1/documenso-settings{path}",
        method=method,
        headers={"Authorization": f"Bearer obk_{user}"},
        **kwargs,
    )


def _save(app, **data):
    return _api(app, "PATCH", json=data)


def _login(app, user: str = "global"):
    client = app.test_client()
    client.post("/auth/login", data={"username": user, "password": "admin123"})
    return client


def _webhook(app, secret: str):
    return app.test_client().post(
        "/api/v1/document-signatures/webhook",
        headers={"X-Documenso-Secret": secret},
        json={"payload": {"externalId": "unbekannt"}},
    )


def _config(app):
    with _session(app) as session:
        return settings_service.load_client(session, app.config).config


# ---------------------------------------------------------------------------
# REST
# ---------------------------------------------------------------------------


def test_save_enables_signing_without_restart_in_every_worker(tmp_path):
    app = _app(tmp_path)
    other_worker = _app(tmp_path)
    page = _login(other_worker)
    assert "Unterschriften" not in page.get("/belege").get_data(as_text=True)

    response = _save(app, base_url=f"{URL}/", public_url="https://sign.example.de", api_token=TOKEN)
    assert response.status_code == 200
    body = response.get_json()
    assert body["enabled"] and body["api_token_set"] and not body["webhook_secret_set"]
    assert body["base_url"] == URL and body["sources"]["base_url"] == "database"
    assert TOKEN not in response.get_data(as_text=True)

    assert "Unterschriften" in page.get("/belege").get_data(as_text=True)
    found = page.get("/suche?q=Unterschriften").get_json()["results"]
    assert [item["label"] for item in found] == ["Unterschriften"]
    config = _config(other_worker)
    assert (config.base_url, config.public_url) == (URL, "https://sign.example.de")
    assert config.api_token == TOKEN

    assert _api(app, "POST", "/delete").get_json()["removed"] is True
    assert "Unterschriften" not in page.get("/belege").get_data(as_text=True)
    assert _api(app, "POST", "/delete").get_json()["removed"] is False


def test_secrets_are_encrypted_and_audited_without_values(tmp_path):
    app = _app(tmp_path)
    assert _save(app, base_url=URL, api_token=TOKEN, webhook_secret=SECRET).status_code == 200
    assert _api(app, "POST", "/delete").status_code == 200
    _save(app, base_url=URL, api_token=TOKEN, webhook_secret=SECRET)
    with _session(app) as session:
        row = session.get(DocumensoSettings, 1)
        assert TOKEN not in row.api_token_encrypted and SECRET not in row.webhook_secret_encrypted
        entries = session.scalars(
            select(AuditLog).where(AuditLog.entity_type == "documenso_settings")
        ).all()
        # Die Anbindung gilt für alle Mandanten und steht deshalb in jeder Kette.
        assert [(e.tenant_id, e.action, e.changed_by) for e in entries] == [
            (tenant, action, "global")
            for action in ("updated", "cleared", "updated")
            for tenant in (1, 2)
        ]
        assert entries[0].payload["changed"] == ["api_token", "base_url", "webhook_secret"]
        text = json.dumps([entry.payload for entry in entries])
        assert TOKEN not in text and SECRET not in text and URL in text
        assert verify_audit_log_integrity(session=session).valid


def test_generated_webhook_secret_is_shown_once(tmp_path):
    app = _app(tmp_path)
    assert _webhook(app, "").status_code == 404
    response = _save(app, generate_webhook_secret=True)
    secret = response.get_json()["generated_webhook_secret"]
    assert len(secret) == 64 and response.headers["Cache-Control"] == "no-store"
    status = _api(app, "GET")
    assert status.get_json()["webhook_secret_set"] and secret not in status.get_data(as_text=True)
    assert _webhook(app, secret).status_code == 200
    assert _webhook(app, "falsch").status_code == 401

    newer = _save(app, generate_webhook_secret=True).get_json()["generated_webhook_secret"]
    assert _webhook(app, secret).status_code == 401 and _webhook(app, newer).status_code == 200
    assert _save(app, webhook_secret=None).get_json()["webhook_secret_set"] is False
    assert _webhook(app, newer).status_code == 404


def test_only_global_admins(tmp_path, checks):
    app = _app(tmp_path)
    for user in ("mandant", "buch"):
        assert _api(app, "GET", user=user).status_code == 403
        assert _api(app, "PATCH", user=user, json={"base_url": URL}).status_code == 403
        assert _api(app, "POST", "/check", user=user).status_code == 403
        assert _api(app, "POST", "/delete", user=user).status_code == 403
        client = _login(app, user)
        page = client.get("/verwaltung/documenso").get_data(as_text=True)
        assert "nur ein globaler Administrator" in page and "<h2>Webhook" not in page
        for path in ("", "/webhook-geheimnis", "/pruefen", "/entfernen"):
            data = {"base_url": URL, "action": "generate"}
            client.post(f"/verwaltung/documenso{path}", data=data)
    assert app.test_client().get("/api/v1/documenso-settings").status_code == 401
    assert checks.configs == []
    with _session(app) as session:
        assert session.get(DocumensoSettings, 1) is None


@pytest.mark.parametrize(
    ("data", "message"),
    [
        ({"base_url": "documenso:3000"}, "http(s)-Adresse"),
        ({"base_url": "http://a:b@documenso"}, "ohne Zugangsdaten"),
        ({"base_url": "http://documenso:3000?x=1"}, "Parameter"),
        ({"base_url": "http://sign.example.de"}, "HTTPS"),
        ({"base_url": "http://unbekannt.example.de"}, "nicht auflösbar"),
        ({"base_url": "http://169.254.169.254"}, "nicht zulässig"),
        ({"base_url": "https://metadaten.example.de"}, "nicht zulässig"),
        ({"base_url": 5}, "muss ein Text"),
        ({"public_url": "javascript:alert(1)"}, "http(s)-Adresse"),
        ({"api_token": "mit leerzeichen"}, "unzulässige Zeichen"),
        ({"api_token": ""}, "nicht leer"),
        ({"webhook_secret": "kurz"}, "mindestens 16"),
        ({"webhook_secret": SECRET, "generate_webhook_secret": True}, "nicht beides"),
        ({}, "Keine Einstellung"),
    ],
)
def test_rejects_invalid_input(tmp_path, data, message):
    app = _app(tmp_path)
    response = _save(app, **data)
    assert response.status_code == 422 and message in response.get_json()["error"]
    with _session(app) as session:
        assert session.get(DocumensoSettings, 1) is None


@pytest.mark.parametrize(
    "url",
    [
        "http://documenso:3000",
        "http://10.0.0.5:3000",
        "http://[::1]:3000",
        "http://intern.example.de",
        "https://sign.example.de",
    ],
)
def test_internal_and_https_addresses_are_allowed(tmp_path, url):
    app = _app(tmp_path)
    assert _save(app, base_url=url, api_token=TOKEN).get_json()["base_url"] == url
    assert _config(app).base_url == url


def test_rejects_unknown_fields(tmp_path):
    app = _app(tmp_path)
    assert _save(app, url=URL).status_code == 400
    assert _save(app, generate_webhook_secret="ja").status_code == 400
    assert _api(app, "PATCH", json=[1]).status_code == 400


def test_new_address_needs_the_token_again(tmp_path):
    app = _app(tmp_path)
    _save(app, base_url=URL, api_token=TOKEN)
    for address in ("https://sign.example.de", None):
        response = _save(app, base_url=address)
        assert response.status_code == 422 and "API-Token neu" in response.get_json()["error"]
    assert _config(app).base_url == URL
    assert _save(app, base_url=f"{URL}/").status_code == 200  # dieselbe Adresse
    assert _save(app, base_url="https://sign.example.de", api_token="api_neu").status_code == 200
    assert _config(app).api_token == "api_neu"


def test_changed_secret_key_is_reported(tmp_path):
    app = _app(tmp_path)
    _save(app, base_url=URL, api_token=TOKEN, webhook_secret=SECRET)
    changed = _app(tmp_path, SECRET_KEY="ein-anderer-schluessel")
    body = _api(changed, "GET").get_json()
    assert not body["enabled"] and not body["api_token_set"]
    assert len([text for text in body["warnings"] if "nicht lesbar" in text]) == 2
    assert _webhook(changed, "").status_code == 404


def test_check_uses_the_effective_settings(tmp_path, checks):
    app = _app(tmp_path)
    assert _api(app, "POST", "/check").status_code == 422
    _save(app, base_url=URL, api_token=TOKEN)
    assert _api(app, "POST", "/check").get_json() == {"ok": True}
    assert [(c.base_url, c.api_token) for c in checks.configs] == [(URL, TOKEN)]
    checks.error = DocumensoError("Documenso lehnt den API-Token ab.", status=401)
    response = _api(app, "POST", "/check")
    assert response.status_code == 502 and "API-Token" in response.get_json()["error"]


def test_target_is_checked_again_when_used(tmp_path, monkeypatch):
    """Ein Name, der seit dem Speichern auf Cloud-Metadaten zeigt, bekommt den Token nicht."""
    app = _app(tmp_path)
    _save(app, base_url="https://sign.example.de", api_token=TOKEN)
    monkeypatch.setattr(
        mcp_client,
        "resolve_host",
        lambda host, port: [mcp_client.ipaddress.ip_address("169.254.169.254")],
    )
    with pytest.raises(DocumensoError, match="nicht zulässig"):
        _config(app)


# ---------------------------------------------------------------------------
# Umgebungsvariablen
# ---------------------------------------------------------------------------


def test_environment_wins_and_locks_fields(tmp_path):
    _save(_app(tmp_path), base_url=URL, api_token=TOKEN, webhook_secret=SECRET)
    app = _app(tmp_path, **ENV)
    config = _config(app)
    assert (config.base_url, config.public_url) == ("http://env.test", "http://env.test")
    assert config.api_token == "api_umgebung"
    assert _webhook(app, ENV["DOCUMENSO_WEBHOOK_SECRET"]).status_code == 200
    assert _webhook(app, SECRET).status_code == 401

    body = _api(app, "GET").get_json()
    assert body["sources"] == {
        "base_url": "environment",
        "public_url": None,
        "api_token": "environment",
        "webhook_secret": "environment",
    }
    assert body["environment_variables"]["api_token"] == "DOCUMENSO_API_TOKEN"
    for data in ({"base_url": URL}, {"api_token": "api_x"}, {"generate_webhook_secret": True}):
        response = _save(app, **data)
        assert response.status_code == 422 and "DOCUMENSO_" in response.get_json()["error"]
    assert _save(app, public_url="https://sign.example.de").status_code == 200
    assert _config(app).public_url == "https://sign.example.de"

    page = _login(app).get("/verwaltung/documenso").get_data(as_text=True)
    assert "Umgebungsvariable <code>DOCUMENSO_URL</code>" in page
    assert 'name="base_url"' not in page and 'name="api_token"' not in page
    assert 'name="public_url"' in page and "api_umgebung" not in page


def test_environment_only_needs_no_database_row(tmp_path):
    app = _app(tmp_path, **ENV)
    assert "Unterschriften" in _login(app).get("/belege").get_data(as_text=True)
    assert _api(app, "GET").get_json()["stored_in_database"] is False


def test_public_url_alone_does_not_lock_the_rest(tmp_path):
    """Das Compose-Overlay verlangt DOCUMENSO_PUBLIC_URL; Adresse und Token dürfen in die UI."""
    app = _app(tmp_path, DOCUMENSO_PUBLIC_URL="https://sign.example.de")
    assert not _api(app, "GET").get_json()["enabled"]
    assert _save(app, base_url=URL, api_token=TOKEN).get_json()["enabled"]
    assert _config(app).public_url == "https://sign.example.de"


def test_address_from_environment_with_stored_token(tmp_path):
    app = _app(tmp_path, DOCUMENSO_URL="http://env.test")
    assert _save(app, api_token=TOKEN).get_json()["enabled"]
    config = _config(app)
    assert (config.base_url, config.api_token) == ("http://env.test", TOKEN)
    # Fällt die Variable weg, geht der Token nicht stillschweigend an eine neue Adresse.
    assert _save(_app(tmp_path), base_url=URL).status_code == 422


def test_token_from_environment_never_goes_to_a_stored_address(tmp_path):
    app = _app(tmp_path, DOCUMENSO_API_TOKEN="api_umgebung")
    body = _save(app, base_url=URL).get_json()
    assert not body["enabled"] and "DOCUMENSO_URL aber nicht" in body["warnings"][0]
    with pytest.raises(DocumensoError, match="nicht eingerichtet"):
        _config(app)
    _save(app, api_token=TOKEN)
    assert _config(app).api_token == TOKEN


def test_invalid_environment_url_hides_credentials(tmp_path):
    app = _app(tmp_path, **{**ENV, "DOCUMENSO_URL": "http://nutzer:passwort@env.test/"})
    response = _api(app, "GET")
    assert "passwort" not in response.get_data(as_text=True)
    assert "DOCUMENSO_URL muss" in response.get_json()["warnings"][0]
    assert _login(app).get("/verwaltung/documenso").status_code == 200


# ---------------------------------------------------------------------------
# Oberfläche
# ---------------------------------------------------------------------------


def test_web_flow(tmp_path, checks):
    app = _app(tmp_path)
    client = _login(app)
    page = client.get("/verwaltung/documenso").get_data(as_text=True)
    assert "nicht eingerichtet" in page and "Verbindung prüfen" not in page
    assert "http://localhost/api/v1/document-signatures/webhook" in page
    for event in settings_service.WEBHOOK_EVENTS:
        assert event in page

    failed = client.post(
        "/verwaltung/documenso",
        data={"base_url": "http://sign.example.de", "public_url": "", "api_token": TOKEN},
    )
    text = failed.get_data(as_text=True)
    assert failed.status_code == 422 and "HTTPS" in text
    assert 'value="http://sign.example.de"' in text and TOKEN not in text

    saved = client.post(
        "/verwaltung/documenso",
        data={"base_url": URL, "public_url": "", "api_token": TOKEN},
        follow_redirects=True,
    ).get_data(as_text=True)
    assert "gespeichert" in saved and "Verbindung zu Documenso steht" in saved
    assert TOKEN not in saved
    # Documenso läuft im selben Compose-Netz und erreicht die App dort direkt.
    assert "<code style=\"word-break:break-all;\">http://app:8000/api/v1/" in saved
    assert checks.configs[-1].base_url == URL

    # Leerer Token behält den gespeicherten.
    client.post("/verwaltung/documenso", data={"base_url": URL, "public_url": "", "api_token": ""})
    assert _config(app).api_token == TOKEN

    checks.error = DocumensoError("Documenso nicht erreichbar (URLError).")
    checked = client.post("/verwaltung/documenso/pruefen", follow_redirects=True)
    assert "fehlgeschlagen: Documenso nicht erreichbar" in checked.get_data(as_text=True)

    client.post("/verwaltung/documenso/entfernen")
    with _session(app) as session:
        assert session.get(DocumensoSettings, 1) is None


def test_web_webhook_secret(tmp_path):
    app = _app(tmp_path)
    client = _login(app)
    path = "/verwaltung/documenso/webhook-geheimnis"
    response = client.post(path, data={"action": "generate"})
    secret = re.search(r"<code>([0-9a-f]{64})</code>", response.get_data(as_text=True)).group(1)
    assert response.headers["Cache-Control"] == "no-store"
    assert secret not in str(response.headers)
    assert secret not in client.get("/verwaltung/documenso").get_data(as_text=True)
    assert _webhook(app, secret).status_code == 200

    short = {"action": "save", "webhook_secret": "kurz"}
    page = client.post(path, data=short, follow_redirects=True)
    assert "mindestens 16" in page.get_data(as_text=True)
    assert _webhook(app, secret).status_code == 200
    client.post(path, data={"action": "save", "webhook_secret": SECRET})
    assert _webhook(app, SECRET).status_code == 200
    client.post(path, data={"action": "remove"})
    assert _webhook(app, SECRET).status_code == 404


# ---------------------------------------------------------------------------
# MCP, Chat, Demo, Client
# ---------------------------------------------------------------------------


def test_mcp_tools_are_kept_from_obi():
    names = [name for name in TOOLS_BY_NAME if "documenso" in name]
    assert len(names) == 4 and all(chat_tool_blocked(name) for name in names)
    properties = TOOLS_BY_NAME["update_documenso_settings"].input_schema["properties"]
    assert set(properties) == {*settings_service.FIELDS, "generate_webhook_secret"}


def test_demo_blocks_the_settings():
    for path in ("/api/v1/documenso-settings", "/verwaltung/documenso/pruefen"):
        assert demo_block_reason(path, "POST") and demo_block_reason(path, "PATCH")


def test_client_check_reads_the_document_list(monkeypatch):
    seen = {}

    def request(self, method, path, **kwargs):
        seen.update(method=method, path=path, **kwargs)
        return seen["answer"]

    monkeypatch.setattr(DocumensoClient, "_request", request)
    client = DocumensoClient(documenso.DocumensoConfig(URL, URL, TOKEN))
    seen["answer"] = b'{"data": [], "count": 0}'
    client.check()
    assert (seen["method"], seen["path"]) == ("GET", "/envelope?page=1&perPage=1")
    for answer in (b"{}", b"<html>", b"[]"):
        seen["answer"] = answer
        with pytest.raises(DocumensoError):
            client.check()
