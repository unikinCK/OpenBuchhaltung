"""Gewerbesteuererklärung: Angaben, Probeberechnung, Datensatz, Prüfen und Senden (ADR-011)."""

from __future__ import annotations

import json
import os
import re
from datetime import date, datetime, timezone
from decimal import Decimal
from io import BytesIO
from pathlib import Path
from xml.etree import ElementTree as ET
from zipfile import ZipFile

import pytest
from sqlalchemy import select

from app.auth import generate_api_token, hash_api_token, hash_password
from app.services.audit_export import build_audit_export_package
from app.services.elster import (
    ALREADY_FILED,
    ElsterError,
    list_elster_submissions,
    preflight_trade_tax_return,
    retry_elster_submission,
    submit_trade_tax_return,
)
from app.services.elster_gewst_xml import (
    GEWST_MAX_YEAR,
    GEWST_NS_TEMPLATE,
    build_gewst_elster_xml,
    gewst_datenart_version,
)
from app.services.elster_notices import NOTICE_VERSION, acknowledge_notices
from app.services.elster_xml import ELSTER_NS, ElsterXmlError, ElsterXmlOptions
from app.services.income_taxes import (
    IncomeTaxConflict,
    IncomeTaxError,
    save_income_tax_return,
)
from app.services.journal_entries import JournalLineInput
from app.services.trade_tax import (
    SPECIAL_CASES,
    TradeTaxInputs,
    calculate_trade_tax,
    compute_trade_tax_declaration,
    save_trade_tax_declaration,
    trade_tax_declaration_proposal,
)
from domain.models import (
    AuditLog,
    Company,
    ElsterSubmission,
    FiscalYear,
    IncomeTaxReturn,
    Tenant,
    User,
)
from tests.test_vat_returns import (
    _account_id,
    _book,
    _create_test_app,
    _make_eric_config,
)
from tests.test_vat_returns import _seed as _seed_company

YEAR = 2025
BASE: dict[str, object] = {
    "legal_form": "gmbh",
    "business_purpose": "Softwareentwicklung",
    "municipality_postal_code": "12345",
    "municipality_city": "Musterstadt",
    "municipality_multiplier": "400",
    "net_income": "70000.55",
    "income_tax_expense": "15000.10",
    "trade_tax_expense": "14000",
    "special_cases": [],
}
FULL: dict[str, object] = {
    **BASE,
    "other_non_deductible": "1200.30",
    "tax_free_income": "10.01",
    "interest": "150000.99",
    "annuities": "100",
    "silent_partner_shares": "200",
    "movable_rents": "60000",
    "electric_vehicle_rents": "9000",
    "immovable_rents": "250000",
    "licence_fees": "40000",
    "licence_fees_50a": "1000",
    "donations": [
        {"recipient": "Beispielverein e. V.", "amount": "500.55"},
        {"recipient": "Beispielverein Wien", "amount": "100.00", "abroad": True},
    ],
    "revenue_and_wages": "1500000",
    "loss_carryforward": "20000",
    "donation_carryforward": "300",
    "prepayments": "10000",
}


def _seed(db) -> Company:
    company = _seed_company(db)
    company.tax_number = "198/113/10010"
    company.tax_office_number = "9198"
    company.street = "Teststraße 1a"
    company.postal_code = "12345"
    company.city = "Teststadt"
    db.commit()
    return company


def _save(db, company: Company, year: int = YEAR, **changes) -> IncomeTaxReturn:
    return save_trade_tax_declaration(
        session=db,
        company_id=company.id,
        year=year,
        values={**BASE, **changes},
        confirmed=True,
        changed_by="pytest",
    )


def _calculate(year: int = YEAR, **changes):
    return calculate_trade_tax(TradeTaxInputs.parse({**BASE, **changes}, year=year))


@pytest.fixture()
def app(tmp_path: Path):
    return _create_test_app(tmp_path)


@pytest.fixture()
def db(app):
    with app.extensions["db_session_factory"]() as session:
        yield session


# --- Probeberechnung ------------------------------------------------------------


def test_profit_adds_back_taxes_and_donations() -> None:
    result = _calculate(**{**FULL, "revenue_and_wages": "0"})
    # 70.000,55 + 15.000,10 + 14.000 + 1.200,30 + 600,55 Spenden − 10,01, abgerundet
    assert result.profit == 100791
    # 150.000 + 100 + 200 + 20 % × 60.000 + 10 % × 9.000 + 50 % × 250.000 + 25 % × 40.000
    assert result.financing_total == Decimal("298200")
    assert result.financing_addition == 24550
    # 601 € Spenden und 300 € Vortrag liegen unter 20 % des Gewinns.
    assert (result.donation_reduction, result.donations_carried_forward) == (901, 0)
    assert result.income_before_loss == 100791 + 24550 - 901
    assert (result.loss_used, result.loss_carried_forward) == (20000, 0)
    assert result.taxable_income == 104440


@pytest.mark.parametrize(
    ("interest", "addition"), [("200000", 0), ("200004", 1), ("199999.99", 0), ("300000", 25000)]
)
def test_financing_allowance(interest: str, addition: int) -> None:
    assert _calculate(interest=interest).financing_addition == addition


@pytest.mark.parametrize(
    ("net_income", "revenue", "deducted"),
    [
        ("0", "0", 2000),  # 20 % von 10.000 € (Spende ist hinzugerechnet)
        ("0", "1000000", 4000),  # 4 ‰ sind mehr
        ("-50000", "1000000", 4000),
        ("-50000", "0", 0),
        ("90000", "0", 10000),
    ],
)
def test_donation_limit(net_income: str, revenue: str, deducted: int) -> None:
    result = _calculate(
        net_income=net_income,
        income_tax_expense="0",
        trade_tax_expense="0",
        donations=[{"recipient": "Beispielverein", "amount": "10000"}],
        revenue_and_wages=revenue,
    )
    assert result.donation_reduction == deducted
    assert result.donations_carried_forward == 10000 - deducted


@pytest.mark.parametrize(
    ("income", "carryforward", "used", "remaining"),
    [
        ("500000", "600000", 500000, 100000),
        ("1000000", "2000000", 1000000, 1000000),
        # Über 1 Mio. € nur zu 60 %: 1.000.000 + 60 % × 500.000
        ("1500000", "2000000", 1300000, 700000),
        ("-30000.50", "1000", 0, 31001),
    ],
)
def test_loss_deduction(income: str, carryforward: str, used: int, remaining: int) -> None:
    result = _calculate(
        net_income=income,
        income_tax_expense="0",
        trade_tax_expense="0",
        loss_carryforward=carryforward,
    )
    assert (result.loss_used, result.loss_carried_forward) == (used, remaining)
    assert result.taxable_income == max(result.income_before_loss, 0) - used


def test_declaration_keeps_the_shape_of_the_estimate(db) -> None:
    company = _seed(db)
    result = compute_trade_tax_declaration(
        session=db, company_id=company.id, year=YEAR, values=FULL
    )
    rows = {row["code"]: row["amount"] for row in result["calculation"]["rows"]}
    assert rows["rounded_trade_income"] == "104400.00"
    assert rows["tax_base_amount"] == "3654.00"
    assert result["calculation"]["tax_total"] == "14616.00"
    assert result["calculation"]["payable"] == "4616.00"
    assert result["basis"]["taxable_income"] == "104440.00"
    assert any("weicht von der GuV ab" in text for text in result["warnings"])


@pytest.mark.parametrize(
    ("changes", "message"),
    [
        ({"net_income": ""}, "Jahresergebnis: Bitte einen Betrag"),
        ({"trade_tax_expense": None}, "0 wenn es keinen gab"),
        ({"interest": "-1"}, "nicht negativ"),
        ({"interest": "1.234"}, "Euro und Cent"),
        ({"interest": "NaN"}, "Euro und Cent"),
        ({"interest": True}, "Euro und Cent"),
        ({"legal_form": "gmbh & co. kg"}, "Rechtsform"),
        ({"business_purpose": "x" * 26}, "25 Zeichen"),
        ({"municipality_postal_code": "1234"}, "Postleitzahl"),
        ({"municipality_multiplier": "4"}, "mindestens 200"),
        ({"licence_fees": "10", "licence_fees_50a": "11"}, "§ 50a"),
        ({"donations": [{"recipient": "", "amount": "5"}]}, "Empfänger"),
        ({"donations": [{"recipient": "A", "amount": "0"}]}, "Betrag fehlt"),
        ({"donations": "A"}, "Liste"),
        ({"special_cases": None}, "leere Liste"),
        ({"special_cases": ["unbekannt"]}, "Unbekannt"),
    ],
)
def test_incomplete_inputs_are_refused(changes: dict, message: str) -> None:
    with pytest.raises(IncomeTaxError, match=re.escape(message)):
        _calculate(**changes)


@pytest.mark.parametrize("case", SPECIAL_CASES)
def test_special_cases_go_to_mein_elster(case: str) -> None:
    with pytest.raises(IncomeTaxError, match="Mein ELSTER"):
        _calculate(special_cases=[case])


def test_real_estate_before_2025_and_old_years_are_refused() -> None:
    with pytest.raises(IncomeTaxError, match="Einheitswert"):
        _calculate(2024, property_tax="100")
    with pytest.raises(IncomeTaxError, match="ab 2022"):
        _calculate(2021)


# --- Vorschlag und Festhalten -----------------------------------------------------


def _book_revenue(db, company: Company, amount: str) -> None:
    _book(
        db,
        company,
        entry_date=date(YEAR, 6, 1),
        description="Umsatz",
        lines=[
            JournalLineInput(
                account_id=_account_id(db, company, "1200"), debit_amount=Decimal(amount)
            ),
            JournalLineInput(
                account_id=_account_id(db, company, "8100"), credit_amount=Decimal(amount)
            ),
        ],
    )


def test_proposal_uses_the_books_and_then_the_last_version(db) -> None:
    company = _seed(db)
    _book_revenue(db, company, "1000.00")

    def proposal() -> dict:
        return trade_tax_declaration_proposal(session=db, company_id=company.id, year=YEAR)

    first = proposal()
    assert (first["booked_net_income"], first["latest_return_id"]) == ("1000.00", None)
    # Mehr weiß die Buchhaltung nicht sicher; Steuern im Aufwand werden nicht geraten.
    assert first["inputs"] == {
        "net_income": "1000.00",
        "municipality_postal_code": "12345",
        "municipality_city": "Teststadt",
    }
    item = _save(db, company, **FULL)
    second = proposal()
    assert (second["latest_return_id"], second["latest_version"]) == (item.id, 1)
    assert second["inputs"]["interest"] == "150000.99"
    # Der Vorschlag lässt sich unverändert wieder verwenden.
    again = compute_trade_tax_declaration(
        session=db, company_id=company.id, year=YEAR, values=second["inputs"]
    )
    assert again == item.calculation


def test_saving_needs_confirmation_and_creates_versions(db) -> None:
    company = _seed(db)
    with pytest.raises(IncomeTaxError, match="bestätigen"):
        save_trade_tax_declaration(
            session=db,
            company_id=company.id,
            year=YEAR,
            values=BASE,
            confirmed=False,
            changed_by="pytest",
        )
    first = _save(db, company)
    with pytest.raises(IncomeTaxConflict, match="genau diesen Angaben"):
        _save(db, company)
    second = _save(db, company, interest="10")
    assert (first.version, second.version) == (1, 2)
    entry = db.scalars(
        select(AuditLog)
        .where(AuditLog.entity_type == "income_tax_return")
        .order_by(AuditLog.id.desc())
    ).first()
    assert "GewSt1A" in json.dumps(entry.payload)


def test_estimate_stays_and_cannot_be_sent(app, db, tmp_path: Path) -> None:
    app.config.update(_make_eric_config(tmp_path))
    company = _seed(db)

    def estimate(**extra) -> IncomeTaxReturn:
        return save_income_tax_return(
            session=db,
            company_id=company.id,
            year=YEAR,
            tax_type=extra.pop("tax_type", "trade_tax"),
            declaration_type=extra.pop("declaration_type", "declaration"),
            changed_by="pytest",
        )

    old = estimate()
    with pytest.raises(IncomeTaxConflict, match="existiert bereits"):
        estimate()
    declared = _save(db, company)
    assert (old.version, declared.version) == (1, 2)
    result = preflight_trade_tax_return(
        session=db,
        income_tax_return_id=old.id,
        environment="test",
        transport="eric",
        config=app.config,
    )
    assert any("nur eine Berechnung" in error for error in result["errors"])
    for other in (
        estimate(tax_type="corporate_income"),
        estimate(declaration_type="prepayment_adjustment"),
    ):
        with pytest.raises(ElsterError, match="keine Gewerbesteuererklärung"):
            _submit(db, app, other, "test", "mock")


def test_two_fiscal_years_in_one_year_are_refused(db) -> None:
    company = _seed(db)
    for label, start, end in (
        ("A", date(YEAR, 1, 1), date(YEAR, 6, 30)),
        ("B", date(YEAR, 7, 1), date(YEAR, 12, 31)),
    ):
        db.add(
            FiscalYear(
                tenant_id=company.tenant_id,
                company_id=company.id,
                label=label,
                start_date=start,
                end_date=end,
            )
        )
    db.commit()
    fiscal_year = db.scalars(select(FiscalYear).where(FiscalYear.label == "B")).one()
    with pytest.raises(IncomeTaxError, match="mehrere Wirtschaftsjahre"):
        compute_trade_tax_declaration(
            session=db, company_id=company.id, fiscal_year_id=fiscal_year.id, values=BASE
        )


# --- Datensatz ----------------------------------------------------------------


def _build(item: IncomeTaxReturn, *, test: bool = True) -> str:
    return build_gewst_elster_xml(
        income_tax_return=item,
        company=item.company,
        options=ElsterXmlOptions(hersteller_id="12345", product_version="1.0", test=test),
    )


def _fields(xml: str, year: int = YEAR) -> list[tuple[str, str]]:
    namespace = f"{{{GEWST_NS_TEMPLATE.format(year=year)}}}"
    form = next(ET.fromstring(xml).iter(f"{namespace}GewSt1A"))
    return [(e.tag.removeprefix(namespace), e.text) for e in form.iter() if len(e) == 0]


def test_record_has_the_official_structure(db) -> None:
    company = _seed(db)
    xml = _build(_save(db, company, **FULL, property_tax="1234.10"))
    root = ET.fromstring(xml)

    def text(tag: str) -> str:
        return next(root.iter(f"{{{ELSTER_NS}}}{tag}")).text

    assert (text("Verfahren"), text("DatenArt"), text("Vorgang")) == (
        "ElsterErklaerung",
        "GewSt",
        "send-Auth",
    )
    assert text("Testmerker") == "700000004"
    assert _fields(xml) == [
        ("E4000101", company.name),
        ("E4000201", "Softwareentwicklung"),
        ("E4000501", "350"),
        ("E4001506", "2"),
        ("E4001507", "2"),
        ("E4001102", "2"),
        ("E4001110", "12345"),
        ("E4001111", "Musterstadt"),
        ("E4001703", "100791"),
        ("E4003202", "150000"),
        ("E4003302", "100"),
        ("E4003407", "200"),
        ("E4003502", "60000"),
        ("E4004402", "9000"),
        ("E4003602", "250000"),
        ("E4003703", "40000"),
        ("E4004103", "1000"),
        ("E4008701", "1235"),
        ("E4009220", "Beispielverein e. V."),
        ("E4009221", "500,55"),
        ("E4009222", "1"),
        ("E4009220", "Beispielverein Wien"),
        ("E4009221", "100,00"),
        ("E4009222", "2"),
        ("E4003403", "601"),
        ("E4004001", "1500000"),
        ("E4014801", "20000"),
        ("E4015001", "300"),
    ]
    for snippet in ("<Unterfallart>20<", "<Zeitraum>2025<", "<StNr>9198011310010<"):
        assert snippet in xml
    assert gewst_datenart_version(YEAR) == "GewSt_2025"


def test_minimal_loss_record_and_production(db) -> None:
    item = _save(db, _seed(db), net_income="-50000.50", licence_fees="100")
    xml = _build(item, test=False)
    assert "Testmerker" not in xml
    fields = dict(_fields(xml))
    assert fields["E4001703"] == "-21001"
    # Der Vordruck verlangt beide Zeilen zusammen.
    assert (fields["E4003703"], fields["E4004103"]) == ("100", "0")
    assert not {"E4003202", "E4003403", "E4014801"} & set(fields)


def test_donations_until_2024_are_one_sum(db) -> None:
    fields = _fields(_build(_save(db, _seed(db), 2024, **FULL)), 2024)
    assert ("E4003403", "601") in fields
    assert not any(code.startswith("E40092") for code, _ in fields)


def test_year_without_check_module_is_refused(db) -> None:
    item = _save(db, _seed(db), GEWST_MAX_YEAR + 1)
    with pytest.raises(ElsterXmlError, match="kein ERiC-Prüfmodul"):
        _build(item)


@pytest.mark.parametrize(
    ("field", "message"), [("tax_number", "Steuernummer"), ("city", "Straße")]
)
def test_record_names_missing_master_data(db, field: str, message: str) -> None:
    item = _save(db, _seed(db))
    setattr(item.company, field, None)
    with pytest.raises(ElsterXmlError, match=message):
        _build(item)


# --- Prüfen und Senden --------------------------------------------------------------


def _submit(db, app, item: IncomeTaxReturn, environment="production", transport="eric"):
    return submit_trade_tax_return(
        session=db,
        income_tax_return_id=item.id,
        environment=environment,
        transport=transport,
        changed_by="anna",
        config=app.config,
    )


def _user(db, username="anna", role="Buchhalter", confirmed=True) -> User:
    user = User(
        username=username, password_hash=hash_password("admin123"), role=role, tenant_id=None
    )
    db.add(user)
    db.flush()
    if confirmed:
        acknowledge_notices(session=db, user_id=user.id, version=NOTICE_VERSION, confirmed=True)
    db.commit()
    return user


def _login(app, username="anna"):
    client = app.test_client()
    client.post("/auth/login", data={"username": username, "password": "admin123"})
    return client


def _setup(app, db, tmp_path: Path, *, environment="production", role="Buchhalter", **kw):
    app.config.update({**_make_eric_config(tmp_path, **kw), "ELSTER_ENVIRONMENT": environment})
    company = _seed(db)
    _user(db, role=role)
    return _login(app), _save(db, company)


def _url(item: IncomeTaxReturn) -> str:
    return f"/ertragsteuern/gewerbesteuererklaerung/{item.id}/elster-senden"


def _text(response) -> str:
    assert response.status_code == 200
    return re.sub(r"\s+", " ", response.get_data(as_text=True))


def _send(client, item: IncomeTaxReturn, environment: str, **extra) -> str:
    data = {"environment": environment, "confirmed": "1", **extra}
    return _text(client.post(_url(item), data=data, follow_redirects=True))


def _state(db, item: IncomeTaxReturn):
    db.expire_all()
    items = list_elster_submissions(
        session=db, company_id=item.company_id, income_tax_return_id=item.id
    )
    return item.status, sorted((i.environment, i.status) for i in items)


def test_page_tests_first_and_files_once(app, db, tmp_path: Path) -> None:
    client, item = _setup(app, db, tmp_path)
    page = _text(client.get(_url(item)))
    assert "Verbindlich an das Finanzamt senden</button>" in page
    assert "99.000 €" in page
    assert "Probeberechnung" in page

    assert "nicht als abgegeben" in _send(client, item, "test")
    assert _state(db, item) == ("erstellt", [("test", "transmitted")])
    submission = db.scalars(select(ElsterSubmission)).one()
    assert "<Testmerker>700000004</Testmerker>" in submission.payload_xml
    assert (submission.procedure, submission.period_label) == ("gewst", str(YEAR))

    assert "beim Finanzamt eingegangen" in _send(client, item, "production")
    expected = ("uebermittelt", [("production", "transmitted"), ("test", "transmitted")])
    assert _state(db, item) == expected
    assert ALREADY_FILED in _send(client, item, "production")
    assert _state(db, item) == expected
    with pytest.raises(IncomeTaxConflict, match="schon abgegeben"):
        _save(db, item.company, interest="10")
    overview = _text(client.get(f"/ertragsteuern?company_id={item.company_id}"))
    assert "abgegeben" in overview and "Protokoll ansehen" in overview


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
    assert _login(app, "neu").get(_url(item)).location.startswith("/ustva/elster-hinweise")


def test_other_tenant_has_no_access(app, db, tmp_path: Path) -> None:
    client, item = _setup(app, db, tmp_path)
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


def test_calendar_year_must_be_over(app, db, tmp_path: Path, monkeypatch) -> None:
    _, item = _setup(app, db, tmp_path)

    class Today(date):
        @classmethod
        def today(cls):
            return cls(YEAR, 12, 31)

    monkeypatch.setattr("app.services.elster.date", Today)
    with pytest.raises(ElsterError, match="noch nicht zu Ende"):
        _submit(db, app, item)
    assert item.status == "erstellt"


def test_only_current_values_are_filed(app, db, tmp_path: Path) -> None:
    _, item = _setup(app, db, tmp_path)
    newer = _save(db, item.company, interest="10")
    with pytest.raises(ElsterError, match="neuere Fassung"):
        _submit(db, app, item)
    _book_revenue(db, item.company, "500.00")
    with pytest.raises(ElsterError, match="seit dem Festhalten geändert"):
        _submit(db, app, newer)
    assert _submit(db, app, _save(db, item.company, interest="10")).status == "transmitted"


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


# --- Formular -------------------------------------------------------------------

FORM = "/ertragsteuern/gewerbesteuererklaerung"


def test_form_calculates_keeps_inputs_and_saves(app, db, tmp_path: Path) -> None:
    app.config.update(_make_eric_config(tmp_path))
    company = _seed(db)
    _book_revenue(db, company, "70000.55")
    _user(db)
    client = _login(app)
    page = _text(client.get(f"{FORM}?company_id={company.id}&year={YEAR}"))
    assert 'value="70.000,55"' in page
    form = {
        "company_id": company.id,
        "year": YEAR,
        **{key: value for key, value in BASE.items() if key != "special_cases"},
        "net_income": "70.000,55",
        "income_tax_expense": "15.000,10",
        "trade_tax_expense": "",
        "donation_recipient": ["Verein A", "", "Verein B"],
        "donation_amount": ["100,00", "", "50"],
        "donation_abroad": "2",
        "action": "preview",
    }
    wrong = _text(client.post(FORM, data=form))
    assert "Gewerbesteuer im Aufwand: Bitte einen Betrag angeben" in wrong
    assert 'value="15.000,10"' in wrong and 'value="Verein B"' in wrong

    # Tausenderpunkt ohne Nachkommastellen: nicht 14 Euro
    form["trade_tax_expense"] = "14.000"
    assert "Probeberechnung" in _text(client.post(FORM, data=form))
    assert db.scalars(select(IncomeTaxReturn)).all() == []
    special = _text(client.post(FORM, data={**form, "special_case": "tax_group"}))
    assert "Nicht abgebildet: Organschaft" in special
    assert "Bitte bestätigen Sie" in _text(client.post(FORM, data={**form, "action": "save"}))

    saved = client.post(
        FORM, data={**form, "action": "save", "confirmed": "1"}, follow_redirects=True
    )
    assert "festgehalten (Fassung 1)" in _text(saved)
    item = db.scalars(select(IncomeTaxReturn)).one()
    inputs = item.calculation["declaration"]["inputs"]
    assert (inputs["net_income"], inputs["trade_tax_expense"]) == ("70000.55", "14000.00")
    donations = inputs["donations"]
    assert [(d["recipient"], d["amount"], d["abroad"]) for d in donations] == [
        ("Verein A", "100.00", False),
        ("Verein B", "50.00", True),
    ]
    assert "Prüfen und senden</a>" in _text(
        client.get(f"/ertragsteuern?company_id={company.id}")
    )


# --- REST, Prüferexport -------------------------------------------------------------


def test_rest_prepares_saves_checks_and_sends(app, db, tmp_path: Path) -> None:
    app.config.update({**_make_eric_config(tmp_path), "ELSTER_ENVIRONMENT": "production"})
    company = _seed(db)
    token = generate_api_token()
    _user(db).api_token_hash = hash_api_token(token)
    db.commit()
    client = app.test_client()
    client.environ_base["HTTP_AUTHORIZATION"] = f"Bearer {token}"
    base = "/api/v1/income-tax-returns"
    declaration = f"{base}/trade-tax-declaration"
    scope = {"company_id": company.id, "year": YEAR}

    proposal = client.get(declaration, query_string=scope)
    assert proposal.get_json()["assessment_year"] == YEAR
    assert client.get(declaration, query_string={"company_id": company.id}).status_code == 400
    assert client.get(declaration, query_string={**scope, "company_id": 99}).status_code == 404
    preview = client.post(f"{declaration}/preview", json={**scope, "inputs": BASE})
    assert preview.status_code == 200
    assert client.post(f"{declaration}/preview", json=scope).status_code == 422
    body = {**scope, "inputs": BASE}
    assert client.post(declaration, json={**body, "confirmed": "ja"}).status_code == 422
    created = client.post(declaration, json={**body, "confirmed": True})
    assert created.status_code == 201
    item = created.get_json()
    assert (item["version"], item["elster_ready"]) == (1, True)
    assert client.post(declaration, json={**body, "confirmed": True}).status_code == 409

    send = {"income_tax_return_id": item["id"], "environment": "production", "transport": "eric"}
    checked = client.post("/api/v1/elster/gewst/preflight", json=send)
    assert checked.status_code == 200, checked.get_json()
    refused = client.post("/api/v1/elster/gewst/submit", json=send)
    assert refused.status_code == 422 and "confirmed=true" in refused.get_json()["error"]
    send["confirmed"] = True
    sent = client.post("/api/v1/elster/gewst/submit", json=send)
    assert sent.status_code == 201
    assert sent.get_json()["income_tax_return_id"] == item["id"]
    assert client.post("/api/v1/elster/gewst/submit", json=send).status_code == 422
    estimate = client.post(base, json={**scope, "tax_type": "corporate_income"}).get_json()
    assert estimate["elster_ready"] is False
    for path in ("preflight", "submit"):
        response = client.post(
            f"/api/v1/elster/gewst/{path}", json={"income_tax_return_id": estimate["id"]}
        )
        assert response.status_code == 422
    listed = client.get(
        "/api/v1/elster/submissions",
        query_string={"company_id": company.id, "income_tax_return_id": item["id"]},
    ).get_json()
    assert [entry["status"] for entry in listed["submissions"]] == ["transmitted"]


def test_mock_test_is_no_filing_and_audit_export_contains_it(app, db) -> None:
    item = _save(db, _seed(db))
    submission = _submit(db, app, item, "test", "mock")
    assert submission.transfer_ticket.startswith("MOCK-GEWST")
    assert item.status == "erstellt"
    content = build_audit_export_package(
        session=db,
        company_id=item.company_id,
        generated_at=datetime(2026, 12, 1, tzinfo=timezone.utc),
        commit_sha="test-commit",
    ).payload
    with ZipFile(BytesIO(content)) as archive:
        texts = {name: archive.read(name).decode("utf-8", "replace") for name in archive.namelist()}
    assert any(submission.transfer_ticket in text for text in texts.values())
    returns = next(text for name, text in texts.items() if "income_tax_returns" in name)
    assert "Softwareentwicklung" in returns


# --- Echte ERiC-Prüfung (nur lokal, ohne Senden) --------------------------------

ERIC_LIBRARY = os.environ.get("OBH_TEST_ERIC_LIBRARY")


@pytest.mark.skipif(not ERIC_LIBRARY, reason="OBH_TEST_ERIC_LIBRARY zeigt nicht auf ERiC")
@pytest.mark.parametrize("year", [2022, 2023, 2024, 2025])
@pytest.mark.parametrize(
    "changes",
    [
        {},
        FULL,
        {"net_income": "-50000.50", "loss_carryforward": "1000"},
        {"net_income": "0", "income_tax_expense": "0", "trade_tax_expense": "0"},
        {"legal_form": "ug", "municipality_postal_code": "01067", "licence_fees": "100"},
        {"legal_form": "ag", "donation_carryforward": "300"},
        {"legal_form": "se", "donation_carryforward": "300", "revenue_and_wages": "100000"},
    ],
)
def test_record_passes_real_eric_validation(db, tmp_path: Path, year: int, changes: dict) -> None:
    from app.services.eric import EricClient

    if year == 2025:
        changes = {**changes, "property_tax": "1234.10"}
    xml = _build(_save(db, _seed(db), year, **changes))
    version = gewst_datenart_version(year)
    with EricClient(ERIC_LIBRARY, tmp_path) as client:
        result = client.process(xml, version, send=False, hints=True)
        assert result.ok, (result.message, result.findings)
        assert not result.hints
        # Gegenprobe: Ohne Angabe zur Gemeinde ist die Erklärung unvollständig.
        wrong = re.sub(r"<(\w+:)?E4001506>.*?</(\w+:)?E4001506>", "", xml)
        assert wrong != xml
        assert not client.process(wrong, version, send=False).ok
