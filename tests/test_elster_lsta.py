"""Lohnsteuer-Anmeldung über ELSTER prüfen und senden (ADR-011, ADR-013)."""

from __future__ import annotations

import json
import os
import re
from datetime import date, datetime, timezone
from decimal import Decimal
from pathlib import Path
from xml.etree import ElementTree as ET

import pytest
from sqlalchemy import select

from app.auth import generate_api_token, hash_api_token, hash_password
from app.services.elster import (
    ALREADY_FILED,
    ElsterError,
    list_elster_submissions,
    preflight_wage_tax_return,
    retry_elster_submission,
    submit_wage_tax_return,
)
from app.services.elster_lsta_xml import (
    LSTA_NS_TEMPLATE,
    build_lsta_elster_xml,
    lsta_datenart_version,
    lsta_kennzahl_values,
)
from app.services.elster_notices import NOTICE_VERSION, acknowledge_notices
from app.services.elster_xml import ELSTER_NS, ElsterXmlError, ElsterXmlOptions
from app.services.payroll import (
    PayrollRunInput,
    create_payroll_employee,
    create_payroll_run,
    post_payroll_run,
)
from app.services.wage_tax_returns import WageTaxReturnError, save_wage_tax_return
from domain.models import (
    ElsterSubmission,
    PayrollEmployee,
    PayrollRun,
    Tenant,
    User,
    WageTaxReturn,
)
from tests.test_payroll import _employee_input
from tests.test_payroll import _seed as _payroll_company
from tests.test_vat_returns import _create_test_app, _make_eric_config

MONTH = "2026-03"
FA = "Finanzamt"


def _seed(db):
    """Gesellschaft mit zwei erfundenen Mitarbeitern (4.000 € brutto, 20 % Lohnsteuer)."""
    company, _accounts = _payroll_company(db)
    company.tax_number = "198/113/10010"
    company.tax_office_number = "9198"
    company.street = "Teststraße 1a"
    company.postal_code = "12345"
    company.city = "Teststadt"
    for number, denomination in (("P-001", "ev"), ("P-002", "rk")):
        payload = _employee_input(company)
        payload.employee_number = number
        payload.church_denomination = denomination
        create_payroll_employee(session=db, payload=payload)
    db.commit()
    return company


def _run(db, company, period=MONTH, paid=date(2026, 3, 31), post=True):
    run = create_payroll_run(
        session=db,
        payload=PayrollRunInput(
            company_id=company.id, period_label=period, payment_date=paid, changed_by="pytest"
        ),
    )
    if post:
        post_payroll_run(session=db, payroll_run_id=run.id, changed_by="pytest")
    return run


def _save(db, company, period=MONTH, correction=False) -> WageTaxReturn:
    return save_wage_tax_return(
        session=db,
        company_id=company.id,
        period_label=period,
        changed_by="pytest",
        correction=correction,
    )


@pytest.fixture()
def app(tmp_path: Path):
    return _create_test_app(tmp_path)


@pytest.fixture()
def db(app):
    with app.extensions["db_session_factory"]() as session:
        yield session


def _build(item: WageTaxReturn, *, test: bool = True) -> str:
    return build_lsta_elster_xml(
        wage_tax_return=item,
        company=item.company,
        options=ElsterXmlOptions(hersteller_id="12345", product_version="1.0", test=test),
    )


def _declaration(xml: str, year: int = 2026) -> list[tuple[str, str]]:
    namespace = f"{{{LSTA_NS_TEMPLATE.format(year=year)}}}"
    node = next(ET.fromstring(xml).iter(f"{namespace}Lohnsteueranmeldung"))
    return [(child.tag.removeprefix(namespace), child.text) for child in node]


def _pin_today(monkeypatch, year: int, month: int, day: int) -> None:
    """Setzt den heutigen Tag für das Festhalten (künftige Zeiträume sind gesperrt)."""

    class Today(date):
        @classmethod
        def today(cls):
            return cls(year, month, day)

    monkeypatch.setattr("app.services.wage_tax_returns.date", Today)


# --- Datensatz ----------------------------------------------------------------


def test_record_has_the_official_structure(db) -> None:
    company = _seed(db)
    _run(db, company)
    xml = _build(_save(db, company))
    root = ET.fromstring(xml)

    def text(tag: str) -> str:
        return next(root.iter(f"{{{ELSTER_NS}}}{tag}")).text

    assert (text("Verfahren"), text("DatenArt"), text("Vorgang")) == (
        "ElsterAnmeldung",
        "LStA",
        "send-Auth",
    )
    assert text("Testmerker") == "700000004"
    receiver = next(root.iter(f"{{{ELSTER_NS}}}Empfaenger"))
    assert (receiver.get("id"), "".join(receiver.itertext()).strip()) == ("F", "9198")
    values = _declaration(xml)
    tax_number = dict(values)["Steuernummer"]
    assert (len(tax_number), tax_number[:4]) == (13, "9198")
    assert [item for item in values if item[0] != "Steuernummer"] == [
        ("Jahr", "2026"),
        ("Zeitraum", "03"),
        ("Kz09", "12345"),
        ("Kz42_lfdJahr", "1600.00"),
        ("Kz42", "1600.00"),
        ("Kz48", "1600.00"),
        ("Kz49", "0.00"),
        ("Kz61_lfdJahr", "40.00"),
        ("Kz61", "40.00"),
        ("Kz62_lfdJahr", "40.00"),
        ("Kz62", "40.00"),
        ("Kz83", "1680.00"),
        ("Kz86", "2"),
    ]
    assert lsta_datenart_version(2026) == "LStA_2026"


def test_record_2027_has_the_new_structure(db, monkeypatch) -> None:
    """Ab 2027 ohne ``Steuerfall``: Zeitraum vorn, Kz 86 vor den Beträgen in ``LStSoliKi``."""
    _pin_today(monkeypatch, 2027, 4, 1)
    company = _seed(db)
    _run(db, company, "2027-03", date(2027, 3, 31))
    root = ET.fromstring(_build(_save(db, company, "2027-03")))
    n = f"{{{LSTA_NS_TEMPLATE.format(year=2027)}}}"
    record = next(root.iter(f"{n}Anmeldungssteuern"))
    assert record.get("version") == "2027"
    blocks = {child.tag.removeprefix(n): child for child in record}
    assert list(blocks) == [
        "Erstellungsdatum",
        "Steuernummer",
        "Allgemein",
        "DatenLieferant",
        "Unternehmer",
        "Lohnsteueranmeldung",
        "LStSoliKi",
    ]

    def content(block: str) -> list[tuple[str, str]]:
        return [(child.tag.removeprefix(n), child.text) for child in blocks[block]]

    assert (len(blocks["Steuernummer"].text), blocks["Steuernummer"].text[:4]) == (13, "9198")
    assert content("Allgemein") == [("Jahr", "2027"), ("Zeitraum", "03")]
    assert dict(content("DatenLieferant"))["Strasse"] == "Teststraße 1a"
    assert dict(content("Unternehmer"))["Hausnummer"] == "1"
    assert content("Lohnsteueranmeldung") == [("Kz09", "12345"), ("Kz86", "2")]
    assert content("LStSoliKi") == [
        ("Kz42_lfdJahr", "1600.00"),
        ("Kz42", "1600.00"),
        ("Kz48", "1600.00"),
        ("Kz49", "0.00"),
        ("Kz61_lfdJahr", "40.00"),
        ("Kz61", "40.00"),
        ("Kz62_lfdJahr", "40.00"),
        ("Kz62", "40.00"),
        ("Kz83", "1680.00"),
    ]
    assert lsta_datenart_version(2027) == "LStA_2027"


def test_correction_2027_is_marked(db, monkeypatch) -> None:
    _pin_today(monkeypatch, 2027, 4, 1)
    company = _seed(db)
    _save(db, company, "2027-03")
    corrected = _save(db, company, "2027-03", correction=True)
    assert _declaration(_build(corrected), 2027) == [
        ("Kz09", "12345"),
        ("Kz10", "1"),
        ("Kz86", "0"),
    ]


def test_production_record_has_no_test_marker(db) -> None:
    company = _seed(db)
    _run(db, company)
    assert "Testmerker" not in _build(_save(db, company), test=False)


def test_zero_return(db) -> None:
    item = _save(db, _seed(db))
    values = dict(_declaration(_build(item)))
    assert (values["Kz42"], values["Kz48"], values["Kz49"]) == ("0.00",) * 3
    assert (values["Kz83"], values["Kz86"]) == ("0.00", "0")
    assert not {"Kz10", "Kz61", "Kz42_lfdJahr"} & set(values)


def test_correction_repeats_all_values_and_zeroes_dropped_church_tax(db) -> None:
    company = _seed(db)
    run = _run(db, company)
    _save(db, company)
    # Der Lohnlauf wurde ohne den zweiten Mitarbeiter korrigiert.
    line = next(item for item in run.lines if item.church_denomination == "rk")
    db.delete(line)
    db.commit()
    db.expire_all()
    corrected = _save(db, company, correction=True)
    values = dict(_declaration(_build(corrected)))
    assert (values["Kz10"], values["Kz62"], values["Kz61"]) == ("1", "0.00", "40.00")
    assert "Kz62_lfdJahr" not in values
    assert (values["Kz83"], values["Kz86"]) == ("840.00", "1")
    assert corrected.kennzahlen[-1]["kennzahl"] == "83"


@pytest.mark.parametrize(
    ("field", "message"), [("tax_number", "Steuernummer"), ("city", "Straße")]
)
def test_record_names_missing_master_data(db, field: str, message: str) -> None:
    company = _seed(db)
    item = _save(db, company)
    setattr(company, field, None)
    with pytest.raises(ElsterXmlError, match=message):
        _build(item)


@pytest.mark.parametrize("year", [2020, 2028])
def test_year_without_check_module_is_refused(db, year: int) -> None:
    # Ein künftiger Zeitraum lässt sich nicht festhalten, deshalb hier nachträglich verschoben.
    item = _save(db, _seed(db), "2026-03")
    item.period_label = f"{year}-03"
    item.date_from, item.date_to = date(year, 3, 1), date(year, 3, 31)
    with pytest.raises(ElsterXmlError, match=f"{year} ist kein ERiC-Prüfmodul"):
        _build(item)


def _values(period_code: str = "03", state: str = "91", **extra: str) -> dict[str, str]:
    amounts = {"42": "0", "48": "0", "49": "0", "83": "0", "86": "1", **extra}
    rows = [{"kennzahl": code, "amount": amount} for code, amount in amounts.items()]
    return lsta_kennzahl_values(rows, period_code=period_code, tax_number=f"{state}98000000000")


@pytest.mark.parametrize(
    ("arguments", "message"),
    [
        ({"42_Vorjahr": "1"}, "Vorjahr lässt sich nur"),
        ({"42_Folgejahr": "1"}, "Folgejahr lässt sich nur"),
        ({"42": "-1"}, "negative Beträge"),
        ({"41": "1"}, "nicht vorgesehen"),
        ({"state": "32", "64": "1"}, "In Sachsen gibt es"),
        ({"state": "26", "64": "1"}, "In Hessen"),
        ({"state": "10"}, "Arbeitskammer im Saarland"),
        ({"state": "24"}, "Arbeitnehmerkammer Bremen"),
    ],
)
def test_unsupported_cases_are_refused(arguments: dict[str, str], message: str) -> None:
    with pytest.raises(ElsterXmlError, match=message):
        _values(**arguments)


def test_missing_mandatory_value_is_refused() -> None:
    with pytest.raises(ElsterXmlError, match="fehlen die Kennzahlen 42"):
        lsta_kennzahl_values(
            [{"kennzahl": "83", "amount": "0"}], period_code="03", tax_number="9198"
        )


def test_allowed_periods_and_states() -> None:
    for period_code in ("01", "02", "41", "19"):
        assert _values(period_code, **{"42_Vorjahr": "1"})["42_Vorjahr"] == "1.00"
    for period_code in ("12", "44", "19"):
        assert _values(period_code, **{"42_Folgejahr": "1"})["42_Folgejahr"] == "1.00"
    assert _values(state="10", **{"86": "0"})["86"] == "0"


# --- Festhalten ---------------------------------------------------------------


def test_new_version_before_filing_is_no_correction(db) -> None:
    company = _seed(db)
    first = _save(db, company)
    with pytest.raises(WageTaxReturnError, match="genau diesen Werten"):
        _save(db, company)
    _run(db, company)
    second = _save(db, company)
    assert [(item.correction_number, item.is_correction) for item in (first, second)] == [
        (0, False),
        (1, False),
    ]
    assert "Kz10" not in dict(_declaration(_build(second)))


def test_first_return_cannot_be_a_correction(db) -> None:
    with pytest.raises(WageTaxReturnError, match="noch keine Anmeldung"):
        _save(db, _seed(db), correction=True)


def test_run_two_years_off_is_refused(db) -> None:
    company = _seed(db)
    run = _run(db, company)
    run.period_label = "2024-03"
    db.commit()
    with pytest.raises(WageTaxReturnError, match="Zahlungsdatum"):
        _save(db, company)


# --- Senden -------------------------------------------------------------------


def _submit(db, app, item: WageTaxReturn, environment="production", transport="eric"):
    return submit_wage_tax_return(
        session=db,
        wage_tax_return_id=item.id,
        environment=environment,
        transport=transport,
        changed_by="anna",
        config=app.config,
    )


def _user(db, username="anna", role="Buchhalter", confirmed=True) -> None:
    user = User(
        username=username, password_hash=hash_password("admin123"), role=role, tenant_id=None
    )
    db.add(user)
    db.flush()
    if confirmed:
        acknowledge_notices(session=db, user_id=user.id, version=NOTICE_VERSION, confirmed=True)
    db.commit()


def _login(app, username="anna"):
    client = app.test_client()
    client.post("/auth/login", data={"username": username, "password": "admin123"})
    return client


def _setup(app, db, tmp_path: Path, *, environment="production", role="Buchhalter", **kw):
    app.config.update({**_make_eric_config(tmp_path, **kw), "ELSTER_ENVIRONMENT": environment})
    company = _seed(db)
    _run(db, company)
    _user(db, role=role)
    return _login(app), _save(db, company)


def _url(item: WageTaxReturn) -> str:
    return f"/lohn/lohnsteuer-anmeldung/{item.id}/elster-senden"


def _text(response) -> str:
    assert response.status_code == 200
    return re.sub(r"\s+", " ", response.get_data(as_text=True))


def _send(client, item: WageTaxReturn, environment: str, **extra) -> str:
    data = {"environment": environment, "confirmed": "1", **extra}
    return _text(client.post(_url(item), data=data, follow_redirects=True))


def _state(db, item: WageTaxReturn):
    db.expire_all()
    items = list_elster_submissions(
        session=db, company_id=item.company_id, wage_tax_return_id=item.id
    )
    return item.status, sorted((i.environment, i.status) for i in items)


def test_page_tests_first_and_files_once(app, db, tmp_path: Path) -> None:
    client, item = _setup(app, db, tmp_path)
    page = _text(client.get(_url(item)))
    assert f"Verbindlich an das {FA} senden</button>" in page
    assert "1.680,00" in page
    assert "Was diese Anmeldung nicht enthält" in page
    lohn = f"/lohn?company_id={item.company_id}&lsta_period={MONTH}"
    assert "Prüfen und senden</a>" in _text(client.get(lohn))

    assert "nicht als abgegeben" in _send(client, item, "test")
    assert _state(db, item) == ("erstellt", [("test", "transmitted")])
    submission = db.scalars(select(ElsterSubmission)).one()
    assert "<Testmerker>700000004</Testmerker>" in submission.payload_xml
    assert (submission.procedure, submission.vat_return_id, submission.zm_return_id) == (
        "lsta",
        None,
        None,
    )

    filed = _send(client, item, "production")
    assert f"beim {FA} eingegangen" in filed
    assert "als Berichtigung (Kz 10) fest" in filed
    assert 'name="confirmed"' not in filed
    expected = ("uebermittelt", [("production", "transmitted"), ("test", "transmitted")])
    assert _state(db, item) == expected
    assert ALREADY_FILED in _send(client, item, "production")
    assert _state(db, item) == expected
    page = _text(client.get(lohn))
    assert "Als Berichtigung festhalten</button>" in page
    assert "Eine Berichtigung ist nur nötig" in page
    # Die Umsatzsteuerseite zeigt nur Umsatzsteuer und ZM.
    assert client.get(f"/ustva?company_id={item.company_id}").status_code == 200


@pytest.mark.parametrize(
    ("data", "message"),
    [
        ({"confirmed": ""}, "Bitte bestätigen Sie das Senden."),
        ({"environment": "production"}, "Umgebung hat sich geändert"),
    ],
)
def test_send_needs_confirmation(app, db, tmp_path: Path, data: dict, message: str) -> None:
    client, item = _setup(app, db, tmp_path, environment="test")
    assert message in _send(client, item, **{"environment": "test", **data})
    assert _state(db, item) == ("erstellt", [])


def test_auditor_may_check_but_not_send(app, db, tmp_path: Path) -> None:
    client, item = _setup(app, db, tmp_path, role="Pruefer")
    assert "darf prüfen, aber nicht senden" in _text(client.get(_url(item)))
    for environment in ("test", "production"):
        _send(client, item, environment)
    assert _state(db, item) == ("erstellt", [])


def test_unconfirmed_notices_lead_to_the_notices(app, db, tmp_path: Path) -> None:
    _, item = _setup(app, db, tmp_path)
    _user(db, "neu", confirmed=False)
    other = _login(app, "neu")
    notices = "/ustva/elster-hinweise?company_id="
    assert other.get(_url(item)).location.startswith(notices)
    sent = other.post(_url(item), data={"environment": "production", "confirmed": "1"})
    assert sent.location.startswith(notices)
    assert _state(db, item) == ("erstellt", [])


def test_other_tenant_has_no_access(app, db, tmp_path: Path) -> None:
    client, item = _setup(app, db, tmp_path)
    assert client.get("/lohn/lohnsteuer-anmeldung/9999/elster-senden").status_code == 404
    tenant = Tenant(name="Fremd")
    db.add(tenant)
    db.flush()
    db.scalars(select(User).where(User.username == "anna")).one().tenant_id = tenant.id
    db.commit()
    form = {"environment": "production", "confirmed": "1"}
    assert client.get(_url(item)).status_code in (403, 404)
    assert client.post(_url(item), data=form).status_code in (403, 404)
    assert _state(db, item) == ("erstellt", [])


def test_test_instance_never_files_for_real(app, db, tmp_path: Path) -> None:
    _, item = _setup(app, db, tmp_path, environment="test")
    with pytest.raises(ElsterError, match="ELSTER_ENVIRONMENT=production"):
        _submit(db, app, item)
    assert _state(db, item) == ("erstellt", [("production", "failed")])


def test_running_period_can_be_tested_but_not_filed(
    app, db, tmp_path: Path, monkeypatch
) -> None:
    _, item = _setup(app, db, tmp_path)

    class Today(date):
        @classmethod
        def today(cls):
            return cls(2026, 3, 31)

    monkeypatch.setattr("app.services.elster.date", Today)
    assert _submit(db, app, item, "test").status == "transmitted"
    with pytest.raises(ElsterError, match="noch nicht zu Ende"):
        _submit(db, app, item)
    assert item.status == "erstellt"


def test_filed_return_is_corrected_with_kz10(app, db, tmp_path: Path) -> None:
    client, item = _setup(app, db, tmp_path)
    company = item.company
    quarter = _save(db, company, "2026-Q1")
    assert _submit(db, app, item).status == "transmitted"
    with pytest.raises(ElsterError, match="überschneidet"):
        _submit(db, app, quarter)

    _run(db, company, "2026-02", date(2026, 3, 5))
    lohn = f"/lohn?company_id={company.id}&lsta_period={MONTH}"
    page = _text(client.get(lohn))
    assert "Bitte als Berichtigung festhalten und senden" in page
    assert "Eine Berichtigung ist nur nötig" not in page
    with pytest.raises(WageTaxReturnError, match="als Berichtigung"):
        _save(db, company)
    with pytest.raises(WageTaxReturnError, match="überschneidet"):
        _save(db, company, "2026-Q1")
    correction = _save(db, company, correction=True)
    assert "noch keine Anmeldung abgegeben" not in _text(client.get(_url(correction)))
    submission = _submit(db, app, correction)
    assert submission.status == "transmitted"
    values = dict(_declaration(submission.payload_xml))
    assert (values["Kz10"], values["Kz83"]) == ("1", "3360.00")
    assert _state(db, item)[0] == "uebermittelt"


def test_correction_without_known_original_is_pointed_out(app, db, tmp_path: Path) -> None:
    client, item = _setup(app, db, tmp_path)
    correction = _save(db, item.company, correction=True)
    assert "noch keine Anmeldung abgegeben" in _text(client.get(_url(correction)))
    with pytest.raises(ElsterError, match="neuere Fassung"):
        _submit(db, app, item)


def test_stale_values_and_draft_runs_are_not_filed(app, db, tmp_path: Path) -> None:
    client, item = _setup(app, db, tmp_path)
    draft = _run(db, item.company, "2026-02", date(2026, 3, 5), post=False)
    with pytest.raises(ElsterError, match=r"noch nicht gebuchte Lohnläufe \(2026-02\)"):
        _submit(db, app, item)
    page = _text(client.get(_url(item)))
    assert f"Verbindlich an das {FA} senden</button>" not in page
    post_payroll_run(session=db, payroll_run_id=draft.id, changed_by="pytest")
    with pytest.raises(ElsterError, match="andere Werte"):
        _submit(db, app, item)
    assert item.status == "erstellt"
    assert _submit(db, app, _save(db, item.company)).status == "transmitted"


def test_failed_submission_can_be_retried(app, db, tmp_path: Path) -> None:
    _, item = _setup(app, db, tmp_path, status="failed")
    failed = _submit(db, app, item)
    assert (failed.status, item.status) == ("failed", "erstellt")
    app.config.update(_make_eric_config(tmp_path))
    retried = retry_elster_submission(
        session=db, submission_id=failed.id, changed_by="anna", config=app.config
    )
    assert retried.status == "transmitted"
    assert _state(db, item)[0] == "uebermittelt"


def test_unsupported_case_blocks_the_check(app, db, tmp_path: Path) -> None:
    _, item = _setup(app, db, tmp_path)
    item.kennzahlen = [
        {**row, "amount": str(-Decimal(row["amount"]))} for row in item.kennzahlen
    ]
    db.commit()
    result = preflight_wage_tax_return(
        session=db,
        wage_tax_return_id=item.id,
        environment="production",
        transport="eric",
        requested_by="anna",
        config=app.config,
    )
    assert not result["ok"]
    assert any("negative Beträge" in error for error in result["errors"])


# --- REST, Prüferexport -------------------------------------------------------


def test_rest_checks_and_sends(app, db, tmp_path: Path) -> None:
    _, item = _setup(app, db, tmp_path)
    token = generate_api_token()
    db.scalars(select(User).where(User.username == "anna")).one().api_token_hash = hash_api_token(
        token
    )
    db.commit()
    client = app.test_client()
    client.environ_base["HTTP_AUTHORIZATION"] = f"Bearer {token}"
    base = "/api/v1/elster"
    body = {"wage_tax_return_id": item.id, "environment": "production", "transport": "eric"}
    checked = client.post(f"{base}/lsta/preflight", json=body)
    assert checked.status_code == 200, checked.get_json()
    assert client.post(f"{base}/lsta/submit", json={}).status_code == 400
    assert client.post(f"{base}/lsta/submit", json={"wage_tax_return_id": 99}).status_code == 404

    sent = client.post(f"{base}/lsta/submit", json=body)
    assert sent.status_code == 201
    assert (sent.get_json()["wage_tax_return_id"], sent.get_json()["procedure"]) == (
        item.id,
        "lsta",
    )
    assert client.post(f"{base}/lsta/submit", json=body).status_code == 422
    items = client.get(
        f"{base}/submissions?company_id={item.company_id}&wage_tax_return_id={item.id}"
    ).get_json()
    assert "transmitted" in json.dumps(items)


def test_mock_test_is_no_filing(app, db) -> None:
    item = _save(db, _seed(db))
    submission = _submit(db, app, item, "test", "mock")
    assert submission.transfer_ticket.startswith("MOCK-LSTA")
    assert item.status == "erstellt"


def test_audit_export_contains_the_submission(app, db) -> None:
    from io import BytesIO
    from zipfile import ZipFile

    from app.services.audit_export import build_audit_export_package

    item = _save(db, _seed(db))
    ticket = _submit(db, app, item, "test", "mock").transfer_ticket
    content = build_audit_export_package(
        session=db,
        company_id=item.company_id,
        generated_at=datetime(2026, 12, 1, tzinfo=timezone.utc),
        commit_sha="test-commit",
    ).payload
    with ZipFile(BytesIO(content)) as archive:
        texts = {name: archive.read(name).decode("utf-8", "replace") for name in archive.namelist()}
    assert any(ticket in text for text in texts.values())
    returns = next(text for name, text in texts.items() if "wage_tax_returns" in name)
    assert "is_correction" in returns


# --- Echte ERiC-Prüfung (nur lokal, ohne Senden) --------------------------------

ERIC_LIBRARY = os.environ.get("OBH_TEST_ERIC_LIBRARY")
needs_eric = pytest.mark.skipif(
    not ERIC_LIBRARY, reason="OBH_TEST_ERIC_LIBRARY zeigt nicht auf ERiC"
)


@needs_eric
@pytest.mark.parametrize(
    ("period", "run", "correction"),
    [
        ("2026-03", ("2026-03", date(2026, 3, 31)), False),
        ("2026-Q1", ("2026-03", date(2026, 3, 31)), False),
        ("2026-Q1", ("2025-12", date(2026, 1, 9)), False),
        ("2025", ("2024-12", date(2025, 1, 9)), False),
        ("2025-12", ("2026-01", date(2025, 12, 30)), False),
        ("2021-05", ("2021-05", date(2021, 5, 31)), False),
        ("2022-05", ("2022-05", date(2022, 5, 31)), False),
        ("2023-05", ("2023-05", date(2023, 5, 31)), False),
        ("2024-05", ("2024-05", date(2024, 5, 31)), False),
        ("2026-04", None, False),
        ("2026-03", ("2026-03", date(2026, 3, 31)), True),
        ("2027-03", ("2027-03", date(2027, 3, 31)), False),
        ("2027-Q1", ("2026-12", date(2027, 1, 8)), False),
        ("2027-12", ("2028-01", date(2027, 12, 30)), False),
        ("2027", ("2026-12", date(2027, 1, 8)), False),
        ("2027-04", None, False),
        ("2027-03", ("2027-03", date(2027, 3, 31)), True),
    ],
)
def test_record_passes_real_eric_validation(
    db, monkeypatch, tmp_path: Path, period: str, run, correction: bool
) -> None:
    from app.services.eric import EricClient

    if period.startswith("2027"):
        _pin_today(monkeypatch, 2028, 1, 3)
    company = _seed(db)
    for employee in db.scalars(select(PayrollEmployee)):
        employee.employment_start = date(2020, 1, 1)
    db.commit()
    if run:
        _run(db, company, *run)
    item = _save(db, company, period)
    if correction:
        # Bisherige katholische Kirchensteuer entfällt und steht mit 0 in der Berichtigung.
        payroll_run = db.scalars(select(PayrollRun)).one()
        db.delete(next(x for x in payroll_run.lines if x.church_denomination == "rk"))
        db.commit()
        db.expire_all()
        item = _save(db, company, period, correction=True)
    xml = _build(item)
    version = lsta_datenart_version(item.date_to.year)
    with EricClient(ERIC_LIBRARY, tmp_path) as client:
        result = client.process(xml, version, send=False, hints=True)
        assert result.ok, (result.message, result.findings)
        # Gegenprobe: Ein falscher Gesamtbetrag fällt auf.
        wrong = re.sub(r"(<(?:\w+:)?Kz83>)[^<]*", r"\g<1>1.23", xml)
        assert wrong != xml
        assert not client.process(wrong, version, send=False).ok
