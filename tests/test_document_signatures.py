"""Unterschriften über Documenso: anfordern, Stand abrufen, Webhook, zurückziehen (ADR-014)."""

from __future__ import annotations

import json
import threading
from datetime import date, timedelta
from http.server import BaseHTTPRequestHandler, HTTPServer
from io import BytesIO
from pathlib import Path
from uuid import uuid4

import pytest
from pypdf import PdfReader
from reportlab.pdfgen import canvas
from sqlalchemy import select

from app import create_app
from app.auth import hash_api_token, hash_password
from app.services import documenso
from app.services import document_signatures as ds
from app.services.demo import demo_block_reason
from app.services.documenso import DocumensoClient, DocumensoConfig, DocumensoError
from app.services.documents import document_file_metadata
from domain.models import AuditLog, Company, Document, DocumentSignature, Tenant, User

SECRET = "webhook-test-secret"
TOKENS = {"admin": "obk_sign-admin", "pruefer": "obk_sign-pruefer", "fremd": "obk_sign-fremd"}
ERIKA = {"name": "Erika Müster", "email": "erika@example.test"}
LUKASZ = {"name": "Łukasz Beispiel", "email": "lukasz@example.test"}


def _pdf(text: str = "Vertrag", pages: int = 1) -> bytes:
    buffer = BytesIO()
    pdf = canvas.Canvas(buffer, pageCompression=0)
    for page in range(pages):
        pdf.drawString(60, 780, f"{text} Seite {page + 1}")
        for line in range(60):
            pdf.drawString(60, 760 - line * 10, f"Absatz {line} " + "x" * 60)
        pdf.showPage()
    pdf.save()
    return buffer.getvalue()


class FakeDocumenso:
    """Merkt sich Aufrufe und spielt den Stand eines Dokuments wie Documenso v2 vor."""

    def __init__(self) -> None:
        self.config = DocumensoConfig("http://documenso.test", "http://sign.test", "api_x")
        self.calls: list[str] = []
        self.envelopes: dict[str, dict] = {}
        self.uploads: list[tuple[dict, str, bytes]] = []
        self.fail: dict[str, DocumensoError] = {}
        self.cancel_reason: str | None = None
        self.signed = _pdf("Unterschrieben", pages=3)
        self.on_cancel = None

    def _call(self, name: str) -> None:
        self.calls.append(name)
        if name in self.fail:
            raise self.fail[name]

    def create_envelope(self, payload, *, file_name, content):
        self._call("create")
        envelope_id = f"envelope_{len(self.envelopes) + 1}"
        self.uploads.append((payload, file_name, content))
        self.envelopes[envelope_id] = {
            "id": envelope_id,
            "status": "DRAFT",
            "team": {"url": "team"},
            "envelopeItems": [{"id": "item_1"}],
            "recipients": [
                {
                    "name": r["name"],
                    "email": r["email"],
                    "role": "SIGNER",
                    "signingOrder": r["signingOrder"],
                    "signingStatus": "NOT_SIGNED",
                    "token": "geheimer-signierlink",
                }
                for r in payload["recipients"]
            ],
        }
        return envelope_id

    def distribute(self, envelope_id):
        self._call("distribute")
        self.envelopes[envelope_id]["status"] = "PENDING"

    def get_envelope(self, envelope_id):
        self._call("get")
        if envelope_id not in self.envelopes:
            raise DocumensoError("Documenso meldet HTTP 404.", status=404)
        return self.envelopes[envelope_id]

    def cancel(self, envelope_id, reason=None):
        self._call("cancel")
        self.cancel_reason = reason
        self.envelopes[envelope_id]["status"] = "CANCELLED"

    def delete(self, envelope_id):
        self._call("delete")
        del self.envelopes[envelope_id]

    def download_signed(self, item_id):
        self._call("download")
        return self.signed

    # --- Verhalten der Unterzeichner ---

    def sign(self, envelope_id: str, *emails: str) -> None:
        envelope = self.envelopes[envelope_id]
        for recipient in envelope["recipients"]:
            if not emails or recipient["email"] in emails:
                recipient["signingStatus"] = "SIGNED"
                recipient["signedAt"] = "2026-12-20T10:00:00.000Z"
        if all(r["signingStatus"] == "SIGNED" for r in envelope["recipients"]):
            envelope["status"] = "COMPLETED"

    def reject(self, envelope_id: str, reason: str) -> None:
        envelope = self.envelopes[envelope_id]
        envelope["status"] = "REJECTED"
        envelope["recipients"][0] |= {"signingStatus": "REJECTED", "rejectionReason": reason}


@pytest.fixture
def fake(monkeypatch):
    client = FakeDocumenso()
    monkeypatch.setattr(documenso, "build_client", lambda config: client)
    return client


def _app(tmp_path: Path, **overrides):
    config = {
        "TESTING": True,
        "DATABASE_URL": f"sqlite+pysqlite:///{tmp_path / 'sign.db'}",
        "DOCUMENT_UPLOAD_DIR": str(tmp_path / "uploads"),
        "API_REQUIRE_AUTH": True,
        "DOCUMENSO_URL": "http://documenso.test",
        "DOCUMENSO_API_TOKEN": "api_test",
        "DOCUMENSO_WEBHOOK_SECRET": SECRET,
    }
    config.update(overrides)
    app = create_app(config)
    with app.extensions["db_session_factory"]() as session:
        tenants = [Tenant(name="Mandant"), Tenant(name="Anderer Mandant")]
        session.add_all(tenants)
        session.flush()
        session.add_all(Company(tenant_id=t.id, name=f"{t.name} GmbH") for t in tenants)
        for username, role, tenant in (
            ("admin", "Admin", tenants[0]),
            ("pruefer", "Pruefer", tenants[0]),
            ("fremd", "Admin", tenants[1]),
        ):
            session.add(
                User(
                    username=username,
                    password_hash=hash_password("admin123"),
                    role=role,
                    tenant_id=tenant.id,
                    api_token_hash=hash_api_token(TOKENS[username]),
                )
            )
        session.commit()
    return app


def _session(app):
    return app.extensions["db_session_factory"]()


def _add_document(app, content: bytes | None = None, **fields) -> int:
    content = content or _pdf()
    with _session(app) as session:
        company = session.scalar(select(Company).order_by(Company.id))
        path = Path(app.config["DOCUMENT_UPLOAD_DIR"]) / f"{uuid4().hex}.pdf"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(content)
        metadata = document_file_metadata(content)
        values = {
            "tenant_id": company.tenant_id,
            "company_id": company.id,
            "file_name": "vertrag.pdf",
            "mime_type": "application/pdf",
            "storage_key": str(path),
            "file_sha256": metadata.file_sha256,
            "file_size_bytes": metadata.file_size_bytes,
            "document_date": date(2026, 12, 1),
            "capture_source": "web",
        } | fields
        document = Document(**values)
        session.add(document)
        session.commit()
        return document.id


def _api(app, method: str, path: str, user: str = "admin", **kwargs):
    return app.test_client().open(
        f"/api/v1{path}",
        method=method,
        headers={"Authorization": f"Bearer {TOKENS[user]}"},
        **kwargs,
    )


def _request(app, document_id: int, user: str = "admin", **fields):
    body = {"document_id": document_id, "recipients": [ERIKA, LUKASZ]} | fields
    return _api(app, "POST", "/document-signatures", user, json=body)


def _webhook(app, external_id: object, secret: str = SECRET):
    return app.test_client().post(
        "/api/v1/document-signatures/webhook",
        json={"event": "DOCUMENT_COMPLETED", "payload": {"externalId": external_id}},
        headers={"X-Documenso-Secret": secret},
    )


def _external_id(app, signature_id: int) -> str:
    with _session(app) as session:
        return session.get(DocumentSignature, signature_id).external_id


def _audit(app) -> list[tuple[str, str, dict]]:
    with _session(app) as session:
        rows = session.scalars(
            select(AuditLog)
            .where(AuditLog.entity_type == "document_signature")
            .order_by(AuditLog.id)
        )
        return [(row.action, row.changed_by, row.payload) for row in rows]


# ---------------------------------------------------------------------------
# Anfordern
# ---------------------------------------------------------------------------


def test_request_appends_signature_page_and_sends(tmp_path, fake):
    app = _app(tmp_path)
    document_id = _add_document(app, _pdf(pages=2))

    response = _request(app, document_id, message="Bitte prüfen", sequential=True)

    assert response.status_code == 201, response.get_json()
    body = response.get_json()
    assert body["status"] == "pending"
    assert body["title"] == "vertrag"
    assert [r["status"] for r in body["recipients"]] == ["open", "open"]
    assert "geheimer-signierlink" not in response.get_data(as_text=True)
    assert fake.calls == ["create", "distribute"]

    payload, file_name, content = fake.uploads[0]
    assert file_name == "vertrag.pdf"
    assert payload["externalId"] == _external_id(app, body["id"])
    assert payload["meta"]["signingOrder"] == "SEQUENTIAL"
    assert payload["meta"]["message"] == "Bitte prüfen"
    reader = PdfReader(BytesIO(content))
    assert len(reader.pages) == 3
    sheet = reader.pages[2].extract_text()
    assert "Erika Müster" in sheet and "vertrag.pdf" in sheet
    for recipient in payload["recipients"]:
        assert [field["type"] for field in recipient["fields"]] == ["SIGNATURE", "DATE"]
        assert {field["page"] for field in recipient["fields"]} == {3}

    action, changed_by, audit = _audit(app)[0]
    assert (action, changed_by) == ("requested", "admin")
    assert [r["email"] for r in audit["recipients"]] == [ERIKA["email"], LUKASZ["email"]]


def test_signature_fields_stay_on_the_page_and_do_not_overlap():
    names = [f"Person {number}" for number in range(ds.MAX_RECIPIENTS)]
    prepared = ds.build_signature_pdf(_pdf(), names=names, file_name="x.pdf", file_sha256="0" * 64)
    boxes = prepared.signature_boxes + prepared.date_boxes
    assert len(boxes) == 2 * ds.MAX_RECIPIENTS
    for box in boxes:
        assert 0 < box.x and box.x + box.width < 100
        assert 0 < box.y and box.y + box.height < 100
    for index, a in enumerate(boxes):
        for b in boxes[index + 1 :]:
            assert (
                a.x + a.width <= b.x
                or b.x + b.width <= a.x
                or a.y + a.height <= b.y
                or b.y + b.height <= a.y
            )


@pytest.mark.parametrize(
    ("recipients", "message"),
    [
        ([], "mindestens einen"),
        (None, "mindestens einen"),
        ([{"name": "", "email": "a@example.test"}], "Namen"),
        ([{"name": "A", "email": "keine-adresse"}], "ungültig"),
        ([{"name": "A", "email": "a@example.test\nBcc: x@example.test"}], "ungültig"),
        ([ERIKA, {"name": "B", "email": "ERIKA@example.test"}], "doppelt"),
        ([{"name": f"P{i}", "email": f"p{i}@example.test"} for i in range(11)], "Höchstens"),
        (["erika@example.test"], "name und email"),
    ],
)
def test_invalid_recipients_are_rejected_before_anything_is_sent(
    tmp_path, fake, recipients, message
):
    app = _app(tmp_path)
    response = _request(app, _add_document(app), recipients=recipients)
    assert response.status_code == 422
    assert message in response.get_json()["error"]
    assert fake.calls == [] and _audit(app) == []


@pytest.mark.parametrize(
    ("fields", "message"),
    [
        ({"mime_type": "image/png"}, "Nur PDF"),
        ({"is_current": False}, "aktuelle Belegversion"),
        ({"capture_source": "sales_invoice"}, "Ausgestellte Rechnungen"),
        ({"file_sha256": "0" * 64}, "gespeicherten Hash"),
    ],
)
def test_documents_that_cannot_be_signed(tmp_path, fake, fields, message):
    app = _app(tmp_path)
    response = _request(app, _add_document(app, **fields))
    assert response.status_code == 422
    assert message in response.get_json()["error"]
    assert fake.calls == []


def test_only_one_open_request_and_no_replacement_meanwhile(tmp_path, fake):
    app = _app(tmp_path)
    document_id = _add_document(app)
    assert _request(app, document_id).status_code == 201
    again = _request(app, document_id)
    assert again.status_code == 422 and "schon zur Unterschrift" in again.get_json()["error"]

    client = app.test_client()
    client.post("/auth/login", data={"username": "admin", "password": "admin123"})
    client.post(
        f"/documents/{document_id}/replace",
        data={"document_file": (BytesIO(_pdf("Neu")), "neu.pdf")},
        content_type="multipart/form-data",
    )
    with _session(app) as session:
        assert session.get(Document, document_id).is_current
        assert len(session.scalars(select(Document)).all()) == 1


def test_draft_placement_leaves_sending_to_the_user(tmp_path, fake):
    app = _app(tmp_path)
    original = _pdf()
    body = _request(app, _add_document(app, original), placement="draft").get_json()
    assert body["status"] == "draft"
    assert body["editor_url"] == "http://sign.test/t/team/documents/envelope_1/edit"
    assert "distribute" not in fake.calls
    payload, _name, content = fake.uploads[0]
    assert content == original
    assert all("fields" not in recipient for recipient in payload["recipients"])

    fake.distribute("envelope_1")
    refreshed = _api(app, "POST", f"/document-signatures/{body['id']}/refresh").get_json()
    assert refreshed["status"] == "pending" and refreshed["editor_url"] is None


def test_failed_handover_frees_the_document(tmp_path, fake):
    app = _app(tmp_path)
    document_id = _add_document(app)
    fake.fail["create"] = DocumensoError("Documenso nicht erreichbar.")
    response = _request(app, document_id)
    assert response.status_code == 502
    assert [entry[0] for entry in _audit(app)] == ["requested", "failed"]

    fake.fail.clear()
    assert _request(app, document_id).status_code == 201


def test_failed_distribution_removes_the_draft(tmp_path, fake):
    app = _app(tmp_path)
    fake.fail["distribute"] = DocumensoError("Documenso meldet HTTP 500.", status=500)
    assert _request(app, _add_document(app)).status_code == 502
    assert fake.envelopes == {}
    assert _audit(app)[-1][0] == "failed"


def test_lost_answer_after_sending_is_recognised(tmp_path, fake, monkeypatch):
    app = _app(tmp_path)
    real = fake.distribute

    def distribute(envelope_id):
        real(envelope_id)
        raise DocumensoError("Documenso nicht erreichbar (TimeoutError).")

    monkeypatch.setattr(fake, "distribute", distribute)
    response = _request(app, _add_document(app))
    assert response.status_code == 201
    assert response.get_json()["status"] == "pending"


def test_unclear_handover_stays_open(tmp_path, fake):
    app = _app(tmp_path)
    document_id = _add_document(app)
    fake.fail["distribute"] = fake.fail["get"] = DocumensoError("Documenso nicht erreichbar.")
    response = _request(app, document_id)
    assert response.status_code == 502 and "unklar" in response.get_json()["error"]
    item = _api(app, "GET", "/document-signatures?company_id=1&status=open").get_json()["items"][0]
    assert item["error"]

    fake.fail.clear()
    cancelled = _api(app, "POST", f"/document-signatures/{item['id']}/cancel", json={})
    assert cancelled.get_json()["status"] == "cancelled"
    assert fake.envelopes == {}


# ---------------------------------------------------------------------------
# Abschluss, Ablehnung, Rückzug
# ---------------------------------------------------------------------------


def test_webhook_stores_signed_pdf_as_new_version_once(tmp_path, fake):
    app = _app(tmp_path)
    document_id = _add_document(app)
    signature_id = _request(app, document_id).get_json()["id"]
    external_id = _external_id(app, signature_id)

    fake.sign("envelope_1", ERIKA["email"])
    assert _webhook(app, external_id).get_json() == {"handled": True}
    body = _api(app, "GET", f"/document-signatures/{signature_id}").get_json()
    assert body["status"] == "pending"
    assert [r["status"] for r in body["recipients"]] == ["signed", "open"]

    fake.sign("envelope_1")
    for _ in range(2):  # Documenso darf dieselbe Nachricht wiederholen
        assert _webhook(app, external_id).status_code == 200
    body = _api(app, "GET", f"/document-signatures/{signature_id}").get_json()
    assert body["status"] == "completed"

    with _session(app) as session:
        documents = session.scalars(select(Document).order_by(Document.id)).all()
        assert len(documents) == 2
        original, signed = documents
        assert not original.is_current and Path(original.storage_key).exists()
        assert signed.id == body["signed_document_id"] and signed.is_current
        assert signed.version_number == 2
        assert signed.capture_source == "signature"
        assert signed.file_name == "vertrag_unterschrieben.pdf"
        assert signed.document_date == original.document_date
        assert Path(signed.storage_key).read_bytes() == fake.signed
    completed = [entry for entry in _audit(app) if entry[0] == "completed"]
    assert len(completed) == 1
    assert completed[0][1] == "documenso"
    assert completed[0][2]["signed_document_id"] == body["signed_document_id"]


def test_webhook_needs_secret_and_ignores_unknown(tmp_path, fake):
    app = _app(tmp_path)
    signature_id = _request(app, _add_document(app)).get_json()["id"]
    external_id = _external_id(app, signature_id)
    fake.sign("envelope_1")
    assert _webhook(app, external_id, secret="falsch").status_code == 401
    assert _webhook(app, external_id, secret="").status_code == 401
    assert _webhook(app, "obh-unbekannt").get_json() == {"handled": False}
    assert _webhook(app, {"x": 1}).get_json() == {"handled": False}
    status = _api(app, "GET", f"/document-signatures/{signature_id}").get_json()["status"]
    assert status == "pending"

    app.config["DOCUMENSO_WEBHOOK_SECRET"] = ""
    assert _webhook(app, external_id, secret="").status_code == 404


def test_webhook_reports_failure_so_that_documenso_can_retry(tmp_path, fake):
    app = _app(tmp_path)
    signature_id = _request(app, _add_document(app)).get_json()["id"]
    fake.sign("envelope_1")
    fake.fail["download"] = DocumensoError("Documenso meldet HTTP 500.", status=500)
    assert _webhook(app, _external_id(app, signature_id)).status_code == 502
    fake.fail.clear()
    body = _api(app, "POST", f"/document-signatures/{signature_id}/refresh").get_json()
    assert body["status"] == "completed"


def test_rejection_keeps_the_document(tmp_path, fake):
    app = _app(tmp_path)
    document_id = _add_document(app)
    signature_id = _request(app, document_id).get_json()["id"]
    fake.reject("envelope_1", "Falscher Betrag")
    body = _api(app, "POST", f"/document-signatures/{signature_id}/refresh").get_json()
    assert body["status"] == "rejected"
    assert body["recipients"][0]["rejection_reason"] == "Falscher Betrag"
    assert _request(app, document_id).status_code == 201  # neuer Versuch möglich


def test_cancel_records_user_and_reason_even_if_webhook_is_faster(tmp_path, fake):
    app = _app(tmp_path)
    signature_id = _request(app, _add_document(app)).get_json()["id"]
    path = f"/document-signatures/{signature_id}/cancel"
    body = _api(app, "POST", path, json={"reason": "Fehler im Text"}).get_json()
    assert body["status"] == "cancelled"
    assert fake.cancel_reason == "Fehler im Text"
    assert _webhook(app, _external_id(app, signature_id)).status_code == 200
    cancelled = [entry for entry in _audit(app) if entry[0] == "cancelled"]
    assert [(entry[1], entry[2]["reason"]) for entry in cancelled] == [("admin", "Fehler im Text")]
    assert _api(app, "POST", path, json={}).status_code == 422


def test_cancel_fails_cleanly_when_documenso_refuses(tmp_path, fake):
    app = _app(tmp_path)
    signature_id = _request(app, _add_document(app)).get_json()["id"]
    fake.fail["cancel"] = DocumensoError("Documenso meldet HTTP 500.", status=500)
    path = f"/document-signatures/{signature_id}"
    assert _api(app, "POST", f"{path}/cancel", json={}).status_code == 502
    assert _api(app, "GET", path).get_json()["status"] == "pending"


def test_cancel_after_completion_stores_the_signed_pdf(tmp_path, fake):
    app = _app(tmp_path)
    signature_id = _request(app, _add_document(app)).get_json()["id"]
    fake.sign("envelope_1")
    path = f"/document-signatures/{signature_id}"
    response = _api(app, "POST", f"{path}/cancel", json={})
    assert response.status_code == 422 and "Zu spät" in response.get_json()["error"]
    assert _api(app, "GET", path).get_json()["signed_document_id"]


def test_deletion_in_documenso(tmp_path, fake):
    app = _app(tmp_path)
    signature_id = _request(app, _add_document(app)).get_json()["id"]
    fake.envelopes.clear()
    path = f"/document-signatures/{signature_id}"
    # Ohne Webhook kann auch eine falsche Adresse der Grund sein: nichts abschließen.
    assert _api(app, "POST", f"{path}/refresh").status_code == 502
    assert _api(app, "GET", path).get_json()["status"] == "pending"
    assert _webhook(app, _external_id(app, signature_id)).status_code == 200
    assert _api(app, "GET", path).get_json()["status"] == "cancelled"


def test_interrupted_handover_can_be_resolved(tmp_path, fake):
    app = _app(tmp_path)
    document_id = _add_document(app)
    signature_id = _request(app, document_id).get_json()["id"]
    with _session(app) as session:
        signature = session.get(DocumentSignature, signature_id)
        signature.status, signature.envelope_id = "sending", None
        session.commit()
    path = f"/document-signatures/{signature_id}"
    assert _api(app, "POST", f"{path}/refresh").get_json()["status"] == "sending"
    assert _api(app, "POST", f"{path}/cancel", json={}).status_code == 422
    with _session(app) as session:
        signature = session.get(DocumentSignature, signature_id)
        signature.created_at -= ds.SENDING_GRACE + timedelta(minutes=1)
        session.commit()
    assert _api(app, "POST", f"{path}/refresh").get_json()["status"] == "failed"


# ---------------------------------------------------------------------------
# Rechte, Abschaltung, Oberfläche
# ---------------------------------------------------------------------------


def test_other_tenant_and_auditor(tmp_path, fake):
    app = _app(tmp_path)
    document_id = _add_document(app)
    assert _request(app, document_id, user="fremd").status_code == 404
    assert _request(app, document_id, user="pruefer").status_code == 403
    signature_id = _request(app, document_id).get_json()["id"]
    path = f"/document-signatures/{signature_id}"
    assert _api(app, "GET", path, "fremd").status_code == 404
    assert _api(app, "POST", f"{path}/cancel", "fremd", json={}).status_code == 404
    assert _api(app, "GET", "/document-signatures?company_id=1", "fremd").status_code == 404
    assert _api(app, "GET", path, "pruefer").status_code == 200
    assert _api(app, "POST", f"{path}/cancel", "pruefer", json={}).status_code == 403
    assert app.test_client().get(f"/api/v1{path}").status_code == 401


def _login(app, username: str = "admin"):
    client = app.test_client()
    client.post("/auth/login", data={"username": username, "password": "admin123"})
    return client


def test_disabled_without_configuration(tmp_path):
    app = _app(tmp_path, DOCUMENSO_URL="", DOCUMENSO_API_TOKEN="")
    document_id = _add_document(app)
    response = _request(app, document_id)
    assert response.status_code == 422 and "nicht eingerichtet" in response.get_json()["error"]
    page = _login(app).get("/belege").get_data(as_text=True)
    assert "Zur Unterschrift" not in page and "Unterschriften" not in page


def test_web_flow(tmp_path, fake):
    app = _app(tmp_path)
    document_id = _add_document(app)
    client = _login(app)
    url = f"/belege/{document_id}/unterschrift"
    assert url in client.get("/belege").get_data(as_text=True)

    invalid = client.post(
        url, data={"recipient_name": ["Erika"], "recipient_email": ["x"], "title": "Mein Titel"}
    )
    assert invalid.status_code == 422
    assert "Mein Titel" in invalid.get_data(as_text=True)  # Eingaben bleiben stehen

    response = client.post(
        url,
        data={
            "recipient_name": [ERIKA["name"], ""],
            "recipient_email": [ERIKA["email"], ""],
            "title": "Dienstvertrag",
            "placement": "signature_page",
        },
        follow_redirects=True,
    )
    page = response.get_data(as_text=True)
    assert "zur Unterschrift versandt" in page and "Stand abrufen" in page
    assert "zur Unterschrift</a>" in client.get("/belege").get_data(as_text=True)
    assert "Dienstvertrag" in client.get("/belege/unterschriften").get_data(as_text=True)

    fake.sign("envelope_1")
    page = client.post("/belege/unterschriften/1/stand", follow_redirects=True).get_data(
        as_text=True
    )
    assert "vertrag_unterschrieben.pdf" in page
    # Auch an der unterschriebenen Fassung ist der Vorgang sichtbar.
    assert "Dienstvertrag" in client.get("/belege/2/unterschrift").get_data(as_text=True)


def test_web_scoping_and_cancel(tmp_path, fake):
    app = _app(tmp_path)
    document_id = _add_document(app)
    _request(app, document_id)
    stranger = _login(app, "fremd")
    assert stranger.get(f"/belege/{document_id}/unterschrift").status_code in {403, 404}
    assert stranger.post("/belege/unterschriften/1/zurueckziehen").status_code in {403, 404}
    _login(app, "pruefer").post("/belege/unterschriften/1/zurueckziehen")
    assert fake.envelopes["envelope_1"]["status"] == "PENDING"
    _login(app).post("/belege/unterschriften/1/zurueckziehen")
    assert fake.envelopes["envelope_1"]["status"] == "CANCELLED"


def test_demo_instance_does_not_send_mail():
    for path in (
        "/api/v1/document-signatures",
        "/api/v1/document-signatures/1/refresh",
        "/belege/3/unterschrift",
        "/belege/unterschriften/1/stand",
    ):
        assert demo_block_reason(path, "POST") is not None
        assert demo_block_reason(path, "GET") is None


# ---------------------------------------------------------------------------
# HTTP-Client
# ---------------------------------------------------------------------------


class _Handler(BaseHTTPRequestHandler):
    def _answer(self):
        body = self.rfile.read(int(self.headers.get("Content-Length") or 0))
        self.server.seen.append((self.command, self.path, dict(self.headers), body))
        status, headers, answer = self.server.answers.pop(0)
        self.send_response(status)
        for name, value in headers.items():
            self.send_header(name, value)
        self.send_header("Content-Length", str(len(answer)))
        self.end_headers()
        self.wfile.write(answer)

    do_GET = do_POST = _answer

    def log_message(self, *args):
        pass


@pytest.fixture
def server():
    httpd = HTTPServer(("127.0.0.1", 0), _Handler)
    httpd.seen, httpd.answers = [], []
    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()
    yield httpd
    httpd.shutdown()
    httpd.server_close()


def _client(server) -> DocumensoClient:
    base = f"http://127.0.0.1:{server.server_port}"
    return DocumensoClient(DocumensoConfig(base, base, "api_geheim"))


def test_client_uploads_multipart(server):
    server.answers.append((200, {}, b'{"id": "envelope_9"}'))
    envelope_id = _client(server).create_envelope(
        {"title": "Grüße"}, file_name='a"b\r\n.pdf', content=b"%PDF-1.4 inhalt"
    )
    assert envelope_id == "envelope_9"
    method, path, headers, body = server.seen[0]
    assert (method, path) == ("POST", "/api/v2/envelope/create")
    assert headers["Authorization"] == "Bearer api_geheim"
    assert json.dumps({"title": "Grüße"}, ensure_ascii=False).encode() in body
    assert b'filename="a_b__.pdf"' in body and b"%PDF-1.4 inhalt" in body


def test_client_does_not_follow_redirects(server):
    location = f"http://127.0.0.1:{server.server_port}/anderswo"
    server.answers.append((302, {"Location": location}, b""))
    with pytest.raises(DocumensoError) as error:
        _client(server).get_envelope("envelope_1")
    assert error.value.status == 302
    assert len(server.seen) == 1  # der Token geht an keine zweite Adresse


def test_client_reports_errors_without_the_token(server):
    client = _client(server)
    server.answers += [
        (401, {}, b'{"message": "Unauthorized"}'),
        (200, {}, b"kein json"),
        (200, {}, b"<html>"),
    ]
    with pytest.raises(DocumensoError, match="DOCUMENSO_API_TOKEN") as error:
        client.get_envelope("envelope_1")
    assert "api_geheim" not in str(error.value)
    with pytest.raises(DocumensoError, match="JSON"):
        client.get_envelope("envelope_1")
    with pytest.raises(DocumensoError, match="kein PDF"):
        client.download_signed("item_1")


def test_config_rejects_bad_urls():
    base = {"DOCUMENSO_API_TOKEN": "api_x"}
    for url in ("documenso.test", "ftp://documenso.test", "http://u:p@documenso.test"):
        with pytest.raises(DocumensoError, match="DOCUMENSO_URL"):
            documenso.load_documenso_config(base | {"DOCUMENSO_URL": url})
    config = documenso.load_documenso_config(base | {"DOCUMENSO_URL": "http://documenso.test/"})
    assert config.base_url == config.public_url == "http://documenso.test"
