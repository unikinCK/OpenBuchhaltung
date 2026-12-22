"""Die gewählte Gesellschaft bleibt in der Oberfläche erhalten (kein Sprung auf die erste)."""

from __future__ import annotations

import re
from pathlib import Path
from types import SimpleNamespace

import pytest

from app import create_app
from app.auth import hash_password
from app.web.helpers import COMPANY_COOKIE
from domain.models import Account, Company, Tenant, User

SELECTED = re.compile(r'<option value="(\d+)" selected>')


@pytest.fixture
def books(tmp_path: Path):
    app = create_app(
        {
            "TESTING": True,
            "CSRF_PROTECT": False,
            "DATABASE_URL": f"sqlite+pysqlite:///{tmp_path / 'auswahl.db'}",
            "DOCUMENT_UPLOAD_DIR": str(tmp_path / "docs"),
        }
    )
    with app.extensions["db_session_factory"]() as session:
        # Wie im Betrieb: Zwei Mandanten, die nicht gemeinte Gesellschaft steht vorn.
        first_tenant, second_tenant = Tenant(name="A"), Tenant(name="Z")
        session.add_all([first_tenant, second_tenant])
        session.flush()
        first = Company(tenant_id=first_tenant.id, name="Alpha GmbH", currency_code="EUR")
        second = Company(tenant_id=second_tenant.id, name="Zeta GmbH", currency_code="EUR")
        session.add_all([first, second])
        session.flush()
        account = Account(
            tenant_id=second_tenant.id,
            company_id=second.id,
            code="1200",
            name="Bank",
            account_type="asset",
        )
        session.add(account)
        for username, tenant_id in (("global", None), ("nur-alpha", first_tenant.id)):
            session.add(
                User(
                    username=username,
                    password_hash=hash_password("geheim123"),
                    role="Admin",
                    tenant_id=tenant_id,
                )
            )
        session.commit()
        return SimpleNamespace(
            app=app, first=first.id, second=second.id, account=account.id
        )


def _login(client, username: str = "global"):
    client.post("/auth/login", data={"username": username, "password": "geheim123"})


@pytest.fixture
def client(books):
    client = books.app.test_client()
    _login(client)
    return client


def _shown(client, path: str = "/") -> int:
    """Im Umschalter der Kopfzeile ausgewählte Gesellschaft."""
    response = client.get(path, follow_redirects=True)
    assert response.status_code == 200
    bar = response.get_data(as_text=True).split('id="company-select"', 1)[1]
    return int(SELECTED.search(bar.split("</select>", 1)[0]).group(1))


def test_first_company_without_any_choice(books, client):
    assert _shown(client) == books.first


@pytest.mark.parametrize("path", ["/", "/buchungen", "/audit-log", "/buchungen?company_id=999"])
def test_choice_survives_pages_without_company(books, client, path):
    assert _shown(client, f"/bank?company_id={books.second}") == books.second
    assert _shown(client, path) == books.second


def test_choice_can_be_changed_back(books, client):
    _shown(client, f"/?company_id={books.second}")
    assert _shown(client, f"/?company_id={books.first}") == books.first
    assert _shown(client) == books.first


def test_choice_survives_pages_without_switcher(books, client):
    _shown(client, f"/?company_id={books.second}")
    page = client.get("/verwaltung/mcp-server")
    assert page.status_code == 200
    assert client.get("/auth/password").status_code == 200
    assert _shown(client) == books.second


def test_choice_survives_new_login(books, client):
    _shown(client, f"/?company_id={books.second}")
    client.post("/auth/logout")
    _login(client)
    assert _shown(client) == books.second


def test_detail_page_sets_the_shown_company(books, client):
    with books.app.test_request_context():
        from flask import url_for

        path = url_for("main.account_detail_page", account_id=books.account)
    assert _shown(client, path) == books.second
    assert _shown(client) == books.second


def test_logo_link_keeps_company(books, client):
    html = client.get(f"/buchungen?company_id={books.second}").get_data(as_text=True)
    assert f'class="brand" href="/?company_id={books.second}"' in html


def test_post_render_uses_company_from_form(books, client):
    """Zweiter Tab mit anderer Gesellschaft: Das Formular entscheidet, nicht der Cookie."""
    _shown(client, f"/?company_id={books.first}")
    response = client.post("/lohn/lohnsteuer-rechner", data={"company_id": str(books.second)})
    assert response.status_code == 200
    bar = response.get_data(as_text=True).split('id="company-select"', 1)[1]
    assert int(SELECTED.search(bar).group(1)) == books.second


def test_foreign_company_is_never_selected(books):
    client = books.app.test_client()
    _login(client, "nur-alpha")
    client.set_cookie(COMPANY_COOKIE, str(books.second))
    for response in (
        client.get("/"),
        client.post("/lohn/lohnsteuer-rechner", data={"company_id": str(books.second)}),
    ):
        html = response.get_data(as_text=True)
        assert response.status_code == 200
        assert "Alpha GmbH" in html
        assert "Zeta GmbH" not in html
        assert f"company_id={books.second}" not in html
        assert f'name="company_id" value="{books.second}"' not in html


def test_cookie_attributes(books, client):
    response = client.get(f"/?company_id={books.second}")
    cookie = next(
        value
        for value in response.headers.getlist("Set-Cookie")
        if value.startswith(f"{COMPANY_COOKIE}=")
    )
    assert "HttpOnly" in cookie and "SameSite=Lax" in cookie and "Max-Age=" in cookie
    # Unverändert: kein erneutes Setzen bei jedem Aufruf.
    again = client.get(f"/?company_id={books.second}")
    assert not any(COMPANY_COOKIE in value for value in again.headers.getlist("Set-Cookie"))
