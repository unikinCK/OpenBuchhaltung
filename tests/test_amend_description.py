"""Buchungstext offener Buchungen berichtigen (Service, API, MCP, UI)."""

from __future__ import annotations

from pathlib import Path

import pytest
from sqlalchemy import select

from app.services.mcp_server import TOOLS_BY_NAME
from domain.models import AuditLog, JournalEntry
from tests.test_amend_controlling import _amend, _app, _setup


def _events(app) -> list[dict]:
    with app.extensions["db_session_factory"]() as session:
        return list(
            session.execute(
                select(AuditLog.payload)
                .where(AuditLog.entity_type == "journal_entry", AuditLog.action == "amended")
                .order_by(AuditLog.id)
            ).scalars()
        )


def _message(response) -> str:
    assert response.status_code == 422, response.get_json()
    return response.get_json()["details"][0]["message"]


def _set_text(app, entry_id: int, text: str) -> None:
    with app.extensions["db_session_factory"]() as session:
        session.get(JournalEntry, entry_id).description = text
        session.commit()


def test_description_changes_only_the_text_and_is_logged(tmp_path: Path) -> None:
    app, client = _app(tmp_path)
    entry_id = _setup(client)["entry_id"]

    response = _amend(client, entry_id, {"description": "  Projektkosten\n Halle 2 "})

    assert response.status_code == 200, response.get_json()
    body = response.get_json()
    assert body["description"] == "Projektkosten Halle 2"
    assert body["entry_date"] == "2026-07-14"
    assert [(line["account_code"], line["debit_amount"]) for line in body["lines"]] == [
        ("0700", "1000.00"),
        ("1200", "0.00"),
    ]
    events = _events(app)
    assert len(events) == 1
    assert events[0]["description"] == {"old": "Projektkosten", "new": "Projektkosten Halle 2"}
    assert "partners" not in events[0]

    # Gleicher Text: kein weiterer Protokolleintrag.
    assert _amend(client, entry_id, {"description": "Projektkosten Halle 2"}).status_code == 200
    assert len(_events(app)) == 1


def test_description_is_validated_and_locked_after_finalizing(tmp_path: Path) -> None:
    app, client = _app(tmp_path)
    entry_id = _setup(client)["entry_id"]

    for value in ("", "   ", None, 5):
        assert "non-empty string" in _message(_amend(client, entry_id, {"description": value}))
    assert "höchstens 500" in _message(_amend(client, entry_id, {"description": "x" * 501}))
    assert _amend(client, entry_id, {"description": "x" * 500}).status_code == 200

    assert client.post(f"/api/v1/journal-entries/{entry_id}/finalize").status_code == 200
    assert "festgeschrieben" in _message(_amend(client, entry_id, {"description": "Neu"}))
    assert len(_events(app)) == 1


@pytest.mark.parametrize("text", ["E-Rechnung RE-1 (Muster GmbH)", "e-rechnung re-1 ("])
def test_description_of_an_imported_einvoice_stays(tmp_path: Path, text: str) -> None:
    app, client = _app(tmp_path)
    data = _setup(client)
    entry_id = data["entry_id"]
    _set_text(app, entry_id, text)

    assert "erkennt der Import" in _message(_amend(client, entry_id, {"description": "Neu"}))

    # Die übrigen Nachträge gehen weiter, auch wenn das Formular den Text nicht anbietet.
    page = client.get(f"/buchungen/{entry_id}").get_data(as_text=True)
    assert 'name="description"' not in page
    assert "erkennt der Import" in page
    unit = {"line_number": 1, "cost_center_id": data["cost_center"]["id"]}
    assert _amend(client, entry_id, {"description": text, "lines": [unit]}).status_code == 200
    assert "description" not in _events(app)[0]


def test_mcp_schema_offers_the_description() -> None:
    schema = TOOLS_BY_NAME["amend_journal_entry"].input_schema
    assert schema["properties"]["description"]["type"] == "string"
    assert schema["required"] == ["journal_entry_id"]


def test_detail_page_changes_the_description(tmp_path: Path) -> None:
    app, client = _app(tmp_path)
    entry_id = _setup(client)["entry_id"]
    page = client.get(f"/buchungen/{entry_id}").get_data(as_text=True)
    assert 'name="description"' in page and 'value="Projektkosten"' in page

    url = f"/buchungen/{entry_id}/ergaenzen"
    response = client.post(url, data={"description": "Projekt <Halle>"}, follow_redirects=True)
    page = response.get_data(as_text=True)
    assert "wurde geändert" in page
    assert "Buchungstext: „Projektkosten“ → „Projekt &lt;Halle&gt;“" in page

    page = client.post(url, data={"description": " "}, follow_redirects=True).get_data(
        as_text=True
    )
    assert "darf nicht leer sein" in page
    assert len(_events(app)) == 1


def test_multiline_text_survives_saving_other_fields(tmp_path: Path) -> None:
    """Das Textfeld ist einzeilig; Speichern ohne Textänderung darf den Text nicht umschreiben."""
    app, client = _app(tmp_path)
    entry_id = _setup(client)["entry_id"]
    _set_text(app, entry_id, "Zeile 1\nZeile 2")
    assert 'value="Zeile 1 Zeile 2"' in client.get(f"/buchungen/{entry_id}").get_data(
        as_text=True
    )

    client.post(
        f"/buchungen/{entry_id}/ergaenzen",
        data={"description": "Zeile 1 Zeile 2", "service_date": "2026-07-01"},
    )

    events = _events(app)
    assert len(events) == 1 and "description" not in events[0]
    with app.extensions["db_session_factory"]() as session:
        assert session.get(JournalEntry, entry_id).description == "Zeile 1\nZeile 2"
