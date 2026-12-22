"""ELSTER-Postfach: Dokumente abrufen, als Belege ablegen, Empfang bestätigen."""

from __future__ import annotations

import base64
import re
from pathlib import Path

import pytest
from sqlalchemy import select

from app.services.elster import ElsterError, EricElsterTransport
from app.services.elster_postbox import (
    DOCUMENT_CATEGORY_NAME,
    confirm_postbox,
    fetch_postbox,
    list_postbox_items,
)
from app.services.elster_postbox_xml import (
    ElsterPostboxError,
    parse_postbox_confirmation,
    parse_postbox_page,
)
from domain.models import Company, Document
from tests.test_elster_send_page import _setup, _text

PDF = b"%PDF-1.4\n" + b"x" * 50
OWN = "1096081508187"
NS = "http://finkonsens.de/elster/elsterdatenabholung/v3"


def _entry(external_id, *, tax_number=OWN, files=("f1",), text=None, packet=None):
    meta = {"bescheiddatum": "20260319", "veranlagungsjahr": "2025", "verfuegbarbis": "20300101"}
    if tax_number:
        meta["steuernummer"] = tax_number
    if text:
        meta["textnachricht"] = text
    metas = "".join(f'<Meta name="{k}">{v}</Meta>' for k, v in meta.items())
    attachments = "".join(
        f"<Anhang><Dateibezeichnung>Bescheid / {f}</Dateibezeichnung>"
        f"<Dateityp>application/pdf</Dateityp><DateiReferenzId>{external_id}-{f}</DateiReferenzId>"
        "<DateiGroesse>100</DateiGroesse></Anhang>"
        for f in files
    )
    body = f"<Anhaenge>{attachments}</Anhaenge>" if files else ""
    if packet:
        body += f"<Datenpaket><ReferenzId>{packet}</ReferenzId><Groesse>9</Groesse></Datenpaket>"
    return (
        f'<Bereitstellung id="{external_id}"><MetaInformationen>{metas}</MetaInformationen>'
        f"{body}</Bereitstellung>"
    )


def _answer(body, code="0"):
    return (
        f"<Elster><RC><Rueckgabe><Code>{code}</Code><Text>Meldung</Text></Rueckgabe></RC>"
        f'<Datenabholung xmlns="{NS}">{body}</Datenabholung></Elster>'
    )


def _page(entries, next_id=None, kind="DivaBescheidKSt"):
    after = f' paginierungLetzteBestId="{next_id}"' if next_id else ""
    return _answer(
        f'<PostfachAnfrageAntwort{after}><DatenartBereitstellung name="{kind}"><Bereitstellungen>'
        f"{''.join(entries)}</Bereitstellungen></DatenartBereitstellung></PostfachAnfrageAntwort>"
    )


class _Postbox:
    """Ersetzt den Runner-Prozess; merkt sich Reihenfolge und Inhalte der Aufrufe."""

    def __init__(self, monkeypatch, *pages):
        self.pages, self.calls, self.confirm_code, self.contents = list(pages), [], "0", {}
        monkeypatch.setattr(EricElsterTransport, "execute", self._bind(self.execute))
        monkeypatch.setattr(EricElsterTransport, "fetch", self._bind(self.fetch))

    @staticmethod
    def _bind(function):
        return lambda _transport, *args, **kwargs: function(*args, **kwargs)

    def execute(self, *, mode, payload_xml, datenart_version):
        assert mode == "send"
        if datenart_version == "PostfachAnfrage_32":
            after = re.search(r'paginierungLetzteBestId="(\w+)"', payload_xml)
            self.calls.append(("query", "alle" if '"alle"' in payload_xml else "neue"))
            xml = self.pages[1 if after else 0]
        else:
            ids = re.findall(r'<Bereitstellung id="(\w+)"', payload_xml)
            self.calls.append(("confirm", ids))
            items = "".join(
                f'<Bereitstellung id="{i}"><Rueckgabe><Code>{self.confirm_code}</Code>'
                "<Text>Text</Text></Rueckgabe></Bereitstellung>"
                for i in ids
            )
            xml = _answer(f"<PostfachBestaetigungAntwort>{items}</PostfachBestaetigungAntwort>")
        return {"status": "transmitted", "server_response_xml": xml}

    def fetch(self, objects, *, hersteller_id):
        assert re.fullmatch(r"\d{5}", hersteller_id)
        ids = [object_id for object_id, _size in objects]
        self.calls.append(("fetch", ids))
        return [self.contents.get(i, PDF + i.encode()) for i in ids]


def _app(tmp_path, **kw):
    app, client, _ = _setup(tmp_path, **kw)
    app.config["DOCUMENT_UPLOAD_DIR"] = str(tmp_path / "uploads")
    with app.extensions["db_session_factory"]() as db:
        company_id = db.scalar(select(Company.id))
    return app, client, company_id


def _fetch(app, company_id, function=fetch_postbox, **kw):
    with app.extensions["db_session_factory"]() as db:
        result = function(
            session=db, company_id=company_id, changed_by="anna", config=app.config, **kw
        )
        db.expunge_all()
        return result


def _items(app, company_id):
    with app.extensions["db_session_factory"]() as db:
        return {i.external_id: i for i in list_postbox_items(db, company_id=company_id)}


def _documents(app):
    with app.extensions["db_session_factory"]() as db:
        return [
            (d.file_name, d.mime_type, d.capture_source, d.category and d.category.name)
            for d in db.scalars(select(Document).order_by(Document.id))
        ]


def test_fetch_stores_then_confirms_and_never_twice(tmp_path: Path, monkeypatch) -> None:
    app, _client, company_id = _app(tmp_path)
    postbox = _Postbox(
        monkeypatch, _page([_entry("a1", files=("f1", "f2"))], "a1"), _page([_entry("a2")])
    )
    result = _fetch(app, company_id)
    assert len(result.stored) == 2 and not result.errors and result.unconfirmed == 0
    assert [name for name, _ in postbox.calls] == ["query", "query", "fetch", "fetch", "confirm"]
    assert postbox.calls[-1] == ("confirm", ["a1", "a2"])
    documents = _documents(app)
    assert len(documents) == 3
    assert documents[0] == (
        "Bescheid - f1 2025 vom 19.03.2026.pdf",
        "application/pdf",
        "elster",
        DOCUMENT_CATEGORY_NAME,
    )
    assert _items(app, company_id)["a1"].confirmed_at is not None

    # ELSTER bietet Bestätigtes noch einige Minuten an.
    postbox.calls.clear()
    assert _fetch(app, company_id, include_fetched=True).stored == []
    assert postbox.calls == [("query", "alle"), ("query", "alle")]
    assert len(_documents(app)) == 3


def test_failed_confirmation_is_repeated(tmp_path: Path, monkeypatch) -> None:
    app, client, company_id = _app(tmp_path)
    postbox = _Postbox(monkeypatch, _page([_entry("a1")]))
    postbox.confirm_code = "77"
    assert _fetch(app, company_id).unconfirmed == 1
    assert _items(app, company_id)["a1"].confirm_error == "Text (77)"
    assert "fehlt noch die Empfangsbestätigung" in _text(client.get("/elster-postfach"))

    postbox.confirm_code = "0"
    postbox.calls.clear()
    assert _fetch(app, company_id, confirm_postbox).unconfirmed == 0
    assert postbox.calls == [("confirm", ["a1"])]
    assert _items(app, company_id)["a1"].confirm_error is None


def test_foreign_tax_numbers_stay_untouched_and_unclear_ones_wait(
    tmp_path: Path, monkeypatch
) -> None:
    app, client, company_id = _app(tmp_path)
    postbox = _Postbox(
        monkeypatch,
        _page(
            [
                _entry("foreign", tax_number="9297053790026"),
                _entry("town", tax_number="7777777777"),
                _entry("none", tax_number=None),
                _entry("note", files=(), text="&lt;p&gt;Hallo&lt;/p&gt;&lt;script&gt;x"),
                _entry("coded", files=(), text=base64.b64encode("<p>Grüße</p>".encode()).decode()),
            ]
        ),
    )
    result = _fetch(app, company_id)
    assert (result.other_tax_numbers, result.review, result.messages) == (1, 2, 2)
    assert postbox.calls == [("query", "neue")]
    items = _items(app, company_id)
    assert set(items) == {"town", "none", "note", "coded"}
    page = _text(client.get("/elster-postfach"))
    assert all(text in page for text in ("Zuordnung prüfen", "Hallo", "Grüße"))
    assert "<script>x" not in page

    postbox.calls.clear()
    data = {"company_id": company_id, "action": "take_over"}
    url = "/elster-postfach/abrufen"
    assert "mindestens ein Dokument" in _text(client.post(url, data=data, follow_redirects=True))
    assert postbox.calls == []
    data["item_id"] = str(items["town"].id)
    done = _text(client.post(url, data=data, follow_redirects=True))
    assert "1 Dokument(e) als Beleg abgelegt" in done
    assert ("fetch", ["town-f1"]) in postbox.calls and ("confirm", ["town"]) in postbox.calls
    assert {k: v.status for k, v in _items(app, company_id).items()} == {
        "town": "stored",
        "none": "review",
        "note": "message",
        "coded": "message",
    }

    # Was ELSTER nicht mehr anbietet, verschwindet; Abgelegtes bleibt.
    postbox.pages = [_answer("", code="190015302")]
    _fetch(app, company_id)
    assert set(_items(app, company_id)) == {"town"}


def test_download_error_leaves_nothing_behind(tmp_path: Path, monkeypatch) -> None:
    app, _client, company_id = _app(tmp_path)
    postbox = _Postbox(monkeypatch, _page([_entry("a1"), _entry("a2")]))
    postbox.contents["a1-f1"] = b""
    result = _fetch(app, company_id)
    assert len(result.stored) == 1 and "leere Datei" in result.errors[0]
    assert postbox.calls[-1] == ("confirm", ["a2"])
    assert set(_items(app, company_id)) == {"a2"}


def test_database_error_removes_the_file(tmp_path: Path, monkeypatch) -> None:
    app, _client, company_id = _app(tmp_path)
    _Postbox(monkeypatch, _page([_entry("a1")]))

    def fail(**_kwargs):
        raise RuntimeError("Datenbank weg")

    monkeypatch.setattr("app.services.elster_postbox.log_audit_event", fail)
    with pytest.raises(RuntimeError):
        _fetch(app, company_id)
    assert _documents(app) == []
    assert [p for p in (tmp_path / "uploads").rglob("*") if p.is_file()] == []


def test_uploaded_copy_is_reused_and_types_follow_the_content(tmp_path: Path, monkeypatch) -> None:
    app, _client, company_id = _app(tmp_path)
    postbox = _Postbox(
        monkeypatch,
        _page([_entry("a1"), _entry("a2"), _entry("a3", files=(), packet="p"), _entry("a4")]),
    )
    postbox.contents |= {"a2-f1": PDF + b"a1-f1", "a4-f1": b"<html><script>"}
    _fetch(app, company_id)
    items = _items(app, company_id)
    assert items["a1"].document_ids == items["a2"].document_ids
    assert ("fetch", ["p"]) in postbox.calls
    assert [d[1] for d in _documents(app)] == [
        "application/pdf",
        "application/pdf",
        "application/octet-stream",
    ]


def test_limit_per_run(tmp_path: Path, monkeypatch) -> None:
    app, _client, company_id = _app(tmp_path)
    monkeypatch.setattr("app.services.elster_postbox.MAX_ITEMS_PER_RUN", 2)
    _Postbox(monkeypatch, _page([_entry(f"a{i}") for i in range(3)]))
    assert (_fetch(app, company_id).remaining, len(_documents(app))) == (1, 2)
    assert (_fetch(app, company_id).remaining, len(_documents(app))) == (0, 3)


def test_requirements(tmp_path: Path, monkeypatch) -> None:
    app, _client, company_id = _app(tmp_path)
    postbox = _Postbox(monkeypatch, _page([]))
    with app.extensions["db_session_factory"]() as db:
        with pytest.raises(ElsterError, match="Hinweise"):
            fetch_postbox(session=db, company_id=company_id, changed_by="bob", config=app.config)
        db.get(Company, company_id).tax_number = None
        db.commit()
    with pytest.raises(ElsterError, match="Steuernummer"):
        _fetch(app, company_id)
    app.config["ELSTER_HERSTELLER_ID"] = ""
    with pytest.raises(ElsterError, match="Hersteller-ID"):
        _fetch(app, company_id)
    assert postbox.calls == []


def test_reader_cannot_fetch(tmp_path: Path, monkeypatch) -> None:
    app, client, company_id = _app(tmp_path, role="Leser")
    postbox = _Postbox(monkeypatch, _page([_entry("a1")]))
    assert "Dokumente abrufen</button>" not in _text(client.get("/elster-postfach"))
    client.post("/elster-postfach/abrufen", data={"company_id": company_id})
    assert postbox.calls == []


def test_answers_with_errors() -> None:
    with pytest.raises(ElsterPostboxError, match="Meldung \\(99\\)"):
        parse_postbox_page(_answer("", code="99"))
    with pytest.raises(ElsterPostboxError, match="keine lesbare"):
        parse_postbox_page("kaputt")
    with pytest.raises(ElsterPostboxError, match="nicht bestätigt"):
        parse_postbox_confirmation(_answer("", code="99"))
