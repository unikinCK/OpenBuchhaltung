"""Pflichthinweise zu ELSTER/ERiC: Texte, Bestätigung je Benutzer und Sperre (ADR-011)."""

from __future__ import annotations

import subprocess
from pathlib import Path

import pytest
from sqlalchemy import create_engine, func, select
from sqlalchemy.orm import Session

from app.auth import generate_api_token, hash_api_token, hash_password
from app.services import elster, elster_notices
from app.services.elster import (
    ElsterNoticeRequiredError,
    list_elster_submissions,
    preflight_vat_return,
    submit_vat_return,
)
from app.services.elster_notices import (
    NOTICE_REQUIRED_MESSAGE,
    NOTICE_VERSION,
    ElsterNoticeError,
    acknowledge_notices,
    get_acknowledgement,
    notice_blocks,
    notices_sha256,
)
from app.services.vat_returns import save_vat_return
from domain.models import AuditLog, Base, Company, ElsterNoticeAcknowledgement, User
from tests.test_vat_returns import (
    _acknowledge_notices,
    _create_test_app,
    _make_eric_config,
    _seed,
    _seed_bookings,
)

# Geänderter Text heißt neue Fassung: NOTICE_VERSION erhöhen und hier eintragen.
KNOWN_VERSIONS = {"2026-12": "a21652d330790d2a6fc43d41ac97db838e9a57fdf9d058f55a8ff439a75400b3"}


@pytest.fixture()
def session() -> Session:
    engine = create_engine("sqlite+pysqlite:///:memory:")
    Base.metadata.create_all(engine)
    with Session(engine) as test_session:
        yield test_session


def _user(session: Session, username: str, tenant_id: int | None = None) -> User:
    user = User(
        username=username,
        password_hash=hash_password("admin123"),
        role="Buchhalter",
        tenant_id=tenant_id,
    )
    session.add(user)
    session.flush()
    return user


def _vat_return(session: Session):
    company = _seed(session)
    _seed_bookings(session, company)
    return save_vat_return(
        session=session, company_id=company.id, period_label="2026-05", changed_by="pytest"
    )


def test_changed_texts_need_a_new_version() -> None:
    assert KNOWN_VERSIONS[NOTICE_VERSION] == notices_sha256()


def test_notices_contain_required_texts() -> None:
    texts = {item["id"]: item["text"] for item in elster_notices.elster_notices()}
    assert list(texts) == ["privacy", "log_files", "backup", "gdpr_letter"]
    assert "Daten über die Art des Betriebssystems des Nutzers" in texts["privacy"]
    assert "Server dieser OpenBuchhaltung-Instanz" in texts["log_files"]
    assert "nur mit Ihrer ausdrücklichen Erlaubnis" in texts["log_files"]
    letter = texts["gdpr_letter"]
    assert "Artikel 12 bis 14 der Datenschutz-Grundverordnung" in letter
    assert "Stand: 1. Juli 2021" in letter
    for number in range(1, 10):
        assert f"## 3.{number} " in letter


def test_notice_blocks_structure() -> None:
    blocks = notice_blocks("## Titel\n\nAbsatz\n\n- eins\n  - innen\n- zwei")
    assert [block["kind"] for block in blocks] == ["h2", "p", "list"]
    assert [entry["nested"] for entry in blocks[2]["entries"]] == [False, True, False]


def test_eric_is_locked_until_the_user_confirms(
    session: Session, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    vat_return = _vat_return(session)
    config = _make_eric_config(tmp_path)
    # Die Bestätigung eines anderen Benutzers zählt nicht.
    _acknowledge_notices(session, "kollege")
    calls: list[object] = []
    real_run = subprocess.run
    monkeypatch.setattr(
        elster.subprocess, "run", lambda *a, **kw: (calls.append(a), real_run(*a, **kw))[1]
    )

    def submit():
        return submit_vat_return(
            session=session,
            vat_return_id=vat_return.id,
            environment="production",
            transport="eric",
            changed_by="pytest",
            config=config,
        )

    def preflight(requested_by: str | None):
        return preflight_vat_return(
            session=session,
            vat_return_id=vat_return.id,
            environment="production",
            transport="eric",
            requested_by=requested_by,
            config=config,
        )

    with pytest.raises(ElsterNoticeRequiredError, match="Datenschutz"):
        submit()
    for requested_by in (None, "pytest"):
        result = preflight(requested_by)
        assert result["ok"] is False
        assert NOTICE_REQUIRED_MESSAGE in result["errors"]
        assert result["eric_validation"] is None
    assert calls == []
    assert list_elster_submissions(session=session, company_id=vat_return.company_id) == []

    _acknowledge_notices(session, "pytest")
    assert preflight("pytest")["ok"] is True
    assert submit().status == "transmitted"
    assert len(calls) == 2


def test_mock_transport_needs_no_confirmation(session: Session, tmp_path: Path) -> None:
    submission = submit_vat_return(
        session=session,
        vat_return_id=_vat_return(session).id,
        environment="test",
        transport="mock",
        changed_by="pytest",
        config=_make_eric_config(tmp_path),
    )
    assert submission.status == "transmitted"


def test_acknowledge_validates_records_once_and_audits(session: Session) -> None:
    company = _seed(session)
    user = _user(session, "anna", company.tenant_id)
    with pytest.raises(ElsterNoticeError, match="gelesen"):
        acknowledge_notices(
            session=session, user_id=user.id, version=NOTICE_VERSION, confirmed=False
        )
    with pytest.raises(ElsterNoticeError, match="geändert"):
        acknowledge_notices(session=session, user_id=user.id, version="alt", confirmed=True)

    first = acknowledge_notices(
        session=session, user_id=user.id, version=NOTICE_VERSION, confirmed=True
    )
    second = acknowledge_notices(
        session=session, user_id=user.id, version=NOTICE_VERSION, confirmed=True
    )
    assert first.id == second.id
    assert first.notice_sha256 == notices_sha256()
    entries = session.scalars(
        select(AuditLog).where(AuditLog.entity_type == "elster_notice_acknowledgement")
    ).all()
    assert [(item.action, item.changed_by) for item in entries] == [("acknowledged", "anna")]


def test_new_version_requires_new_confirmation(
    session: Session, monkeypatch: pytest.MonkeyPatch
) -> None:
    _acknowledge_notices(session, "anna")
    assert get_acknowledgement(session, "anna") is not None
    monkeypatch.setattr(elster_notices, "NOTICE_VERSION", "2099-01")
    assert get_acknowledgement(session, "anna") is None


def _login_app(tmp_path: Path):
    app = _create_test_app(tmp_path)
    app.config.update(_make_eric_config(tmp_path))
    with app.extensions["db_session_factory"]() as db:
        vat_return = _vat_return(db)
        user = _user(db, "anna")
        token = generate_api_token()
        user.api_token_hash = hash_api_token(token)
        db.commit()
        ids = (token, vat_return.id, vat_return.company_id)
    client = app.test_client()
    client.post("/auth/login", data={"username": "anna", "password": "admin123"})
    return app, client, ids


def _count(app) -> int:
    with app.extensions["db_session_factory"]() as db:
        return db.scalar(select(func.count()).select_from(ElsterNoticeAcknowledgement))


def test_notices_api(tmp_path: Path) -> None:
    app, _, (token, vat_return_id, _) = _login_app(tmp_path)
    client = app.test_client()
    client.environ_base["HTTP_AUTHORIZATION"] = f"Bearer {token}"
    payload = client.get("/api/v1/elster/notices").get_json()
    assert payload["acknowledged"] is False
    assert payload["username"] == "anna"
    assert [item["id"] for item in payload["notices"]][-1] == "gdpr_letter"

    body = {"vat_return_id": vat_return_id, "environment": "production", "transport": "eric"}
    blocked = client.post("/api/v1/elster/ustva/submit", json=body)
    assert blocked.status_code == 422
    assert blocked.get_json()["error"] == NOTICE_REQUIRED_MESSAGE
    checked = client.post("/api/v1/elster/ustva/preflight", json=body)
    assert NOTICE_REQUIRED_MESSAGE in checked.get_json()["errors"]

    url = "/api/v1/elster/notices/acknowledge"
    # Nur ein echtes true zählt als Bestätigung.
    for bad in ({"version": NOTICE_VERSION}, {"version": NOTICE_VERSION, "confirmed": "true"}):
        assert client.post(url, json=bad).status_code == 422
    assert client.post(url, json={"version": "alt", "confirmed": True}).status_code == 422
    assert _count(app) == 0

    done = client.post(url, json={"version": payload["version"], "confirmed": True})
    assert done.status_code == 200, done.get_json()
    assert done.get_json()["acknowledged"] is True
    assert client.get("/api/v1/elster/notices").get_json()["acknowledged_at"]
    assert client.post("/api/v1/elster/ustva/preflight", json=body).status_code == 200
    assert client.post("/api/v1/elster/ustva/submit", json=body).status_code == 201


def test_notices_api_needs_a_personal_login(tmp_path: Path) -> None:
    app = _create_test_app(tmp_path)
    response = app.test_client().post(
        "/api/v1/elster/notices/acknowledge", json={"version": NOTICE_VERSION, "confirmed": True}
    )
    assert response.status_code == 422
    assert "persönlichen Zugang" in response.get_json()["error"]


def test_notices_web(tmp_path: Path) -> None:
    app, client, (_, _, company_id) = _login_app(tmp_path)
    ustva = client.get(f"/ustva?company_id={company_id}").get_data(as_text=True)
    assert "Bevor Sie über ELSTER prüfen oder übermitteln" in ustva

    page = client.get("/ustva/elster-hinweise").get_data(as_text=True)
    assert "Datenschutzhinweis durch die Finanzverwaltung" in page
    assert "3.8 Welche Rechte" in page
    assert "Kenntnisnahme bestätigen" in page

    client.post("/ustva/elster-hinweise", data={"version": NOTICE_VERSION})
    assert _count(app) == 0
    client.post("/ustva/elster-hinweise", data={"version": NOTICE_VERSION, "confirmed": "1"})
    assert _count(app) == 1
    assert "Sie haben diese Fassung" in client.get("/ustva/elster-hinweise").get_data(as_text=True)
    ustva = client.get(f"/ustva?company_id={company_id}").get_data(as_text=True)
    assert "Bevor Sie über ELSTER prüfen oder übermitteln" not in ustva


def test_notices_keep_the_company(tmp_path: Path) -> None:
    app, client, (_, _, company_id) = _login_app(tmp_path)
    with app.extensions["db_session_factory"]() as db:
        tenant_id = db.get(Company, company_id).tenant_id
        other = Company(tenant_id=tenant_id, name="AAA zuerst", currency_code="EUR")
        db.add(other)
        db.commit()
        other_id = other.id
    page = client.get(f"/ustva/elster-hinweise?company_id={company_id}").get_data(as_text=True)
    assert f'name="company_id" value="{company_id}"' in page
    # Ein zweiter Tab zeigt inzwischen eine andere Gesellschaft.
    ustva = client.get(f"/ustva?company_id={other_id}").get_data(as_text=True)
    assert "AAA zuerst · Umgebung" in ustva

    data = {"version": NOTICE_VERSION, "company_id": company_id}
    refused = client.post("/ustva/elster-hinweise", data=data)
    assert refused.location == f"/ustva/elster-hinweise?company_id={company_id}"
    accepted = client.post("/ustva/elster-hinweise", data={**data, "confirmed": "1"})
    assert accepted.location == f"/ustva?company_id={company_id}"


def test_configuration_names_company_without_certificate(tmp_path: Path) -> None:
    app, client, (_, _, company_id) = _login_app(tmp_path)
    app.config["ELSTER_CERTIFICATE_PATH"] = ""
    page = client.get(f"/ustva?company_id={company_id}").get_data(as_text=True)
    assert "fehlt ein gültiges ELSTER-Zertifikat" in page
    assert f"/verwaltung/firmendaten?company_id={company_id}#elster-zertifikat" in page
