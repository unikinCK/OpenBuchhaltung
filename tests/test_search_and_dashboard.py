"""Suche/Filter der Massendaten-Seiten und Dashboard-Aufgabenkacheln."""

from __future__ import annotations

import re
from datetime import date, timedelta
from decimal import Decimal
from io import StringIO
from pathlib import Path

from app import create_app
from app.auth import hash_password
from app.services.bank_import import import_bank_csv
from app.services.journal_entries import (
    JournalEntryInput,
    JournalLineInput,
    create_journal_entry,
)
from app.services.open_items import OpenItemInput, create_open_item
from domain.models import Account, Company, Tenant, User


def _create_app(tmp_path: Path):
    return create_app(
        {
            "TESTING": True,
            "DATABASE_URL": f"sqlite+pysqlite:///{tmp_path / 'search.db'}",
        }
    )


def _seed(app):
    with app.extensions["db_session_factory"]() as session:
        tenant = Tenant(name="Such Tenant")
        company = Company(name="Such GmbH", currency_code="EUR", tenant=tenant)
        session.add_all([tenant, company])
        session.flush()
        bank = Account(
            tenant_id=tenant.id,
            company_id=company.id,
            code="1200",
            name="Bank",
            account_type="asset",
        )
        rent = Account(
            tenant_id=tenant.id,
            company_id=company.id,
            code="4200",
            name="Miete",
            account_type="expense",
        )
        receivable = Account(
            tenant_id=tenant.id,
            company_id=company.id,
            code="1400",
            name="Forderungen",
            account_type="asset",
        )
        session.add_all([bank, rent, receivable])
        session.add(
            User(
                username="sucher",
                password_hash=hash_password("passwort"),
                role="Admin",
                tenant_id=None,
            )
        )
        session.flush()

        import_bank_csv(
            session=session,
            company_id=company.id,
            bank_account_id=bank.id,
            csv_stream=StringIO(
                "Buchungstag;Verwendungszweck;Betrag\n"
                "05.07.2026;Miete Juli;-595,00\n"
                "06.07.2026;Serverkosten;-49,00\n"
            ),
            changed_by="seed",
        )
        create_journal_entry(
            session=session,
            payload=JournalEntryInput(
                company_id=company.id,
                entry_date=date(2026, 7, 6),
                description="Servermiete Juli",
                status="posted",
                changed_by="seed",
                lines=[
                    JournalLineInput(rent.id, Decimal("49.00"), Decimal("0.00")),
                    JournalLineInput(bank.id, Decimal("0.00"), Decimal("49.00")),
                ],
            ),
        )
        create_open_item(
            session=session,
            payload=OpenItemInput(
                company_id=company.id,
                account_id=receivable.id,
                item_type="receivable",
                reference="RE-77",
                counterparty="Kunde Überfällig",
                entry_date=date.today() - timedelta(days=40),
                due_date=date.today() - timedelta(days=10),
                amount=Decimal("100.00"),
                changed_by="seed",
            ),
        )
        session.commit()
        return company.id


def _login(app):
    client = app.test_client()
    client.post("/auth/login", data={"username": "sucher", "password": "passwort"})
    return client


def test_bank_page_filters_by_query_and_date(tmp_path):
    app = _create_app(tmp_path)
    company_id = _seed(app)
    client = _login(app)

    filtered = client.get(f"/bank?company_id={company_id}&q=Server")
    assert filtered.status_code == 200
    assert "Serverkosten".encode() in filtered.data
    assert "Miete Juli".encode() not in filtered.data

    dated = client.get(f"/bank?company_id={company_id}&date_to=2026-07-05")
    assert "Miete Juli".encode() in dated.data
    assert "Serverkosten".encode() not in dated.data


def test_journal_and_open_items_filter_by_query(tmp_path):
    app = _create_app(tmp_path)
    company_id = _seed(app)
    client = _login(app)

    journal = client.get(f"/buchungen?company_id={company_id}&q=Servermiete")
    assert "Servermiete Juli".encode() in journal.data

    no_hit = client.get(f"/buchungen?company_id={company_id}&q=NichtVorhanden")
    assert "Servermiete Juli".encode() not in no_hit.data

    opos = client.get(f"/offene-posten?company_id={company_id}&q=RE-77")
    assert b"RE-77" in opos.data
    opos_none = client.get(f"/offene-posten?company_id={company_id}&q=RE-99")
    assert b"RE-77" not in opos_none.data


def test_bank_api_supports_query_filter(tmp_path):
    app = _create_app(tmp_path)
    company_id = _seed(app)
    client = _login(app)

    response = client.get(f"/api/v1/bank-transactions?company_id={company_id}&q=Server")
    assert response.status_code == 200
    body = response.get_json()
    assert body["total"] == 1
    assert body["transactions"][0]["purpose"] == "Serverkosten"

    bad_date = client.get(
        f"/api/v1/bank-transactions?company_id={company_id}&date_from=kein-datum"
    )
    assert bad_date.status_code == 400


def test_dashboard_shows_open_task_tiles(tmp_path):
    app = _create_app(tmp_path)
    company_id = _seed(app)
    client = _login(app)

    response = client.get(f"/?company_id={company_id}")
    assert response.status_code == 200
    page = response.data.decode()
    assert "Offene Aufgaben" in page
    assert "Unverbuchte Bankumsätze" in page
    assert "Überfällige offene Posten" in page
    # Ein offener Umsatz ist verbucht? Nein: beide offen; ein OPOS überfällig.
    with app.extensions["db_session_factory"]() as session:
        from app.services.dashboard import open_task_counts

        tasks = open_task_counts(session, company_id)
    assert tasks["open_bank_transactions"] == 2
    assert tasks["overdue_open_items"] == 1
    assert tasks["unlinked_documents"] == 0
    assert tasks["pending_match_suggestions"] == 0


def test_dashboard_api_summarizes_tasks_banks_and_result(tmp_path):
    app = _create_app(tmp_path)
    company_id = _seed(app)
    client = _login(app)

    response = client.get(f"/api/v1/dashboard?company_id={company_id}&as_of=2026-07-31")
    assert response.status_code == 200
    body = response.get_json()
    assert body["as_of"] == "2026-07-31"
    assert body["tasks"]["open_bank_transactions"] == 2
    assert body["tasks"]["overdue_open_items"] == 1

    [bank] = body["bank_accounts"]
    assert bank["account_code"] == "1200"
    assert bank["book_balance"] == "-49.00"
    assert bank["statement_total"] == "-644.00"
    assert bank["open_transactions"] == 2
    assert bank["latest_booking_date"] == "2026-07-06"

    assert body["income_statement"]["total_expense"] == "49.00"
    assert body["income_statement"]["net_income"] == "-49.00"
    assert set(body["balance_sheet"]) == {"total_assets", "total_liabilities_and_equity"}

    before = client.get(f"/api/v1/dashboard?company_id={company_id}&as_of=2026-07-05")
    assert before.get_json()["income_statement"]["total_expense"] == "0.00"

    assert client.get("/api/v1/dashboard").status_code == 400
    assert client.get(f"/api/v1/dashboard?company_id={company_id}&as_of=x").status_code == 400
    assert client.get("/api/v1/dashboard?company_id=999").status_code == 404


def test_dashboard_api_adds_months_deadlines_and_liquid_funds(tmp_path):
    app = _create_app(tmp_path)
    company_id = _seed(app)
    client = _login(app)

    body = client.get(f"/api/v1/dashboard?company_id={company_id}&as_of=2026-07-31").get_json()
    # Bisherige Felder bleiben, die neuen kommen dazu.
    assert {"tasks", "bank_accounts", "income_statement", "balance_sheet"} <= set(body)
    assert [row["month"] for row in body["monthly"]][:2] == ["2026-01", "2026-02"]
    assert len(body["monthly"]) == 12
    revenue = sum(Decimal(row["revenue"]) for row in body["monthly"])
    expense = sum(Decimal(row["expense"]) for row in body["monthly"])
    # as_of liegt nach der letzten Buchung: Die Monate ergeben zusammen das Ergebnis.
    assert revenue == Decimal(body["income_statement"]["total_revenue"])
    assert expense == Decimal(body["income_statement"]["total_expense"])
    assert Decimal(body["liquid_funds"]) == sum(
        Decimal(row["book_balance"]) for row in body["bank_accounts"]
    )
    assert body["previous_income_statement"] is None  # im Vorjahr nichts gebucht
    assert isinstance(body["deadlines"], list)
    for item in body["deadlines"]:
        assert {"kind", "title", "period", "due_date", "days_left", "overdue"} <= set(item)


def test_dashboard_page_shows_only_open_tasks_and_new_sections(tmp_path):
    app = _create_app(tmp_path)
    company_id = _seed(app)
    client = _login(app)

    page = client.get(f"/?company_id={company_id}").data.decode()
    assert "Liquide Mittel" in page
    assert "Nächste Fristen" in page
    assert "Bank und Kasse" in page
    assert "Erträge und Aufwendungen je Monat" in page
    # Bereiche ohne offene Punkte stehen nicht mehr als eigene Kachel da.
    assert "Unverknüpfte Belege" not in page
    assert "ohne offene Punkte" in page


def test_navigation_groups_and_header_tools(tmp_path):
    app = _create_app(tmp_path)
    company_id = _seed(app)
    client = _login(app)

    page = client.get(f"/?company_id={company_id}").data.decode()
    labels = re.findall(
        r'<button type="button" class="nav-group-label"[^>]*>\s*([^<\s][^<]*?)\s*<', page
    )
    assert labels[:7] == [
        "Buchen", "Belege", "Zahlungen", "Anlagen &amp; Lohn", "Abschluss", "Steuern", "KI",
    ]
    assert "Steuern &amp; Berichte" not in page and "Bank &amp; OPOS" not in page
    assert "data-search-open" in page
    assert f'data-search-url="/suche?company_id={company_id}"' in page
    assert 'class="company-bar"' not in page


def test_every_navigation_endpoint_exists(tmp_path):
    from app.web.navigation import ADMIN_ITEMS, NAV_GROUPS

    app = _create_app(tmp_path)
    endpoints = [endpoint for _, items in NAV_GROUPS for endpoint, _ in items]
    endpoints += [endpoint for endpoint, _ in ADMIN_ITEMS]
    assert len(endpoints) == len(set(endpoints))
    missing = [endpoint for endpoint in endpoints if endpoint not in app.view_functions]
    assert not missing


def test_quick_search_finds_pages_accounts_and_entries(tmp_path):
    app = _create_app(tmp_path)
    company_id = _seed(app)
    client = _login(app)

    def search(query: str) -> list[dict]:
        response = client.get("/suche", query_string={"company_id": company_id, "q": query})
        assert response.status_code == 200
        return response.get_json()["results"]

    pages = search("bilanz")
    assert {"Steuerbilanz", "E-Bilanz", "Eröffnungsbilanz"} <= {
        item["label"] for item in pages if item["kind"] == "Seite"
    }
    assert all(f"company_id={company_id}" in item["url"] for item in pages)
    # Der Gruppenname findet alle Seiten der Gruppe.
    assert "UStVA" in {item["label"] for item in search("steuern")}

    entries = [item for item in search("Servermiete") if item["kind"] == "Buchung"]
    assert entries and entries[0]["url"].startswith("/buchungen/")

    with app.extensions["db_session_factory"]() as session:
        from domain.models import Account

        account = session.query(Account).filter_by(company_id=company_id).first()
    hits = [item for item in search(account.code) if item["kind"] == "Konto"]
    assert any(item["url"] == f"/konten/{account.id}" for item in hits)

    assert search("") == []
    assert search("%") == []  # Platzhalter werden wörtlich gesucht
    # Ein Zeichen reicht nur für Seiten, nicht für die Datenbank.
    assert all(item["kind"] == "Seite" for item in search("a"))


def test_quick_search_needs_login_and_stays_in_tenant(tmp_path):
    app = _create_app(tmp_path)
    company_id = _seed(app)
    assert app.test_client().get(f"/suche?company_id={company_id}&q=Servermiete").status_code in (
        302,
        401,
    )
    # Eine unbekannte Gesellschaft fällt auf die eigene zurück, nie auf eine fremde.
    client = _login(app)
    results = client.get("/suche?company_id=99999&q=Servermiete").get_json()["results"]
    assert all(item["kind"] != "Buchung" or "/buchungen/" in item["url"] for item in results)
