"""Körperschaftsteuererklärung: Angaben, Rechnung, Datensatz, Prüfen und Senden (ADR-011)."""

from __future__ import annotations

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

from app.auth import generate_api_token, hash_api_token
from app.services.audit_export import build_audit_export_package
from app.services.corporate_tax import (
    CORPORATE_TAX_MAX_YEAR,
    SPECIAL_CASES,
    CorporateTaxInputs,
    calculate_corporate_tax,
    compute_corporate_tax_declaration,
    corporate_tax_declaration_proposal,
    save_corporate_tax_declaration,
)
from app.services.elster import (
    ALREADY_FILED,
    ElsterError,
    list_elster_submissions,
    preflight_corporate_tax_return,
    retry_elster_submission,
    submit_corporate_tax_return,
    submit_trade_tax_return,
)
from app.services.elster_kst_xml import (
    KST_MAX_YEAR,
    KST_NS_TEMPLATE,
    build_kst_elster_xml,
    kst_datenart_version,
)
from app.services.elster_xml import ELSTER_NS, ElsterXmlError, ElsterXmlOptions
from app.services.income_taxes import (
    IncomeTaxConflict,
    IncomeTaxError,
    IncomeTaxPeriod,
    save_income_tax_return,
)
from domain.models import AuditLog, Company, ElsterSubmission, IncomeTaxReturn, Tenant, User
from tests.test_elster_gewst import BASE as TRADE_TAX_BASE
from tests.test_elster_gewst import _book_revenue, _login, _seed, _text, _user
from tests.test_elster_gewst import _save as _save_trade_tax
from tests.test_vat_returns import _create_test_app, _make_eric_config

YEAR = 2025


def _tax_id(first_ten: str) -> str:
    """Ergänzt die Prüfziffer (ISO 7064, Mod 11,10) zu einer erfundenen Nummer."""
    product = 10
    for digit in first_ten:
        total = (int(digit) + product) % 10 or 10
        product = total * 2 % 11
    return first_ten + str((11 - product) % 10)


PERSON: dict[str, object] = {
    "name": "Erika Beispiel",
    "street": "Beispielweg 1",
    "postal_city": "12345 Musterstadt",
    "tax_id": _tax_id("4703892816"),
    "share_amount": "15000",
    "share_percent": "60",
    "held_from": "2020-01-01",
}
HOLDING: dict[str, object] = {
    "name": "Beispiel Holding GmbH",
    "street": "Beispielweg 2",
    "postal_city": "12345 Musterstadt",
    "tax_number": "9198011310010",
    "share_amount": "10000",
    "share_percent": "40",
    "held_from": "2020-01-01",
}
BASE: dict[str, object] = {
    "legal_form": "gmbh",
    "management_place": "Musterstadt",
    "registered_office": "Musterstadt",
    "net_income": "70000.55",
    "corporate_tax_expense": "14000.10",
    "solidarity_surcharge_expense": "770",
    "trade_tax_expense": "14000",
    "contribution_account": "0",
    "shareholders": [PERSON, HOLDING],
    "shareholder_contracts": [],
    "special_cases": [],
}
DONATIONS = [
    {"recipient": "Beispielverein e. V.", "amount": "500.55"},
    {"recipient": "Beispielverein Wien", "amount": "100.99", "abroad": True},
]
NO_TAXES = {
    "corporate_tax_expense": "0",
    "solidarity_surcharge_expense": "0",
    "trade_tax_expense": "0",
}


def _full(year: int) -> dict[str, object]:
    return {
        "corporate_tax_expense": "-300.50",
        "capital_yields_tax_expense": "125.40",
        "capital_yields_tax_withheld": "125.40",
        "solidarity_surcharge_withheld": "6.89",
        "tax_ancillary_expense": "33.50",
        "other_non_deductible": "1200.30",
        "investment_deduction": "20000",
        "investment_deduction_reversals": {str(year - 1): "5000", str(year - 3): "100"},
        "tax_free_income": [
            {
                "legal_basis": "§ 13 InvZulG",
                "description": "Zulage",
                "income": "1000.50",
                "expenses": "10.20",
            }
        ],
        "donations": DONATIONS,
        "donation_carryforward": "300",
        "revenue_and_wages": "1500000",
        "loss_carryforward": "20000",
        "shareholder_contracts": [
            {
                "kind": "Darlehen",
                "agreed_on": f"{year}-03-01",
                "partner": "Erika Beispiel",
                "amount": "1200",
            }
        ],
    }


def _distribution(year: int = YEAR, amount: str = "20000", certified: str = "0", month: int = 5):
    return {
        "resolved_on": f"{year}-{month:02}-01",
        "paid_on": f"{year}-{month:02}-02",
        "amount": amount,
        "certified_contribution": certified,
    }


def _values(year: int = YEAR, **changes) -> dict[str, object]:
    corona = {"corona_aid": "0"} if year == 2022 else {}
    return {**BASE, **corona, **changes}


def _parse(year: int = YEAR, **changes) -> CorporateTaxInputs:
    period = IncomeTaxPeriod(None, str(year), date(year, 1, 1), date(year, 12, 31))
    return CorporateTaxInputs.parse(_values(year, **changes), period=period)


def _calculate(year: int = YEAR, **changes):
    return calculate_corporate_tax(_parse(year, **changes), year)


def _save(db, company: Company, year: int = YEAR, **changes) -> IncomeTaxReturn:
    return save_corporate_tax_declaration(
        session=db,
        company_id=company.id,
        year=year,
        values=_values(year, **changes),
        confirmed=True,
        changed_by="pytest",
    )


def _compute(db, company: Company, year: int = YEAR, **changes) -> dict:
    return compute_corporate_tax_declaration(
        session=db, company_id=company.id, year=year, values=_values(year, **changes)
    )


@pytest.fixture()
def app(tmp_path: Path):
    return _create_test_app(tmp_path)


@pytest.fixture()
def db(app):
    with app.extensions["db_session_factory"]() as session:
        yield session


# --- Rechnung -------------------------------------------------------------------


def test_profit_adds_taxes_and_rounds_per_line() -> None:
    result = _calculate(**_full(YEAR))
    # 70000 − 301 + 770 + 125 + 14000 + 33 + 1200 + 601 Spenden + 5100 − 20000 − 991
    assert result.expenses["corporate_tax_expense"] == -301
    assert result.tax_free_income == 991
    assert result.profit == 70537
    assert (result.donations, result.donations_deducted) == (602, 902)
    assert result.income_before_loss == 69635
    assert (result.loss_used, result.taxable_income) == (20000, 49635)
    assert result.corporate_tax == 7445
    assert result.solidarity_surcharge == Decimal("409.47")


def test_payable_credits_bank_interest_tax(db) -> None:
    result = _compute(
        db,
        _seed(db),
        capital_yields_tax_withheld="125.40",
        solidarity_surcharge_withheld="6.89",
        prepayments="1000",
    )
    rows = {row["code"]: row["amount"] for row in result["calculation"]["rows"]}
    # 98.770 € Einkommen; die Kapitalertragsteuer wird aufgerundet (§ 36 Abs. 3 EStG).
    assert rows["corporate_tax"] == "14815.00"
    assert rows["solidarity_surcharge"] == "814.82"
    assert rows["capital_yields_tax_credit"] == "126.00"
    assert rows["payable"] == "14496.93"
    assert any("keine ist als Aufwand hinzugerechnet" in text for text in result["warnings"])


@pytest.mark.parametrize(
    ("year", "income", "carryforward", "used"),
    [
        (2023, "3000000", "5000000", "2200000"),
        (2024, "3000000", "5000000", "2400000"),
        (2025, "3000001", "5000000", "2400001"),
        (2025, "3000000", "1500000", "1500000"),
        (2025, "400000", "1500000", "400000"),
    ],
)
def test_loss_deduction_above_one_million_is_limited(
    year: int, income: str, carryforward: str, used: str
) -> None:
    result = _calculate(year, net_income=income, loss_carryforward=carryforward, **NO_TAXES)
    assert result.loss_used == Decimal(used)
    assert result.loss_carried_forward == Decimal(carryforward) - Decimal(used)


def test_loss_year_needs_the_carryback_decision() -> None:
    loss = {"net_income": "-50000.50", "loss_carryforward": "1000", **NO_TAXES}
    with pytest.raises(IncomeTaxError, match="0 ist der Verzicht"):
        _calculate(**loss)
    waived = _calculate(**loss, loss_carryback="0")
    assert (waived.taxable_income, waived.corporate_tax) == (-50001, 0)
    assert waived.loss_carried_forward == 51001
    assert _calculate(**loss, loss_carryback="20000").loss_carried_forward == 31001
    with pytest.raises(IncomeTaxError, match="höchstens 50.001,00"):
        _calculate(**loss, loss_carryback="50002")
    with pytest.raises(IncomeTaxError, match="kein Verlust"):
        _calculate(loss_carryback="1")


@pytest.mark.parametrize(("year", "limit"), [(2023, "2000000"), (2024, "1000000")])
def test_carryback_limit_depends_on_the_year(year: int, limit: str) -> None:
    loss = {"net_income": "-2000000", **NO_TAXES}
    assert _calculate(year, **loss, loss_carryback=limit).loss_carryback == Decimal(limit)
    if year == 2024:
        with pytest.raises(IncomeTaxError, match="höchstens 1.000.000,00"):
            _calculate(year, **loss, loss_carryback="1000001")


def test_donation_limit_and_carryforward() -> None:
    donation = [{"recipient": "Beispielverein e. V.", "amount": "90000"}]
    result = _calculate(net_income="10000", donations=donation, **NO_TAXES)
    assert (result.profit, result.donations_deducted) == (100000, 20000)
    assert result.donations_carried_forward == 70000


def test_distribution_uses_profit_before_contribution_account() -> None:
    known = {
        "equity_previous_year": "60000",
        "nominal_capital_previous_year": "25000",
        "contribution_account": "25000",
    }
    result = _calculate(distributions=[_distribution(certified="10000")], **known)
    assert (result.distributable_profit, result.contribution_used) == (10000, 10000)
    assert result.contribution_account_closing == 15000
    # Ohne Bescheinigung bleibt das Einlagekonto stehen (§ 27 Abs. 5 KStG).
    assert _calculate(distributions=[_distribution()], **known).contribution_used == 0
    with pytest.raises(IncomeTaxError, match="höher als der errechnete Betrag von 10.000,00"):
        _calculate(distributions=[_distribution(certified="10001")], **known)
    two = [_distribution(certified="1"), _distribution(month=6)]
    with pytest.raises(IncomeTaxError, match="Mehrere Ausschüttungen"):
        _calculate(distributions=two, **known)


def test_contributions_reduce_the_special_statement_first() -> None:
    entry = {"shareholder": PERSON["name"], "paid_on": f"{YEAR}-02-01", "amount": "5000"}
    result = _calculate(contributions=[entry], special_statement="3000")
    assert result.contribution_account_closing == 2000
    assert result.special_statement_closing == 0


# --- Angaben prüfen ---------------------------------------------------------------


def _founded(**changes) -> dict[str, object]:
    founder = {
        **PERSON,
        "share_percent": "100",
        "share_amount": "25000",
        "held_from": f"{YEAR}-01-01",
        "changed": True,
    }
    return {
        "newly_founded": True,
        "contribution_account": "",
        "shareholders": [founder],
        **changes,
    }


@pytest.mark.parametrize(
    ("changes", "message"),
    [
        ({"legal_form": "kg"}, "Rechtsform"),
        ({"special_cases": None}, "special_cases"),
        ({"special_cases": ["quatsch"]}, "Unbekannt"),
        ({"shareholder_contracts": None}, "shareholder_contracts"),
        ({"management_place": "x" * 25}, "höchstens 24 Zeichen"),
        ({"corporate_tax_expense": ""}, "Körperschaftsteuer im Aufwand"),
        ({"contribution_account": ""}, "Einlagekonto"),
        ({"contribution_account": "1", "special_statement": "1"}, "nicht beide"),
        ({"solidarity_surcharge_withheld": "5"}, "fehlt die Kapitalertragsteuer"),
        ({"investment_deduction": "200000.01"}, "höchstens 200.000,00"),
        ({"investment_deduction_reversals": {"2021": "5"}}, "2022, 2023, 2024"),
        ({"corona_aid": "5"}, "nur für 2022"),
        ({"shareholders": []}, "alle Anteilseigner"),
        ({"shareholders": [PERSON]}, "nicht 100 %"),
        ({"shareholders": [{**PERSON, "tax_id": ""}, HOLDING]}, "Steuernummer oder"),
        ({"shareholders": [{**PERSON, "tax_id": "123"}, HOLDING]}, "elf Ziffern"),
        ({"shareholders": [PERSON, {**HOLDING, "tax_number": "198/113"}]}, "13-stellig"),
        ({"shareholders": [{**PERSON, "share_percent": "60.12345"}, HOLDING]}, "in Prozent"),
        ({"shareholders": [{**PERSON, "held_from": "2025-03-01"}, HOLDING]}, "als geändert"),
        ({"shareholders": [{**PERSON, "held_from": "1.3.2025"}, HOLDING]}, "JJJJ-MM-TT"),
        (
            {"contributions": [{"shareholder": "X", "paid_on": "2025-02-01", "amount": "1"}]},
            "genauso schreiben",
        ),
        ({"distributions": [_distribution(2024)]}, "Eigenkapital"),
        (
            {
                "distributions": [_distribution(2024)],
                "equity_previous_year": "1",
                "nominal_capital_previous_year": "1",
            },
            "nicht im Wirtschaftsjahr",
        ),
        (_founded(loss_carryforward="5"), "Neu gegründet"),
        (
            _founded(
                distributions=[_distribution()],
                equity_previous_year="0",
                nominal_capital_previous_year="0",
            ),
            "Gründungsjahr",
        ),
    ],
)
def test_incomplete_inputs_are_refused(changes: dict, message: str) -> None:
    with pytest.raises(IncomeTaxError, match=message):
        _parse(**changes)


@pytest.mark.parametrize("case", sorted(SPECIAL_CASES))
def test_special_cases_are_refused_before_saving(db, case: str) -> None:
    with pytest.raises(IncomeTaxError, match="Nicht abgebildet.*Mein ELSTER"):
        _save(db, _seed(db), special_cases=[case])
    assert db.scalars(select(IncomeTaxReturn)).all() == []


@pytest.mark.parametrize("year", [2021, CORPORATE_TAX_MAX_YEAR + 1])
def test_other_years_are_refused(year: int) -> None:
    with pytest.raises(IncomeTaxError, match="gibt es hier für 2022 bis"):
        _parse(year)


def test_2022_asks_for_corona_aid() -> None:
    with pytest.raises(IncomeTaxError, match="Corona"):
        _parse(2022, corona_aid="")


# --- Vorschlag und Abgleich ----------------------------------------------------------


def test_proposal_uses_previous_year_and_trade_tax(db) -> None:
    company = _seed(db)
    left = {**HOLDING, "held_until": "2024-06-30", "changed": True}
    joined = {**HOLDING, "name": "Neu GmbH", "held_from": "2024-07-01", "changed": True}
    _save(
        db,
        company,
        2024,
        net_income="-50000",
        loss_carryback="0",
        contribution_account="700",
        shareholders=[PERSON, left, joined],
        **NO_TAXES,
    )
    _save_trade_tax(db, company, other_non_deductible="1200", donations=DONATIONS)
    proposal = corporate_tax_declaration_proposal(session=db, company_id=company.id, year=YEAR)
    inputs = proposal["inputs"]
    assert (inputs["loss_carryforward"], inputs["contribution_account"]) == ("50000.00", "700.00")
    assert [(s["name"], s["changed"]) for s in inputs["shareholders"]] == [
        (PERSON["name"], False),
        ("Neu GmbH", False),
    ]
    assert (inputs["net_income"], inputs["trade_tax_expense"]) == ("70000.55", "14000.00")
    assert inputs["other_non_deductible"] == "1200.00"
    # Körperschaftsteuer und Soli stehen in der Gewerbesteuererklärung nur zusammen.
    assert "corporate_tax_expense" not in inputs
    assert len(proposal["sources"]) == 2

    _save(db, company)
    again = corporate_tax_declaration_proposal(session=db, company_id=company.id, year=YEAR)
    assert again["sources"] == []
    assert again["inputs"]["corporate_tax_expense"] == "14000.10"


def test_deviations_from_trade_tax_are_shown(db) -> None:
    company = _seed(db)
    assert _compute(db, company)["trade_tax_deviations"] == []
    _save_trade_tax(db, company)
    # 14.000,10 € + 770 € gegen 15.000,10 €
    deviations = _compute(db, company)["trade_tax_deviations"]
    assert [text.split(":")[0] for text in deviations] == [
        "Körperschaftsteuer, Solidaritätszuschlag und Kapitalertragsteuer im Aufwand",
        "Steuerlicher Gewinn vor Spenden",
    ]
    assert _compute(db, company, solidarity_surcharge_expense="1000")["trade_tax_deviations"] == []


# --- Festhalten ---------------------------------------------------------------------


def test_versions_audit_and_estimate(db) -> None:
    company = _seed(db)
    first = _save(db, company)
    with pytest.raises(IncomeTaxConflict, match="genau diesen Angaben"):
        _save(db, company)
    second = _save(db, company, other_non_deductible="10")
    assert (first.version, second.version, second.status) == (1, 2, "erstellt")
    assert db.scalars(select(AuditLog).where(AuditLog.entity_type == "income_tax_return")).all()
    with pytest.raises(IncomeTaxError, match="bestätigen"):
        save_corporate_tax_declaration(
            session=db,
            company_id=company.id,
            year=YEAR,
            values=_values(),
            confirmed=False,
            changed_by="pytest",
        )


def test_estimate_and_other_tax_cannot_be_sent(db, app, tmp_path: Path) -> None:
    app.config.update(_make_eric_config(tmp_path))
    company = _seed(db)
    estimate = save_income_tax_return(
        session=db,
        company_id=company.id,
        year=YEAR,
        tax_type="corporate_income",
        declaration_type="declaration",
        changed_by="pytest",
    )
    result = preflight_corporate_tax_return(
        session=db,
        income_tax_return_id=estimate.id,
        environment="test",
        transport="eric",
        config=app.config,
    )
    assert any("nur eine Berechnung" in error for error in result["errors"])
    with pytest.raises(ElsterError, match="keine Körperschaftsteuererklärung"):
        _submit(db, app, _save_trade_tax(db, company), "test", "mock")
    with pytest.raises(ElsterError, match="keine Gewerbesteuererklärung"):
        submit_trade_tax_return(
            session=db,
            income_tax_return_id=_save(db, company).id,
            environment="test",
            transport="mock",
            changed_by="anna",
            config=app.config,
        )


# --- Datensatz ----------------------------------------------------------------------


def _build(item: IncomeTaxReturn, *, test: bool = True) -> str:
    return build_kst_elster_xml(
        income_tax_return=item,
        company=item.company,
        options=ElsterXmlOptions(hersteller_id="12345", product_version="1.0", test=test),
    )


def _fields(xml: str, form: str, year: int = YEAR) -> list[tuple[str, str]]:
    namespace = f"{{{KST_NS_TEMPLATE.format(year=year)}}}"
    root = next(ET.fromstring(xml).iter(f"{namespace}E30")).find(f"{namespace}{form}")
    if root is None:
        return []
    return [(e.tag.removeprefix(namespace), e.text) for e in root.iter() if len(e) == 0]


def test_record_has_the_official_structure(db) -> None:
    company = _seed(db)
    xml = _build(_save(db, company, **_full(YEAR)))
    root = ET.fromstring(xml)

    def text(tag: str) -> str:
        return next(root.iter(f"{{{ELSTER_NS}}}{tag}")).text

    assert (text("Verfahren"), text("DatenArt"), text("Vorgang")) == (
        "ElsterErklaerung",
        "KSt",
        "send-Auth",
    )
    assert text("Testmerker") == "700000004"
    assert kst_datenart_version(YEAR) == "KSt_30_2025"
    for snippet in ("<Unterfallart>30<", "<Zeitraum>2025<", "<StNr>9198011310010<"):
        assert snippet in xml
    main = _fields(xml, "KSt1")
    assert main[:8] == [
        ("E8000016", "X"),
        ("E8000101", company.name),
        ("E8000501", "Musterstadt"),
        ("E8000601", "Musterstadt"),
        ("E8001105", "350"),
        ("E8002606", "01.01.2025"),
        ("E8002607", "31.12.2025"),
        ("E8001007", "2"),
    ]
    assert main[-1] == ("E8122601", "2")
    assert _fields(xml, "GK") == [
        ("WJ", "WJ1"),
        ("E8002001", "70000"),
        ("E8002602", "20000"),
        ("E8002603", "100"),
        ("E8002605", "5000"),
        ("E8100301", "-301"),
        ("E8100501", "770"),
        ("E8100601", "125"),
        ("E8100702", "14000"),
        ("E8101101", "33"),
        ("E8101301", "1200"),
        ("E8101401", "601"),
        ("E8003604", "§ 13 InvZulG"),
        ("E8003605", "Zulage"),
        ("E8003606", "1000,50"),
        ("E8003607", "10,20"),
        ("E8003701", "991"),
        ("E8109901", "70537"),
    ]
    assert _fields(xml, "ZVE") == [
        ("E8004904", "70537"),
        ("E8005401", "70537"),
        ("E8005601", "902"),
        ("E8006901", "69635"),
        ("E8007001", "20000"),
        ("E8007501", "49635"),
        ("E8007504", "49635"),
        ("E8007502", "7445"),
    ]
    assert _fields(xml, "Z")[-5:] == [
        ("E8009701", "902"),
        ("E8006101", "902"),
        ("E8010101", "0"),
        ("E8009601", "100"),
        ("E8006001", "1500000"),
    ]
    assert _fields(xml, "WA") == [
        ("E8120401", "125,40"),
        ("E8120601", "6,89"),
        ("E8122801", "1"),
        ("E8123003", "Darlehen"),
        ("E8123004", "01.03.2025"),
        ("E8123005", "Erika Beispiel"),
        ("E8123006", "1200"),
    ]


def test_minimal_record_leaves_out_unused_forms(db) -> None:
    xml = _build(_save(db, _seed(db)), test=False)
    assert "Testmerker" not in xml
    assert _fields(xml, "Z") == _fields(xml, "Verluste") == []
    assert _fields(xml, "WA") == [("E8122801", "2")]
    assert [code for code, _ in _fields(xml, "KSt1F")] == [
        "WJ",
        "E8240103",
        "E8240201",
        "E8245601",
        "E8245602",
    ]


def test_loss_record(db) -> None:
    loss = {"net_income": "-50000.50", "loss_carryforward": "1000", "loss_carryback": "0"}
    xml = _build(_save(db, _seed(db), **loss, **NO_TAXES))
    assert _fields(xml, "Verluste") == [
        ("E8007801", "1000"),
        ("E8008001", "50001"),
        ("E8008102", "0"),
        ("E8009201", "51001"),
    ]
    assert dict(_fields(xml, "ZVE"))["E8007502"] == "0"


@pytest.mark.parametrize(("year", "itemised"), [(2023, False), (2024, True)])
def test_contributions_name_the_shareholder_from_2024(db, year: int, itemised: bool) -> None:
    entry = {"shareholder": PERSON["name"], "paid_on": f"{year}-02-01", "amount": "5000"}
    fields = dict(_fields(_build(_save(db, _seed(db), year, contributions=[entry])), "KSt1F", year))
    assert fields["E8241601"] == "5000"
    assert (fields.get("E8241510") == PERSON["name"]) is itemised


def test_year_without_check_module_is_refused(db) -> None:
    item = _save(db, _seed(db), KST_MAX_YEAR + 1)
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


# --- Prüfen und Senden ----------------------------------------------------------------


def _submit(db, app, item: IncomeTaxReturn, environment="production", transport="eric"):
    return submit_corporate_tax_return(
        session=db,
        income_tax_return_id=item.id,
        environment=environment,
        transport=transport,
        changed_by="anna",
        config=app.config,
    )


def _setup(app, db, tmp_path: Path, *, environment="production", role="Buchhalter", **kw):
    app.config.update({**_make_eric_config(tmp_path, **kw), "ELSTER_ENVIRONMENT": environment})
    company = _seed(db)
    _user(db, role=role)
    return _login(app), _save(db, company)


def _url(item: IncomeTaxReturn) -> str:
    return f"/ertragsteuern/koerperschaftsteuererklaerung/{item.id}/elster-senden"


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
    _save_trade_tax(db, item.company)
    page = _text(client.get(_url(item)))
    assert "Verbindlich an das Finanzamt senden</button>" in page
    assert "Anlage GK: steuerlicher Gewinn" in page and "98.770 €" in page
    assert "Probeberechnung" in page
    assert "weichen von der festgehaltenen Gewerbesteuererklärung ab" in page

    assert "nicht als abgegeben" in _send(client, item, "test")
    assert _state(db, item) == ("erstellt", [("test", "transmitted")])
    submission = db.scalars(select(ElsterSubmission)).one()
    assert "<Testmerker>700000004</Testmerker>" in submission.payload_xml
    assert (submission.procedure, submission.period_label) == ("kst", str(YEAR))

    assert "beim Finanzamt eingegangen" in _send(client, item, "production")
    expected = ("uebermittelt", [("production", "transmitted"), ("test", "transmitted")])
    assert _state(db, item) == expected
    assert ALREADY_FILED in _send(client, item, "production")
    assert _state(db, item) == expected
    with pytest.raises(IncomeTaxConflict, match="schon abgegeben"):
        _save(db, item.company, other_non_deductible="10")
    # Die Gewerbesteuererklärung desselben Jahres bleibt davon unberührt.
    assert _save_trade_tax(db, item.company, interest="10").version == 2
    overview = _text(client.get(f"/ertragsteuern?company_id={item.company_id}"))
    assert "Protokoll ansehen" in overview and _url(item) in overview


def test_auditor_may_check_but_not_send(app, db, tmp_path: Path) -> None:
    client, item = _setup(app, db, tmp_path, role="Pruefer")
    assert "darf prüfen, aber nicht senden" in _text(client.get(_url(item)))
    for environment in ("test", "production"):
        _send(client, item, environment)
    assert _state(db, item) == ("erstellt", [])


def test_other_tenant_and_other_tax_have_no_page(app, db, tmp_path: Path) -> None:
    client, item = _setup(app, db, tmp_path)
    trade_tax = _save_trade_tax(db, item.company)
    assert client.get(_url(trade_tax)).status_code == 404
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
    newer = _save(db, item.company, other_non_deductible="10")
    with pytest.raises(ElsterError, match="neuere Fassung"):
        _submit(db, app, item)
    _book_revenue(db, item.company, "500.00")
    with pytest.raises(ElsterError, match="seit dem Festhalten geändert"):
        _submit(db, app, newer)
    current = _save(db, item.company, other_non_deductible="10")
    assert _submit(db, app, current).status == "transmitted"


def test_failed_submission_is_retried_as_corporate_tax(app, db, tmp_path: Path) -> None:
    _, item = _setup(app, db, tmp_path, status="failed")
    failed = _submit(db, app, item)
    assert (failed.status, item.status) == ("failed", "erstellt")
    app.config.update(_make_eric_config(tmp_path))
    retried = retry_elster_submission(
        session=db, submission_id=failed.id, changed_by="anna", config=app.config
    )
    assert (retried.status, retried.procedure) == ("transmitted", "kst")
    assert _state(db, item)[0] == "uebermittelt"


# --- Formular ---------------------------------------------------------------------------

FORM = "/ertragsteuern/koerperschaftsteuererklaerung"


def test_form_calculates_keeps_inputs_and_saves(app, db, tmp_path: Path) -> None:
    app.config.update(_make_eric_config(tmp_path))
    company = _seed(db)
    _book_revenue(db, company, "70000.55")
    _user(db)
    client = _login(app)
    page = _text(client.get(f"{FORM}?company_id={company.id}&year={YEAR}"))
    assert 'value="70.000,55"' in page and 'value="Teststadt"' in page
    assert "Corona" not in page

    people = [PERSON, HOLDING, {}]
    keys = ("name", "street", "postal_city", "tax_id", "tax_number", "held_from", "held_until")
    form = {
        "company_id": company.id,
        "year": YEAR,
        "legal_form": "gmbh",
        "management_place": "Musterstadt",
        "registered_office": "Musterstadt",
        "net_income": "70.000,55",
        "corporate_tax_expense": "14.000,10",
        "solidarity_surcharge_expense": "",
        "trade_tax_expense": "14.000",
        "contribution_account": "0",
        "reversal-2024": "5.000",
        **{f"shareholders-{key}": [str(p.get(key, "")) for p in people] for key in keys},
        "shareholders-share_amount": ["15.000", "10.000,00", ""],
        "shareholders-share_percent": ["66,6667", "33,3333", ""],
        "shareholders-changed": "1",
        "contributions-shareholder": ["", PERSON["name"]],
        "contributions-paid_on": ["", f"{YEAR}-02-01"],
        "contributions-kind": ["cash", "in_kind"],
        "contributions-description": ["", "Fahrzeug"],
        "contributions-amount": ["", "5.000"],
        "donation_recipient": ["Verein A"],
        "donation_amount": ["100,00"],
        "action": "preview",
    }
    wrong = _text(client.post(FORM, data=form))
    assert "Solidaritätszuschlag im Aufwand: Bitte einen Betrag angeben" in wrong
    for kept in ("14.000,10", "66,6667", "Fahrzeug", "Verein A"):
        assert f'value="{kept}"' in wrong

    form["solidarity_surcharge_expense"] = "0"
    preview = _text(client.post(FORM, data=form))
    assert "Probeberechnung" in preview and "Steuerliches Einlagekonto" in preview
    assert db.scalars(select(IncomeTaxReturn)).all() == []
    special = _text(client.post(FORM, data={**form, "special_case": "tax_group"}))
    assert "Nicht abgebildet: Organschaft" in special
    assert "Bitte bestätigen Sie" in _text(client.post(FORM, data={**form, "action": "save"}))

    saved = client.post(
        FORM, data={**form, "action": "save", "confirmed": "1"}, follow_redirects=True
    )
    assert "festgehalten (Fassung 1)" in _text(saved)
    # Gespeicherte Angaben stehen unverändert wieder im Formular.
    assert 'value="66,6667"' in _text(saved) and 'value="5.000,00"' in _text(saved)
    inputs = db.scalars(select(IncomeTaxReturn)).one().calculation["declaration"]["inputs"]
    assert (inputs["trade_tax_expense"], inputs["contribution_account"]) == ("14000.00", "0.00")
    assert inputs["investment_deduction_reversals"] == {"2024": "5000.00"}
    assert [(s["share_amount"], s["changed"]) for s in inputs["shareholders"]] == [
        ("15000.00", False),
        ("10000.00", True),
    ]
    assert [(c["kind"], c["amount"]) for c in inputs["contributions"]] == [("in_kind", "5000.00")]
    assert "Prüfen und senden</a>" in _text(
        client.get(f"/ertragsteuern?company_id={company.id}")
    )


def test_form_for_2022_asks_for_corona_aid(app, db) -> None:
    company = _seed(db)
    _user(db)
    page = _text(_login(app).get(f"{FORM}?company_id={company.id}&year=2022"))
    assert "Erhaltene Corona-Hilfen" in page and "Hinzurechnung aus 2017" in page


# --- REST, Prüferexport ---------------------------------------------------------------------


def test_rest_prepares_saves_checks_and_sends(app, db, tmp_path: Path) -> None:
    app.config.update({**_make_eric_config(tmp_path), "ELSTER_ENVIRONMENT": "production"})
    company = _seed(db)
    token = generate_api_token()
    _user(db).api_token_hash = hash_api_token(token)
    db.commit()
    client = app.test_client()
    client.environ_base["HTTP_AUTHORIZATION"] = f"Bearer {token}"
    base = "/api/v1/income-tax-returns"
    declaration = f"{base}/corporate-tax-declaration"
    scope = {"company_id": company.id, "year": YEAR}

    proposal = client.get(declaration, query_string=scope)
    assert proposal.get_json()["reversal_years"] == [2022, 2023, 2024]
    assert client.get(declaration, query_string={"company_id": company.id}).status_code == 400
    assert client.get(declaration, query_string={**scope, "company_id": 99}).status_code == 404
    body = {**scope, "inputs": BASE}
    assert client.post(f"{declaration}/preview", json=body).status_code == 200
    assert client.post(f"{declaration}/preview", json=scope).status_code == 422
    assert client.post(declaration, json={**body, "confirmed": "ja"}).status_code == 422
    created = client.post(declaration, json={**body, "confirmed": True})
    assert created.status_code == 201
    item = created.get_json()
    assert (item["version"], item["elster_ready"]) == (1, True)
    assert client.post(declaration, json={**body, "confirmed": True}).status_code == 409

    send = {"income_tax_return_id": item["id"], "environment": "production", "transport": "eric"}
    checked = client.post("/api/v1/elster/kst/preflight", json=send)
    assert checked.status_code == 200, checked.get_json()
    assert client.post("/api/v1/elster/gewst/submit", json=send).status_code == 422
    refused = client.post("/api/v1/elster/kst/submit", json=send)
    assert refused.status_code == 422 and "confirmed=true" in refused.get_json()["error"]
    send["confirmed"] = True
    sent = client.post("/api/v1/elster/kst/submit", json=send)
    assert sent.status_code == 201
    assert sent.get_json()["income_tax_return_id"] == item["id"]
    assert client.post("/api/v1/elster/kst/submit", json=send).status_code == 422
    trade_tax = client.post(
        f"{base}/trade-tax-declaration", json={**scope, "inputs": TRADE_TAX_BASE, "confirmed": True}
    ).get_json()
    assert trade_tax["elster_ready"] is True


def test_mock_test_is_no_filing_and_audit_export_contains_it(app, db) -> None:
    item = _save(db, _seed(db))
    submission = _submit(db, app, item, "test", "mock")
    assert submission.transfer_ticket.startswith("MOCK-KST")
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
    assert "Beispiel Holding GmbH" in returns


# --- Echte ERiC-Prüfung (nur lokal, ohne Senden) ----------------------------------------------

ERIC_LIBRARY = os.environ.get("OBH_TEST_ERIC_LIBRARY")
_KNOWN = {"equity_previous_year": "60000", "nominal_capital_previous_year": "25000"}


def _eric_cases(year: int) -> dict[str, dict[str, object]]:
    loss = {"net_income": "-50000.50", **NO_TAXES}
    contribution = {"shareholder": PERSON["name"], "paid_on": f"{year}-02-01", "amount": "5000"}
    founder = {
        **PERSON,
        "share_percent": "100",
        "share_amount": "25000",
        "held_from": f"{year}-01-01",
        "changed": True,
    }
    half = {**HOLDING, "share_percent": "39.5"}
    oldest = {2022: 5, 2023: 6}.get(year, 3)
    return {
        "einfach": {},
        "voll": _full(year),
        "iab": {
            "investment_deduction_reversals": {
                str(year - offset): "100" for offset in range(1, oldest + 1)
            }
        },
        "verlust": {**loss, "loss_carryforward": "1000", "loss_carryback": "0"},
        "ruecktrag": {**loss, "loss_carryback": "5000"},
        "verlust_spenden": {**loss, "loss_carryback": "0", "donations": DONATIONS},
        "mindestbesteuerung": {"net_income": "3000000.70", "loss_carryforward": "5000000"},
        "vortrag_verbraucht": {"net_income": "3000000", "loss_carryforward": "1500000"},
        "null": {
            "net_income": "0",
            "loss_carryforward": "100",
            "donation_carryforward": "50",
            **NO_TAXES,
        },
        "spende_ueber_grenze": {"donations": [{"recipient": "Verein", "amount": "90000"}]},
        "gruendung": {
            "newly_founded": True,
            "contribution_account": "",
            "shareholders": [founder],
            "contributions": [contribution],
        },
        "ausschuettung": {
            "distributions": [_distribution(year, "5000"), _distribution(year, "1000", month=6)],
            **_KNOWN,
        },
        "einlagenrueckgewaehr": {
            "distributions": [_distribution(year, "20000", "5000")],
            **_KNOWN,
            "contribution_account": "25000",
        },
        "sonderausweis": {
            "special_statement": "3000",
            "contributions": [{**contribution, "kind": "in_kind", "description": "Fahrzeug"}],
        },
        "wechsel": {
            "legal_form": "ug",
            "loss_carryforward": "500",
            "shareholders": [
                {**PERSON, "share_percent": "60.5"},
                {**half, "held_until": f"{year}-06-30", "changed": True},
                {**half, "name": "Neu GmbH", "held_from": f"{year}-07-01", "changed": True},
            ],
        },
        "ag": {"legal_form": "ag"},
        "se": {"legal_form": "se"},
    }


@pytest.mark.skipif(not ERIC_LIBRARY, reason="OBH_TEST_ERIC_LIBRARY zeigt nicht auf ERiC")
@pytest.mark.parametrize("year", [2022, 2023, 2024, 2025])
@pytest.mark.parametrize("case", list(_eric_cases(YEAR)))
def test_record_passes_real_eric_validation(db, tmp_path: Path, year: int, case: str) -> None:
    from app.services.eric import EricClient

    xml = _build(_save(db, _seed(db), year, **_eric_cases(year)[case]))
    version = kst_datenart_version(year)
    with EricClient(ERIC_LIBRARY, tmp_path) as client:
        result = client.process(xml, version, send=False, hints=True)
        assert result.ok, (result.message, result.findings)
        assert not result.hints
        # Gegenprobe: Eine falsche Steuer weist ERiC zurück.
        wrong = re.sub(r"(E8007502>)\d+<", r"\g<1>7<", xml)
        assert wrong != xml
        assert not client.process(wrong, version, send=False).ok
