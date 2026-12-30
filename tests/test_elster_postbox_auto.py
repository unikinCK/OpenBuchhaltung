"""ELSTER-Postfach: täglicher automatischer Abruf, Bekanntgabe und Einspruchsfrist."""

from __future__ import annotations

import json
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

import pytest
from sqlalchemy import select

from app.auth import generate_api_token, hash_api_token, hash_password
from app.services.elster import ElsterError, ElsterNoticeRequiredError
from app.services.elster_postbox import mark_postbox_items_seen
from app.services.elster_postbox_auto import (
    RETRY_AFTER,
    auto_fetch_status,
    disable_postbox_auto_fetch,
    due_now,
    enable_postbox_auto_fetch,
    fetch_time,
    run_postbox_auto_fetches,
)
from app.services.elster_postbox_deadlines import notice_deadlines, notice_period
from app.services.mcp_server import MCPServer
from app.services.push import register_device
from app.services.tax_office_messages import STATUS_SENT, create_message
from domain.models import (
    AuditLog,
    Company,
    ElsterPostboxItem,
    ElsterPostboxRun,
    PushNotification,
    TaxOfficeMessage,
    User,
)
from tests.test_elster_postbox import (
    _answer,
    _app,
    _documents,
    _entry,
    _items,
    _page,
    _Postbox,
)
from tests.test_elster_send_page import _text
from tests.test_mcp_server import _TestClientHttp

# 07:00 Uhr in Berlin ist vorbei, der Tag hat noch Platz für eine Wiederholung.
MORNING = datetime(2027, 1, 12, 8, 0, tzinfo=timezone.utc)


def _dated(external_id: str, day: date, **kw) -> str:
    return _entry(external_id, **kw).replace("20260319", f"{day:%Y%m%d}")


def _enable(app, company_id, username="anna"):
    with app.extensions["db_session_factory"]() as db:
        user_id = db.scalar(select(User.id).where(User.username == username))
        enable_postbox_auto_fetch(
            session=db,
            company_id=company_id,
            user_id=user_id,
            changed_by=username,
            config=app.config,
        )


def _run(app, now=MORNING, **kw):
    return run_postbox_auto_fetches(
        app.extensions["db_session_factory"], config=app.config, only_due=True, now=now, **kw
    )


def _runs(app):
    with app.extensions["db_session_factory"]() as db:
        return [
            (run.status, run.stored, run.message)
            for run in db.scalars(select(ElsterPostboxRun).order_by(ElsterPostboxRun.id))
        ]


def _status(app, company_id, now=None):
    with app.extensions["db_session_factory"]() as db:
        return auto_fetch_status(db, company_id, app.config, now=now)


# --- Frist ---------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("provided", "notified", "ends"),
    [
        # Donnerstag bereitgestellt: vierter Tag ist Montag, ein Monat später Donnerstag.
        ("2026-12-24", "2026-12-28", "2027-01-28"),
        # Vierter Tag ist ein Samstag: Bekanntgabe am Montag.
        ("2026-12-29", "2027-01-04", "2027-02-04"),
        # Vierter Tag ist ein Sonntag, das Fristende fällt auf einen Montag.
        ("2027-01-27", "2027-02-01", "2027-03-01"),
        # Fristende Karfreitag: Dienstag nach Ostern.
        ("2027-02-22", "2027-02-26", "2027-03-30"),
        # Bekanntgabe am 31.: Die Frist endet am letzten Tag des Folgemonats.
        ("2025-01-27", "2025-01-31", "2025-02-28"),
    ],
)
def test_notification_and_objection_period(provided, notified, ends) -> None:
    item = ElsterPostboxItem(
        document_type="DivaBescheidKSt",
        status="stored",
        document_date=date.fromisoformat(provided),
    )
    assert notice_period(item) == (
        date.fromisoformat(provided),
        False,
        date.fromisoformat(notified),
        date.fromisoformat(ends),
    )


def test_only_notices_have_a_period_and_a_missing_date_is_an_estimate() -> None:
    letter = ElsterPostboxItem(
        document_type="DivaSonstigeMitteilung", status="stored", document_date=date(2027, 1, 4)
    )
    assert notice_period(letter) is None
    message = ElsterPostboxItem(
        document_type="EPBescheid", status="message", document_date=date(2027, 1, 4)
    )
    assert notice_period(message) is None
    # Kurz vor Mitternacht UTC ist in Berlin schon der nächste Tag.
    undated = ElsterPostboxItem(
        document_type="Gewerbesteuerbescheid",
        status="review",
        created_at=datetime(2027, 1, 4, 23, 30, tzinfo=timezone.utc),
    )
    assert notice_period(undated) == (date(2027, 1, 5), True, date(2027, 1, 11), date(2027, 2, 11))


def test_deadline_follows_the_objection(tmp_path: Path, monkeypatch) -> None:
    app, client, company_id = _app(tmp_path)
    today = date.today()
    entries = [_dated("new", today - timedelta(days=2)), _dated("old", today - timedelta(days=60))]
    _Postbox(monkeypatch, _page(entries))
    _enable(app, company_id)
    _run(app)
    items = _items(app, company_id)

    def deadlines(**kw):
        with app.extensions["db_session_factory"]() as db:
            return {d.item_id: d for d in notice_deadlines(db, company_id, **kw)}

    assert deadlines()[items["old"].id].status == "abgelaufen"
    assert deadlines(environment="production") == {}
    running = deadlines()[items["new"].id]
    assert running.status == "laeuft" and running.running and running.objection_possible
    assert running.days_left == (running.ends_on - today).days > 0

    page = _text(client.get("/fristen"))
    assert "Einspruchsfristen" in page and "Einspruch vorbereiten" in page
    assert f"{running.ends_on:%d.%m.%Y}" in page
    assert "Abgelaufen oder Einspruch eingelegt (1)" in page

    with app.extensions["db_session_factory"]() as db:
        message = create_message(
            session=db,
            company_id=company_id,
            kind="einspruch",
            content=None,
            changed_by="anna",
            notice_document_id=items["new"].document_ids[0],
        )
        db.commit()
        message_id = message.id
    assert deadlines()[running.item_id].status == "einspruch_entwurf"
    assert deadlines()[running.item_id].objection_id == message_id
    assert f"/finanzamt/{message_id}" in _text(client.get("/fristen"))
    assert "Einspruch im Entwurf" in _text(client.get("/elster-postfach"))

    with app.extensions["db_session_factory"]() as db:
        db.get(TaxOfficeMessage, message_id).status = STATUS_SENT
        db.commit()
    done = deadlines()[running.item_id]
    assert done.status == "einspruch_uebermittelt" and not done.running
    assert "Einspruch übermittelt" in _text(client.get("/elster-postfach"))


# --- Geplanter Lauf ------------------------------------------------------------------------


def test_scheduled_run_stores_then_confirms_once_a_day(tmp_path: Path, monkeypatch) -> None:
    app, client, company_id = _app(tmp_path)
    app.config["PUSH_RELAY_URL"] = "https://relay.example"
    postbox = _Postbox(monkeypatch, _page([_entry("a1"), _entry("note", files=(), text="Hallo")]))
    with app.extensions["db_session_factory"]() as db:
        register_device(db, user=db.scalar(select(User)), device_token="a" * 64)
        db.commit()
    assert _run(app) == []  # ausgeschaltet
    assert postbox.calls == []

    _enable(app, company_id)
    (run,) = _run(app)
    assert run["company_id"] == company_id
    assert (run["status"], run["stored"], run["noted"]) == ("ok", 1, 1)
    assert [name for name, _ in postbox.calls] == ["query", "fetch", "confirm"]
    item = _items(app, company_id)["a1"]
    assert item.fetched_by == "anna (automatisch)" and item.confirmed_at and item.seen_at is None
    assert len(_documents(app)) == 1
    with app.extensions["db_session_factory"]() as db:
        (notification,) = db.scalars(select(PushNotification))
        assert notification.event == "elster_postbox"
        assert notification.body == "2 neue Dokumente im ELSTER-Postfach"
        actions = [
            row.action
            for row in db.scalars(select(AuditLog).order_by(AuditLog.id))
            if row.entity_type == "elster_postbox_auto_fetch"
        ]
        assert actions == ["enabled"]

    # Am selben Tag kein zweiter Lauf, am nächsten wieder; nichts Neues ist kein Fehler.
    postbox.calls.clear()
    assert _run(app, now=MORNING + timedelta(hours=6)) == []
    assert postbox.calls == []
    postbox.pages = [_answer("", code="190015302")]
    (later,) = _run(app, now=MORNING + timedelta(days=1))
    assert (later["status"], later["stored"]) == ("ok", 0)
    assert "Keine neuen Belege" in later["message"]
    assert postbox.calls == [("query", "neue")]

    status = _status(app, company_id, now=MORNING + timedelta(days=1, hours=1))
    assert status["enabled"] and status["user"] == "anna" and not status["stale"]
    assert status["fetch_time"] == "07:00" and len(status["runs"]) == 2
    assert _status(app, company_id, now=MORNING + timedelta(days=3))["stale"]

    page = _text(client.get("/elster-postfach"))
    assert "Eingeschaltet" in page and "läuft im Namen von anna" in page
    assert "Letzte Läufe" in page and "fehlgeschlagen" not in page
    assert "neu</span>" in page and "bekannt gegeben 23.03.2026" in page
    assert "Frist bis 23.04.2026" in page

    with app.extensions["db_session_factory"]() as db:
        disable_postbox_auto_fetch(session=db, company_id=company_id, changed_by="anna")
    assert _run(app, now=MORNING + timedelta(days=2)) == []
    assert not _status(app, company_id, now=MORNING + timedelta(days=9))["stale"]


def test_failed_run_confirms_nothing_and_is_repeated(tmp_path: Path, monkeypatch) -> None:
    app, client, company_id = _app(tmp_path)
    postbox = _Postbox(monkeypatch, _answer("", code="99"))
    _enable(app, company_id)

    # ELSTER lehnt die Anfrage ab.
    (run,) = _run(app)
    assert run["status"] == "error" and "Meldung (99)" in run["message"]
    assert postbox.calls == [("query", "neue")]
    # Wiederholt wird erst nach der Wartezeit, dann am selben Tag.
    assert _run(app, now=MORNING + RETRY_AFTER - timedelta(minutes=1)) == []

    # Die Datei lässt sich nicht laden: nichts abgelegt, nichts bestätigt.
    postbox.pages = [_page([_entry("a1")])]
    postbox.contents["a1-f1"] = b""
    postbox.calls.clear()
    (run,) = _run(app, now=MORNING + RETRY_AFTER)
    assert run["status"] == "error" and "leere Datei" in run["message"]
    assert [name for name, _ in postbox.calls] == ["query", "fetch"]
    assert _documents(app) == [] and _items(app, company_id) == {}

    page = _text(client.get("/elster-postfach"))
    assert "Automatischer Abruf fehlgeschlagen" in page and "leere Datei" in page
    assert "Der automatische Abruf des ELSTER-Postfachs läuft nicht." in _text(client.get("/"))

    # ELSTER bestätigt den Empfang nicht: Der Beleg bleibt, der Lauf gilt als unvollständig.
    del postbox.contents["a1-f1"]
    postbox.confirm_code = "77"
    (run,) = _run(app, now=MORNING + 2 * RETRY_AFTER)
    assert (run["status"], run["stored"], run["unconfirmed"]) == ("error", 1, 1)
    assert "Empfangsbestätigung" in run["message"]
    assert _items(app, company_id)["a1"].confirmed_at is None

    # Der nächste Lauf holt die Bestätigung nach.
    postbox.confirm_code = "0"
    postbox.pages = [_answer("", code="190015302")]
    postbox.calls.clear()
    (run,) = _run(app, now=MORNING + 3 * RETRY_AFTER)
    assert run["status"] == "ok" and postbox.calls[-1] == ("confirm", ["a1"])
    assert "fehlgeschlagen" not in _text(client.get("/elster-postfach"))
    assert [status for status, _, _ in _runs(app)] == ["error", "error", "error", "ok"]


def test_missing_requirements_are_logged_without_calling_elster(
    tmp_path: Path, monkeypatch
) -> None:
    app, _client, company_id = _app(tmp_path)
    postbox = _Postbox(monkeypatch, _page([_entry("a1")]))
    _enable(app, company_id)

    hersteller_id = app.config["ELSTER_HERSTELLER_ID"]
    app.config["ELSTER_HERSTELLER_ID"] = ""
    (run,) = _run(app)
    assert run["status"] == "error" and "ERiC und die Hersteller-ID" in run["message"]
    app.config["ELSTER_HERSTELLER_ID"] = hersteller_id

    certificate = Path(app.config["ELSTER_CERTIFICATE_PATH"])
    certificate.rename(certificate.with_suffix(".weg"))
    (run,) = _run(app, now=MORNING + RETRY_AFTER)
    assert run["status"] == "error" and "ELSTER-Zertifikat" in run["message"]
    certificate.with_suffix(".weg").rename(certificate)

    with app.extensions["db_session_factory"]() as db:
        db.scalar(select(User)).is_active = False
        db.commit()
    (run,) = _run(app, now=MORNING + 2 * RETRY_AFTER)
    assert run["status"] == "error" and "nicht mehr aktiv" in run["message"]
    assert postbox.calls == [] and _documents(app) == []


def test_enabling_checks_what_the_run_needs(tmp_path: Path, monkeypatch) -> None:
    app, _client, company_id = _app(tmp_path)
    _Postbox(monkeypatch, _page([]))
    with app.extensions["db_session_factory"]() as db:
        db.add(User(username="bob", password_hash=hash_password("admin123"), role="Buchhalter"))
        db.commit()
        arguments = {"session": db, "company_id": company_id, "config": app.config}
        with pytest.raises(ElsterError, match="persönlichen Zugang"):
            enable_postbox_auto_fetch(**arguments, user_id=None, changed_by="api")
        bob = db.scalar(select(User.id).where(User.username == "bob"))
        with pytest.raises(ElsterNoticeRequiredError):
            enable_postbox_auto_fetch(**arguments, user_id=bob, changed_by="bob")
        db.get(Company, company_id).tax_number = None
        db.commit()
        anna = db.scalar(select(User.id).where(User.username == "anna"))
        with pytest.raises(ElsterError, match="Steuernummer"):
            enable_postbox_auto_fetch(**arguments, user_id=anna, changed_by="anna")
    assert not _status(app, company_id)["enabled"]
    assert _run(app) == []


def test_fetch_time() -> None:
    assert f"{fetch_time({}):%H:%M}" == "07:00"
    config = {"ELSTER_POSTBOX_FETCH_TIME": "05:30"}
    assert not due_now(config, datetime(2027, 1, 12, 4, 0, tzinfo=timezone.utc))  # 05:00 Berlin
    assert due_now(config, datetime(2027, 1, 12, 4, 30, tzinfo=timezone.utc))
    with pytest.raises(ElsterError, match="HH:MM"):
        fetch_time({"ELSTER_POSTBOX_FETCH_TIME": "früh"})


def test_cli_runs_enabled_companies(tmp_path: Path, monkeypatch) -> None:
    app, _client, company_id = _app(tmp_path)
    _Postbox(monkeypatch, _page([_entry("a1")]))
    _enable(app, company_id)
    result = app.test_cli_runner().invoke(args=["elster-postbox-fetch"])
    assert result.exit_code == 0, result.output
    assert f"Gesellschaft {company_id}: ok – 1 Dokument(e) als Beleg abgelegt." in result.output


# --- Oberfläche, REST, MCP -----------------------------------------------------------------


def test_web_switch_and_seen_marker(tmp_path: Path, monkeypatch) -> None:
    app, client, company_id = _app(tmp_path)
    _Postbox(monkeypatch, _page([_entry("a1"), _entry("a2")]))
    page = _text(client.get("/elster-postfach"))
    assert "Ausgeschaltet." in page and "Automatischen Abruf einschalten" in page

    data = {"company_id": company_id}
    done = _text(client.post("/elster-postfach/automatik", data=data, follow_redirects=True))
    assert "läuft täglich in Ihrem Namen" in done and "Automatischen Abruf ausschalten" in done
    _run(app)
    assert "Neue Dokumente im ELSTER-Postfach" in _text(client.get("/"))
    with app.extensions["db_session_factory"]() as db:
        from app.services.dashboard import open_task_counts

        assert open_task_counts(db, company_id)["elster_new_documents"] == 2

    first = _items(app, company_id)["a1"].id
    data["item_id"] = str(first)
    seen = _text(client.post("/elster-postfach/gelesen", data=data, follow_redirects=True))
    assert "1 Dokument(e) als gelesen markiert" in seen and "1 Dokument(e) sind neu" in seen
    del data["item_id"]
    client.post("/elster-postfach/gelesen", data=data)
    items = _items(app, company_id)
    assert all(item.seen_at and item.seen_by == "anna" for item in items.values())
    with app.extensions["db_session_factory"]() as db:
        assert open_task_counts(db, company_id)["elster_new_documents"] == 0
        assert mark_postbox_items_seen(session=db, company_id=company_id, changed_by="x") == 0

    data["action"] = "disable"
    off = _text(client.post("/elster-postfach/automatik", data=data, follow_redirects=True))
    assert "Der automatische Abruf ist ausgeschaltet." in off


def test_reader_cannot_switch(tmp_path: Path, monkeypatch) -> None:
    app, client, company_id = _app(tmp_path, role="Leser")
    _Postbox(monkeypatch, _page([]))
    assert "Automatischen Abruf einschalten" not in _text(client.get("/elster-postfach"))
    client.post("/elster-postfach/automatik", data={"company_id": company_id})
    assert not _status(app, company_id)["enabled"]


def _api(app, client) -> str:
    token = generate_api_token()
    with app.extensions["db_session_factory"]() as db:
        db.scalar(select(User)).api_token_hash = hash_api_token(token)
        db.commit()
    client.environ_base["HTTP_AUTHORIZATION"] = f"Bearer {token}"
    return token


def test_api(tmp_path: Path, monkeypatch) -> None:
    app, client, company_id = _app(tmp_path)
    _Postbox(monkeypatch, _page([_dated("a1", date(2027, 1, 4))]))
    _api(app, client)
    url = f"/api/v1/companies/{company_id}/elster-postbox"
    assert client.get(f"{url}/auto-fetch").get_json()["enabled"] is False
    assert client.get("/api/v1/companies/999/elster-postbox/auto-fetch").status_code == 404
    assert client.post(f"{url}/auto-fetch", json={"enabled": "ja"}).status_code == 400
    enabled = client.post(f"{url}/auto-fetch", json={"enabled": True}).get_json()
    assert enabled["enabled"] and enabled["user"] == "anna" and enabled["last_run"] is None

    _run(app)
    body = client.get(url).get_json()
    assert body["unseen"] == 1 and body["auto_fetch"]["last_run"]["status"] == "ok"
    (item,) = body["items"]
    assert item["seen"] is False
    assert (
        item["deadline"]["provided_on"],
        item["deadline"]["notified_on"],
        item["deadline"]["ends_on"],
    ) == ("2027-01-04", "2027-01-08", "2027-02-08")

    deadlines = client.get(
        "/api/v1/tax-deadlines", query_string={"company_id": company_id, "as_of": "2027-01-20"}
    ).get_json()
    (notice,) = deadlines["notice_deadlines"]
    assert (notice["status"], notice["days_left"], notice["running"]) == ("laeuft", 19, True)
    assert notice["item_id"] == item["id"] and notice["document_id"] == item["document_ids"][0]
    assert any("§ 122a" in note for note in deadlines["notes"])
    late = client.get(
        "/api/v1/tax-deadlines", query_string={"company_id": company_id, "as_of": "2027-03-01"}
    ).get_json()
    assert late["notice_deadlines"][0]["status"] == "abgelaufen"

    assert client.post(f"{url}/seen", json={"item_ids": []}).status_code == 400
    assert client.post(f"{url}/seen", json={"item_ids": [item["id"]]}).get_json()["marked"] == 1
    assert client.get(url).get_json()["unseen"] == 0
    assert client.post(f"{url}/auto-fetch", json={"enabled": False}).get_json()["enabled"] is False

    # Ohne bestätigte Hinweise lässt sich der Abruf nicht einschalten.
    with app.extensions["db_session_factory"]() as db:
        bob = User(username="bob", password_hash=hash_password("admin123"), role="Buchhalter")
        bob.api_token_hash = hash_api_token("bob-token")
        db.add(bob)
        db.commit()
    client.environ_base["HTTP_AUTHORIZATION"] = "Bearer bob-token"
    refused = client.post(f"{url}/auto-fetch", json={"enabled": True})
    assert refused.status_code == 422 and "Hinweise" in refused.get_json()["error"]


def test_mcp_tools(tmp_path: Path, monkeypatch) -> None:
    app, client, company_id = _app(tmp_path)
    _Postbox(monkeypatch, _page([_dated("a1", date(2027, 1, 4))]))
    server = MCPServer(http=_TestClientHttp(app.test_client(), token=_api(app, client)))

    def call(name: str, **arguments):
        result = server.handle(
            {
                "jsonrpc": "2.0",
                "id": name,
                "method": "tools/call",
                "params": {"name": name, "arguments": {"company_id": company_id, **arguments}},
            }
        )["result"]
        assert result["isError"] is False, result
        return json.loads(result["content"][0]["text"])

    assert call("get_elster_postbox_auto_fetch")["enabled"] is False
    assert call("set_elster_postbox_auto_fetch", enabled=True)["user"] == "anna"
    _run(app)
    status = call("get_elster_postbox_auto_fetch")
    assert status["last_run"]["stored"] == 1 and status["last_success_at"]
    (item,) = call("list_elster_postbox")["items"]
    assert item["deadline"]["ends_on"] == "2027-02-08"
    (notice,) = call("list_tax_deadlines", as_of="2027-01-20")["notice_deadlines"]
    assert notice["ends_on"] == "2027-02-08" and notice["status"] == "laeuft"
    assert call("mark_elster_postbox_seen")["marked"] == 1
    assert call("set_elster_postbox_auto_fetch", enabled=False)["enabled"] is False
