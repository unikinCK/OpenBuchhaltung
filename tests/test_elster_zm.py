"""Zusammenfassende Meldung: festhalten, prüfen und über ELSTER senden (ADR-011)."""

from __future__ import annotations

import json
import os
import re
from datetime import date, datetime, timezone
from pathlib import Path
from xml.etree import ElementTree as ET

import pytest
from sqlalchemy import select

from app.auth import generate_api_token, hash_api_token, hash_password
from app.services.elster import (
    ALREADY_FILED_MESSAGE,
    ElsterError,
    list_elster_submissions,
    preflight_zm_return,
    retry_elster_submission,
    submit_zm_return,
)
from app.services.elster_notices import NOTICE_VERSION, acknowledge_notices
from app.services.elster_xml import ELSTER_NS, ElsterXmlError, ElsterXmlOptions
from app.services.elster_zm_xml import build_zm_elster_xml, zm_period
from app.services.zm import ZmReturnError, list_zm_returns, save_zm_return
from domain.models import AuditLog, BusinessPartner, ElsterSubmission, User, ZmReturn
from tests.test_ustva_eu_zm import _book, _company, _partner
from tests.test_vat_returns import _create_test_app, _make_eric_config

DAY = date(2025, 9, 10)
QUARTER = "2025-Q3"
NS = f"{{{ELSTER_NS}}}"


def _seed(db):
    """Gesellschaft mit Lieferung und Leistung an einen erfundenen Kunden in Österreich."""
    company = _company(db)
    company.vat_id = "DE123456788"
    company.street = "Teststraße 1a"
    company.postal_code = "12345"
    company.city = "Teststadt"
    customer = _partner(
        db, company, "Muster AT", country_code="AT", vat_id="ATU12345675", is_customer=True
    )
    _sale(db, company, customer, "8125", "1000.90")
    _sale(db, company, customer, "8336", "500.00")
    db.commit()
    return company, customer


def _sale(db, company, customer, account: str, amount: str, day=DAY):
    partner_id = customer.id if customer else None
    _book(
        db,
        company,
        "EU-Umsatz",
        ("1400", amount, "0", partner_id),
        (account, "0", amount),
        day=day,
    )
    db.commit()


def _save(db, company_id: int, period: str = QUARTER) -> ZmReturn:
    zm_return = save_zm_return(
        session=db, company_id=company_id, period_label=period, changed_by="pytest"
    )
    db.commit()
    return zm_return


@pytest.fixture()
def app(tmp_path: Path):
    return _create_test_app(tmp_path)


@pytest.fixture()
def db(app):
    with app.extensions["db_session_factory"]() as session:
        yield session


def _options(**kwargs) -> ElsterXmlOptions:
    return ElsterXmlOptions(
        **{"hersteller_id": "12345", "product_version": "1.0", "test": True, **kwargs}
    )


def _build(zm_return: ZmReturn, **kwargs) -> str:
    return build_zm_elster_xml(
        zm_return=zm_return, company=zm_return.company, options=_options(**kwargs)
    )


# --- Datensatz ----------------------------------------------------------------


@pytest.mark.parametrize(
    ("label", "expected"),
    [
        ("2025-Q1", ("1", "2025")),
        ("2025-Q4", ("4", "2025")),
        ("2025", ("5", "2025")),
        ("2025-01", ("21", "2025")),
        ("2025-12", ("32", "2025")),
    ],
)
def test_period_codes(label: str, expected: tuple[str, str]) -> None:
    assert zm_period(label) == expected


def test_unknown_period_is_refused() -> None:
    with pytest.raises(ElsterXmlError, match="nicht zulässig"):
        zm_period("2025-H1")


def test_record_has_the_official_structure(db) -> None:
    company, _ = _seed(db)
    xml = _build(_save(db, company.id))
    root = ET.fromstring(xml)

    def text(tag: str) -> str:
        return next(root.iter(f"{NS}{tag}")).text

    assert (text("Verfahren"), text("DatenArt"), text("Vorgang")) == (
        "ElsterExtern",
        "ZMDO",
        "send-Auth",
    )
    assert text("Testmerker") == "700000004"
    receiver = next(root.iter(f"{NS}Empfaenger"))
    assert (receiver.get("id"), "".join(receiver.itertext()).strip()) == ("L", "BF")
    assert text("knri") == "DE123456788"
    assert (text("zulnr1"), text("zulnr2")) == ("N", "1111111")
    assert (text("hausnr"), text("hausnrzusatz")) == ("1", "a")
    report = next(root.iter(f"{NS}zm-zeilen"))
    assert report.attrib == {"waehrung": "1", "meldeart": "10"}
    assert (text("anzeige"), text("widerruf")) == ("false", "false")
    assert (text("quart"), text("jahr")) == ("3", "2025")
    assert [
        (line.get("umsatzart"), line.find(f"{NS}knre").text, line.find(f"{NS}betrag").text)
        for line in report.iter(f"{NS}zeile")
    ] == [("L", "ATU12345675", "1000"), ("S", "ATU12345675", "500")]


def test_production_record_has_no_test_marker(db) -> None:
    company, _ = _seed(db)
    assert "Testmerker" not in _build(_save(db, company.id), test=False)


@pytest.mark.parametrize(
    ("field", "message"), [("vat_id", "USt-IdNr. der Gesellschaft"), ("city", "Straße")]
)
def test_record_names_missing_master_data(db, field: str, message: str) -> None:
    company, _ = _seed(db)
    zm_return = _save(db, company.id)
    setattr(company, field, None)
    with pytest.raises(ElsterXmlError, match=message):
        _build(zm_return)


# --- Festhalten ---------------------------------------------------------------


def test_triangular_trade_and_greek_prefix(db) -> None:
    company, _ = _seed(db)
    greek = _partner(
        db, company, "Muster GR", country_code="GR", vat_id="EL123456783", is_customer=True
    )
    _sale(db, company, greek, "8125", "80.00")
    rows = _save(db, company.id).rows
    assert ("EL123456783", "L", "80") in {
        (row["vat_id"], row["kind"], row["amount_euro"]) for row in rows
    }


def test_missing_vat_id_blocks_saving_and_is_named(db) -> None:
    company, _ = _seed(db)
    unknown = _partner(db, company, "Muster ohne Nummer", country_code="AT", is_customer=True)
    _sale(db, company, unknown, "8125", "10.00")
    with pytest.raises(ZmReturnError, match="ohne USt-IdNr.*Muster ohne Nummer"):
        _save(db, company.id)
    assert list_zm_returns(session=db, company_id=company.id) == []


def test_empty_period_is_not_reported(db) -> None:
    company, _ = _seed(db)
    with pytest.raises(ZmReturnError, match="Nullmeldungen"):
        _save(db, company.id, "2025-Q1")


def test_new_version_replaces_the_old_one_until_filing(db) -> None:
    company, customer = _seed(db)
    first = _save(db, company.id)
    with pytest.raises(ZmReturnError, match="genau diesen Werten"):
        _save(db, company.id)
    old_rows = list(first.rows)
    _sale(db, company, customer, "8125", "100.00")
    second = _save(db, company.id)

    assert (first.version, second.version) == (1, 2)
    assert first.rows == old_rows
    actions = db.scalars(
        select(AuditLog.action).where(AuditLog.entity_type == "zm_return")
    ).all()
    assert actions == ["created", "created"]


# --- Senden -------------------------------------------------------------------


def _submit(db, app, zm_return: ZmReturn, environment: str = "production"):
    return submit_zm_return(
        session=db,
        zm_return_id=zm_return.id,
        environment=environment,
        transport="eric",
        changed_by="anna",
        config=app.config,
    )


def _user(db, role: str = "Buchhalter", tenant_id: int | None = None) -> None:
    user = User(
        username="anna", password_hash=hash_password("admin123"), role=role, tenant_id=tenant_id
    )
    db.add(user)
    db.flush()
    acknowledge_notices(session=db, user_id=user.id, version=NOTICE_VERSION, confirmed=True)
    db.commit()


def _setup(app, db, tmp_path: Path, *, environment="production", role="Buchhalter", **kw):
    app.config.update({**_make_eric_config(tmp_path, **kw), "ELSTER_ENVIRONMENT": environment})
    company, _ = _seed(db)
    _user(db, role)
    client = app.test_client()
    client.post("/auth/login", data={"username": "anna", "password": "admin123"})
    return client, _save(db, company.id)


def _text(response) -> str:
    assert response.status_code == 200
    return re.sub(r"\s+", " ", response.get_data(as_text=True))


def _send(client, zm_return_id: int, environment: str, **extra) -> str:
    return _text(
        client.post(
            f"/zm/{zm_return_id}/elster-senden",
            data={"environment": environment, "confirmed": "1", **extra},
            follow_redirects=True,
        )
    )


def _state(db, zm_return: ZmReturn):
    db.expire_all()
    items = list_elster_submissions(
        session=db, company_id=zm_return.company_id, zm_return_id=zm_return.id
    )
    return zm_return.status, sorted((i.environment, i.status) for i in items)


def test_page_tests_first_and_files_once(app, db, tmp_path: Path) -> None:
    client, zm_return = _setup(app, db, tmp_path)
    page = _text(client.get(f"/zm/{zm_return.id}/elster-senden"))
    assert "Echtbetrieb:" in page
    assert "Verbindlich an das Bundeszentralamt für Steuern senden</button>" in page
    assert "ATU12345675" in page
    assert _state(db, zm_return) == ("erstellt", [])

    tested = _send(client, zm_return.id, "test")
    assert "Beim Bundeszentralamt für Steuern gilt sie nicht als abgegeben" in tested
    assert _state(db, zm_return) == ("erstellt", [("test", "transmitted")])
    submission = db.scalars(select(ElsterSubmission)).one()
    assert "<Testmerker>700000004</Testmerker>" in submission.payload_xml
    assert (submission.procedure, submission.vat_return_id) == ("zm", None)
    assert "nur getestet" in _text(client.get("/ustva?period=2025-Q3"))

    filed = _send(client, zm_return.id, "production")
    assert "Das Bundeszentralamt für Steuern hat die Meldung erhalten" in filed
    assert "beim Bundeszentralamt für Steuern eingegangen" in filed
    assert 'name="confirmed"' not in filed
    expected = ("uebermittelt", [("production", "transmitted"), ("test", "transmitted")])
    assert _state(db, zm_return) == expected

    assert ALREADY_FILED_MESSAGE in _send(client, zm_return.id, "production")
    assert _state(db, zm_return) == expected


@pytest.mark.parametrize(
    ("data", "message"),
    [
        ({"confirmed": ""}, "Bitte bestätigen Sie das Senden."),
        ({"environment": "production"}, "Umgebung hat sich geändert"),
    ],
)
def test_send_needs_confirmation(app, db, tmp_path: Path, data: dict, message: str) -> None:
    client, zm_return = _setup(app, db, tmp_path, environment="test")
    assert message in _send(client, zm_return.id, **{"environment": "test", **data})
    assert _state(db, zm_return) == ("erstellt", [])


def test_auditor_may_check_but_not_change(app, db, tmp_path: Path) -> None:
    client, zm_return = _setup(app, db, tmp_path, role="Pruefer")
    assert "darf prüfen, aber nicht senden" in _text(
        client.get(f"/zm/{zm_return.id}/elster-senden")
    )
    for environment in ("test", "production"):
        _send(client, zm_return.id, environment)
    client.post(
        "/zm/festhalten", data={"company_id": zm_return.company_id, "period": "2025-09"}
    )
    assert _state(db, zm_return) == ("erstellt", [])
    assert len(list_zm_returns(session=db, company_id=zm_return.company_id)) == 1


def test_unconfirmed_notices_lead_to_the_notices(app, db, tmp_path: Path) -> None:
    _, zm_return = _setup(app, db, tmp_path)
    db.add(
        User(
            username="neu",
            password_hash=hash_password("admin123"),
            role="Buchhalter",
            tenant_id=None,
        )
    )
    db.commit()
    other = app.test_client()
    other.post("/auth/login", data={"username": "neu", "password": "admin123"})
    url = f"/zm/{zm_return.id}/elster-senden"
    assert other.get(url).location.startswith("/ustva/elster-hinweise?company_id=")
    sent = other.post(url, data={"environment": "production", "confirmed": "1"})
    assert sent.location.startswith("/ustva/elster-hinweise?company_id=")
    assert _state(db, zm_return) == ("erstellt", [])


def test_other_tenant_has_no_access(app, db, tmp_path: Path) -> None:
    from domain.models import Tenant

    client, zm_return = _setup(app, db, tmp_path)
    assert client.get("/zm/9999/elster-senden").status_code == 404
    tenant = Tenant(name="Fremd")
    db.add(tenant)
    db.flush()
    db.scalars(select(User).where(User.username == "anna")).one().tenant_id = tenant.id
    db.commit()
    url = f"/zm/{zm_return.id}/elster-senden"
    form = {"environment": "production", "confirmed": "1"}
    assert client.get(url).status_code in (403, 404)
    assert client.post(url, data=form).status_code in (403, 404)
    assert _state(db, zm_return) == ("erstellt", [])


def test_test_instance_never_files_for_real(app, db, tmp_path: Path) -> None:
    _, zm_return = _setup(app, db, tmp_path, environment="test")
    with pytest.raises(ElsterError, match="ELSTER_ENVIRONMENT=production"):
        _submit(db, app, zm_return)
    assert _state(db, zm_return) == ("erstellt", [("production", "failed")])


def test_running_period_can_be_tested_but_not_filed(app, db, tmp_path: Path) -> None:
    _, zm_return = _setup(app, db, tmp_path)
    zm_return.date_to = date(2999, 9, 30)
    db.commit()
    assert _submit(db, app, zm_return, "test").status == "transmitted"
    with pytest.raises(ElsterError, match="noch nicht zu Ende"):
        _submit(db, app, zm_return)
    assert zm_return.status == "erstellt"


def test_replaced_version_and_overlap_are_not_filed(app, db, tmp_path: Path) -> None:
    _, first = _setup(app, db, tmp_path)
    customer = db.scalars(select(BusinessPartner)).first()
    _sale(db, first.company, customer, "8125", "100.00")
    second = _save(db, first.company_id)
    month = _save(db, first.company_id, "2025-09")
    with pytest.raises(ElsterError, match="neuere Fassung"):
        _submit(db, app, first)

    assert _submit(db, app, second).status == "transmitted"
    with pytest.raises(ElsterError, match="überschneidet"):
        _submit(db, app, month)
    _sale(db, first.company, customer, "8125", "7.00")
    with pytest.raises(ZmReturnError, match="Mein ELSTER"):
        _save(db, first.company_id)


def test_changed_bookings_are_shown(app, db, tmp_path: Path) -> None:
    client, zm_return = _setup(app, db, tmp_path)
    url = f"/ustva?company_id={zm_return.company_id}&period={QUARTER}"
    page = _text(client.get(url))
    assert "Buchungen geändert" not in page
    assert "festhalten</button>" not in page.partition('id="zm"')[2].partition("</section>")[0]
    customer = db.scalars(select(BusinessPartner)).first()
    _sale(db, zm_return.company, customer, "8125", "100.00")
    assert "Bitte erneut festhalten" in _text(client.get(url))

    saved = client.post(
        "/zm/festhalten",
        data={"company_id": zm_return.company_id, "period": QUARTER},
        follow_redirects=True,
    )
    page = _text(saved)
    assert "wurde festgehalten" in page
    assert "<td>ersetzt</td>" in page
    assert "Buchungen geändert" not in page


def test_failed_submission_can_be_retried(app, db, tmp_path: Path) -> None:
    _, zm_return = _setup(app, db, tmp_path, status="failed")
    failed = _submit(db, app, zm_return)
    assert (failed.status, zm_return.status) == ("failed", "erstellt")
    app.config.update(_make_eric_config(tmp_path))
    retried = retry_elster_submission(
        session=db, submission_id=failed.id, changed_by="anna", config=app.config
    )
    assert retried.status == "transmitted"
    assert _state(db, zm_return)[0] == "uebermittelt"


def test_hints_do_not_block(app, db, tmp_path: Path) -> None:
    client, zm_return = _setup(app, db, tmp_path)
    runner = Path(app.config["ELSTER_ERIC_COMMAND"])
    runner.write_text(
        runner.read_text(encoding="utf-8").replace(
            "with open(", "response['hints'] = ['knre: nicht schlüssig']\nwith open(", 1
        ),
        encoding="utf-8",
    )
    page = _text(client.get(f"/zm/{zm_return.id}/elster-senden"))
    assert "<li>knre: nicht schlüssig</li>" in page
    assert "Verbindlich an das Bundeszentralamt für Steuern senden</button>" in page


# --- REST, Prüferexport -------------------------------------------------------


def test_rest_saves_checks_and_sends(app, db, tmp_path: Path) -> None:
    _, zm_return = _setup(app, db, tmp_path)
    company_id = zm_return.company_id
    token = generate_api_token()
    db.scalars(select(User).where(User.username == "anna")).one().api_token_hash = hash_api_token(
        token
    )
    db.commit()
    client = app.test_client()
    client.environ_base["HTTP_AUTHORIZATION"] = f"Bearer {token}"
    base = "/api/v1"
    created = client.post(
        f"{base}/zm-returns", json={"company_id": company_id, "period": "2025-09"}
    )
    assert created.status_code == 201
    month_id = created.get_json()["id"]
    again = client.post(
        f"{base}/zm-returns", json={"company_id": company_id, "period": "2025-09"}
    )
    assert 400 <= again.status_code < 500
    listed = client.get(f"{base}/zm-returns?company_id={company_id}").get_json()
    assert {item["period_label"] for item in listed["zm_returns"]} == {QUARTER, "2025-09"}

    body = {"zm_return_id": month_id, "environment": "production", "transport": "eric"}
    checked = client.post(f"{base}/elster/zm/preflight", json=body)
    assert checked.status_code == 200, checked.get_json()
    assert client.post(f"{base}/elster/zm/submit", json={}).status_code == 400
    assert client.post(f"{base}/elster/zm/submit", json={"zm_return_id": 999}).status_code == 404

    sent = client.post(f"{base}/elster/zm/submit", json=body)
    assert sent.status_code == 201
    assert (sent.get_json()["zm_return_id"], sent.get_json()["procedure"]) == (month_id, "zm")
    assert client.post(f"{base}/elster/zm/submit", json=body).status_code == 422
    items = client.get(
        f"{base}/elster/submissions?company_id={company_id}&zm_return_id={month_id}"
    ).get_json()
    assert "transmitted" in json.dumps(items)


def test_mock_test_is_no_filing(app, db) -> None:
    company, _ = _seed(db)
    zm_return = _save(db, company.id)
    submission = submit_zm_return(
        session=db,
        zm_return_id=zm_return.id,
        environment="test",
        transport="mock",
        changed_by="pytest",
        config=app.config,
    )
    assert submission.transfer_ticket.startswith("MOCK-ZM")
    assert zm_return.status == "erstellt"


def test_audit_export_contains_zm_returns(db) -> None:
    from io import BytesIO
    from zipfile import ZipFile

    from app.services.audit_export import build_audit_export_package

    company, _ = _seed(db)
    _save(db, company.id)
    content = build_audit_export_package(
        session=db,
        company_id=company.id,
        generated_at=datetime(2025, 10, 1, tzinfo=timezone.utc),
        commit_sha="test-commit",
    ).payload
    with ZipFile(BytesIO(content)) as archive:
        name = next(item for item in archive.namelist() if "zm_returns" in item)
        assert "ATU12345675" in archive.read(name).decode("utf-8")


ERIC_LIBRARY = os.environ.get("OBH_TEST_ERIC_LIBRARY")


@pytest.mark.skipif(not ERIC_LIBRARY, reason="OBH_TEST_ERIC_LIBRARY zeigt nicht auf ERiC")
@pytest.mark.parametrize("period", [QUARTER, "2025-09", "2025"])
def test_record_passes_real_eric_validation(db, tmp_path: Path, period: str) -> None:
    """Prüft den Datensatz mit der echten ERiC-Bibliothek (nur lokal, ohne Senden)."""
    from app.services.eric import EricClient

    company, _ = _seed(db)
    xml = _build(_save(db, company.id, period))
    with EricClient(ERIC_LIBRARY, tmp_path) as client:
        result = client.process(xml, "ZMDO", send=False, hints=True)
        assert result.ok, (result.message, result.findings)
        # Auch D ist zulässig, eine doppelte Zeile (Nummer und Art) nicht.
        triangular = xml.replace('umsatzart="S"', 'umsatzart="D"')
        assert client.process(triangular, "ZMDO", send=False).ok
        double = xml.replace('umsatzart="S"', 'umsatzart="L"')
        assert not client.process(double, "ZMDO", send=False).ok
        # Eine unschlüssige Nummer ist nur ein Hinweis.
        implausible = client.process(
            xml.replace("ATU12345675", "ATU12345678"), "ZMDO", send=False, hints=True
        )
        assert implausible.ok
        assert implausible.hints


def test_preflight_names_the_missing_own_vat_id(app, db, tmp_path: Path) -> None:
    _, zm_return = _setup(app, db, tmp_path)
    zm_return.company.vat_id = None
    db.commit()
    result = preflight_zm_return(
        session=db,
        zm_return_id=zm_return.id,
        environment="production",
        transport="eric",
        requested_by="anna",
        config=app.config,
    )
    assert not result["ok"]
    assert any("USt-IdNr. der Gesellschaft" in error for error in result["errors"])
