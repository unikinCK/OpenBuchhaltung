"""USt-Jahreserklärung: Umrechnung der Kennziffern, Datensatz und Weg über ERiC (ADR-011)."""

from __future__ import annotations

import os
from datetime import date
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace
from xml.etree import ElementTree as ET

import pytest

import app.services.elster as elster_service
from app.services.elster import (
    ElsterError,
    advance_payments_proposal,
    list_elster_submissions,
    preflight_vat_return,
    retry_elster_submission,
    submit_vat_return,
)
from app.services.elster_annual_xml import (
    AnnualInputs,
    annual_figures,
    annual_taxation_method,
    build_annual_elster_xml,
    tax_free_rule,
)
from app.services.elster_xml import ElsterXmlError, ElsterXmlOptions
from app.services.vat_returns import save_vat_return
from domain.models import VatReturn
from tests.test_elster_send_page import _send, _setup, _state, _text
from tests.test_elster_xml import _company as _base_company

NS = "{http://finkonsens.de/elster/elstererklaerung/ust/e50/v2026}"
RULE = {"tax_free_rule": "§ 4 Nr. 12"}
ZERO_ROWS = [("81", "0"), ("86", "0"), ("48", "0"), ("USt", "0"), ("66", "0"), ("83", "0")]
FULL_ROWS = [
    ("81", "10000"),
    ("86", "500"),
    ("35", "100", "Umsätze zu anderen Steuersätzen (16 %, Bemessungsgrundlage)"),
    ("87", "50"),
    ("41", "2000"),
    ("43", "700"),
    ("48", "0"),
    ("21", "30"),
    ("45", "40"),
    ("60", "60"),
    ("89", "1000"),
    ("93", "100"),
    ("46", "300"),
    ("47", "57"),
    ("84", "200"),
    ("85", "38"),
    ("USt", "2243.10"),
    ("66", "800.21"),
    ("61", "197"),
    ("67", "95"),
    ("83", "1150.89"),
]


def _company(**overrides):
    values = {
        "is_small_business": False,
        "vat_cash_basis_from": None,
        "vat_cash_basis_until": None,
        **overrides,
    }
    return _base_company(**values)


def _return(rows, year="2026"):
    return SimpleNamespace(
        id=7,
        period_label=year,
        kennzahlen=[
            {"kennziffer": row[0], "amount": row[1], "label": row[2] if len(row) > 2 else ""}
            for row in rows
        ],
    )


def _inputs(advance="0", exports=None, rule=None):
    return AnnualInputs.parse(
        {"advance_payments": advance, "export_sales": exports, "tax_free_rule": rule}
    )


def _build(rows, inputs, *, year="2026", **company):
    return build_annual_elster_xml(
        vat_return=_return(rows, year),
        company=_company(**company),
        options=ElsterXmlOptions(hersteller_id="12345"),
        inputs=inputs,
    )


def test_figures_add_up_to_the_cent() -> None:
    figures = annual_figures(_return(FULL_ROWS), _inputs("1000.50", "300"))
    fields = figures.fields
    assert fields["E3003304"] == Decimal("1900.00")
    assert fields["E3005002"] == Decimal("16.00")
    assert fields["E3006001"] == fields["E3009201"] == Decimal("1951.00")
    assert fields["E3101501"] == Decimal("197.00")
    assert fields["E3102601"] == Decimal("95.00")
    assert fields["E3009801"] == Decimal("2243.00")
    assert fields["E3011101"] == Decimal("1150.79")
    assert fields["E3011401"] == Decimal("150.29")
    assert (fields["E3103801"], fields["E3103902"], fields["E3104201"]) == (300, 400, 400)
    assert figures.tax_deviation == Decimal("-0.10")
    # Bis 2024 enthält die Summe auch die Ausfuhrlieferungen.
    older = annual_figures(_return(FULL_ROWS, "2024"), _inputs("0", "300"))
    assert older.fields["E3104201"] == 700


def test_xml_uses_comma_amounts_and_no_prefixes() -> None:
    xml = _build(FULL_ROWS, _inputs("1000.50", "700"))
    assert "xmlns:" not in xml
    root = ET.fromstring(xml)
    form = root.find(f".//{NS}USt2A")
    assert form.findtext(f".//{NS}E3003303") == "10000"
    assert form.findtext(f".//{NS}E3011301") == "1000,50"
    assert form.findtext(f".//{NS}E3002203") == "1"
    assert form.find(f".//{NS}E3103902") is None
    header = root.find(f".//{NS}Vorsatz")
    assert header.findtext(f"{NS}Zeitraum") == "2026"
    assert header.findtext(f"{NS}StNr") == "1096081508187"
    assert "<Testmerker>" in xml


def test_year_without_tax_has_no_subtotals() -> None:
    fields = annual_figures(_return(ZERO_ROWS), _inputs()).fields
    assert set(fields) == {"E3011101", "E3011301", "E3011401"}


@pytest.mark.parametrize(
    ("rows", "inputs", "message"),
    [
        (ZERO_ROWS, AnnualInputs(), "Vorauszahlungssoll fehlt"),
        ([("48", "10")], _inputs(), "Befreiungsvorschrift"),
        ([("42", "10")], _inputs(), "Dreiecksgeschäfte"),
        ([("43", "10")], _inputs(), "Ausfuhrlieferungen"),
        ([("43", "10")], _inputs(exports="11"), "nicht über Kennziffer 43"),
        ([("35", "10")], _inputs(), "fehlt der Satz"),
        ([("99", "10")], _inputs(), "Kennziffer 99"),
        ([("81", "100"), ("USt", "50")], _inputs(), "passt nicht zu den"),
    ],
)
def test_unclear_returns_are_rejected(rows, inputs, message) -> None:
    with pytest.raises(ElsterXmlError, match=message):
        annual_figures(_return(rows), inputs)


def test_company_and_year_limits() -> None:
    with pytest.raises(ElsterXmlError, match="2022 wird über ERiC nicht"):
        _build(ZERO_ROWS, _inputs(), year="2022")
    with pytest.raises(ElsterXmlError, match="Kleinunternehmer"):
        _build(ZERO_ROWS, _inputs(), is_small_business=True)
    with pytest.raises(ElsterXmlError, match="Straße, Postleitzahl"):
        _build(ZERO_ROWS, _inputs(), street=None)
    for value in ("abc", "1.234", "NaN", True):
        with pytest.raises(ElsterXmlError, match="Vorauszahlungssoll"):
            AnnualInputs.parse({"advance_payments": value})


def test_taxation_method() -> None:
    def method(start, until=None):
        return annual_taxation_method(
            _company(vat_cash_basis_from=start, vat_cash_basis_until=until), 2026
        )

    assert method(None) == method(date(2027, 1, 1)) == "1"
    assert method(date(2020, 1, 1), date(2025, 12, 31)) == "1"
    assert method(date(2026, 1, 1)) == method(date(2020, 1, 1), date(2026, 12, 31)) == "2"
    with pytest.raises(ElsterXmlError, match="gewechselt"):
        method(date(2026, 7, 1))


def _hold(db, company_id: int, label: str) -> None:
    save_vat_return(session=db, company_id=company_id, period_label=label, changed_by="pytest")


def test_proposal_counts_each_month_once(tmp_path: Path) -> None:
    app, _client, vat_return_id = _setup(tmp_path, period="2026")
    with app.extensions["db_session_factory"]() as db:
        annual = db.get(VatReturn, vat_return_id)
        assert advance_payments_proposal(db, annual) == {
            "amount": "0.00",
            "periods": [],
            "complete": True,
        }
        for label in ("2026-05", "2026-Q2", "2026-01"):
            _hold(db, annual.company_id, label)
        proposal = advance_payments_proposal(db, annual)
        assert proposal["periods"] == ["2026-01", "2026-Q2"]
        assert proposal["complete"] is False


@pytest.mark.parametrize(
    ("rule", "text", "field"),
    [
        ("§ 4 Nr. 12", "§ 4 Nr. 12 UStG", "E3104401"),
        ("§ 4 Nr. 30", None, None),
        ("Nr. 21 Buchst. a", "§ 4 Nr. 21 Buchst. a UStG", "E3104502"),
        ("8I", "§ 4 Nr. 8 Buchst. i UStG", "E3104502"),
        ("§4 Nr.8a UStG", "§ 4 Nr. 8 Buchst. a UStG", "E3104902"),
        ("8", None, None),
        ("§ 4 Nr. 1a", None, None),
    ],
)
def test_tax_free_rule_decides_the_line(rule, text, field) -> None:
    if text is None:
        with pytest.raises(ElsterXmlError, match="Befreiungsvorschrift"):
            tax_free_rule(rule)
        return
    assert (tax_free_rule(rule).text, tax_free_rule(rule).amount_field) == (text, field)
    # Der normalisierte Text bleibt lesbar (Protokoll, erneuter Versuch).
    assert tax_free_rule(text).text == text
    fields = annual_figures(_return([("48", "10")]), _inputs(rule=rule)).fields
    assert fields[field] == 10


def test_page_asks_for_advance_payments_before_sending(tmp_path: Path) -> None:
    app, client, vat_return_id = _setup(tmp_path, period="2026")
    url = f"/ustva/{vat_return_id}/elster-senden"
    assert url in _text(client.get("/ustva"))

    assert "Kennziffer 48: Bitte die Befreiungsvorschrift" in _text(client.get(url))
    page = _text(client.get(url, query_string=RULE))
    assert "fehlerfrei" in page
    assert "Diese Werte erhält ELSTER" in page
    assert "Bitte bestätigen Sie zuerst oben das Vorauszahlungssoll" in page
    assert 'name="confirmed"' not in page

    page = _text(client.get(url, query_string={**RULE, "advance_payments": "1.234,50"}))
    assert 'name="confirmed"' in page
    assert '<input type="hidden" name="advance_payments" value="1.234,50" />' in page

    assert "Vorauszahlungssoll fehlt" in _send(client, vat_return_id, "test", **RULE)
    sent = _send(client, vat_return_id, "test", advance_payments="1.234,50", **RULE)
    assert "Transferticket: ERIC-" in sent
    status, attempts = _state(app, vat_return_id)
    assert status == "erstellt"
    assert sorted(attempts) == [("test", "eric", "failed"), ("test", "eric", "transmitted")]
    with app.extensions["db_session_factory"]() as db:
        company_id = db.get(VatReturn, vat_return_id).company_id
        accepted = next(
            item
            for item in list_elster_submissions(session=db, company_id=company_id)
            if item.status == "transmitted"
        )
        assert accepted.procedure == "ust_jahreserklaerung"
        assert accepted.annual_inputs == {
            "advance_payments": "1234.50",
            "tax_free_rule": "§ 4 Nr. 12 UStG",
        }
        assert "<E3011301>1234,50</E3011301>" in accepted.payload_xml

    assert "Vorauszahlungssoll: Bitte einen Betrag" in _text(
        client.get(url, query_string={"advance_payments": "viel"})
    )


def _submit(db, app, vat_return_id: int, environment: str, **inputs):
    return submit_vat_return(
        session=db,
        vat_return_id=vat_return_id,
        environment=environment,
        transport="eric",
        changed_by="anna",
        config=app.config,
        annual_inputs={**RULE, **inputs},
    )


class _Day(date):
    current = date(2027, 3, 1)

    @classmethod
    def today(cls):
        return cls.current


def test_running_year_can_be_tested_but_not_filed(tmp_path: Path, monkeypatch) -> None:
    app, client, vat_return_id = _setup(tmp_path, environment="production", period="2026")
    monkeypatch.setattr(elster_service, "date", _Day)
    monkeypatch.setattr(_Day, "current", date(2026, 12, 31))
    url = f"/ustva/{vat_return_id}/elster-senden"
    assert "Als Test senden</button>" not in _text(client.get(url, query_string=RULE))

    inputs = {**RULE, "advance_payments": "1.234,50"}
    page = _text(client.get(url, query_string=inputs))
    assert "Als Test senden</button>" in page
    assert "Verbindlich an das Finanzamt senden</button>" not in page
    assert "gilt sie nicht als abgegeben" in _send(client, vat_return_id, "test", **inputs)
    assert _state(app, vat_return_id) == ("erstellt", [("test", "eric", "transmitted")])


def test_filing_waits_for_the_end_of_the_year(tmp_path: Path, monkeypatch) -> None:
    app, _client, vat_return_id = _setup(tmp_path, environment="production", period="2026")
    monkeypatch.setattr(elster_service, "date", _Day)
    with app.extensions["db_session_factory"]() as db:
        monkeypatch.setattr(_Day, "current", date(2026, 12, 31))
        with pytest.raises(ElsterError, match="noch nicht zu Ende"):
            _submit(db, app, vat_return_id, "production", advance_payments="0")
        checked = preflight_vat_return(
            session=db,
            vat_return_id=vat_return_id,
            environment="production",
            transport="eric",
            requested_by="anna",
            config=app.config,
            annual_inputs=RULE,
        )
        assert any("noch nicht zu Ende" in error for error in checked["errors"])
        db.rollback()
        monkeypatch.setattr(_Day, "current", date(2027, 1, 1))
        filed = _submit(db, app, vat_return_id, "production", advance_payments="0")
        assert filed.status == "transmitted"
    assert _state(app, vat_return_id)[0] == "uebermittelt"


def test_retry_keeps_the_inputs(tmp_path: Path) -> None:
    app, _client, vat_return_id = _setup(tmp_path, period="2026")
    with app.extensions["db_session_factory"]() as db:
        company = db.get(VatReturn, vat_return_id).company
        street, company.street = company.street, None
        db.commit()
        with pytest.raises(ElsterError, match="Straße"):
            _submit(db, app, vat_return_id, "test", advance_payments="12.30")
        company.street = street
        db.commit()
        failed = list_elster_submissions(session=db, company_id=company.id)[0]
        retried = retry_elster_submission(
            session=db, submission_id=failed.id, changed_by="anna", config=app.config
        )
        assert retried.status == "transmitted"
        assert retried.annual_inputs["advance_payments"] == "12.30"


ERIC_LIBRARY = os.environ.get("OBH_TEST_ERIC_LIBRARY")


@pytest.mark.skipif(not ERIC_LIBRARY, reason="OBH_TEST_ERIC_LIBRARY zeigt nicht auf ERiC")
@pytest.mark.parametrize("year", ["2023", "2024", "2025", "2026"])
def test_generated_annual_return_passes_real_eric_validation(tmp_path: Path, year: str) -> None:
    from app.services.eric import EricClient

    negative = [("81", "-100"), ("86", "200"), ("USt", "-5"), ("66", "10"), ("83", "-15")]
    cases = [
        _build(FULL_ROWS, _inputs("1000.50", exports), year=year) for exports in ("0", "300", "700")
    ] + [_build(rows, _inputs("0"), year=year) for rows in (ZERO_ROWS, negative)]
    cases += [
        _build([*ZERO_ROWS, ("48", "900")], _inputs("0", rule=rule), year=year)
        for rule in ("12", "21a", "8a")
    ]
    with EricClient(ERIC_LIBRARY, tmp_path) as client:
        for xml in cases:
            result = client.process(xml, f"USt_{year}", send=False)
            assert result.ok, (result.message, result.findings)
