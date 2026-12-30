"""Steuerkontoabfrage: Anfrage, Antwort, Übersicht, Gegenüberstellung (erfundene Daten)."""

from __future__ import annotations

import os
from datetime import date, datetime, timezone
from decimal import Decimal
from pathlib import Path
from xml.etree import ElementTree as ET

import pytest
from sqlalchemy import select

from app.auth import generate_api_token, hash_api_token
from app.services import elster_tax_account as service
from app.services.elster import ElsterError, EricElsterTransport
from app.services.elster_tax_account_xml import (
    MAX_PARTS,
    ElsterTaxAccountError,
    build_tax_account_query_xml,
    parse_tax_account_answers,
    tax_account_parts,
)
from app.services.elster_xml import ElsterXmlOptions
from domain.models import (
    Account,
    AuditLog,
    BankTransaction,
    Company,
    ElsterTaxAccountQuery,
    User,
    VatReturn,
)
from tests.test_elster_send_page import _setup, _text

OWN = "1096081508187"
TEST_NUMBER = "9198011310010"
NS = "http://finkonsens.de/elster/elsterkontoabfrage/kontoabfrage/v6"
TODAY = date(2026, 12, 23)  # Mittwoch


def _part(kind, *, taxes="", number=OWN, extra="", code="0", text="ok", remark="", body=None):
    if body is None:
        body = (
            "<kontoabfrage-output><abfrage-tagesdatum>23.12.2026 10:00:00</abfrage-tagesdatum>"
            f"<abfrage-steuernummer>1</abfrage-steuernummer>{taxes}"
            f"<abfrage-erlaeuterung>{remark}</abfrage-erlaeuterung></kontoabfrage-output>"
        )
    return (
        f'<kontoabfrage-teil><q:kontoabfrage-input xmlns:q="urn:{kind}">'
        f"<q:kontoabfrage-art>{kind}</q:kontoabfrage-art>"
        f"<q:steuernummer>{number}</q:steuernummer>{extra}</q:kontoabfrage-input>"
        f"{body if code == '0' else ''}<bearbeitungshinweis><return-code>{code}</return-code>"
        f"<return-text>{text}</return-text></bearbeitungshinweis></kontoabfrage-teil>"
    )


def _zs(tax_type, year, **kw):
    extra = f"<q:steuerart>{tax_type}</q:steuerart><q:zeitraum>{year}</q:zeitraum>"
    return _part("ZS", extra=extra, **kw)


def _tax(label, *rows):
    items = "".join(
        f"<steuerart-teilbetrag><teilbetrag-zeitraum>{period}</teilbetrag-zeitraum>"
        f"<teilbetrag-faelligkeit>{due}</teilbetrag-faelligkeit>"
        + (f"<teilbetrag-wert>{value}</teilbetrag-wert>" if value else "")
        + f"<teilbetrag-erlaeuterung>{note}</teilbetrag-erlaeuterung></steuerart-teilbetrag>"
        for period, due, value, note in rows
    )
    return (
        f"<abfrage-steuerart><steuerart-klartext>{label}</steuerart-klartext>{items}"
        "</abfrage-steuerart>"
    )


def _xml(*parts, header="0"):
    return (
        '<Elster xmlns="http://www.elster.de/elsterxml/schema/v11">'
        "<TransferTicket>eh123</TransferTicket>"
        f"<RC><Rueckgabe><Code>{header}</Code><Text>Kopf</Text></Rueckgabe></RC>"
        f'<kontoabfrage xmlns="{NS}" version="6">{"".join(parts)}</kontoabfrage></Elster>'
    )


def _server(monkeypatch, xml, status="transmitted"):
    calls = []

    def execute(_transport, *, mode, payload_xml, datenart_version):
        calls.append((mode, datenart_version, payload_xml))
        return {"status": status, "server_response_xml": xml, "response_protocol": "weg"}

    monkeypatch.setattr(EricElsterTransport, "execute", execute)
    return calls


def _app(tmp_path, *, environment="production", **kw):
    app, client, _ = _setup(tmp_path, environment=environment, **kw)
    with app.extensions["db_session_factory"]() as db:
        company = db.scalar(select(Company))
        if environment == "test":
            company.tax_number = TEST_NUMBER
            db.commit()
        return app, client, company.id


def _fetch(app, company_id, **kw):
    with app.extensions["db_session_factory"]() as db:
        query = service.fetch_tax_account(
            session=db, company_id=company_id, changed_by="anna", config=app.config, **kw
        )
        db.refresh(query)
        db.expunge_all()
        return query


def _query(xml):
    answers = [item.as_dict() for item in parse_tax_account_answers(xml, OWN)]
    return ElsterTaxAccountQuery(
        environment="production",
        company_id=1,
        date_from=date(2026, 1, 1),
        queried_at=datetime(2026, 12, 23, 9, tzinfo=timezone.utc),
        answers=answers,
    )


# --- Anfrage ---------------------------------------------------------------------


def _build(*, test, year_from=2025, number=TEST_NUMBER):
    return build_tax_account_query_xml(
        sender="Muster & Söhne GmbH",
        tax_number=number,
        parts=tax_account_parts(year_from=year_from, today=TODAY),
        options=ElsterXmlOptions(hersteller_id="12345", test=test),
    )


def test_query_contains_all_kinds_and_the_test_marker_only_in_tests() -> None:
    xml = _build(test=True)
    root = ET.fromstring(xml)
    base = "http://www.elster.de/KontoAbfrage/{}-Abfrage/06"
    kinds = {
        kind: root.findall(f".//{{{base.format(kind)}}}kontoabfrage-input")
        for kind in ("O", "I", "ZS")
    }
    assert [len(kinds[k]) for k in ("O", "I", "ZS")] == [1, 1, 10]
    value = kinds["I"][0].find(f"{{{base.format('I')}}}wertstellungsdatum")
    assert (value.text, value.get("option")) == ("01012025", "V")
    assert "<Testmerker>230000001</Testmerker>" in xml
    assert '<Empfaenger id="F">9198</Empfaenger>' in xml
    assert "Testmerker" not in _build(test=False)


def test_longest_allowed_query_fits_into_one_request() -> None:
    parts = tax_account_parts(year_from=TODAY.year - service.MAX_YEARS + 1, today=TODAY)
    assert len(parts) <= MAX_PARTS


# --- Antwort ---------------------------------------------------------------------


def test_answers_keep_amounts_signs_and_notices() -> None:
    xml = _xml(
        _part(
            "O",
            taxes=_tax(
                "Umsatzsteuer",
                ("2025", "10.01.2026", "", "Anmeldung fehlt"),
                ("1.Vj.2026", "sofort", "-2.061,05", ""),
            ),
        ),
        _zs("KSt", 2025, taxes=_tax("Körperschaftsteuer"), remark="Abgabe-Art nicht vorhanden"),
        _zs("USt", 2026, code="111", text="Fehler"),
    )
    first, second, third = parse_tax_account_answers(xml, OWN)
    assert [(e.amount, e.due, e.note) for e in first.entries] == [
        (None, "2026-01-10", "Anmeldung fehlt"),
        ("-2061.05", None, "(Fälligkeit: sofort)"),
    ]
    assert (second.entries, second.note) == ([], "Abgabe-Art nicht vorhanden")
    assert (third.tax_type, third.year, third.error_code) == ("USt", 2026, "111")


def test_unusable_answers_are_refused() -> None:
    with pytest.raises(ElsterTaxAccountError, match="anderen Steuernummer"):
        parse_tax_account_answers(_xml(_part("O", number="9198011310029")), OWN)
    with pytest.raises(ElsterTaxAccountError, match="Betrag"):
        bad = _tax("Umsatzsteuer", ("2025", "10.01.2026", "1.23,4x", ""))
        parse_tax_account_answers(_xml(_part("O", taxes=bad)), OWN)
    with pytest.raises(ElsterTaxAccountError, match="lesbare"):
        parse_tax_account_answers("kaputt", OWN)
    (only,) = parse_tax_account_answers(_xml(header="610101999"), OWN)
    assert (only.error_code, only.error) == ("610101999", "Kopf")


def test_second_answer_layout_is_shown_but_never_interpreted() -> None:
    body = (
        "<kontoabfrage_antwort><steuerkontoOffeneBetraege><zeile><text>Umsatzsteuer</text>"
        "<faelligkeitWertstellung>10.01.2026</faelligkeitWertstellung><betrag>100,00</betrag>"
        "<offenForderung>100,00</offenForderung></zeile></steuerkontoOffeneBetraege>"
        "</kontoabfrage_antwort>"
    )
    overview = service.tax_account_overview(_query(_xml(_part("O", body=body))), today=TODAY)
    (row,) = overview["open_items"]
    assert (row["amount"], row["status"]) == (None, "notice")
    assert row["note"] == "Betrag: 100,00 €; Offen (Forderung): 100,00 €"
    # Unbekannt ist nicht 0 €.
    assert overview["unclassified"] and overview["totals"]["overdue"] is None


# --- Übersicht -------------------------------------------------------------------


def test_open_items_by_due_date() -> None:
    rows = [
        ("a", "21.12.2026", "10,00", ""),  # Montag, vorbei
        ("b", "23.12.2026", "20,00", ""),  # heute
        ("c", "22.01.2027", "40,00", ""),  # genau 30 Tage
        ("d", "23.01.2027", "80,00", ""),
        ("e", "10.12.2026", "-5,00", "Erstattung"),
        ("f", "10.12.2026", "", "Anmeldung fehlt"),
    ]
    query = _query(_xml(_part("O", taxes=_tax("Umsatzsteuer", *rows))))
    overview = service.tax_account_overview(query, today=TODAY)
    states = {row["period"]: row["status"] for row in overview["open_items"]}
    assert states == {
        "a": "overdue",
        "b": "due_soon",
        "c": "due_soon",
        "d": "open",
        "e": "credit",
        "f": "notice",
    }
    totals = overview["totals"]
    assert [totals[k] for k in ("overdue", "due_soon", "open", "credit")] == [10, 60, 80, -5]
    # Samstag fällig: bis Montag nicht überfällig.
    query = _query(
        _xml(_part("O", taxes=_tax("Umsatzsteuer", ("s", "19.12.2026", "1,00", ""))))
    )
    for today, status in ((date(2026, 12, 21), "due_soon"), (date(2026, 12, 22), "overdue")):
        (row,) = service.tax_account_overview(query, today=today)["open_items"]
        assert row["status"] == status


@pytest.mark.parametrize(
    ("text", "label"),
    [
        ("1.Vj.2026", "2026-Q1"),
        ("05.2026", "2026-05"),
        ("Mai 2026", "2026-05"),
        ("März 2026", "2026-03"),
        ("2026", None),
        ("13.2026", None),
        ("Foo 2026", None),
    ],
)
def test_period_label(text, label) -> None:
    assert service.period_label(text) == label


# --- Gegenüberstellung -----------------------------------------------------------


def _bank(number, day, amount, text="Finanzamt Musterstadt", entry=None):
    return BankTransaction(
        id=number,
        booking_date=day,
        amount=Decimal(amount),
        counterparty=text,
        purpose="Zahlung",
        currency_code="EUR",
        status="open",
        journal_entry_id=entry,
    )


def _paid(*rows):
    return [
        {
            "tax": tax,
            "period": "2026",
            "due": due,
            "amount": None if amount is None else Decimal(amount),
            "note": "",
        }
        for tax, due, amount in rows
    ]


def test_payments_match_only_when_unique() -> None:
    day = date(2026, 3, 10)

    def states(paid, bank):
        return [
            (r["state"], r["transaction"] and r["transaction"].id)
            for r in service.compare_payments(_paid(*paid), bank)
        ]

    ust = ("Umsatzsteuer", day, "100.00")
    assert states([ust], [_bank(1, day, "-100")]) == [("match", 1)]
    assert states([ust], [_bank(1, date(2026, 3, 20), "-100")]) == [("match", 1)]
    # Zu weit weg, falsches Vorzeichen, falscher Betrag, kein Bezug zum Finanzamt.
    assert states([ust], [_bank(1, date(2026, 3, 21), "-100")]) == [("no_bank_data", None)]
    assert states([ust], [_bank(1, day, "100")]) == [("missing", None)]
    assert states([ust], [_bank(1, day, "-100.01")]) == [("missing", None)]
    assert states([ust], [_bank(1, day, "-100", "Lieferant GmbH")]) == [("missing", None)]
    assert states([ust], [_bank(1, day, "-100"), _bank(2, day, "-100")]) == [("ambiguous", None)]
    # Ein Umsatz kann nicht zwei Zahlungen belegen.
    assert states([ust, ("Lohnsteuer", day, "100.00")], [_bank(1, day, "-100")]) == [
        ("ambiguous", None)
    ] * 2
    # Erstattung ist im Steuerkonto negativ, auf der Bank ein Eingang.
    assert states([("Umsatzsteuer", day, "-50.00")], [_bank(1, day, "50")]) == [("match", 1)]
    assert states([("Umsatzsteuer", None, "5.00")], []) == [("unclear", None)]


def test_solidarity_surcharge_is_paid_together() -> None:
    day = date(2026, 3, 10)
    paid = _paid(
        ("Körperschaftsteuer", day, "1000.00"),
        ("Solidaritätszuschlag zur Körperschaftsteuer", day, "55.00"),
    )
    (row,) = service.compare_payments(paid, [_bank(1, day, "-1055")])
    assert (row["state"], row["amount"], len(row["taxes"])) == ("match", Decimal("1055.00"), 2)


ANSWER = _xml(
    _part("O", taxes=_tax("Umsatzsteuer", ("05.2026", "10.07.2026", "999,00", ""))),
    _part("I", taxes=_tax("Lohnsteuer", ("04.2026", "11.05.2026", "250,00", "Zahlung"))),
    _zs("USt", 2026, taxes=_tax("Umsatzsteuer", ("05.2026", "10.07.2026", "999,00", "Soll"))),
    _zs("LSt", 2026, taxes=_tax("Lohnsteuer", ("04.2026", "11.05.2026", "250,00", "Soll"))),
)


def _seed_bank(app, company_id):
    with app.extensions["db_session_factory"]() as db:
        company = db.get(Company, company_id)
        account = db.scalar(select(Account).where(Account.code == "1200"))
        for number, (amount, who) in enumerate(
            [("-250", "Finanzkasse Musterstadt"), ("-77", "Finanzamt Musterstadt")]
        ):
            db.add(
                BankTransaction(
                    tenant_id=company.tenant_id,
                    company_id=company_id,
                    bank_account_id=account.id,
                    booking_date=date(2026, 5, 12),
                    amount=Decimal(amount),
                    purpose="Steuer",
                    counterparty=who,
                    dedup_hash=str(number),
                )
            )
        db.commit()


def test_page_compares_with_the_books_and_changes_nothing(tmp_path: Path, monkeypatch) -> None:
    app, client, company_id = _app(tmp_path)
    _seed_bank(app, company_id)
    calls = _server(monkeypatch, ANSWER)
    page = _text(client.get("/steuerkonto"))
    assert "Steuerkonto abrufen</button>" in page and calls == []

    data = {"company_id": company_id, "year_from": "2026"}
    page = _text(client.post("/steuerkonto/abrufen", data=data, follow_redirects=True))
    assert [call[:2] for call in calls] == [("send", "ElsterKontoabfrage_6")]
    assert "Testmerker" not in calls[0][2]
    assert "Das Steuerkonto ist abgerufen." in page and "Testdaten" not in page
    assert "Finanzkasse Musterstadt" in page and "noch nicht gebucht" in page
    assert "Bankumsätze ohne Gegenstück" in page and "-77,00 €" in page
    assert "Abweichung" in page and "hier nicht festgehalten" in page
    with app.extensions["db_session_factory"]() as db:
        assert {t.status for t in db.scalars(select(BankTransaction))} == {"open"}
        assert db.scalar(select(VatReturn)).status == "erstellt"
        entry = db.scalar(
            select(AuditLog).where(AuditLog.entity_type == "elster_tax_account_query")
        )
        assert entry.action == "answered" and "999" not in str(entry.payload)


def test_vat_assessment_equal_to_the_recorded_return(tmp_path: Path) -> None:
    app, _client, company_id = _app(tmp_path)
    with app.extensions["db_session_factory"]() as db:
        rows = db.scalar(select(VatReturn)).kennzahlen
        own = next(Decimal(str(r["amount"])) for r in rows if str(r["kennziffer"]) == "83")
        assessed = [{"tax_type": "USt", "period": "05.2026", "amount": own}]
        (row,) = service.compare_assessments(db, company_id, assessed)
        assert (row["state"], row["difference"], row["filed"]) == ("match", 0, False)


def test_rejection_is_recorded_and_explained(tmp_path: Path, monkeypatch) -> None:
    app, client, company_id = _app(tmp_path)
    _server(monkeypatch, ANSWER)
    _fetch(app, company_id)
    text = "Die für die Abfrage erforderliche Berechtigung liegt nicht vor."
    refused = _xml(_part("O", code="230077012", text=text), header="230077012")
    _server(monkeypatch, refused, status="failed")
    query = _fetch(app, company_id)
    assert (query.status, query.error_code, query.answers) == ("rejected", "230077012", [])
    page = _text(client.get("/steuerkonto"))
    assert text in page and "Abrufvollmacht" in page
    # Der letzte brauchbare Stand bleibt sichtbar.
    assert "Stand laut Finanzamt" in page and "999,00 €" in page


def test_refused_certificate_file_is_not_a_reason_to_retry(tmp_path: Path, monkeypatch) -> None:
    app, client, company_id = _app(tmp_path)
    text = "Die verwendete Signatur ist fuer das von Ihnen gewuenschte Verfahren nicht zugelassen."
    refused = _xml(_part("O", code="130025001", text=text), header="130025001")
    _server(monkeypatch, refused, status="failed")
    query = _fetch(app, company_id)
    assert (query.status, query.error_code) == ("rejected", "130025001")
    assert service.error_help(query) == service.SIGNATURE_HELP
    page = _text(client.get("/steuerkonto"))
    assert text in page and "ElsterSecure, Sicherheitsstick oder Signaturkarte" in page
    assert "später erneut abrufen" not in page


def test_partial_failure_is_not_shown_as_zero(tmp_path: Path, monkeypatch) -> None:
    app, client, company_id = _app(tmp_path)
    _server(monkeypatch, _xml(_part("O", code="111", text="Störung"), _part("I")), "failed")
    assert _fetch(app, company_id).status == "answered"
    page = _text(client.get("/steuerkonto"))
    assert "Nicht geliefert: offene Beträge" in page
    assert "Keine offenen Beträge gemeldet" not in page
    assert '<div class="stat-label">Überfällig</div><div class="stat-value">–</div>' in page


def test_test_mode_is_separate_and_refuses_real_numbers(tmp_path: Path, monkeypatch) -> None:
    app, client, company_id = _app(tmp_path, environment="test")
    calls = _server(monkeypatch, ANSWER.replace(OWN, TEST_NUMBER))
    _fetch(app, company_id)
    assert "<Testmerker>230000001</Testmerker>" in calls[0][2]
    page = _text(client.get("/steuerkonto"))
    assert "Testmodus:" in page and "nicht mit Ihrer Buchhaltung verglichen" in page
    assert "Anmeldungen im Vergleich" not in page

    app.config["ELSTER_ENVIRONMENT"] = "production"
    assert "999,00" not in _text(client.get("/steuerkonto"))

    app.config["ELSTER_ENVIRONMENT"] = "test"
    with app.extensions["db_session_factory"]() as db:
        db.get(Company, company_id).tax_number = OWN
        db.commit()
    with pytest.raises(ElsterError, match="Teststeuernummern"):
        _fetch(app, company_id)
    assert len(calls) == 1


def test_requirements_and_roles(tmp_path: Path, monkeypatch) -> None:
    app, client, company_id = _app(tmp_path, role="Leser")
    calls = _server(monkeypatch, ANSWER)
    assert "Steuerkonto abrufen</button>" not in _text(client.get("/steuerkonto"))
    client.post("/steuerkonto/abrufen", data={"company_id": company_id})
    with pytest.raises(ElsterError, match="erste Jahr"):
        _fetch(app, company_id, year_from=1999)
    with app.extensions["db_session_factory"]() as db:
        with pytest.raises(ElsterError, match="Hinweise"):
            service.fetch_tax_account(
                session=db, company_id=company_id, changed_by="bob", config=app.config
            )
    assert calls == []
    _server(monkeypatch, "", status="failed")
    with pytest.raises(ElsterError, match="nicht erreichbar: weg"):
        _fetch(app, company_id)


def test_api(tmp_path: Path, monkeypatch) -> None:
    app, client, company_id = _app(tmp_path)
    _seed_bank(app, company_id)
    _server(monkeypatch, ANSWER)
    token = generate_api_token()
    with app.extensions["db_session_factory"]() as db:
        db.scalar(select(User)).api_token_hash = hash_api_token(token)
        db.commit()
    client.environ_base["HTTP_AUTHORIZATION"] = f"Bearer {token}"
    url = f"/api/v1/companies/{company_id}/elster-tax-account"
    assert client.get(url).get_json()["account"] is None
    assert client.post(f"{url}/fetch", json={"year_from": "2026"}).status_code == 400
    assert client.post(f"{url}/fetch", json={"year_from": 1999}).status_code == 422
    assert client.get("/api/v1/companies/999/elster-tax-account").status_code == 404
    body = client.post(f"{url}/fetch", json={"year_from": 2026}).get_json()
    assert body["latest_query"]["status"] == "answered"
    assert body["account"]["totals"]["paid"] == "250.00"
    (payment,) = body["comparison"]["payments"]
    assert payment["state"] == "match" and payment["transaction"]["amount"] == "-250.00"
    assert client.get(url).get_json() == body


# --- Echte ERiC-Prüfung (nur lokal, ohne Senden) --------------------------------

ERIC_LIBRARY = os.environ.get("OBH_TEST_ERIC_LIBRARY")


@pytest.mark.skipif(not ERIC_LIBRARY, reason="OBH_TEST_ERIC_LIBRARY zeigt nicht auf ERiC")
@pytest.mark.parametrize("year_from", [2017, 2025, 2026])
@pytest.mark.parametrize("test", [True, False])
def test_eric_accepts_the_query(tmp_path: Path, year_from, test) -> None:
    transport = EricElsterTransport(
        eric_library_path=ERIC_LIBRARY, certificate_path=None, log_dir=str(tmp_path)
    )
    result = transport.execute(
        mode="validate",
        payload_xml=_build(test=test, year_from=year_from),
        datenart_version="ElsterKontoabfrage_6",
    )
    assert result["status"] == "validated", result["response_protocol"]
