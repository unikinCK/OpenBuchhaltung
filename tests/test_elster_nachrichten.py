"""Nachrichten ans Finanzamt: Entwurf, Frist, Datensatz, Vorschau, Bestätigung und Versand."""

from __future__ import annotations

import base64
import hashlib
import os
import re
from datetime import date, datetime, timedelta, timezone
from io import BytesIO
from pathlib import Path
from xml.etree import ElementTree as ET
from zipfile import ZipFile

import pytest
from sqlalchemy import select

from app.auth import generate_api_token, hash_api_token
from app.services.audit_export import build_audit_export_package
from app.services.chat import chat_tool_blocked, chat_tool_requires_confirmation
from app.services.elster import (
    ALREADY_FILED,
    MESSAGE_CHANGED,
    MESSAGE_CONFIRMATION_REQUIRED,
    ElsterError,
    elster_payload_hash_matches,
    message_declaration,
    preflight_tax_office_message,
    retry_elster_submission,
    submit_tax_office_message,
)
from app.services.elster_nachricht_xml import (
    ADVANCE_PERIODS,
    ASSESSMENT_TYPES,
    CLAIM_PERIODS,
    CLAIM_TYPES,
    DOCUMENT_PERIOD_TYPES,
    DOCUMENT_TAX_TYPES,
    EXTENSION_PERIOD_TYPES,
    EXTENSION_TAX_TYPES,
    MESSAGE_KINDS,
    PREPAYMENT_QUARTERS,
    VAT_CLAIMS,
    elster_text,
)
from app.services.elster_xml import ElsterXmlError, ElsterXmlOptions
from app.services.tax_office_messages import (
    TaxOfficeMessageError,
    create_message,
    delete_message,
    message_notices,
    message_options,
    message_problems,
    national_holidays,
    objection_deadline,
    objection_proposal,
    update_message,
)
from domain.models import (
    AuditLog,
    Company,
    ElsterPostboxItem,
    ElsterSubmission,
    TaxOfficeMessage,
    Tenant,
)
from tests.nachrichten_cases import CASES, TEXT, TODAY, add_document, pdf_bytes, seed_company
from tests.test_elster_gewst import _login, _text, _user
from tests.test_vat_returns import _create_test_app, _make_eric_config

OPTIONS = ElsterXmlOptions(hersteller_id="12345", product_version="1.0", test=True)
KINDS = list(CASES)


@pytest.fixture()
def app(tmp_path: Path):
    return _create_test_app(tmp_path)


@pytest.fixture()
def db(app):
    with app.extensions["db_session_factory"]() as session:
        yield session


@pytest.fixture()
def docs(tmp_path: Path) -> Path:
    folder = tmp_path / "belege"
    folder.mkdir()
    return folder


@pytest.fixture()
def company(db) -> Company:
    return seed_company(db)


def _create(db, company: Company, kind: str, content=None, **kw) -> TaxOfficeMessage:
    return create_message(
        session=db,
        company_id=company.id,
        kind=kind,
        content=CASES[kind] if content is None else content,
        changed_by="anna",
        **kw,
    )


def _changed(db, company, kind: str, **changes) -> TaxOfficeMessage:
    return _create(db, company, kind, CASES[kind] | changes)


def _build(message: TaxOfficeMessage, options: ElsterXmlOptions = OPTIONS) -> str:
    return message_declaration(message).build_xml(options)


def _leaves(xml: str) -> list[tuple[str, str]]:
    """Blattelemente der Nutzdaten in Reihenfolge, ohne Namensräume."""
    root = ET.fromstring(xml)
    payload = next(node for node in root.iter() if node.tag.endswith("}Nutzdaten"))
    return [
        (node.tag.split("}")[1], node.text or "") for node in payload.iter() if len(node) == 0
    ]


def _eric(app, tmp_path: Path, environment: str = "production", **kw) -> None:
    app.config.update({**_make_eric_config(tmp_path, **kw), "ELSTER_ENVIRONMENT": environment})


def _preview(db, app, message, environment="production", transport="eric"):
    return preflight_tax_office_message(
        session=db,
        tax_office_message_id=message.id,
        environment=environment,
        transport=transport,
        requested_by="anna",
        config=app.config,
    )


def _submit(db, app, message, environment="production", transport="eric", **kw):
    return submit_tax_office_message(
        session=db,
        tax_office_message_id=message.id,
        environment=environment,
        transport=transport,
        changed_by="anna",
        config=app.config,
        **kw,
    )


def _file(db, app, message) -> ElsterSubmission:
    payload_hash = _preview(db, app, message)["elster_xml"]["payload_hash"]
    return _submit(db, app, message, confirmed=True, payload_hash=payload_hash)


# --- Datensatz --------------------------------------------------------------------------------


@pytest.mark.parametrize("kind", KINDS)
def test_every_kind_builds_a_test_record(db, company, docs, kind: str) -> None:
    document = add_document(db, company, docs)
    attachments = [document.id] if MESSAGE_KINDS[kind].attachments else []
    message = _create(db, company, kind, attachments=attachments)
    assert message_problems(message) == []
    xml = _build(message)
    assert "<Verfahren>ElsterNachricht</Verfahren>" in xml
    assert f"<DatenArt>{MESSAGE_KINDS[kind].datenart}</DatenArt>" in xml
    assert xml.count("<Testmerker>700000004</Testmerker>") == 1
    assert '<Empfaenger id="F">9198</Empfaenger>' in xml
    assert f'xmlns="{MESSAGE_KINDS[kind].namespace}"' in xml
    leaves = _leaves(xml)
    assert ("Steuernummer", "9198011310010") in leaves
    assert ("Name", "Muster GmbH") in leaves
    assert xml.count("<Anhang>") == len(attachments)
    # Derselbe Entwurf ergibt immer denselben Datensatz; darauf beruht die Bestätigung.
    assert _build(message) == xml
    echt = _build(message, ElsterXmlOptions(hersteller_id="12345", product_version="1", test=False))
    assert "<Testmerker" not in echt


def test_objection_record_in_schema_order(db, company) -> None:
    leaves = _leaves(_build(_create(db, company, "einspruch")))
    issued = date.fromisoformat(CASES["einspruch"]["assessment_date"])
    assert leaves == [
        ("Steuernummer", "9198011310010"),
        ("Name", "Muster GmbH"),
        ("Strasse", "Teststraße"),
        ("Hausnummer", "1"),
        ("Hausnummernzusatz", "a"),
        ("Postleitzahl", "12345"),
        ("Ort", "Teststadt"),
        ("Email", "test@example.org"),
        ("Telefon", "030/1234-56"),
        ("VaId", "44"),
        ("Jahr", str(TODAY.year - 2)),
        ("Verwaltungsakt_Datum", f"{issued:%d.%m.%Y}"),
        ("AdV", "t"),
        ("Schlagwort", "Testfall einer Software"),
        ("Text", TEXT),
        ("AdV_aktiv", "X"),
    ]


def test_deferral_groups_claims_by_tax(db, company) -> None:
    case = CASES["stundung"]
    message = _changed(db, company, "stundung", taxes=list(reversed(case["taxes"])))
    leaves = _leaves(_build(message))
    # Das Schema verlangt Umsatzsteuer vor Körperschaftsteuer, egal wie erfasst wurde.
    assert [value for tag, value in leaves if tag == "AbgabeArt"] == [
        "2900000",
        "2550000",
        "2500000",
    ]
    assert ("ZuStundenderBetrag", "1200.50") in leaves
    assert ("ErwErstattung", "2000.00") in leaves
    assert ("StgArt", "1") in leaves


def test_attachments_are_embedded_and_archived_as_reference(db, app, company, docs, tmp_path):
    _eric(app, tmp_path, "test")
    _user(db)
    files = [pdf_bytes(1), pdf_bytes(2)]
    first, second = (
        add_document(db, company, docs, f"Beleg {n}.pdf", content)
        for n, content in enumerate(files)
    )
    message = _create(
        db,
        company,
        "belegnachreichung",
        attachments=[{"document_id": first.id, "name": "Rechnung"}, second.id],
    )
    sent_xml = _build(message, ElsterXmlOptions("12345", test=True, product_version=_version()))
    leaves = _leaves(sent_xml)
    assert [v for t, v in leaves if t == "Dateibezeichnung"] == ["Rechnung", "Beleg 1"]
    assert [base64.b64decode(v) for t, v in leaves if t == "Dateiinhalt"] == files
    assert ("EmailRueckmeldung", "test@example.org") in leaves
    submission = _submit(db, app, message, "test")
    stored = submission.payload_xml
    assert submission.status == "transmitted" and elster_payload_hash_matches(submission)
    assert base64.b64encode(files[0]).decode() not in stored
    assert f"Beleg {first.id}, SHA-256 {first.file_sha256}" in stored
    # Aus Archiv und Belegen lässt sich der gesendete Datensatz wiederherstellen.
    restored = re.sub(r"<!-- Dateiinhalte.*-->\n", "", stored)
    for document, content in zip((first, second), files, strict=True):
        restored = restored.replace(
            f"Beleg {document.id}, SHA-256 {document.file_sha256}",
            base64.b64encode(content).decode(),
        )
    assert hashlib.sha256(restored.encode()).hexdigest() in stored


def _version() -> str:
    from app.version import get_version

    return get_version()


def test_text_is_adapted_to_the_allowed_characters(db, company) -> None:
    assert elster_text("„Prüfung“ – 5 €\r\nZeile…") == '"Prüfung" - 5 €\nZeile...'
    message = _changed(db, company, "sonstige_nachricht", text="Daumen hoch 👍")
    assert "👍" in message_problems(message)[0]
    with pytest.raises(ElsterXmlError):
        _build(message)
    company.name = "Muster 👍 GmbH"
    with pytest.raises(ElsterXmlError, match="Firmendaten"):
        _build(_create(db, company, "sonstige_nachricht"))


# --- Angaben ----------------------------------------------------------------------------------

LAST_YEAR = TODAY.year - 1


@pytest.mark.parametrize(
    ("kind", "changes", "expected"),
    [
        ("sonstige_nachricht", {"subject": " "}, "Betreff fehlt"),
        ("sonstige_nachricht", {"text": "x" * 15001}, "zu lang"),
        ("belegnachreichung", {"tax_types": []}, "Steuerart fehlt"),
        ("belegnachreichung", {"tax_types": ["9999"]}, "Unbekannte Steuerart"),
        ("belegnachreichung", {"tax_types": ["200"]}, "Zeitraum fehlt"),
        ("belegnachreichung", {"tax_types": ["200", "0610"], "period": "05"}, "nicht zusammen"),
        ("belegnachreichung", {"tax_types": ["200"], "period": "19"}, "passt nicht"),
        ("belegnachreichung", {"period": "05"}, "nur bei Voranmeldungen"),
        ("belegnachreichung", {"year": TODAY.year + 1}, "Jahr muss zwischen"),
        ("belegnachreichung", {"text": ""}, "mindestens einen Beleg"),
        ("fristverlaengerung", {"requested_until": TODAY.isoformat()}, "in der Zukunft"),
        ("fristverlaengerung", {"text": ""}, "Begründung fehlt"),
        ("fristverlaengerung", {"processing": "sofort"}, "Bearbeitungsart"),
        ("anpassung_vz", {"items": []}, "mindestens eine Steuerart"),
        ("anpassung_vz", {"items": [{"tax_type": "0610", "year": LAST_YEAR}]}, "Quartal"),
        (
            "anpassung_vz",
            {"items": [{"tax_type": "1841", "quarter": "Q1", "year": LAST_YEAR}]},
            "ohne Quartal",
        ),
        (
            "anpassung_vz",
            {"items": [{"tax_type": "1840", "quarter": "Q1", "year": LAST_YEAR}]},
            "Gemeinde",
        ),
        (
            "anpassung_vz",
            {"items": [{"tax_type": "0610", "quarter": "Q1", "year": LAST_YEAR}] * 2},
            "nur einmal",
        ),
        ("stundung", {"refunds": []}, "welche Erstattung"),
        (
            "stundung",
            {"refunds": [CASES["stundung"]["refunds"][0] | {"amount": "1"}]},
            "muss den zu stundenden Betrag decken",
        ),
        ("stundung", {"taxes": CASES["stundung"]["taxes"][:1] * 2}, "doppelt"),
        ("stundung", {"refund_reason": "2"}, "Art des Antrags fehlt"),
        (
            "stundung",
            {"taxes": [CASES["stundung"]["taxes"][0] | {"period": "45"}]},
            "passt nicht zur Abgabe",
        ),
        ("einspruch", {"assessment_type": ""}, "Bescheid auswählen"),
        ("einspruch", {"year": ""}, "Jahr fehlt"),
        ("einspruch", {"period": "05"}, "nicht vorgesehen"),
        ("einspruch", {"assessment_type": "72"}, "Zeitraum fehlt"),
        ("einspruch", {"assessment_type": "57"}, "Bezeichnung des Bescheids fehlt"),
        (
            "einspruch",
            {"assessment_date": (TODAY + timedelta(days=1)).isoformat()},
            "nicht in der Zukunft",
        ),
        ("einspruch", {"delivery": "fixed"}, "Tag der Zustellung"),
        ("einspruch", {"received_on": "2000-01-01"}, "nicht vor dem Datum"),
        ("einspruch", {"text": ""}, "Begründung fehlt"),
        ("einspruch_ruecknahme", {"complete": False}, "vollständig zurücknehmen"),
    ],
)
def test_incomplete_drafts_can_be_saved_but_not_sent(
    db, app, company, tmp_path, kind: str, changes: dict, expected: str
) -> None:
    _eric(app, tmp_path)
    _user(db)
    message = _changed(db, company, kind, **changes)
    assert any(expected in problem for problem in message_problems(message))
    assert _preview(db, app, message)["ok"] is False
    assert _preview(db, app, message, "test", "mock")["ok"] is False
    for environment, transport in (("test", "mock"), ("test", "eric"), ("production", "eric")):
        with pytest.raises(ElsterError):
            _submit(db, app, message, environment, transport, confirmed=True, payload_hash="0")
    assert db.scalars(select(ElsterSubmission)).all() == []


@pytest.mark.parametrize(
    ("kind", "content", "expected"),
    [
        ("grundsteuer", {}, "kind muss"),
        ("sonstige_nachricht", {"iban": "x"}, "Unbekannte Angabe"),
        ("sonstige_nachricht", ["x"], "Objekt"),
        ("einspruch", {"assessment_date": "31.12.2025"}, "kein gültiges Datum"),
        ("einspruch", {"year": "25"}, "vierstelliges Jahr"),
        ("stundung", {"taxes": [{"amount": "1.2345"}]}, "kein gültiger Betrag"),
        ("stundung", {"taxes": {"amount": "1"}}, "Liste"),
        ("stundung", {"taxes": [{"betrag": "1"}]}, "Unbekannte Angabe"),
    ],
)
def test_unreadable_values_are_refused(db, company, kind, content, expected) -> None:
    with pytest.raises(TaxOfficeMessageError, match=expected):
        _create(db, company, kind, content)


def test_amounts_accept_german_notation(db, company) -> None:
    message = _create(db, company, "stundung", {"taxes": [{"amount": "1.234,5"}]})
    assert message.content["taxes"][0]["amount"] == "1234.50"
    message = _create(db, company, "stundung", {"taxes": [{"amount": "300.000"}]})
    assert message.content["taxes"][0]["amount"] == "300000.00"


# --- Einspruchsfrist --------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("issued", "delivery", "received", "notified", "ends"),
    [
        # Vierter Tag ist ein Freitag, Fristende ein Montag.
        ("2026-11-02", "mail", None, "2026-11-06", "2026-12-07"),
        # Vierter Tag fällt auf Samstag: Bekanntgabe am Montag.
        ("2026-06-02", "mail", None, "2026-06-08", "2026-07-08"),
        # Früherer Zugang verkürzt nichts, späterer zählt.
        ("2026-11-02", "mail", "2026-11-04", "2026-11-06", "2026-12-07"),
        ("2026-11-02", "mail", "2026-11-11", "2026-11-11", "2026-12-11"),
        # Monatsende ohne gleichen Tag.
        ("2026-01-28", "fixed", "2026-01-31", "2026-01-31", "2026-03-02"),
        # Heiligabend als vierter Tag; Fristende im neuen Jahr am Sonntag.
        ("2026-12-20", "mail", None, "2026-12-24", "2027-01-25"),
        # Vierter Tag am 2. Weihnachtstag (Samstag).
        ("2026-12-22", "mail", None, "2026-12-28", "2027-01-28"),
        # Karfreitag bis Ostermontag 2026.
        ("2026-03-30", "mail", None, "2026-04-07", "2026-05-07"),
    ],
)
def test_objection_deadline(issued, delivery, received, notified, ends) -> None:
    deadline = objection_deadline(
        {"assessment_date": issued, "delivery": delivery, "received_on": received}
    )
    assert deadline is not None
    assert (deadline.notified_on.isoformat(), deadline.ends_on.isoformat()) == (notified, ends)


def test_deadline_needs_its_dates_and_holidays_are_national() -> None:
    assert objection_deadline({"assessment_date": None, "delivery": "mail"}) is None
    assert objection_deadline({"assessment_date": "2026-01-02", "delivery": "fixed"}) is None
    holidays = national_holidays(2027)
    assert len(holidays) == 9
    assert {date(2027, 3, 26), date(2027, 3, 29), date(2027, 5, 6), date(2027, 5, 17)} <= holidays


def test_objection_notices(db, company) -> None:
    late = _changed(
        db, company, "einspruch", assessment_date=(TODAY - timedelta(days=90)).isoformat()
    )
    assert any("Einspruchsfrist endete" in item for item in message_notices(db, late))
    timely = _create(db, company, "einspruch")
    notices = message_notices(db, timely)
    assert len(notices) == 1 and "schiebt die Zahlung nicht auf" in notices[0]


# --- Anhänge ----------------------------------------------------------------------------------


def test_attachment_rules(db, company, docs) -> None:
    good = add_document(db, company, docs, "Kontoauszug „Mai“ 👍.pdf")
    image = add_document(db, company, docs, "Foto.png", b"\x89PNG", mime_type="image/png")
    broken = add_document(db, company, docs, "Kaputt.pdf", b"%PDF-1.4 defekt")
    locked = add_document(db, company, docs, "Geheim.pdf", pdf_bytes(password="x"))
    long = add_document(db, company, docs, "Lang.pdf", pdf_bytes(201))
    tenant = Tenant(name="Andere")
    other = Company(tenant=tenant, name="Andere GmbH", currency_code="EUR")
    db.add_all([tenant, other])
    db.flush()
    foreign = add_document(db, other, docs)
    db.commit()

    def attach(*attachments, kind="sonstige_nachricht"):
        return _create(db, company, kind, attachments=list(attachments))

    for document, expected in (
        (image, "kein PDF"),
        (broken, "kein lesbares PDF"),
        (locked, "Passwort"),
        (long, "201 Seiten"),
        (foreign, "nicht gefunden"),
    ):
        with pytest.raises(TaxOfficeMessageError, match=expected):
            attach(document.id)
        db.rollback()
    with pytest.raises(TaxOfficeMessageError, match="nicht vorgesehen"):
        attach(good.id, kind="einspruch_ruecknahme")
    db.rollback()
    with pytest.raises(TaxOfficeMessageError, match="doppelt"):
        attach({"document_id": good.id, "name": "a"}, {"document_id": _copy(db, good), "name": "A"})
    db.rollback()
    with pytest.raises(TaxOfficeMessageError, match="50 Zeichen"):
        attach({"document_id": good.id, "name": "a" * 51})
    db.rollback()
    message = attach(good.id, good.id, _copy(db, good))
    names = [item.name for item in message.attachments]
    assert len(names) == 2 and names[1] == f"{names[0]} (2)"
    assert "👍" not in names[0]
    # Bleibt ein Beleg angehängt, behält er seine Bezeichnung; die Reihenfolge folgt der Liste.
    reordered = update_message(
        session=db,
        message_id=message.id,
        changes={"attachments": [item.document_id for item in reversed(message.attachments)]},
        changed_by="anna",
    )
    assert [item.name for item in reordered.attachments] == list(reversed(names))


def _copy(db, document) -> int:
    from domain.models import Document

    copy = Document(
        tenant_id=document.tenant_id,
        company_id=document.company_id,
        file_name=document.file_name,
        storage_key=document.storage_key + "x",
        mime_type=document.mime_type,
        file_sha256=document.file_sha256,
        file_size_bytes=document.file_size_bytes,
    )
    Path(copy.storage_key).write_bytes(Path(document.storage_key).read_bytes())
    db.add(copy)
    db.flush()
    return copy.id


def test_changed_file_blocks_sending_and_new_version_is_noted(
    db, app, company, docs, tmp_path
) -> None:
    _eric(app, tmp_path)
    _user(db)
    document = add_document(db, company, docs)
    message = _create(db, company, "sonstige_nachricht", attachments=[document.id])
    document.is_current = False
    db.commit()
    assert any("neuere Fassung" in item for item in message_notices(db, message))
    payload_hash = _preview(db, app, message)["elster_xml"]["payload_hash"]
    Path(document.storage_key).write_bytes(pdf_bytes(3))
    assert "hat sich seit dem Anhängen geändert" in " ".join(_preview(db, app, message)["errors"])
    with pytest.raises(ElsterError, match="seit dem Anhängen geändert"):
        _submit(db, app, message, confirmed=True, payload_hash=payload_hash)
    assert message.status == "entwurf"


# --- Versand ----------------------------------------------------------------------------------


def test_filing_needs_confirmation_of_exactly_this_content(db, app, company, tmp_path) -> None:
    _eric(app, tmp_path)
    _user(db)
    message = _create(db, company, "einspruch")
    shown = _preview(db, app, message)
    assert shown["ok"], shown["errors"]
    payload_hash = shown["elster_xml"]["payload_hash"]
    for arguments in (
        {},
        {"confirmed": True},
        {"payload_hash": payload_hash},
        {"confirmed": "ja", "payload_hash": payload_hash},
    ):
        with pytest.raises(ElsterError) as refused:
            _submit(db, app, message, **arguments)
        assert str(refused.value) == MESSAGE_CONFIRMATION_REQUIRED
    update_message(
        session=db,
        message_id=message.id,
        changes={"content": {"text": "Anderer Text"}},
        changed_by="kai",
    )
    with pytest.raises(ElsterError) as changed:
        _submit(db, app, message, confirmed=True, payload_hash=payload_hash)
    assert str(changed.value) == MESSAGE_CHANGED
    # Auch der Hash der Testfassung bestätigt keinen verbindlichen Versand.
    test_hash = _preview(db, app, message, "test")["elster_xml"]["payload_hash"]
    with pytest.raises(ElsterError, match="seit der Vorschau"):
        _submit(db, app, message, confirmed=True, payload_hash=test_hash)
    assert db.scalars(select(ElsterSubmission)).all() == []
    assert message.status == "entwurf"


def test_sent_message_is_final_and_goes_out_once(db, app, company, tmp_path) -> None:
    _eric(app, tmp_path)
    _user(db)
    message = _create(db, company, "sonstige_nachricht")
    tested = _submit(db, app, message, "test")
    assert "<Testmerker>700000004</Testmerker>" in tested.payload_xml
    assert message.status == "entwurf"
    filed = _file(db, app, message)
    assert filed.transfer_ticket.startswith("ERIC-") and filed.procedure == "sonstige_nachricht"
    assert "<Testmerker" not in filed.payload_xml
    assert message.status == "uebermittelt"
    payload_hash = _preview(db, app, message)["elster_xml"]["payload_hash"]
    for environment in ("production", "test"):
        with pytest.raises(ElsterError, match=ALREADY_FILED):
            _submit(db, app, message, environment, confirmed=True, payload_hash=payload_hash)
    with pytest.raises(TaxOfficeMessageError, match="nicht mehr ändern"):
        update_message(session=db, message_id=message.id, changes={}, changed_by="anna")
    with pytest.raises(TaxOfficeMessageError, match="nicht mehr ändern oder löschen"):
        delete_message(session=db, message_id=message.id, changed_by="anna")
    twin = _create(db, company, "sonstige_nachricht")
    assert any(f"Nr. {message.id}" in item for item in message_notices(db, twin))
    actions = [
        entry.action
        for entry in db.scalars(select(AuditLog).order_by(AuditLog.id))
        if entry.entity_type == "tax_office_message" and entry.entity_id == str(message.id)
    ]
    assert actions == ["created", "elster_transmitted", "elster_transmitted"]


def test_failed_filing_keeps_the_draft_and_warns_after_a_timeout(
    db, app, company, tmp_path
) -> None:
    _eric(app, tmp_path, status="failed")
    _user(db)
    message = _create(db, company, "sonstige_nachricht")
    payload_hash = hashlib.sha256(
        _build(message, ElsterXmlOptions("12345", test=False, product_version=_version())).encode()
    ).hexdigest()
    submission = _submit(db, app, message, confirmed=True, payload_hash=payload_hash)
    assert (submission.status, message.status) == ("failed", "entwurf")
    with pytest.raises(ElsterError, match="nur über Vorschau"):
        retry_elster_submission(
            session=db, submission_id=submission.id, changed_by="anna", config=app.config
        )
    with pytest.raises(TaxOfficeMessageError, match="Protokoll bleibt"):
        delete_message(session=db, message_id=message.id, changed_by="anna")
    assert not any("ohne Antwort" in item for item in message_notices(db, message))
    submission.response_protocol = "ERiC command timed out."
    db.commit()
    assert any("ohne Antwort" in item for item in message_notices(db, message))


def test_test_instance_never_files(db, app, company, tmp_path) -> None:
    _eric(app, tmp_path, "test")
    _user(db)
    message = _create(db, company, "sonstige_nachricht")
    payload_hash = _preview(db, app, message)["elster_xml"]["payload_hash"]
    with pytest.raises(ElsterError, match="ELSTER_ENVIRONMENT=production"):
        _submit(db, app, message, confirmed=True, payload_hash=payload_hash)
    assert message.status == "entwurf"


def test_draft_with_tests_only_can_be_deleted(db, app, company, docs) -> None:
    document = add_document(db, company, docs)
    message = _create(db, company, "sonstige_nachricht", attachments=[document.id])
    submission = _submit(db, app, message, "test", "mock")
    assert submission.transfer_ticket.startswith("MOCK-NACHRICHT")
    assert message.status == "entwurf"
    delete_message(session=db, message_id=message.id, changed_by="anna")
    assert db.scalars(select(TaxOfficeMessage)).all() == []
    assert db.scalars(select(ElsterSubmission)).all() == []


def test_withdrawal_takes_over_the_sent_objection(db, app, company, tmp_path) -> None:
    _eric(app, tmp_path)
    _user(db)
    draft = _create(db, company, "einspruch")
    with pytest.raises(TaxOfficeMessageError, match="gesendete Einspruch"):
        _create(db, company, "einspruch_ruecknahme", {"complete": True}, objection_id=draft.id)
    db.rollback()
    filed = _file(db, app, draft)
    withdrawal = _create(
        db, company, "einspruch_ruecknahme", {"complete": True, "year": 1999}, objection_id=draft.id
    )
    assert withdrawal.content["year"] == draft.content["year"]
    assert withdrawal.content["original_ticket"] == filed.transfer_ticket
    assert message_problems(withdrawal) == []
    leaves = _leaves(_build(withdrawal))
    assert leaves[:2] == [
        ("RuecknahmeVollstaendig", "X"),
        ("ETidUrspruenglicherEinspruch", filed.transfer_ticket),
    ]
    assert "AdV" not in dict(leaves)
    with pytest.raises(TaxOfficeMessageError, match="nur bei der Rücknahme"):
        _create(db, company, "sonstige_nachricht", objection_id=draft.id)


def test_objection_proposal_from_a_fetched_notice(db, company, docs) -> None:
    document = add_document(db, company, docs, "Bescheid.pdf")
    db.add(
        ElsterPostboxItem(
            tenant_id=company.tenant_id,
            company_id=company.id,
            external_id="test-1",
            environment="test",
            document_type="DivaBescheidKSt",
            title="Bescheid für 2024",
            document_date=date(2026, 3, 2),
            status="stored",
            document_ids=[document.id],
        )
    )
    db.commit()
    proposal = objection_proposal(db, company.id, document.id)
    content = proposal["content"]
    assert proposal["notice_document_id"] == document.id
    assert (content["assessment_type"], content["year"], content["assessment_date"]) == (
        "44",
        2024,
        "2026-03-02",
    )
    with pytest.raises(TaxOfficeMessageError):
        objection_proposal(db, company.id, 999)


# --- Oberfläche -------------------------------------------------------------------------------


def _attribute(html: str, name: str) -> list[str]:
    return re.findall(rf'name="{name}" value="([^"]*)"', html)


def test_page_drafts_previews_and_files(db, app, company, docs, tmp_path) -> None:
    _eric(app, tmp_path)
    _user(db)
    document = add_document(db, company, docs, "Gutachten.pdf")
    db.commit()
    client = _login(app)
    overview = _text(client.get(f"/finanzamt?company_id={company.id}"))
    for kind in MESSAGE_KINDS.values():
        assert kind.label in overview
        assert client.get(f"/finanzamt/neu?kind={kind.key}").status_code == 200
    assert "Mein ELSTER" in overview

    form = {
        "company_id": company.id,
        "kind": "einspruch",
        "assessment_type": "44",
        "assessment_date": "2026-11-02",
        "year": "2024",
        # Ausgeblendete Felder gehen mit und werden verworfen.
        "period": "05",
        "reference_date": "2024-12-31",
        "assessment_name": "alt",
        "delivery": "mail",
        "suspension": "full",
        "subject": "Test",
        "text": "Testtext mit <b>Markup</b>",
        "attachment": [f"#{document.id} Gutachten.pdf (01.01.2026)", ""],
        "attachment_name": ["", ""],
        "notice_document": "",
        "action": "check",
    }
    response = client.post("/finanzamt/neu", data=form)
    message = db.scalars(select(TaxOfficeMessage)).one()
    url = f"/finanzamt/{message.id}"
    assert response.headers["Location"].endswith(f"{url}/elster-senden")
    assert message.content["period"] is None and message.content["assessment_name"] is None

    page = _text(client.get(f"{url}/elster-senden"))
    assert "Diese Dateien gehen ans Finanzamt" in page and "Gutachten.pdf" in page
    assert "&lt;b&gt;Markup&lt;/b&gt;" in page
    assert "07.12.2026" in page and "keine Rechtsberatung" in page
    assert "Echtbetrieb:" in page and "In voller Höhe beantragen" in page
    payload_hash = _attribute(page, "payload_hash")[-1]
    assert len(payload_hash) == 64

    def send(environment="production", **extra):
        data = {"environment": environment, "confirmed": "1", "payload_hash": payload_hash}
        return _text(
            client.post(f"{url}/elster-senden", data=data | extra, follow_redirects=True)
        )

    assert "Bitte bestätigen Sie das Senden" in send(confirmed="")
    assert "rechtliche Wirkung" in send(payload_hash="")
    assert "nicht als abgegeben" in send("test")
    edited = client.post(url, data=form | {"text": "Neuer Text", "action": "save"})
    assert edited.status_code == 302
    assert "seit der Vorschau geändert" in send()
    payload_hash = _attribute(_text(client.get(f"{url}/elster-senden")), "payload_hash")[-1]
    final = send()
    assert "Das Finanzamt hat die Meldung erhalten" in final
    assert "gesendet und unveränderlich" in final and "Neuer Text" in final
    assert "Gutachten.pdf" in final and "Transferticket ERIC-" in final
    assert "Einspruch zurücknehmen" in final
    assert client.get(f"{url}/elster-senden").headers["Location"].endswith(url)
    refused = _text(client.post(url, data=form, follow_redirects=True))
    assert "nicht mehr ändern" in refused
    withdrawal = _text(
        client.get(f"/finanzamt/neu?kind=einspruch_ruecknahme&objection_id={message.id}")
    )
    assert f'<option value="{message.id}" selected>' in withdrawal
    assert "Transferticket" in _text(client.get("/finanzamt"))


def test_page_keeps_input_after_an_error_and_lists_open_points(db, app, company) -> None:
    _user(db)
    client = _login(app)
    form = {
        "company_id": company.id,
        "kind": "stundung",
        "taxes_tax_type": ["2900000", ""],
        "taxes_period": ["05", ""],
        "taxes_year": ["2026", ""],
        "taxes_due_date": ["", ""],
        "taxes_amount": ["viel", ""],
        "refunds_tax_type": [""],
        "text": "Mein Text",
    }
    refused = client.post("/finanzamt/neu", data=form)
    assert refused.status_code == 422
    html = refused.get_data(as_text=True)
    assert "kein gültiger Betrag" in html and "Mein Text" in html and 'value="viel"' in html
    assert db.scalars(select(TaxOfficeMessage)).all() == []
    form["taxes_amount"] = ["1.200,50", ""]
    saved = _text(
        client.post("/finanzamt/neu", data=form | {"action": "check"}, follow_redirects=True)
    )
    assert "Vor dem Senden noch offen" in saved and "welche Erstattung" in saved
    assert 'value="1200,50"' in saved
    message = db.scalars(select(TaxOfficeMessage)).one()
    assert len(message.content["taxes"]) == 1
    wrong = client.post(f"/finanzamt/{message.id}", data=form | {"attachment": "irgendwas"})
    assert wrong.status_code == 422 and "aus der Liste" in wrong.get_data(as_text=True)
    deleted = _text(client.post(f"/finanzamt/{message.id}/loeschen", follow_redirects=True))
    assert "Entwurf gelöscht" in deleted


def test_auditor_may_look_but_not_write(db, app, company) -> None:
    message = _create(db, company, "sonstige_nachricht")
    _user(db, role="Pruefer")
    client = _login(app)
    page = _text(client.get(f"/finanzamt/{message.id}"))
    assert "Speichern und Vorschau" not in page and "Entwurf löschen" not in page
    refused = client.post(f"/finanzamt/{message.id}/loeschen", follow_redirects=True)
    assert "nur Lesezugriff" in refused.get_data(as_text=True)
    assert db.scalars(select(TaxOfficeMessage)).all() == [message]
    assert client.get("/finanzamt/999").status_code == 404


# --- REST, MCP, Chat, Prüferexport ------------------------------------------------------------


def test_rest_follows_the_same_confirmation(db, app, company, docs, tmp_path) -> None:
    _eric(app, tmp_path)
    token = generate_api_token()
    _user(db).api_token_hash = hash_api_token(token)
    document = add_document(db, company, docs)
    db.commit()
    client = app.test_client()
    client.environ_base["HTTP_AUTHORIZATION"] = f"Bearer {token}"
    base = "/api/v1/tax-office-messages"
    options = client.get(f"{base}/options").get_json()
    assert [item["kind"] for item in options["kinds"]] == list(MESSAGE_KINDS)
    assert options == message_options()

    body = {
        "company_id": company.id,
        "kind": "einspruch",
        "content": CASES["einspruch"],
        "attachments": [{"document_id": document.id, "name": "Anlage"}],
        "notice_document_id": document.id,
    }
    assert client.post(base, json=body | {"company_id": 99}).status_code == 404
    assert client.post(base, json={"kind": "einspruch"}).status_code == 400
    assert client.post(base, json=body | {"kind": "x"}).status_code == 422
    created = client.post(base, json=body)
    assert created.status_code == 201, created.get_json()
    item = created.get_json()
    assert item["problems"] == [] and item["objection_deadline"]["ends_on"]
    patched = client.patch(f"{base}/{item['id']}", json={"content": {"subject": "Neu"}})
    assert patched.get_json()["content"]["subject"] == "Neu"
    assert patched.get_json()["content"]["text"] == TEXT
    assert client.patch(f"{base}/{item['id']}", json={"status": "x"}).status_code == 422

    send = {
        "tax_office_message_id": item["id"],
        "environment": "production",
        "transport": "eric",
    }
    checked = client.post("/api/v1/elster/nachrichten/preflight", json=send)
    assert checked.status_code == 200, checked.get_json()
    preview = checked.get_json()
    assert preview["attachments"][0]["name"] == "Anlage" and preview["content"]["text"] == TEXT
    payload_hash = preview["elster_xml"]["payload_hash"]
    submit = "/api/v1/elster/nachrichten/submit"
    for missing in ({}, {"confirmed": True}, {"confirmed": "true", "payload_hash": payload_hash}):
        refused = client.post(submit, json=send | missing)
        assert refused.status_code == 422
        assert refused.get_json()["error"] == MESSAGE_CONFIRMATION_REQUIRED
    confirmed = send | {"confirmed": True, "payload_hash": payload_hash}
    sent = client.post(submit, json=confirmed)
    assert sent.status_code == 201 and sent.get_json()["tax_office_message_id"] == item["id"]
    assert client.post(submit, json=confirmed).status_code == 422
    listed = client.get(
        "/api/v1/elster/submissions",
        query_string={"company_id": company.id, "tax_office_message_id": item["id"]},
    ).get_json()
    assert len(listed["submissions"]) == 1
    shown = client.get(f"{base}/{item['id']}").get_json()
    assert shown["status"] == "uebermittelt" and shown["transfer_ticket"]
    listing = client.get(base, query_string={"company_id": company.id, "status": "uebermittelt"})
    assert [row["id"] for row in listing.get_json()["messages"]] == [item["id"]]
    assert client.post(f"{base}/{item['id']}/delete").status_code == 422
    proposal = client.get(
        f"{base}/objection-proposal",
        query_string={"company_id": company.id, "document_id": document.id},
    )
    assert proposal.get_json()["kind"] == "einspruch"
    draft = client.post(base, json={"company_id": company.id, "kind": "sonstige_nachricht"})
    assert client.post(f"{base}/{draft.get_json()['id']}/delete").get_json()["deleted"] is True


def test_chat_may_draft_with_confirmation_but_never_send() -> None:
    for name in ("submit_tax_office_message_elster", "preflight_tax_office_message_elster"):
        assert chat_tool_blocked(name)
    for name in ("create", "update", "delete"):
        assert not chat_tool_blocked(f"{name}_tax_office_message")
        assert chat_tool_requires_confirmation(f"{name}_tax_office_message")
    assert not chat_tool_requires_confirmation("get_tax_office_message")


def test_audit_export_contains_messages_and_attachments(db, app, company, docs) -> None:
    document = add_document(db, company, docs)
    message = _create(db, company, "sonstige_nachricht", attachments=[document.id])
    submission = _submit(db, app, message, "test", "mock")
    content = build_audit_export_package(
        session=db,
        company_id=company.id,
        generated_at=datetime(2026, 12, 1, tzinfo=timezone.utc),
        commit_sha="test-commit",
    ).payload
    with ZipFile(BytesIO(content)) as archive:
        texts = {name: archive.read(name).decode("utf-8", "replace") for name in archive.namelist()}
    for table, marker in (
        ("tax_office_messages", "Testnachricht"),
        ("tax_office_message_attachments", document.file_sha256),
        ("elster_submissions", submission.transfer_ticket),
    ):
        assert any(table in name and marker in text for name, text in texts.items()), table


# --- Echte ERiC-Prüfung (nur lokal, ohne Senden) ----------------------------------------------

ERIC_LIBRARY = os.environ.get("OBH_TEST_ERIC_LIBRARY")
needs_eric = pytest.mark.skipif(
    not ERIC_LIBRARY, reason="OBH_TEST_ERIC_LIBRARY zeigt nicht auf ERiC"
)


def _assessment(key: str) -> dict:
    kind = ASSESSMENT_TYPES[key]
    return {
        "assessment_type": key,
        "assessment_name": "Test" if key == "57" else None,
        "year": TODAY.year - 1 if kind.year else None,
        "period": "05" if kind.period else None,
        "reference_date": f"{TODAY.year - 1}-12-31" if kind.reference_date else None,
    }


def _eric_variants():
    for kind in KINDS:
        yield kind, {}
    for known, periodic, kind in (
        (DOCUMENT_TAX_TYPES, DOCUMENT_PERIOD_TYPES, "belegnachreichung"),
        (EXTENSION_TAX_TYPES, EXTENSION_PERIOD_TYPES, "fristverlaengerung"),
    ):
        for code in known:
            yield kind, {"tax_types": [code], "period": "05" if code in periodic else None}
        yield kind, {"tax_types": [code for code in known if code not in periodic][:8]}
        for period in sorted(ADVANCE_PERIODS):
            yield kind, {"tax_types": ["200"], "period": period}
    yield "belegnachreichung", {"tax_types": ["200", "0010"], "period": "41"}
    yield "belegnachreichung", {"tax_types": ["0010"], "period": "19"}
    for quarter in PREPAYMENT_QUARTERS:
        yield (
            "anpassung_vz",
            {"items": [{"tax_type": "0610", "quarter": quarter, "year": TODAY.year}]},
        )
    for code in CLAIM_TYPES:
        refund = "2500000" if code in VAT_CLAIMS else "2900000"
        for period in sorted(CLAIM_PERIODS[code]):
            row = {"tax_type": code, "year": TODAY.year, "period": period, "amount": "10"}
            other = {"tax_type": refund, "year": TODAY.year, "period": "00", "amount": "10"}
            yield "stundung", {"taxes": [row], "refunds": [other]}
            yield "stundung", {"taxes": [other], "refunds": [row]}
    yield "stundung", {"refund_reason": "2", "refund_request": "Test", "text": ""}
    for key in ASSESSMENT_TYPES:
        for suspension in ("none", "full", "partial"):
            yield "einspruch", {**_assessment(key), "suspension": suspension}
        yield "einspruch_ruecknahme", _assessment(key)
    for extra in ({"year": 2024}, {"year": 2024, "period": "42"}, {"reference_date": "2024-12-31"}):
        yield "einspruch", {**_assessment("57"), **extra}
    yield "einspruch_ruecknahme", {"original_ticket": "a" * 32}


@needs_eric
def test_every_variant_passes_real_eric_validation(db, company, docs, tmp_path: Path) -> None:
    from app.services.eric import EricClient

    document = add_document(db, company, docs, content=pdf_bytes(200))
    failures = []
    with EricClient(ERIC_LIBRARY, tmp_path) as client:
        for kind, changes in _eric_variants():
            attachments = [document.id] if MESSAGE_KINDS[kind].attachments and not changes else []
            message = _create(db, company, kind, CASES[kind] | changes, attachments=attachments)
            assert message_problems(message) == [], (kind, changes)
            result = client.process(
                _build(message), MESSAGE_KINDS[kind].datenart_version, send=False, hints=True
            )
            if not result.ok:
                failures.append((kind, changes, result.message, result.findings))
    assert failures == []


@needs_eric
def test_real_eric_rejects_what_the_checks_reject(db, company, tmp_path: Path) -> None:
    from app.services.eric import EricClient

    with EricClient(ERIC_LIBRARY, tmp_path) as client:
        for kind, old, new in (
            ("sonstige_nachricht", "<Betreff>", "<Betreff>" + "x" * 99),
            ("belegnachreichung", "<Steuerart>0610<", "<Steuerart>200<"),
            ("fristverlaengerung", f"<Jahr>{LAST_YEAR}<", "<Jahr>2010<"),
            ("anpassung_vz", "<Steuerart>1841<", "<Steuerart>1840<"),
            ("stundung", "<ErwErstattung>2000.00<", "<ErwErstattung>1.00<"),
            ("einspruch", "<VaId>44<", "<VaId>72<"),
            ("einspruch_ruecknahme", "<RuecknahmeVollstaendig>X</RuecknahmeVollstaendig>", ""),
        ):
            xml = _build(_create(db, company, kind))
            assert old in xml, kind
            version = MESSAGE_KINDS[kind].datenart_version
            assert not client.process(xml.replace(old, new), version, send=False).ok, kind


@needs_eric
def test_trade_tax_prepayment_in_a_city_state_passes_eric(db, company, tmp_path: Path) -> None:
    from app.services.eric import EricClient

    # Teststeuernummer aus der ERiC-Dokumentation (Testfinanzamt Berlin).
    company.tax_number, company.tax_office_number = "1121081508150", None
    item = {"tax_type": "1840", "quarter": "Q1", "year": TODAY.year}
    message = _create(db, company, "anpassung_vz", {"items": [item], "text": TEXT})
    assert message_problems(message) == []
    with EricClient(ERIC_LIBRARY, tmp_path) as client:
        result = client.process(_build(message), "AnpassungVorauszahlung_22", send=False)
    assert result.ok, (result.message, result.findings)
