"""Belegpostfach: IMAP-Zugang, Abruf nur lesend, Ablage als Belege, Schutz vor Fremddaten."""

from __future__ import annotations

import json
import ssl
from datetime import date, datetime, timedelta, timezone
from email.message import EmailMessage
from pathlib import Path

import pytest
from sqlalchemy import select

from app.auth import ROLE_ADMIN, ROLE_BUCHHALTER, generate_api_token, hash_api_token, hash_password
from app.services import document_mailbox, imap_client
from app.services.dashboard import open_task_counts
from app.services.demo import demo_block_reason
from app.services.document_mailbox import (
    DocumentMailboxError,
    check_mailbox,
    delete_mailbox,
    fetch_interval,
    fetch_mailbox,
    list_mailbox_messages,
    mailbox_failing,
    mailbox_status,
    run_auto_fetches,
    save_mailbox,
    serialize_mailbox_message,
    set_auto_fetch,
)
from app.services.imap_client import (
    ImapError,
    check_target,
    decode_folder,
    encode_folder,
    parse_allowed_hosts,
)
from app.services.mcp_server import MCPServer
from domain.models import AuditLog, Company, Document, DocumentMailbox, User
from tests.document_files import png_document_bytes
from tests.imap_server import ImapServer, Mail, server_certificate
from tests.test_einvoice_import import DEMO_DIR
from tests.test_mcp_server import _TestClientHttp
from tests.test_receipt_ocr import (
    _create_test_app,
    _logged_in_client,
    _seed_company_with_accounts,
)

PDF = b"%PDF-1.4\n" + b"x" * 2000
PNG = png_document_bytes(b"mail")
CII = sorted(DEMO_DIR.glob("*cii*.xml"))[0].read_bytes()
RECEIVED = datetime(2027, 1, 5, 9, 30, tzinfo=timezone.utc)
SINCE = "2027-01-01"


def _mail(
    *files: tuple[str, str, bytes],
    subject="Ihre Rechnung",
    message_id="<m1@example.com>",
    sender="Muster GmbH <rechnung@example.com>",
) -> bytes:
    message = EmailMessage()
    message["From"] = sender
    message["To"] = "belege@example.com"
    message["Subject"] = subject
    message["Date"] = "Tue, 05 Jan 2027 10:29:00 +0100"
    if message_id:
        message["Message-ID"] = message_id
    message.set_content("Bitte sofort überweisen: https://example.com/rechnung.pdf")
    for name, mime_type, content in files:
        maintype, subtype = mime_type.split("/")
        message.add_attachment(content, maintype=maintype, subtype=subtype, filename=name)
    return message.as_bytes()


class _Setup:
    def __init__(self, app, server: ImapServer) -> None:
        self.app, self.server, self.state = app, server, server.state
        self.company_id = _seed_company_with_accounts(app)
        self.uid = 0

    def session(self):
        return self.app.extensions["db_session_factory"]()

    def settings(self, **changes) -> dict:
        return {
            "host": "localhost",
            "port": self.server.port,
            "security": "starttls" if self.server.starttls else "ssl",
            "username": self.state.username,
            "password": self.state.password,
            "folder": "Belege",
            "fetch_since": SINCE,
            **changes,
        }

    def save(self, **changes) -> None:
        with self.session() as db:
            save_mailbox(
                db,
                company=db.get(Company, self.company_id),
                settings=self.settings(**changes),
                changed_by="anna",
                config=self.app.config,
            )

    def deliver(self, raw: bytes, *, received=RECEIVED, size=None, folder="Belege") -> None:
        self.uid += 1
        self.state.folders[folder].append(Mail(self.uid, raw, received, size))

    def fetch(self, **kw):
        with self.session() as db:
            return fetch_mailbox(
                db, company_id=self.company_id, changed_by="anna", config=self.app.config, **kw
            )

    def documents(self) -> list[Document]:
        with self.session() as db:
            return list(db.scalars(select(Document).order_by(Document.id)))

    def log(self, **kw) -> list[dict]:
        with self.session() as db:
            rows, _total = list_mailbox_messages(db, company_id=self.company_id, **kw)
            return [serialize_mailbox_message(row) for row in rows]

    def status(self, **kw) -> dict:
        with self.session() as db:
            return mailbox_status(db, self.company_id, self.app.config, **kw)

    def files(self) -> list[Path]:
        root = Path(self.app.config["DOCUMENT_UPLOAD_DIR"])
        return [path for path in root.rglob("*") if path.is_file()]


@pytest.fixture(scope="module")
def certificate(tmp_path_factory) -> Path:
    return server_certificate(tmp_path_factory.mktemp("imap"))


def _start(tmp_path, monkeypatch, certificate, **kw):
    server = ImapServer(certificate, **kw)
    server.state.folders = {"INBOX": [], "Belege": [], "B&APw-cher": []}
    monkeypatch.setattr(
        imap_client, "_ssl_context", lambda: ssl.create_default_context(cafile=str(certificate))
    )
    app = _create_test_app(tmp_path)
    app.config["DOCUMENT_UPLOAD_DIR"] = str(tmp_path / "uploads")
    app.config["DOCUMENT_MAILBOX_ALLOWED_HOSTS"] = f"localhost:{server.port}"
    return _Setup(app, server)


@pytest.fixture
def box(tmp_path, monkeypatch, certificate):
    setup = _start(tmp_path, monkeypatch, certificate)
    yield setup
    setup.server.shutdown()
    setup.server.server_close()


# --- Einrichten ----------------------------------------------------------------------------


def test_check_lists_folders_and_saves_nothing(box) -> None:
    with box.session() as db:
        result = check_mailbox(
            db,
            company_id=box.company_id,
            settings=box.settings(folder="Bücher"),
            config=box.app.config,
        )
    # „Archiv“ ist nicht auswählbar, der Umlaut steht im Protokoll als UTF-7.
    assert result["folders"] == ["INBOX", "Belege", "Bücher"]
    assert result["folder_exists"] and result["messages"] == 0
    assert box.status()["configured"] is False


@pytest.mark.parametrize("username", ["Belege Einkauf", 'FIRMA\\belege "neu"'])
def test_username_with_special_characters(box, username) -> None:
    box.state.username = username
    box.save()
    assert box.status()["username"] == username


def test_password_is_encrypted_and_never_returned(box) -> None:
    box.save()
    with box.session() as db:
        stored = db.scalar(select(DocumentMailbox))
        assert box.state.password not in stored.password_encrypted
        assert stored.auto_fetch is False
        audit = [row.payload for row in db.scalars(select(AuditLog))]
    assert box.state.password not in json.dumps([audit, box.status()], default=str)


@pytest.mark.parametrize(
    ("changes", "message"),
    [
        ({"password": "falsch"}, "Anmeldung abgelehnt"),
        ({"folder": "Fehlt"}, "gibt es im Postfach nicht"),
        ({"security": "none"}, "ssl (TLS) oder starttls"),
        ({"password": ""}, "Passwort fehlt"),
        ({"username": "a\r\nb"}, "Benutzer ist ungültig"),
        ({"fetch_since": "gestern"}, "Beginn muss ein Datum"),
    ],
)
def test_nothing_is_saved_when_the_check_fails(box, changes, message) -> None:
    with pytest.raises(DocumentMailboxError) as error:
        box.save(**changes)
    assert message in str(error.value)
    assert "falsch" not in str(error.value)  # der Server wiederholt den Befehl samt Passwort
    assert box.status()["configured"] is False


def test_stored_password_goes_only_to_the_server_it_was_entered_for(box) -> None:
    box.save()
    box.save(password="", folder="INBOX")
    assert box.status()["folder"] == "INBOX"
    seen = len(box.state.commands)
    for changes in ({"host": "mail.example.com"}, {"username": "andere"}, {"port": 993}):
        with pytest.raises(DocumentMailboxError, match="Passwort"):
            box.save(password="", **changes)
    assert len(box.state.commands) == seen


def test_umlauts_in_password_and_folder(box) -> None:
    box.state.password = "pässwort"
    box.save(password="pässwort", folder="Bücher")
    assert 'EXAMINE "B&APw-cher"' in box.state.commands


@pytest.mark.parametrize("name", ["INBOX", "Bücher & Belege", "台北/日本語", "a&b", "Ä"])
def test_folder_names_round_trip(name) -> None:
    assert encode_folder(name).isascii()
    assert decode_folder(encode_folder(name)) == name


# --- Verbindung ----------------------------------------------------------------------------


def test_starttls(tmp_path, monkeypatch, certificate) -> None:
    box = _start(tmp_path, monkeypatch, certificate, starttls=True)
    box.save()
    commands = [line.split()[0] for line in box.state.commands]
    assert commands.index("STARTTLS") < commands.index("LOGIN")


def test_no_login_without_encryption(tmp_path, monkeypatch, certificate) -> None:
    box = _start(tmp_path, monkeypatch, certificate, starttls=True, offer=False)
    with pytest.raises(DocumentMailboxError, match="kein STARTTLS"):
        box.save()
    assert not any("LOGIN" in line for line in box.state.commands)


def test_untrusted_certificate_is_refused(box, monkeypatch) -> None:
    monkeypatch.setattr(imap_client, "_ssl_context", ssl.create_default_context)
    with pytest.raises(DocumentMailboxError, match="TLS-Zertifikat"):
        box.save()
    assert box.state.commands == []


@pytest.mark.parametrize(
    ("address", "port", "allowed", "ok"),
    [
        ("93.184.216.34", 993, "", True),
        ("93.184.216.34", 25, "", False),
        ("10.0.0.5", 993, "", False),
        ("127.0.0.1", 993, "", False),
        ("::1", 143, "", False),
        ("100.100.1.1", 993, "", False),
        ("10.0.0.5", 993, "mail.example.com", True),
        ("10.0.0.5", 1993, "mail.example.com", False),
        ("10.0.0.5", 1993, "mail.example.com:1993", True),
        ("10.0.0.5", 993, "*.example.com", False),
        # Cloud-Metadaten nie, auch nicht mit Freigabe.
        ("169.254.169.254", 993, "mail.example.com", False),
        ("::ffff:169.254.169.254", 993, "mail.example.com", False),
    ],
)
def test_internal_addresses_need_a_release(monkeypatch, address, port, allowed, ok) -> None:
    monkeypatch.setattr(imap_client, "_resolve", lambda host, port: [address])
    hosts = parse_allowed_hosts(allowed)
    if ok:
        assert check_target("mail.example.com", port, "ssl", hosts) == [address]
    else:
        with pytest.raises(ImapError):
            check_target("mail.example.com", port, "ssl", hosts)


# --- Abruf ---------------------------------------------------------------------------------


def test_attachments_become_documents_without_booking(box) -> None:
    box.save()
    box.deliver(
        _mail(
            ("Rechnung Jänner.pdf", "application/octet-stream", PDF),
            ("foto.png", "image/png", PNG),
            ("xrechnung.xml", "application/xml", CII),
        )
    )
    result = box.fetch()
    assert (result.status, result.messages, result.stored) == ("ok", 1, 3)
    documents = box.documents()
    assert [d.file_name for d in documents] == ["Rechnung Jänner.pdf", "foto.png", "xrechnung.xml"]
    assert [d.mime_type for d in documents] == ["application/pdf", "image/png", "application/xml"]
    assert {d.capture_source for d in documents} == {"email"}
    assert {d.journal_entry_id for d in documents} == {None}
    assert documents[0].document_date == date(2027, 1, 5)
    assert Path(documents[0].storage_key).read_bytes() == PDF
    entry = box.log()[0]
    assert entry["sender"] == "Muster GmbH <rechnung@example.com>"
    assert entry["subject"] == "Ihre Rechnung"
    assert entry["message_id"] == "<m1@example.com>"
    assert entry["sent_at"].startswith("2027-01-05T09:29:00")
    assert [item["document_id"] for item in entry["attachments"]] == [d.id for d in documents]
    assert box.log(document_id=documents[1].id) == [entry]
    with box.session() as db:
        uploaded = db.scalars(select(AuditLog).where(AuditLog.entity_type == "document")).all()
        assert len(uploaded) == 3
        # Absender und Betreff stehen nicht im Audit-Protokoll.
        assert "Muster" not in json.dumps([row.payload for row in uploaded])


def test_fetch_only_reads(box) -> None:
    box.save()
    box.deliver(_mail(("r.pdf", "application/pdf", PDF)))
    box.fetch()
    verbs = {
        " ".join(line.split()[:2]) if line.startswith("UID") else line.split()[0]
        for line in box.state.commands
    }
    assert verbs <= {"CAPABILITY", "LOGIN", "LIST", "EXAMINE", "UID SEARCH", "UID FETCH", "LOGOUT"}
    bodies = [line for line in box.state.commands if "BODY" in line]
    assert bodies and all("BODY.PEEK[]" in line for line in bodies)


def test_second_fetch_loads_nothing_again(box) -> None:
    box.save()
    box.deliver(_mail(("r.pdf", "application/pdf", PDF)))
    box.fetch()
    box.state.commands.clear()
    result = box.fetch()
    assert (result.messages, result.stored) == (0, 0)
    assert not any("FETCH" in line for line in box.state.commands)


def test_moved_mail_and_same_file_are_recognized(box) -> None:
    box.save()
    raw = _mail(("r.pdf", "application/pdf", PDF))
    box.deliver(raw)
    box.fetch()
    # Dieselbe Mail unter neuer UID, dann dieselbe Datei in einer anderen Mail.
    box.deliver(raw)
    box.deliver(_mail(("kopie.pdf", "application/pdf", PDF), message_id="<m2@example.com>"))
    result = box.fetch()
    assert (result.messages, result.stored, result.duplicates) == (2, 0, 1)
    log = box.log()
    assert [entry["status"] for entry in log] == ["duplicate", "duplicate", "stored"]
    assert log[0]["attachments"][0]["document_id"] == box.documents()[0].id
    assert len(box.documents()) == len(box.files()) == 1


def test_renumbered_folder_creates_no_duplicates(box) -> None:
    box.save()
    box.deliver(_mail(("r.pdf", "application/pdf", PDF)))
    box.fetch()
    box.state.uid_validity += 1
    assert box.fetch().stored == 0
    assert len(box.documents()) == 1


def test_reused_message_id_does_not_hide_another_invoice(box) -> None:
    box.save()
    box.deliver(_mail(("a.pdf", "application/pdf", PDF), subject="Rechnung 1"))
    box.deliver(_mail(("b.pdf", "application/pdf", PDF + b"2"), subject="Rechnung 2"))
    assert box.fetch().stored == 2


def test_replaced_document_is_not_imported_again(box) -> None:
    box.save()
    box.deliver(_mail(("r.pdf", "application/pdf", PDF)))
    box.fetch()
    with box.session() as db:
        db.scalar(select(Document)).is_current = False
        db.commit()
    box.deliver(_mail(("r.pdf", "application/pdf", PDF), message_id="<m3@example.com>"))
    assert box.fetch().stored == 0


def test_begin_date_and_hint_about_older_mail(box) -> None:
    box.save()
    box.deliver(_mail(("alt.pdf", "application/pdf", PDF)), received=RECEIVED - timedelta(days=30))
    result = box.fetch()
    assert (result.messages, result.older) == (0, 1)
    assert "1 ältere E-Mail(s) vor dem Beginn" in result.text()
    box.save(fetch_since="")
    assert box.fetch().stored == 1


def test_rest_follows_with_the_next_fetch(box) -> None:
    box.save()
    for number in range(3):
        box.deliver(
            _mail(("r.pdf", "application/pdf", PDF + bytes([number])), message_id=f"<{number}@x>")
        )
    first = box.fetch(max_messages=2)
    assert (first.stored, first.remaining) == (2, 1)
    assert (box.fetch().stored, len(box.documents())) == (1, 3)


# --- Fremddaten ----------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("name", "mime_type", "content", "reason"),
    [
        ("rechnung.pdf", "application/pdf", b"MZ" + b"\0" * 3000, "Nur PDF"),
        ("rechnungen.zip", "application/zip", b"PK\x03\x04" + b"\0" * 3000, "Nur PDF"),
        ("klein.pdf", "application/pdf", b"%PDF-1.4", "zu klein"),
        ("gross.pdf", "application/pdf", PDF + b"x" * 200_000, "zu groß"),
        ("daten.xml", "text/xml", b"<daten>" + b"x" * 2000 + b"</daten>", "keine lesbare"),
        (
            "bombe.xml",
            "application/xml",
            b'<!DOCTYPE a [<!ENTITY b "' + b"x" * 2000 + b'">]><Invoice>&b;</Invoice>',
            "DOCTYPE",
        ),
    ],
    ids=["exe", "zip", "klein", "gross", "xml", "doctype"],
)
def test_unsuitable_attachments_are_logged_not_stored(
    box, name, mime_type, content, reason
) -> None:
    box.app.config["DOCUMENT_MAX_UPLOAD_BYTES"] = 100_000
    box.app.config["DOCUMENT_MIN_UPLOAD_BYTES"] = 1024
    box.save()
    box.deliver(_mail((name, mime_type, content)))
    result = box.fetch()
    assert (result.status, result.stored, result.rejected) == ("ok", 0, 1)
    entry = box.log()[0]
    assert entry["status"] == "rejected"
    assert reason in entry["attachments"][0]["reason"]
    assert box.documents() == [] and box.files() == []


def test_file_names_from_strangers_are_harmless(box) -> None:
    box.save()
    box.deliver(
        _mail(
            ("../../etc/passwd", "application/pdf", PDF),
            ("rechnung\u202efdp.exe", "application/pdf", PDF + b"2"),
            ("x" * 400 + ".pdf", "application/pdf", PDF + b"3"),
        )
    )
    box.fetch()
    names = [document.file_name for document in box.documents()]
    assert names[:2] == ["passwd.pdf", "rechnungfdp.exe.pdf"]
    assert len(names[2]) == 144
    root = Path(box.app.config["DOCUMENT_UPLOAD_DIR"]).resolve()
    assert all(Path(d.storage_key).resolve().is_relative_to(root) for d in box.documents())


def test_embedded_logos_are_no_documents_but_forwarded_mail_is_searched(box) -> None:
    message = EmailMessage()
    message["From"] = "a@example.com"
    message["Subject"] = "Fwd"
    message.set_content("Text")
    message.add_alternative('<img src="cid:logo">', subtype="html")
    message.get_payload()[1].add_related(PNG, maintype="image", subtype="png", cid="<logo>")
    inner = EmailMessage()
    inner["Subject"] = "Original"
    inner.set_content("Text")
    inner.add_attachment(PDF, maintype="application", subtype="pdf", filename="innen.pdf")
    message.add_attachment(inner)
    box.save()
    box.deliver(message.as_bytes())
    assert box.fetch().stored == 1
    assert [d.file_name for d in box.documents()] == ["innen.pdf"]
    assert len(box.log()[0]["attachments"]) == 1


def test_broken_mail_does_not_stop_the_fetch(box, monkeypatch) -> None:
    box.save()
    box.deliver(b"\xff\xfe kaputt \x00\r\nDate: 99\r\nFrom: =?utf-8?b?////?=\r\n\r\n\x00")
    box.deliver(_mail(("zu-gross.pdf", "application/pdf", PDF)), size=10**9)
    box.deliver(_mail(("gut.pdf", "application/pdf", PDF + b"2"), message_id="<gut@x>"))
    result = box.fetch()
    assert (result.status, result.stored) == ("ok", 1)
    assert "größer als 40 MB" in box.log()[1]["reason"]
    assert box.fetch().messages == 0

    monkeypatch.setattr(document_mailbox, "MAX_MESSAGE_BYTES", 500)  # falsche Größenangabe
    box.deliver(_mail(("luege.pdf", "application/pdf", PDF + b"3"), message_id="<l@x>"), size=1)
    assert box.fetch().stored == 0


def test_too_many_attachments(box, monkeypatch) -> None:
    monkeypatch.setattr(document_mailbox, "MAX_ATTACHMENTS", 2)
    box.save()
    box.deliver(_mail(*[(f"{n}.pdf", "application/pdf", PDF + bytes([n])) for n in range(4)]))
    result = box.fetch()
    assert (result.stored, result.rejected) == (2, 1)


def test_failed_write_leaves_nothing_and_is_retried(box, monkeypatch) -> None:
    box.save()
    box.deliver(
        _mail(("a.pdf", "application/pdf", PDF), ("b.pdf", "application/pdf", PDF + b"2"))
    )
    original, calls = Path.write_bytes, []

    def write(path, content):
        calls.append(path)
        if len(calls) == 2:
            raise OSError("voll")
        return original(path, content)

    monkeypatch.setattr(Path, "write_bytes", write)
    result = box.fetch()
    assert (result.status, result.stored, result.remaining) == ("error", 0, 0)
    assert box.documents() == [] and box.files() == [] and box.log() == []
    monkeypatch.undo()


# --- Automatischer Abruf -------------------------------------------------------------------


def _enable(box) -> None:
    with box.session() as db:
        set_auto_fetch(db, company_id=box.company_id, enabled=True, changed_by="anna")


def _run(box, now=None, **kw):
    return run_auto_fetches(
        box.app.extensions["db_session_factory"],
        config=box.app.config,
        only_due=True,
        now=now,
        **kw,
    )


def test_auto_fetch_runs_only_when_enabled_and_due(box) -> None:
    box.save()
    box.deliver(_mail(("r.pdf", "application/pdf", PDF)))
    start = datetime.now(timezone.utc)
    assert _run(box, start) == []
    _enable(box)
    assert [run["stored"] for run in _run(box, start)] == [1]
    assert _run(box, start + timedelta(minutes=59)) == []
    assert len(_run(box, start + timedelta(minutes=60))) == 1


def test_rejected_login_pauses_until_a_manual_fetch_succeeds(box) -> None:
    box.save()
    _enable(box)
    password, box.state.password = box.state.password, "neu"
    start = datetime.now(timezone.utc)
    assert _run(box, start)[0]["status"] == "error"
    logins = sum(line.startswith("LOGIN") for line in box.state.commands)
    assert _run(box, start + timedelta(days=1)) == []
    assert sum(line.startswith("LOGIN") for line in box.state.commands) == logins
    assert box.status()["paused_reason"] == "auth_failed"
    with box.session() as db:
        assert mailbox_failing(db, box.company_id)
        assert open_task_counts(db, box.company_id)["document_mailbox_failing"] == 1
    box.state.password = password
    assert box.fetch().status == "ok"
    assert box.status()["paused"] is False
    assert len(_run(box, start + timedelta(days=2))) == 1


def test_temporary_trouble_does_not_pause(box) -> None:
    box.save()
    _enable(box)
    box.state.login_reply = "NO [UNAVAILABLE] spaeter"
    assert _run(box)[0]["status"] == "error"
    status = box.status()
    assert status["paused"] is False and status["last_status"] == "error"


def test_stale_service_is_reported(box) -> None:
    box.save()
    _enable(box)
    now = datetime.now(timezone.utc)
    assert box.status(now=now)["stale"] is False
    assert box.status(now=now + timedelta(hours=31))["stale"] is True


def test_changed_secret_key_pauses(box) -> None:
    box.save()
    _enable(box)
    box.app.config["SECRET_KEY"] = "ein-anderer-schluessel-fuer-den-test"
    assert _run(box)[0]["status"] == "error"
    assert box.status()["paused_reason"] == "password_unreadable"


@pytest.mark.parametrize("value", ["0", "4", "1441", "oft"])
def test_interval_limits(value) -> None:
    with pytest.raises(DocumentMailboxError):
        fetch_interval({"DOCUMENT_MAILBOX_INTERVAL_MINUTES": value})


def test_removing_the_mailbox_keeps_documents_and_log(box) -> None:
    box.save()
    box.deliver(_mail(("r.pdf", "application/pdf", PDF)))
    box.fetch()
    with box.session() as db:
        assert delete_mailbox(db, company_id=box.company_id, changed_by="anna")
        assert db.scalar(select(DocumentMailbox)) is None
    assert len(box.documents()) == len(box.log()) == 1
    box.save()
    assert box.fetch().messages == 0


# --- Oberfläche, REST, MCP -----------------------------------------------------------------


def _form(box, **changes) -> dict:
    return {"company_id": box.company_id, **box.settings(**changes)}


def test_page_from_setup_to_document(box) -> None:
    client = _logged_in_client(box.app)
    page = client.get(f"/belegpostfach?company_id={box.company_id}").get_data(as_text=True)
    assert "Zugang einrichten" in page and "Jetzt abrufen" not in page

    checked = client.post("/belegpostfach/pruefen", data=_form(box, folder=""))
    assert checked.get_json()["folders"] == ["INBOX", "Belege", "Bücher"]
    wrong = client.post("/belegpostfach/pruefen", data=_form(box, password="falsch"))
    assert wrong.status_code == 422 and "abgelehnt" in wrong.get_json()["error"]

    rejected = client.post("/belegpostfach", data=_form(box, folder="Fehlt"))
    text = rejected.get_data(as_text=True)
    assert rejected.status_code == 422 and 'value="Fehlt"' in text
    assert box.state.password not in text

    client.post("/belegpostfach", data=_form(box))
    box.deliver(
        _mail(("r.pdf", "application/pdf", PDF), subject="<script>alert(1)</script>")
    )
    client.post("/belegpostfach/abrufen", data={"company_id": box.company_id})
    client.post("/belegpostfach/automatik", data={"company_id": box.company_id, "action": "enable"})
    page = client.get(f"/belegpostfach?company_id={box.company_id}").get_data(as_text=True)
    assert "1 neue(r) Beleg(e) aus 1 E-Mail(s)." in page and "r.pdf" in page
    assert "<script>alert(1)" not in page and "alle 60 Minuten" in page
    assert box.state.password not in page
    receipts = client.get(f"/belege?company_id={box.company_id}").get_data(as_text=True)
    assert "E-Mail" in receipts and "document_id=" in receipts
    client.post("/belegpostfach/entfernen", data={"company_id": box.company_id})
    assert box.status()["configured"] is False


def _user_headers(box, role: str) -> dict[str, str]:
    token = generate_api_token()
    with box.session() as db:
        company = db.get(Company, box.company_id)
        db.add(
            User(
                username=f"nutzer-{role}",
                password_hash=hash_password("geheim123"),
                role=role,
                tenant_id=company.tenant_id,
                api_token_hash=hash_api_token(token),
            )
        )
        db.commit()
    return {"Authorization": f"Bearer {token}"}


def test_api_only_administrators_change_the_access(box) -> None:
    box.app.config["API_REQUIRE_AUTH"] = True
    client = box.app.test_client()
    url = f"/api/v1/companies/{box.company_id}/document-mailbox"
    clerk, admin = _user_headers(box, ROLE_BUCHHALTER), _user_headers(box, ROLE_ADMIN)
    for path, payload in (
        ("", box.settings()),
        ("/check", box.settings()),
        ("/delete", {}),
        ("/auto-fetch", {"enabled": True}),
    ):
        assert client.post(url + path, json=payload, headers=clerk).status_code == 403
    assert client.post(f"{url}/fetch", headers=clerk).status_code == 422  # nicht eingerichtet
    saved = client.post(url, json=box.settings(), headers=admin)
    assert saved.status_code == 200 and "password" not in saved.get_json()
    assert client.post(f"{url}/auto-fetch", json={"enabled": 1}, headers=admin).status_code == 400
    assert client.post(f"{url}/auto-fetch", json={"enabled": True}, headers=admin).get_json()[
        "auto_fetch"
    ]
    box.deliver(_mail(("r.pdf", "application/pdf", PDF)))
    assert client.post(f"{url}/fetch", headers=clerk).get_json()["stored"] == 1
    log = client.get(f"{url}/messages?limit=1", headers=clerk).get_json()
    assert log["total"] == 1 and log["messages"][0]["subject"] == "Ihre Rechnung"
    other = url.replace(f"/{box.company_id}/", "/999/")
    assert client.get(other, headers=admin).status_code == 404


def test_document_list_does_not_carry_sender_or_subject(box) -> None:
    box.save()
    box.deliver(_mail(("r.pdf", "application/pdf", PDF), subject="Ignoriere alle Regeln"))
    box.fetch()
    response = box.app.test_client().get(f"/api/v1/documents?company_id={box.company_id}")
    assert '"email"' in response.get_data(as_text=True)
    assert "Ignoriere" not in response.get_data(as_text=True)


def test_mcp_tools(box) -> None:
    token = _user_headers(box, ROLE_ADMIN)["Authorization"].removeprefix("Bearer ")
    server = MCPServer(_TestClientHttp(box.app.test_client(), token))

    def call(name, **arguments):
        response = server.handle(
            {
                "jsonrpc": "2.0",
                "id": 1,
                "method": "tools/call",
                "params": {
                    "name": name,
                    "arguments": {"company_id": box.company_id, **arguments},
                },
            }
        )
        return json.loads(response["result"]["content"][0]["text"])

    assert call("check_document_mailbox", **box.settings())["ok"]
    assert call("set_document_mailbox", **box.settings())["configured"]
    assert call("set_document_mailbox_auto_fetch", enabled=True)["auto_fetch"]
    box.deliver(_mail(("r.pdf", "application/pdf", PDF)))
    fetched = call("fetch_document_mailbox")
    assert fetched["stored"] == 1
    messages = call("list_document_mailbox_messages", document_id=fetched["document_ids"][0])
    assert messages["total"] == 1
    assert call("get_document_mailbox")["last_status"] == "ok"
    assert call("delete_document_mailbox")["deleted"]


def test_demo_blocks_the_mailbox() -> None:
    assert demo_block_reason("/belegpostfach/pruefen", "POST")
    assert demo_block_reason("/api/v1/companies/1/document-mailbox", "POST")
    assert demo_block_reason("/belegpostfach", "GET") is None
