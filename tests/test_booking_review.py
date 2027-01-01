"""Buchungsprüfung: rechnet über alle Buchungen und sagt, wenn ein Agent nicht alles gesehen hat."""

from __future__ import annotations

import json
from datetime import date, timedelta
from decimal import Decimal

import pytest

from app.services import agents as service
from app.services import booking_review as review_module
from app.services.agent_coverage import ReadCoverage
from app.services.agent_reports import render_report
from app.services.booking_review import (
    GROUPS,
    BookingReviewError,
    booking_review,
    invoice_references,
    review_page,
    review_period,
)
from app.services.chat import TOOL_RESULT_LLM_LIMIT, compact_json_text
from app.services.result_pages import json_chars, view_result
from domain.models import (
    Account,
    BankTransaction,
    BusinessPartner,
    Company,
    DepreciationEntry,
    DepreciationReversal,
    Document,
    FiscalYear,
    FixedAsset,
    JournalEntry,
    JournalEntryLine,
    Period,
    TaxCode,
)
from tests.test_agents import FakeModel, Plain, api, app, browser, db, run  # noqa: F401

DAY = date(2026, 11, 20)
ACCOUNTS = (
    ("0420", "Büroeinrichtung", "asset"),
    ("1360", "Geldtransit", "asset"),
    ("1400", "Forderungen aus Lieferungen und Leistungen", "asset"),
    ("1576", "Abziehbare Vorsteuer 19 %", "asset"),
    ("1577", "Abziehbare Vorsteuer § 13b UStG 19 %", "asset"),
    ("1600", "Verbindlichkeiten aus Lieferungen und Leistungen", "liability"),
    ("1776", "Umsatzsteuer 19 %", "liability"),
    ("1787", "Umsatzsteuer nach § 13b UStG 19 %", "liability"),
    ("2650", "Zinserträge", "revenue"),
    ("3123", "Sonstige Leistungen EU 19 % Vorsteuer 19 % Umsatzsteuer", "expense"),
    ("4830", "Abschreibungen auf Sachanlagen", "expense"),
    ("4930", "Bürobedarf", "expense"),
    ("8125", "Steuerfreie innergemeinschaftliche Lieferungen", "revenue"),
    ("8336", "Erlöse aus sonstigen Leistungen EU", "revenue"),
    ("8338", "Erlöse aus im Drittland steuerbaren Leistungen", "revenue"),
    ("8400", "Erlöse 19 % USt", "revenue"),
)


class Books:
    """Kleine SKR03-Buchhaltung der Ersten GmbH."""

    def __init__(self, session) -> None:
        self.db = session
        self.company = session.get(Company, 1)
        for code, name, kind in ACCOUNTS:
            self.add(Account, code=code, name=name, account_type=kind)
        self.accounts = {
            row.code: row for row in session.query(Account).filter_by(company_id=1).all()
        }
        days = {"start_date": date(2026, 1, 1), "end_date": date(2026, 12, 31)}
        self.year = self.add(FiscalYear, label="2026", **days)
        self.period = Period(
            tenant_id=1, fiscal_year_id=self.year.id, period_number=1, **days
        )
        session.add(self.period)
        self.add(
            TaxCode, code="VSt19", rate=Decimal(19), kind="input",
            vat_account_id=self.accounts["1576"].id,
        )
        session.flush()
        self.count = 0

    def add(self, model, **values):
        row = model(tenant_id=1, company_id=1, **values)
        self.db.add(row)
        self.db.flush()
        return row

    def partner(self, name, country="DE", vat_id=None):
        self.count += 1
        return self.add(
            BusinessPartner, name=name, country_code=country, vat_id=vat_id,
            creditor_number=str(70000 + self.count),
        )

    def book(
        self, *lines, day=DAY, text="Büromaterial", partner=None, source="manual", beleg=False,
        reversal_of=None, line_text=None,
    ) -> JournalEntry:
        """``lines``: (Konto, Betrag), Soll positiv, Haben negativ."""
        self.count += 1
        entry = JournalEntry(
            tenant_id=1, company_id=1, fiscal_year_id=self.year.id, period_id=self.period.id,
            entry_date=day, posting_number=f"2026-{self.count:04d}", description=text,
            source=source, reversal_of_id=reversal_of.id if reversal_of else None,
        )
        for number, (code, amount) in enumerate(lines, 1):
            side = "debit_amount" if amount > 0 else "credit_amount"
            entry.lines.append(
                JournalEntryLine(
                    tenant_id=1, line_number=number, account_id=self.accounts[code].id,
                    partner_id=partner.id if partner else None, description=line_text,
                    **{side: abs(Decimal(amount))},
                )
            )
        self.db.add(entry)
        self.db.flush()
        if beleg:
            self.add(
                Document, journal_entry_id=entry.id, file_name=f"beleg-{entry.id}.pdf",
                storage_key=f"beleg-{entry.id}", mime_type="application/pdf",
            )
        return entry

    def review(self, **values):
        self.db.flush()
        values = {"date_from": date(2026, 11, 1), "date_to": date(2026, 12, 31), **values}
        return booking_review(self.db, self.company, **values)

    def groups(self, **values):
        return self.review(**values)["groups"]


@pytest.fixture()
def books(app):  # noqa: F811
    with app.app_context(), db(app) as session:
        yield Books(session)


def numbers(items):
    return [[entry["posting_number"] for entry in item["entries"]] for item in items]


def many(books, count=120, *, same_day=True, text="Lieferschein"):
    """Viele verschiedene Buchungen, auf Wunsch alle am selben Tag."""
    partner = books.partner("Beispiel Bürobedarf GmbH & Co. KG")
    for index in range(count):
        net = Decimal(100 + index)
        tax = (net * Decimal("0.19")).quantize(Decimal("0.01"))
        books.book(
            ("4930", net), ("1576", tax), ("1600", -(net + tax)),
            day=DAY if same_day else DAY + timedelta(days=index % 30),
            text=f"{text} {index} für Stifte, Papier und Ordner der Abteilung {index % 7}",
            partner=partner,
        )
    books.db.commit()


# --- Liste ---------------------------------------------------------------------------------


@pytest.mark.parametrize("same_day", [True, False])
def test_compact_list_reaches_every_entry_without_being_cut(app, books, same_day):  # noqa: F811
    many(books, same_day=same_day)
    seen, offset, pages = [], 0, 0
    while offset is not None:
        response = api(
            app, "GET", f"/journal-entries?company_id=1&compact=true&offset={offset}"
        )
        assert len(compact_json_text(response.get_data(as_text=True))) < TOOL_RESULT_LLM_LIMIT
        page = response.get_json()
        assert page["total"] == 120 and page["offset"] == offset
        seen += [entry["id"] for entry in page["entries"]]
        offset, pages = page["next_offset"], pages + 1
    assert len(seen) == len(set(seen)) == 120
    assert 1 < pages <= 4


def test_compact_entry_has_what_a_review_needs(app, books):  # noqa: F811
    partner = books.partner("Papierhaus Beispiel")
    code = books.db.query(TaxCode).filter_by(company_id=1).one()
    first = books.book(
        ("4930", 100), ("1576", 19), ("1600", -119), partner=partner, beleg=True
    )
    first.lines[0].tax_code_id = code.id
    storno = books.book(
        ("1600", 119), ("1576", -19), ("4930", -100), partner=partner, reversal_of=first,
        source="storno", text="x" * 500,
    )
    books.db.commit()
    page = api(app, "GET", "/journal-entries?company_id=1&compact=1").get_json()
    newest, oldest = page["entries"]
    assert oldest == {
        "id": first.id,
        "posting_number": first.posting_number,
        "entry_date": "2026-11-20",
        "description": "Büromaterial",
        "documents": 1,
        "partners": ["Papierhaus Beispiel"],
        "reversed_by": storno.posting_number,
        "lines": [
            {"account": "4930", "debit": "100.00", "tax_code": "VSt19"},
            {"account": "1576", "debit": "19.00"},
            {"account": "1600", "credit": "119.00"},
        ],
    }
    assert newest["reversal_of"] == first.posting_number and newest["documents"] == 0
    assert len(newest["description"]) == 160
    assert page["accounts"]["4930"] == "Bürobedarf"


def test_standard_list_keeps_its_format_and_can_be_paged(app, books):  # noqa: F811
    many(books, 5)
    page = api(app, "GET", "/journal-entries?company_id=1&limit=2&offset=4").get_json()
    assert (page["total"], page["offset"], page["limit"]) == (5, 4, 2)
    assert page["next_offset"] is None
    (entry,) = page["entries"]
    assert {"content_hash", "documents", "lines", "partners", "period_id"} <= set(entry)
    assert entry["lines"][0]["account_name"] == "Bürobedarf" and entry["documents"] == []
    first = api(app, "GET", "/journal-entries?company_id=1&limit=2").get_json()
    assert first["next_offset"] == 2 and len(first["entries"]) == 2


def test_huge_entry_does_not_fill_the_page(app, books):  # noqa: F811
    books.book(*[("4930", 1)] * 300, ("1600", -300))
    books.db.commit()
    (entry,) = api(app, "GET", "/journal-entries?company_id=1&compact=1").get_json()["entries"]
    assert len(entry["lines"]) == 40 and entry["more_lines"] == 261


# --- Doppelbuchungen -----------------------------------------------------------------------


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("Rechnung 4711 Papierhaus", {"4711"}),
        ("RE-2026-0815", {"20260815"}),
        ("Rechnungsnr. AB/99-12, Kundennr. 123456", {"AB9912"}),
        ("Invoice no. INV-0042", {"INV0042"}),
        ("Rechnung 11/2026 Miete", set()),
        ("Rechnung vom 03.11.2026", set()),
        ("Reinigung 12345, Vertrag 998877", set()),
        (None, set()),
    ],
)
def test_invoice_references(text, expected):
    assert invoice_references(text) == expected


def test_duplicates_are_found_with_a_reason(books):
    paper, other = books.partner("Papierhaus Beispiel"), books.partner("Anderer Laden")
    invoice = [("4930", 100), ("1576", 19), ("1600", -119)]
    a = books.book(*invoice, partner=paper, text="Rechnung 4711")
    b = books.book(*invoice, partner=paper, text="RE 4711", day=DAY + timedelta(days=25))
    # Dieselbe Ausgabe noch einmal direkt über die Bank, auf einem anderen Konto
    c = books.book(("4930", 50), ("1200", -50), partner=paper)
    d = books.book(("4920", 50), ("1200", -50), partner=paper, day=DAY + timedelta(days=3))
    e = books.book(("4930", 70), ("1200", -70))
    f = books.book(("4930", 70), ("1200", -70), partner=other)
    groups = books.groups()["duplicates"]
    assert numbers(groups) == [
        [a.posting_number, b.posting_number],
        [e.posting_number, f.posting_number],
        [c.posting_number, d.posting_number],
    ]
    assert [item["reason"] for item in groups] == [
        review_module.REASON_REFERENCE,
        review_module.REASON_ACCOUNTS,
        review_module.REASON_PARTNER,
    ]


def test_what_is_not_a_duplicate(books):
    paper, other = books.partner("Papierhaus Beispiel"), books.partner("Anderer Laden")
    invoice = [("4930", 100), ("1576", 19), ("1600", -119)]
    first = books.book(*invoice, partner=paper, text="Rechnung 4711")
    books.book(("1600", 119), ("1200", -119), partner=paper)  # Zahlung dazu
    books.book(*invoice, partner=other)
    books.book(*invoice, partner=paper, text="Rechnung 4712")  # andere Rechnung
    books.book(*invoice, partner=paper, day=DAY + timedelta(days=30))  # nächster Monat
    books.book(("1600", 119), ("1576", -19), ("4930", -100), partner=paper)  # Gutschrift
    storno = books.book(
        ("1600", 119), ("1576", -19), ("4930", -100), partner=paper, reversal_of=first,
        source="storno", text="Storno",
    )
    books.book(*invoice, partner=paper, text="Rechnung 4711", day=storno.entry_date)
    review = books.review()
    assert review["groups"]["duplicates"] == []
    assert any("Rechnungsnummern verschieden sind: 1 Paar" in note for note in review["notes"])


def test_duplicate_of_an_entry_before_the_period(books):
    invoice = [("4930", 100), ("1600", -100)]
    paper = books.partner("Papierhaus Beispiel")
    books.book(*invoice, partner=paper, day=date(2026, 9, 1), text="Rechnung 4711")
    books.book(*invoice, partner=paper, day=date(2026, 9, 2), text="Rechnung 4711")
    assert books.groups()["duplicates"] == []
    books.book(*invoice, partner=paper, text="Rechnung 4711")
    assert len(books.groups()["duplicates"][0]["entries"]) == 3
    assert books.review()["entries_checked"] == 1


def test_two_bank_transactions_hint_at_a_double_payment(books):
    for index in range(2):
        entry = books.book(("4930", 50), ("1200", -50))
        books.add(
            BankTransaction, bank_account_id=books.accounts["1200"].id, booking_date=DAY,
            amount=Decimal(-50), purpose="Kauf", dedup_hash=f"kauf-{index}",
            journal_entry_id=entry.id, status="booked",
        )
    (item,) = books.groups()["duplicates"]
    assert "eigenen Bankumsatz" in item["note"]


def test_many_equal_entries_form_one_group(books):
    for _ in range(150):
        books.book(("4930", 5), ("1200", -5))
    (item,) = books.groups()["duplicates"]
    assert len(item["entries"]) == 150


# --- Belege --------------------------------------------------------------------------------


def test_missing_documents_are_separated_by_kind(books):
    missing = books.book(("4930", 100), ("1600", -100))
    asset = books.book(("0420", 900), ("1576", 171), ("1600", -1071), text="Schrank")
    books.book(("4930", 80), ("1600", -80), beleg=True)
    payment = books.book(("1600", 100), ("1200", -98), ("4930", -2))  # mit Skonto
    transfer = books.book(("1360", 500), ("1200", -500))
    reclass = books.book(("1400", 20), ("1600", -20))
    depreciation = books.book(("4830", 90), ("0420", -90))
    payroll = books.book(("4930", 1000), ("1600", -1000), source="payroll")
    old = books.book(("4930", 30), ("1600", -30))
    storno = books.book(("1600", 30), ("4930", -30), reversal_of=old, source="storno")
    groups = books.groups()

    def found(name):
        return {item["id"] for item in groups[name]}

    assert found("missing_documents") == {missing.id, asset.id}
    assert found("without_document_payments") == {payment.id}
    assert found("without_document_transfers") == {transfer.id, reclass.id}
    assert found("without_document_depreciation") == {depreciation.id}
    assert found("without_document_reversals") == {old.id, storno.id}
    assert found("without_document_automatic") == {payroll.id}


# --- Partner im Ausland --------------------------------------------------------------------


# Land, USt-IdNr., Buchungszeilen und der erwartete Hinweis (None: unauffällig)
FOREIGN_CASES = (
    ("IE", "IE1234567X", [("3123", 100), ("1577", 19), ("1787", -19), ("1600", -100)], None),
    ("IE", "IE1234567X", [("3123", 100), ("1600", -100)], "Keine Steuer nach § 13b"),
    ("IE", None, [("4930", 100), ("1577", 19), ("1600", -119)], "ohne die geschuldete"),
    ("US", None, [("4930", 100), ("1576", 19), ("1600", -119)], "Deutsche Vorsteuer"),
    # Ausländischer Anbieter mit deutscher USt-IdNr.: normale Eingangsrechnung
    ("LU", "DE123456789", [("4930", 100), ("1576", 19), ("1600", -119)], "unbeteiligt"),
    # Ausgangsleistungen: das Konto entscheidet, ein Steuercode ist nicht nötig
    ("AT", "ATU12345678", [("1400", 100), ("8336", -100)], None),
    ("AT", "ATU12345678", [("1400", 100), ("8125", -100)], None),
    ("AT", None, [("1400", 100), ("8336", -100)], "USt-IdNr. des Kunden fehlt"),
    ("AT", "ATU12345678", [("1400", 100), ("8338", -100)], "Kennzahl 45"),
    ("AT", "ATU12345678", [("1400", 100), ("2650", -100)], "ohne UStVA-Kennzahl"),
    ("AT", "ATU12345678", [("1400", 119), ("8400", -100), ("1776", -19)], "Deutsche Umsatz"),
    ("AT", None, [("1400", 119), ("8400", -100), ("1776", -19)], None),
    ("CH", None, [("1400", 100), ("8338", -100)], None),
    ("CH", None, [("1400", 100), ("8336", -100)], "nur für Kunden in der EU"),
)


def test_foreign_partners(books):
    expected = {
        books.book(*lines, partner=books.partner(f"Fremde Firma {number}", country, vat_id)).id: (
            country,
            "sale" if lines[0][0] == "1400" else "purchase",
            problem,
        )
        for number, (country, vat_id, lines, problem) in enumerate(FOREIGN_CASES)
    }
    review = books.review()
    found = {item["entry"]["id"]: item for item in review["groups"]["foreign_partners"]}
    for entry_id, (country, direction, problem) in expected.items():
        if problem in (None, "unbeteiligt"):
            assert entry_id not in found, found[entry_id]
            continue
        item = found[entry_id]
        assert problem in item["problem"]
        assert (item["country"], item["direction"]) == (country, direction)
    assert review["foreign_partners_fine"] == {"purchase": 1, "sale": 4}


def test_foreign_payment_and_legal_form(books):
    foreign = books.partner("Fremde Firma", "US")
    books.book(("1600", 100), ("1200", -100), partner=foreign)  # Zahlung, keine Leistung
    books.book(("4930", 100), ("1600", -100), partner=books.partner("Sample Cloud Ltd"))
    (item,) = books.groups()["foreign_partners"]
    assert "ausländische Rechtsform" in item["sign"]


# --- Stornos -------------------------------------------------------------------------------


@pytest.mark.parametrize("recorded", [True, False])
def test_reversal_and_rebooking_of_an_asset_are_a_pair(books, recorded):
    asset = books.add(
        FixedAsset, asset_number="A-7", name="Regal", acquisition_date=date(2026, 1, 5),
        in_service_date=date(2026, 1, 5), acquisition_cost=Decimal(900), method="linear",
        useful_life_months=36, asset_account_id=books.accounts["0420"].id,
        depreciation_account_id=books.accounts["4830"].id,
    )
    old = books.book(("4830", 200), ("0420", -200), line_text="Abschreibung A-7")
    storno = books.book(
        ("0420", 200), ("4830", -200), reversal_of=old, source="storno",
        line_text="Abschreibung A-7",
    )
    if recorded:  # ältere Stornos kennen das Anlagegut nur aus dem Zeilentext
        books.add(
            DepreciationReversal, fixed_asset_id=asset.id, journal_entry_id=old.id,
            reversal_journal_entry_id=storno.id, kind="planmaessig", amount=Decimal(200),
            booked_on=DAY, reversed_on=DAY, created_by="test",
        )
    (item,) = books.groups()["reversals"]
    assert item["original"]["id"] == old.id and item["rebooking"] is None
    new = books.book(("4830", 300), ("0420", -300))
    values = {"book_value_before": Decimal(900), "book_value_after": Decimal(600)}
    books.add(
        DepreciationEntry, fixed_asset_id=asset.id, journal_entry_id=new.id, fiscal_year=2026,
        depreciation_date=DAY, amount=Decimal(300), **values,
    )
    (item,) = books.groups()["reversals"]
    assert item["reversal"]["id"] == storno.id
    assert item["asset"]["number"] == "A-7"
    assert item["rebooking"]["id"] == new.id and item["rebooking"]["amount"] == "300.00"
    text = render_report(
        books.db, 1, {"summary": "Fertig."}, proposals=[], overviews=["buchungspruefung"]
    )
    assert "### Vom Programm geprüft" in text


def test_next_years_depreciation_is_no_rebooking(books):
    asset = books.add(
        FixedAsset, asset_number="A-8", name="Tisch", acquisition_date=date(2025, 1, 5),
        in_service_date=date(2025, 1, 5), acquisition_cost=Decimal(900), method="linear",
        useful_life_months=36, asset_account_id=books.accounts["0420"].id,
        depreciation_account_id=books.accounts["4830"].id,
    )
    old = books.book(
        ("4830", 300), ("0420", -300), line_text="Abschreibung A-8", day=date(2025, 12, 31)
    )
    books.book(
        ("0420", 300), ("4830", -300), reversal_of=old, source="storno",
        line_text="Abschreibung A-8",
    )
    new = books.book(("4830", 300), ("0420", -300), day=date(2026, 12, 31))
    values = {"book_value_before": Decimal(600), "book_value_after": Decimal(300)}
    books.add(
        DepreciationEntry, fixed_asset_id=asset.id, journal_entry_id=new.id, fiscal_year=2026,
        depreciation_date=new.entry_date, amount=Decimal(300), **values,
    )
    (item,) = books.groups()["reversals"]
    assert item["asset"]["number"] == "A-8" and item["rebooking"] is None


# --- Zeitraum, REST, MCP, Seite ------------------------------------------------------------


def test_review_period():
    today = date(2026, 12, 31)
    assert review_period(None, None, today=today) == (date(2026, 11, 1), today)
    with pytest.raises(BookingReviewError):
        review_period(today, date(2026, 1, 1))
    with pytest.raises(BookingReviewError):
        review_period(date(2024, 1, 1), today)


def test_review_covers_all_entries_and_fits_for_a_model(app, books):  # noqa: F811
    many(books)
    for index in range(40):
        books.book(
            ("4930", 1000 + index), ("1600", -1000 - index), text="Rechnung unbekannt " * 9,
            partner=books.partner("Fremde Firma mit langem Namen " * 3 + str(index), "US"),
        )
    books.db.commit()
    base = "/booking-review?company_id=1&date_from=2026-11-01&date_to=2026-12-31"
    overview = api(app, "GET", base).get_json()
    assert json_chars(overview) < TOOL_RESULT_LLM_LIMIT
    assert overview["entries_checked"] == 160
    assert overview["totals"]["missing_documents"] == 160
    assert overview["totals"]["foreign_partners"] == 40
    assert {"missing_documents", "foreign_partners"} <= set(overview["more"])
    seen, offset = [], 0
    while offset is not None:
        page = api(app, "GET", f"{base}&group=missing_documents&offset={offset}").get_json()
        assert json_chars(page) < TOOL_RESULT_LLM_LIMIT
        seen += [item["id"] for item in page["items"]]
        offset = page["next_offset"]
    assert len(set(seen)) == 160


def test_review_page_of_an_empty_company(books):
    review = books.review()
    assert review["entries_checked"] == 0
    page = review_page(review)
    assert page["totals"] == dict.fromkeys(GROUPS, 0) and page["more"] == []
    with pytest.raises(BookingReviewError):
        review_page(review, group="erfunden")


@pytest.mark.parametrize(
    ("query", "status"),
    [
        ("", 400),
        ("?company_id=2", 404),  # anderer Mandant
        ("?company_id=1&date_from=gestern", 400),
        ("?company_id=1&date_from=2026-12-01&date_to=2026-01-01", 400),
        ("?company_id=1&group=erfunden", 400),
        ("?company_id=1", 200),
    ],
)
def test_review_api_validation(app, query, status):  # noqa: F811
    assert api(app, "GET", f"/booking-review{query}").status_code == status


def test_review_over_mcp(app, books):  # noqa: F811
    many(books, 3)
    response = api(
        app, "POST", "/mcp/call",
        json={
            "method": "tools/call",
            "params": {
                "name": "get_booking_review",
                "arguments": {"company_id": 1, "date_to": "2026-12-31", "limit": 2},
            },
        },
    )
    result = json.loads(response.get_json()["result"]["content"][0]["text"])
    assert result["totals"]["missing_documents"] == 3
    assert len(result["missing_documents"]) == 2 and result["more"] == ["missing_documents"]


def test_review_page_renders(app, books):  # noqa: F811
    paper = books.partner("Papierhaus <b>Beispiel</b>", "US")
    for _ in range(2):
        books.book(("4930", 100), ("1600", -100), partner=paper)
    storno = books.book(("1600", 7), ("4930", -7), source="storno")
    storno.reversal_of_id = books.book(("4930", 7), ("1600", -7)).id
    books.db.commit()
    client = browser(app)
    url = "/buchungspruefung?company_id=1&date_from=2026-11-01&date_to=2026-12-31"
    html = client.get(url).get_data(as_text=True)
    assert "Geprüft: 4 Buchungen vom 01.11.2026 bis 31.12.2026." in html
    assert "gleiche Konten und Beträge" in html and "Keine Steuer nach § 13b" in html
    assert "<b>Beispiel</b>" not in html
    wrong = client.get("/buchungspruefung?company_id=1&date_from=2026-12-01&date_to=2026-01-01")
    assert "liegt nach seinem Ende" in wrong.get_data(as_text=True)
    assert "Buchungsprüfung" in client.get("/").get_data(as_text=True)


# --- Was der Agent gesehen hat -------------------------------------------------------------


def test_view_result_counts_only_complete_records():
    rows = [{"id": number, "text": "x" * 20} for number in range(10)]
    text = json.dumps({"a": [1, 2], "entries": rows, "total": 50}, separators=(",", ":"))
    full = view_result(text, len(text))
    assert (full.truncated, full.shown, full.total) == (False, 10, 50)
    end_of_third = text.index('{"id":3')
    assert view_result(text, end_of_third - 1).shown == 3
    assert view_result(text, end_of_third - 2).shown == 2
    assert "2 von 50 Einträgen" in view_result(text, end_of_third - 2).note()
    bare = json.dumps(rows, separators=(",", ":"), ensure_ascii=False)
    assert view_result(bare, len(bare)).shown == 10
    assert view_result("kein JSON", 3).truncated and view_result("kein JSON", 3).items == ()


def view(ids, *, shown=None, total=None):
    rows = [{"id": number} for number in ids]
    text = json.dumps({"rows": rows, "total": total or len(rows)}, separators=(",", ":"))
    limit = len(text) if shown is None else text.index("]") - (len(rows) - shown) * 9
    return view_result(text, limit)


def test_coverage_adds_up_pages_and_narrower_queries():
    coverage = ReadCoverage()
    filters = {"company_id": 1, "date_from": "2026-11-01", "date_to": "2026-11-30"}
    coverage.record("list_journal_entries", filters, view(range(10, 20), total=20))
    assert coverage.report_note().startswith(
        "**Unvollständige Datenbasis:** Der Agent hat nur gelesen: 10 von 20 Buchungen "
        "(01.11.2026 bis 30.11.2026)."
    )
    coverage.record(
        "list_journal_entries", {**filters, "offset": 10, "compact": True},
        view(range(20, 30), total=20),
    )
    assert coverage.gaps() == [] and coverage.report_note() is None
    # Abgeschnitten, der Rest kommt über eine engere Abfrage
    coverage.record("list_documents", {}, view(range(10, 20), shown=4))
    assert coverage.gaps()[0].text() == "4 von 10 Belegen"
    coverage.record("list_documents", {"category_id": 3}, view(range(14, 20)))
    assert coverage.gaps() == []
    # Nachschlagen ist kein Prüfen
    coverage.record("list_accounts", {}, view(range(10, 20), shown=2, total=500))
    assert coverage.gaps() == []


def test_agent_reads_everything_page_by_page(app, books, monkeypatch):  # noqa: F811
    monkeypatch.setattr(review_module, "DEFAULT_DAYS", 400)
    many(books)
    call = {"date_from": "2026-11-01", "date_to": "2026-12-31", "compact": True}
    steps = [[("get_booking_review", {})], [("list_journal_entries", call)]]
    # Wie ein Modell: weiter mit next_offset aus der Antwort
    offset = 0
    while True:
        page = api(
            app, "GET",
            "/journal-entries?company_id=1&compact=1&date_from=2026-11-01&date_to=2026-12-31"
            f"&offset={offset}",
        ).get_json()
        offset = page["next_offset"]
        if offset is None:
            break
        steps.append([("list_journal_entries", {**call, "offset": offset})])
    model = FakeModel(*steps, "Keine Auffälligkeiten.")
    result = run(app, model, agent="buchungspruefung")
    assert result["report"].startswith("Keine Auffälligkeiten.")
    assert "Unvollständige Datenbasis" not in result["report"]
    assert "Grundlage: alle 120 Buchungen" in result["report"]
    assert "| Ohne Beleg, Beleg zu erwarten | 120 |" in result["report"]
    assert not any("gekürzt" in output for output in model.tool_outputs())


def test_incomplete_reading_is_sent_back_once_and_then_stated(app, books):  # noqa: F811
    """Der Fall aus dem ersten echten Lauf: alles am selben Tag, viermal dieselbe Abfrage."""
    many(books)
    call = ("list_journal_entries", {"date_from": "2026-11-20", "date_to": "2026-11-20"})
    full = ("list_journal_entries", {**call[1], "limit": 500})
    claim = "Im ganzen Zeitraum gibt es keine Doppelbuchungen."
    model = FakeModel([full], [full], claim, claim)
    result = run(app, model, agent="buchungspruefung")
    first, second, third = model.tool_outputs()
    assert "Vollständig zu sehen sind" in first and "von 120 Einträgen" in first
    assert "hast du schon gestellt" in second and len(second) < 500
    assert "Bericht noch nicht angenommen" in third and "von 120 Buchungen" in third
    note, rest = result["report"].split("\n\n", 1)
    assert note.startswith("**Unvollständige Datenbasis:** Der Agent hat nur gelesen: ")
    shown = int(note.split("gelesen: ")[1].split(" von 120 Buchungen (20.11.2026 bis")[0])
    assert 0 < shown < 30
    assert rest.startswith(claim)


def test_note_is_set_for_a_plain_text_report_too(app, books):  # noqa: F811
    many(books, 30)
    model = FakeModel(
        [("list_journal_entries", {"limit": 5})], Plain("Alles gut."), Plain("Alles gut.")
    )
    report = run(app, model, agent="buchungspruefung")["report"]
    assert "5 von 30 Buchungen" in report.split("\n\n")[0] and report.endswith("Alles gut.")


def test_no_second_chance_without_calls_left(app, books):  # noqa: F811
    many(books, 30)
    app.config["AGENT_MAX_TOOL_CALLS"] = 1
    model = FakeModel([("list_journal_entries", {"limit": 5})], "Fertig.")
    report = run(app, model, agent="buchungspruefung")["report"]
    assert "5 von 30 Buchungen" in report.split("\n\n")[0]


def test_task_of_the_agent_names_the_program_checks():
    template = service.TEMPLATES_BY_KEY["buchungspruefung"]
    assert template.overviews == ("buchungspruefung",)
    assert "get_booking_review" in template.instructions and "compact" in template.instructions
