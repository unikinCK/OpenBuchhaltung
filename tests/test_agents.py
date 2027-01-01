"""Agenten (ADR-017): Läufe, Vorschläge, Rechte, Zeitplan, UI, REST und MCP."""

from __future__ import annotations

import json
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from unittest.mock import patch

import pytest

from app import create_app
from app.auth import hash_api_token, hash_password
from app.services import agents as service
from app.services.agent_catalog import AGENT_TEMPLATES
from app.services.chat import CHAT_TOOL_GROUPS, chat_tool_blocked
from app.services.chat_llm import ChatLLMError
from app.services.mcp_server import TOOLS_BY_NAME
from domain.models import (
    Account,
    Agent,
    AgentProposal,
    AgentRun,
    AuditLog,
    BankTransaction,
    ChatConversation,
    Company,
    FiscalYear,
    OpenItem,
    TaxLedgerClosing,
    Tenant,
    User,
)


class Plain(str):
    """Antwort als Text, ohne den Bericht über das Werkzeug abzugeben."""


class FakeModel:
    """Spielt vorgegebene Antworten ab: Bericht als Text oder Liste von ``(werkzeug, argumente)``.

    Ein Text geht als Bericht über ``submit_report``; ``Plain`` und Leeres als reine Textantwort.
    """

    def __init__(self, *steps):
        self.steps = list(steps)
        self.payloads: list[dict] = []

    def __call__(self, endpoint_url, payload, *, api_key=None, timeout=None, on_event=None):
        self.payloads.append(json.loads(json.dumps(payload)))
        step = self.steps.pop(0)
        if isinstance(step, Exception):
            raise step
        if callable(step):
            step = step()
        if isinstance(step, str) and step.strip() and not isinstance(step, Plain):
            step = [("submit_report", {"summary": step})]
        if isinstance(step, str):
            content = [{"type": "output_text", "text": step}]
            return {"output": [{"type": "message", "role": "assistant", "content": content}]}
        return {
            "output": [
                {
                    "type": "function_call",
                    "name": name,
                    "arguments": json.dumps(arguments),
                    "call_id": f"call_{len(self.payloads)}_{index}",
                }
                for index, (name, arguments) in enumerate(step)
            ]
        }

    def tool_outputs(self) -> list[str]:
        return [
            item["output"]
            for item in self.payloads[-1]["input"]
            if item.get("type") == "function_call_output"
        ]


@pytest.fixture()
def app(tmp_path, monkeypatch):
    app = create_app(
        {
            "TESTING": True,
            "DATABASE_URL": f"sqlite+pysqlite:///{tmp_path / 'agents.db'}",
            "CHAT_LLM_ENDPOINT_URL": "http://llm.test/v1/responses",
            "CHAT_LLM_MODEL": "test-model",
        }
    )
    # Läufe im Test sofort und im selben Thread ausführen.
    monkeypatch.setattr(service, "_start_thread", lambda target: target())
    with app.extensions["db_session_factory"]() as session:
        for number, name in enumerate(("Erste GmbH", "Zweite GmbH"), start=1):
            tenant = Tenant(name=f"Mandant {number}")
            company = Company(name=name, currency_code="EUR", tenant=tenant)
            session.add(company)
            session.flush()
            common = {"tenant_id": tenant.id, "company_id": company.id}
            bank = Account(code="1200", name="Bank", account_type="asset", **common)
            phone = Account(code="4920", name="Telefon", account_type="expense", **common)
            session.add_all([bank, phone])
            session.flush()
            session.add(
                BankTransaction(
                    bank_account_id=bank.id,
                    booking_date=date(2026, 12, 1),
                    amount=Decimal("-59.90"),
                    purpose="Rechnung 4711",
                    counterparty="Telefon AG",
                    dedup_hash=f"hash-{number}",
                    **common,
                )
            )
            for role in ("Buchhalter", "Pruefer"):
                username = f"{role.lower()}{number}"
                session.add(
                    User(
                        username=username,
                        password_hash=hash_password("geheim12345"),
                        role=role,
                        tenant_id=tenant.id,
                        api_token_hash=hash_api_token(username),
                    )
                )
        session.add(
            User(
                username="chef",
                password_hash=hash_password("geheim12345"),
                role="Admin",
                api_token_hash=hash_api_token("chef"),
            )
        )
        session.commit()
    return app


def db(app):
    return app.extensions["db_session_factory"]()


def api(app, method, path, *, user="buchhalter1", **kwargs):
    return app.test_client().open(
        f"/api/v1{path}",
        method=method,
        headers={"Authorization": f"Bearer {user}"},
        **kwargs,
    )


def browser(app, username="buchhalter1"):
    client = app.test_client()
    client.post("/auth/login", data={"username": username, "password": "geheim12345"})
    return client


def run(app, model, *, agent="belegabgleich", user="buchhalter1", company_id=1):
    with patch("app.services.chat_llm._post_json", model):
        response = api(
            app, "POST", f"/agents/{agent}/run", user=user, json={"company_id": company_id}
        )
    assert response.status_code == 202, response.get_json()
    return api(
        app, "GET", f"/agent-runs/{response.get_json()['id']}?include_steps=1", user=user
    ).get_json()


def booking(company_id=1, **changes):
    offset = 2 * (company_id - 1)
    return (
        "book_bank_transaction",
        {
            "transaction_id": company_id,
            "contra_account_id": offset + 2,
            "begruendung": "Rechnung 4711 passt.",
            **changes,
        },
    )


# --- Katalog -------------------------------------------------------------------------------


def test_templates_are_consistent():
    keys = [template.key for template in AGENT_TEMPLATES]
    assert len(keys) == len(set(keys))
    assert not any(key.isdigit() for key in keys)  # Ziffern sind IDs eigener Agenten
    names = set()
    for template in AGENT_TEMPLATES:
        assert set(template.tool_groups) <= set(CHAT_TOOL_GROUPS)
        assert len(template.name) <= service.MAX_NAME_LENGTH
        assert len(template.description) <= service.MAX_DESCRIPTION_LENGTH
        assert len(template.instructions) <= service.MAX_INSTRUCTIONS_LENGTH
        names.add(template.name)
    assert len(names) == len(keys)


# Angaben und Antwortfelder von Werkzeugen, die ein Auftrag nennen darf
PARAMETERS_IN_TASKS = {"auto_post", "date_from", "missing_documents", "next_offset"}


@pytest.mark.parametrize("template", AGENT_TEMPLATES, ids=lambda template: template.key)
def test_templates_name_only_tools_the_agent_can_see(app, template):
    """Ein Auftrag, der ein unsichtbares Werkzeug nennt, liefe ins Leere."""
    with app.app_context():
        toolbox = service.AgentToolbox(
            session_factory=app.extensions["db_session_factory"],
            company_id=1,
            agent_id=0,
            tool_groups=template.tool_groups,
            allow_proposals=template.allow_proposals,
            read_user={"id": None, "username": "x", "role": "Pruefer", "tenant_id": 1},
        )
    visible = {definition["name"] for definition in toolbox.definitions}
    mentioned = {name for name in TOOLS_BY_NAME if name in template.instructions.split()}
    mentioned |= {
        word
        for word in "".join(
            char if char.isalnum() or char == "_" else " " for char in template.instructions
        ).split()
        if "_" in word and word not in PARAMETERS_IN_TASKS
    }
    assert mentioned <= visible, mentioned - visible


def test_obi_cannot_use_agent_tools():
    names = [name for name in TOOLS_BY_NAME if "agent" in name]
    assert len(names) == 13
    assert all(chat_tool_blocked(name) for name in names)


# --- Lauf und Vorschläge -------------------------------------------------------------------


def test_run_reads_collects_proposals_and_changes_nothing(app):
    model = FakeModel(
        [("list_bank_transactions", {"company_id": 1, "status": "open"})],
        [booking()],
        "**Ergebnis:** Ein Umsatz ist zuzuordnen.",
    )
    result = run(app, model)

    assert result["status"] == "done"
    assert result["report"].startswith("**Ergebnis:**")
    assert result["agent"] == "belegabgleich"
    assert result["started_by"] == "buchhalter1"
    assert [step["name"] for step in result["steps"]] == [
        "list_bank_transactions",
        "book_bank_transaction",
    ]
    assert "Telefon AG" in result["steps"][0]["result_text"]
    assert "NICHT ausgeführt" in model.tool_outputs()[1]
    assert not model.steps  # nach dem Bericht wird nicht weitergefragt

    (proposal,) = result["proposals"]
    assert proposal["status"] == "open"
    assert proposal["reason"] == "Rechnung 4711 passt."
    assert "begruendung" not in proposal["arguments"]
    # Der Freigebende sieht Klartext statt IDs.
    fields = dict(proposal["summary"]["fields"])
    assert fields["Gegenkonto"] == "4920 Telefon"
    assert fields["Bankumsatz"] == "01.12.2026, -59,90 €, Telefon AG, Rechnung 4711"

    with db(app) as session:
        assert session.get(BankTransaction, 1).status == "open"


@pytest.mark.parametrize("tool", ["close_tax_ledger_year", "reopen_tax_ledger_year"])
def test_sealing_the_tax_ledger_is_only_proposed(app, tool):
    """Auch mit „confirmed“ vom Agenten entscheidet erst der Benutzer, und nur ein Administrator."""
    with db(app) as session:
        session.add(
            FiscalYear(
                tenant_id=1, company_id=1, label="2026",
                start_date=date(2026, 1, 1), end_date=date(2026, 12, 31),
            )
        )
        session.commit()
    arguments = {"company_id": 1, "fiscal_year_id": 1, "checksum": "a" * 64, "confirmed": True}
    if tool.startswith("reopen"):
        arguments["reason"] = "Nachtrag"
    result = run(app, FakeModel([(tool, {**arguments, "begruendung": "Fertig."})], "Bericht"))
    (proposal,) = result["proposals"]
    assert proposal["status"] == "open" and proposal["arguments"]["confirmed"] is True
    refused = api(app, "POST", f"/agent-proposals/{proposal['id']}/confirm").get_json()
    assert refused["status"] == "failed" and "Forbidden" in refused["result"], refused
    with db(app) as session:
        assert session.query(TaxLedgerClosing).count() == 0


def test_prompt_contains_task_and_marks_writes_as_proposals(app):
    api(
        app,
        "PATCH",
        "/agents/belegabgleich",
        json={"company_id": 1, "extra_instructions": "Die Miete läuft über die Mutter."},
    )
    model = FakeModel("Nichts zu tun.")
    run(app, model)
    payload = model.payloads[0]
    system, task = (item["content"][0]["text"] for item in payload["input"])
    assert "company_id=1" in system and "Belege, Buchungen, Konto" in system
    assert "get_bank_reconciliation" in task
    assert "Die Miete läuft über die Mutter." in task
    tools = {tool["name"]: tool for tool in payload["tools"]}
    assert "Vorschlag" in tools["book_bank_transaction"]["description"]
    assert "begruendung" in tools["book_bank_transaction"]["parameters"]["required"]
    assert "begruendung" not in tools["list_accounts"]["parameters"]["properties"]
    assert "book_bank_transaction_to_open_item" in tools  # Fachgebiet vorab geladen
    assert "list_elster_submissions" in tools
    assert not {"run_agent", "send_chat_message", "submit_vat_return_elster"} & set(tools)
    # Die gemeinsame Werkzeugdefinition bleibt unverändert.
    schema = TOOLS_BY_NAME["book_bank_transaction"].input_schema
    assert "begruendung" not in schema["properties"]


def test_load_tools_marks_late_write_tools_too(app):
    model = FakeModel([("load_tools", {"group": "anlagen"})], "Fertig.")
    run(app, model)
    tools = {tool["name"]: tool for tool in model.payloads[1]["tools"]}
    assert "begruendung" in tools["create_fixed_asset"]["parameters"]["properties"]


def test_report_only_agent_sees_no_write_tools_and_cannot_propose(app):
    model = FakeModel([booking()], "Nur Bericht.")
    result = run(app, model, agent="ideen")
    names = {tool["name"] for tool in model.payloads[0]["tools"]}
    assert "book_bank_transaction" not in names and "list_accounts" in names
    assert result["proposals"] == []
    assert "berichtet nur" in model.tool_outputs()[0]


@pytest.mark.parametrize(
    ("call", "message"),
    [
        (booking(contra_account_id=None), "Es fehlt: contra_account_id"),
        (booking(erfunden=1), "Unbekannte Angaben: erfunden"),
        (booking(transaction_id=999), "transaction_id=999"),
        (booking(contra_account_id=4), "contra_account_id=4"),  # Konto der Zweiten GmbH
        (("list_accounts", {"company_id": 2}), "nur für company_id=1"),
        (("create_account", {"company_id": 2, "code": "1", "name": "x"}), "nur für company_id=1"),
        (("set_user_password", {"user_id": 1, "new_password": "x"}), "nicht zur Verfügung"),
        (("submit_vat_return_elster", {"vat_return_id": 1}), "nicht zur Verfügung"),
    ],
)
def test_invalid_calls_are_refused(app, call, message):
    model = FakeModel([call], "Fertig.")
    result = run(app, model)
    assert result["proposals"] == []
    assert message in model.tool_outputs()[0]


def test_duplicate_proposals_are_noted_once(app):
    result = run(app, FakeModel([booking(), booking(begruendung="nochmal")], "Fertig."))
    assert len(result["proposals"]) == 1


def test_empty_reply_is_asked_again_and_steps_survive_a_failure(app):
    model = FakeModel([("list_accounts", {"company_id": 1})], "", "Bericht.")
    result = run(app, model)
    assert result["status"] == "done" and result["report"] == "Bericht."
    assert "war leer" in model.payloads[-1]["input"][-1]["content"][0]["text"]

    failed = run(app, FakeModel([("list_accounts", {"company_id": 1})], "", " ", ""))
    assert failed["status"] == "failed" and "keine Antwort" in failed["error"]
    assert [step["name"] for step in failed["steps"]] == ["list_accounts"]


def test_proposals_only_written_in_the_report_are_requested_once(app):
    report = "Vorschlag: Umsatz auf 4920 buchen."
    model = FakeModel(report, [booking()], "Ein Vorschlag eingereicht.")
    result = run(app, model)
    assert len(result["proposals"]) == 1
    assert result["report"] == "Ein Vorschlag eingereicht."
    assert "nicht eingereicht" in model.payloads[1]["input"][-1]["output"]
    # Höchstens eine Rückfrage, auch wenn der Bericht gleich bleibt.
    assert run(app, FakeModel(report, report))["report"] == report


def test_report_without_open_proposals_is_not_questioned(app):
    assert run(app, FakeModel("Nichts zu tun."))["status"] == "done"
    assert run(app, FakeModel([booking()], "Ein Vorschlag."))["status"] == "done"
    # Nur-Bericht-Agenten dürfen von Vorschlägen sprechen.
    assert run(app, FakeModel("Mein Vorschlag: sparen."), agent="ideen")["status"] == "done"


def test_prompt_names_the_last_closed_month(app):
    model = FakeModel("Nichts zu tun.")
    now = datetime(2027, 1, 1, 12, tzinfo=timezone.utc)
    with patch.object(service, "_now", return_value=now):
        run(app, model)
    system = model.payloads[0]["input"][0]["content"][0]["text"]
    assert "2027-01-01 (Freitag). Letzter abgeschlossener Monat: 2026-12." in system


def test_output_budget_ends_reading(app, monkeypatch):
    monkeypatch.setattr(service, "TOOL_OUTPUT_BUDGET_CHARS", 10)
    model = FakeModel(
        [("list_accounts", {"company_id": 1})], [("list_accounts", {"company_id": 1})], "Ende."
    )
    run(app, model)
    assert "gib jetzt den Bericht" in model.tool_outputs()[1]


def test_call_limit_still_leaves_room_for_the_report(app):
    app.config["AGENT_MAX_TOOL_CALLS"] = 1
    call = ("list_accounts", {})  # die einzige mögliche Gesellschaft wird ergänzt
    model = FakeModel([call, call], "Ende.")
    result = run(app, model)
    first, second = model.tool_outputs()
    assert "4920" in first and "Grenze dieses Laufs" in second
    assert result["report"].endswith("\n\nEnde.")
    assert "Die Grenze des Laufs war erreicht; ausgefallene Abfragen: 1." in result["report"]


def test_global_admin_run_reads_only_the_companys_tenant(app):
    """Den Bericht sehen alle Benutzer des Mandanten, also darf nichts Fremdes hinein."""
    model = FakeModel([("list_companies", {})], "Fertig.")
    result = run(app, model, user="chef")
    assert "Erste GmbH" in model.tool_outputs()[0]
    assert "Zweite GmbH" not in model.tool_outputs()[0]
    assert result["status"] == "done"


# --- Vorschläge entscheiden ----------------------------------------------------------------


def _proposed(app) -> int:
    return run(app, FakeModel([booking()], "Fertig."))["proposals"][0]["id"]


def _open_period(app):
    response = api(
        app,
        "POST",
        "/fiscal-years",
        user="chef",
        json={
            "company_id": 1,
            "label": "2026",
            "start_date": "2026-01-01",
            "end_date": "2026-12-31",
        },
    )
    assert response.status_code == 201, response.get_json()


def test_confirm_executes_once_and_is_audited(app):
    _open_period(app)
    proposal_id = _proposed(app)
    done = api(app, "POST", f"/agent-proposals/{proposal_id}/confirm")
    assert done.status_code == 200
    assert done.get_json()["status"] == "done", done.get_json()
    assert done.get_json()["decided_by"] == "buchhalter1"
    again = api(app, "POST", f"/agent-proposals/{proposal_id}/confirm")
    assert again.status_code == 422
    with db(app) as session:
        assert session.get(BankTransaction, 1).journal_entry_id is not None
        events = session.query(AuditLog).filter_by(entity_type="agent_proposal").all()
        assert [event.action for event in events] == ["executed"]


def _set_transaction_status(app, status):
    with db(app) as session:
        session.get(BankTransaction, 1).status = status
        session.commit()


def test_failed_proposal_shows_reason_and_can_be_retried(app):
    proposal_id = _proposed(app)
    _set_transaction_status(app, "booked")  # inzwischen von Hand gebucht
    failed = api(app, "POST", f"/agent-proposals/{proposal_id}/confirm").get_json()
    assert failed["status"] == "failed" and failed["decidable"]
    assert failed["result"] and not failed["result"].startswith("{")
    _set_transaction_status(app, "open")
    retried = api(app, "POST", f"/agent-proposals/{proposal_id}/confirm").get_json()
    assert retried["status"] == "done", retried


def test_crash_while_executing_does_not_leave_the_proposal_hanging(app):
    proposal_id = _proposed(app)
    with patch.object(service, "build_tool_executor", side_effect=RuntimeError("kaputt")):
        result = api(app, "POST", f"/agent-proposals/{proposal_id}/confirm").get_json()
    assert result["status"] == "failed"
    assert "prüfen" in result["result"]


def test_rejected_proposal_is_not_repeated(app):
    proposal_id = _proposed(app)
    rejected = api(app, "POST", f"/agent-proposals/{proposal_id}/reject").get_json()
    assert rejected["status"] == "rejected"
    model = FakeModel([booking(begruendung="Neuer Versuch")], "Fertig.")
    result = run(app, model)
    assert result["proposals"] == []
    assert "schon abgelehnt" in model.tool_outputs()[0]
    task = model.payloads[0]["input"][1]["content"][0]["text"]
    assert "abgelehnt" in task and "Dein letzter Bericht" in task


def test_new_run_supersedes_open_proposals_but_a_failed_one_does_not(app):
    first = _proposed(app)
    failed = run(app, FakeModel(ChatLLMError("KI-Server aus")))
    assert failed["status"] == "failed" and failed["error"] == "KI-Server aus"
    with db(app) as session:
        assert session.get(AgentProposal, first).status == "open"
    second = _proposed(app)
    with db(app) as session:
        assert session.get(AgentProposal, first).status == "superseded"
        assert session.get(AgentProposal, second).status == "open"
    assert api(app, "POST", f"/agent-proposals/{first}/confirm").status_code == 422


# --- Rechte und Mandantentrennung ----------------------------------------------------------


def test_auditor_reads_but_cannot_start_or_decide(app):
    proposal_id = _proposed(app)
    for path, body in (
        ("/agents/belegabgleich/run", {"company_id": 1}),
        ("/agents/belegabgleich/schedule", {"company_id": 1, "schedule": "daily"}),
        ("/agents", {"company_id": 1, "name": "x", "instructions": "y"}),
        (f"/agent-proposals/{proposal_id}/confirm", {}),
        (f"/agent-proposals/{proposal_id}/reject", {}),
        ("/agent-runs/1/cancel", {}),
    ):
        assert api(app, "POST", path, user="pruefer1", json=body).status_code == 403, path
    assert api(app, "GET", "/agent-runs/1", user="pruefer1").status_code == 200
    page = browser(app, "pruefer1").get("/agenten/laeufe/1").get_data(as_text=True)
    assert "Vorschläge" in page and "Ausgewählte ausführen" not in page


def test_other_tenant_sees_nothing(app):
    proposal_id = _proposed(app)
    stranger = {"user": "buchhalter2"}
    assert api(app, "GET", "/agents?company_id=1", **stranger).status_code == 404
    assert api(app, "GET", "/agent-runs/1", **stranger).status_code == 404
    assert api(app, "POST", "/agent-runs/1/discuss", **stranger).status_code == 404
    for action in ("confirm", "reject"):
        path = f"/agent-proposals/{proposal_id}/{action}"
        assert api(app, "POST", path, **stranger).status_code == 404
    client = browser(app, "buchhalter2")
    assert client.get("/agenten/laeufe/1").status_code == 404
    assert client.get("/agenten/laeufe/1/stand").status_code == 404
    client.post(
        "/agenten/laeufe/1/vorschlaege", data={"decision": "reject", "proposal_id": proposal_id}
    )
    with db(app) as session:
        assert session.get(AgentProposal, proposal_id).status == "open"


# --- Abbruch, Parallelität, verwaiste Läufe ------------------------------------------------


def test_cancel_stops_before_the_next_step(app):
    def cancel_now():
        assert api(app, "POST", "/agent-runs/1/cancel").status_code == 200
        return [("list_accounts", {"company_id": 1})]

    result = run(app, FakeModel(cancel_now))
    assert result["status"] == "cancelled"
    assert result["report"] is None
    assert api(app, "POST", "/agent-runs/1/cancel").status_code == 422


def test_agent_runs_only_once_at_a_time(app):
    def start_again():
        response = api(app, "POST", "/agents/belegabgleich/run", json={"company_id": 1})
        assert response.status_code == 422
        assert "läuft bereits" in response.get_json()["error"]
        return "Fertig."

    assert run(app, FakeModel(start_again))["status"] == "done"


def test_orphaned_run_is_closed_and_cannot_finish_later(app):
    def lose_heartbeat():
        with db(app) as session:
            entry = session.get(AgentRun, 1)
            entry.heartbeat_at = datetime.now(timezone.utc) - timedelta(hours=2)
            session.commit()
        assert api(app, "GET", "/agent-runs/1").get_json()["status"] == "failed"
        return "Zu spät."

    result = run(app, FakeModel(lose_heartbeat))
    assert result["status"] == "failed"
    assert "neu gestartet" in result["error"]
    assert result["report"] is None


def test_missing_llm_is_reported_before_a_run_is_created(app):
    app.config["CHAT_LLM_ENDPOINT_URL"] = None
    response = api(app, "POST", "/agents/belegabgleich/run", json={"company_id": 1})
    assert response.status_code == 422
    assert "KI-Zugang" in response.get_json()["error"]
    with db(app) as session:
        assert session.query(AgentRun).count() == 0


# --- Eigene Agenten ------------------------------------------------------------------------


def _own_agent(app, **changes):
    body = {
        "company_id": 1,
        "name": "Reisekosten",
        "instructions": "Prüfe Reisekosten.",
        "tool_groups": ["lohn"],
        **changes,
    }
    return api(app, "POST", "/agents", json=body)


def test_own_agent_lifecycle(app):
    created = _own_agent(app)
    assert created.status_code == 201
    ref = created.get_json()["ref"]
    model = FakeModel([booking()], "Alles belegt.")
    result = run(app, model, agent=ref)
    assert result["agent_name"] == "Reisekosten"
    assert "Prüfe Reisekosten." in model.payloads[0]["input"][1]["content"][0]["text"]
    assert "list_payroll_runs" in {tool["name"] for tool in model.payloads[0]["tools"]}

    changed = api(
        app,
        "PATCH",
        f"/agents/{ref}",
        json={"company_id": 1, "name": "Spesen", "allow_proposals": False},
    ).get_json()
    assert (changed["name"], changed["allow_proposals"]) == ("Spesen", False)
    assert changed["instructions"] == "Prüfe Reisekosten."

    deleted = api(app, "POST", f"/agents/{ref}/delete", json={"company_id": 1})
    assert deleted.status_code == 200
    assert api(app, "GET", f"/agents/{ref}?company_id=1").status_code == 404
    kept = api(app, "GET", f"/agent-runs/{result['id']}").get_json()
    assert kept["report"] == "Alles belegt."
    assert kept["proposals"][0]["status"] == "superseded"
    assert _own_agent(app, name="Spesen").status_code == 201  # Name wieder frei
    with db(app) as session:
        actions = [
            event.action
            for event in session.query(AuditLog).filter_by(entity_type="agent").order_by("id")
        ]
    assert actions == ["created", "updated", "deleted", "created"]


@pytest.mark.parametrize(
    "changes",
    [
        {"name": " "},
        {"name": "x" * 81},
        {"name": "Ideen"},  # heißt schon ein vordefinierter Agent
        {"instructions": ""},
        {"instructions": "x" * 8001},
        {"tool_groups": ["gibt-es-nicht"]},
        {"tool_groups": "lohn"},
        {"allow_proposals": "ja"},
    ],
)
def test_own_agent_validation(app, changes):
    assert _own_agent(app, **changes).status_code == 422


def test_predefined_agents_keep_their_task(app):
    body = {"company_id": 1, "instructions": "Buche alles sofort."}
    assert api(app, "PATCH", "/agents/ideen", json=body).status_code == 422
    assert api(app, "POST", "/agents/ideen/delete", json={"company_id": 1}).status_code == 422


def test_listing_shows_predefined_agents_without_creating_rows(app):
    listed = api(app, "GET", "/agents?company_id=1").get_json()
    assert [agent["ref"] for agent in listed["agents"]] == [t.key for t in AGENT_TEMPLATES]
    with db(app) as session:
        assert session.query(Agent).count() == 0
    run_view = run(app, FakeModel([booking()], "Fertig."))
    first = api(app, "GET", "/agents?company_id=1").get_json()["agents"][0]
    assert first["open_proposals"] == 1
    assert first["open_proposals_run_id"] == run_view["id"] == first["last_run"]["id"]
    tasks = api(app, "GET", "/dashboard?company_id=1").get_json()["tasks"]
    assert tasks["agent_proposals"] == 1


# --- Zeitplan ------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("fields", "after", "expected"),
    [
        # Winterzeit: 06:30 Berlin = 05:30 UTC
        ({"schedule": "daily"}, "2026-12-29T04:00", "2026-12-29T05:30"),
        ({"schedule": "daily"}, "2026-12-29T05:30", "2026-12-30T05:30"),
        # über die Umstellung auf Sommerzeit am 28.03.2027 hinweg: 04:30 UTC
        ({"schedule": "daily"}, "2027-03-27T06:00", "2027-03-28T04:30"),
        ({"schedule": "weekly", "schedule_weekday": 0}, "2026-12-29T04:00", "2027-01-04T05:30"),
        ({"schedule": "monthly", "schedule_day": 28}, "2026-12-29T04:00", "2027-01-28T05:30"),
    ],
)
def test_next_run_after(fields, after, expected):
    row = Agent(schedule_time="06:30", **fields)
    moment = datetime.fromisoformat(after).replace(tzinfo=timezone.utc)
    result = service.next_run_after(row, moment)
    assert result.strftime("%Y-%m-%dT%H:%M") == expected


def _schedule(app, user="buchhalter1", **changes):
    body = {"company_id": 1, "schedule": "daily", "time": "07:15", **changes}
    return api(app, "POST", "/agents/belegabgleich/schedule", user=user, json=body)


def _run_due(app, model, *, days=2):
    with app.app_context(), patch("app.services.chat_llm._post_json", model):
        return service.run_due_agents(
            app.extensions["db_session_factory"],
            now=datetime.now(timezone.utc) + timedelta(days=days),
        )


def test_schedule_runs_when_due_and_only_once(app):
    view = _schedule(app).get_json()
    assert view["schedule_label"] == "täglich um 07:15 Uhr"
    assert view["schedule_user"] == "buchhalter1"
    assert _run_due(app, FakeModel(), days=-1) == []
    model = FakeModel([booking()], "Geplanter Bericht.")
    # Zwei verpasste Tage ergeben einen Lauf, nicht zwei.
    assert _run_due(app, model) == [(1, "done")]
    assert _run_due(app, FakeModel()) == []
    result = api(app, "GET", "/agent-runs/1").get_json()
    assert result["trigger"] == "schedule"
    assert result["started_by"] == "buchhalter1 (geplant)"
    assert result["proposals"][0]["status"] == "open"

    off = _schedule(app, schedule="none").get_json()
    assert off["schedule"] == "none" and off["next_run_at"] is None


@pytest.mark.parametrize("change", [{"is_active": False}, {"role": "Pruefer"}, {"tenant_id": 2}])
def test_schedule_stops_when_its_user_lost_the_right(app, change):
    _schedule(app)
    with db(app) as session:
        user = session.query(User).filter_by(username="buchhalter1").one()
        for key, value in change.items():
            setattr(user, key, value)
        session.commit()
    assert _run_due(app, FakeModel()) == [(1, "failed")]
    with db(app) as session:
        assert session.get(Agent, 1).schedule == "none"
        assert "Zeitplan ist ausgeschaltet" in session.get(AgentRun, 1).error


@pytest.mark.parametrize(
    "changes",
    [
        {"schedule": "hourly"},
        {"time": "25:00"},
        {"time": "abends"},
        {"schedule": "weekly", "weekday": 7},
        {"schedule": "weekly"},
        {"schedule": "monthly", "day": 31},
    ],
)
def test_schedule_validation(app, changes):
    assert _schedule(app, **changes).status_code == 422
    with db(app) as session:
        assert session.query(Agent).filter(Agent.schedule != "none").count() == 0


def test_schedule_needs_a_real_user(app):
    app.config["API_AUTH_TOKEN"] = "global"
    assert _schedule(app, user="global").status_code == 422


# --- Oberfläche ----------------------------------------------------------------------------


def test_pages_render_and_work(app):
    client = browser(app)
    overview = client.get("/agenten").get_data(as_text=True)
    for template in AGENT_TEMPLATES:
        assert template.name in overview

    copy = client.get("/agenten/neu?vorlage=belegabgleich&company_id=1").get_data(as_text=True)
    assert "Belege, Buchungen, Konto (eigener)" in copy and "get_bank_reconciliation" in copy

    form = {
        "company_id": 1,
        "name": "Eigener <b>",
        "description": "Kurz",
        "instructions": "Prüfe\r\netwas",
        "tool_groups": ["anlagen"],
        "allow_proposals": "1",
    }
    created = client.post("/agenten/neu", data=form)
    assert created.status_code == 302
    detail = client.get(created.headers["Location"]).get_data(as_text=True)
    assert "Eigener &lt;b&gt;" in detail and "Anlagenbuchhaltung" in detail
    ref = created.headers["Location"].split("?")[0].rsplit("/", 1)[1]
    assert "Prüfe" in client.get(f"/agenten/{ref}/bearbeiten?company_id=1").get_data(as_text=True)

    # Fehler: Eingaben bleiben stehen.
    failed = client.post("/agenten/neu", data={**form, "name": ""})
    assert failed.status_code == 400
    assert "etwas</textarea>" in failed.get_data(as_text=True)

    saved = client.post(
        f"/agenten/{ref}/zeitplan",
        data={"company_id": 1, "schedule": "weekly", "weekday": "4", "time": "08:00"},
        follow_redirects=True,
    ).get_data(as_text=True)
    assert "Jeden freitag" not in saved and "eden Freitag um 08:00 Uhr" in saved


def test_run_page_and_batch_decision(app):
    _open_period(app)
    with db(app) as session:
        session.add(
            OpenItem(
                tenant_id=1,
                company_id=1,
                account_id=1,
                item_type="receivable",
                reference="RE-1",
                counterparty="Kunde",
                entry_date=date(2026, 10, 1),
                due_date=date(2026, 10, 15),
                original_amount=Decimal("100"),
                open_amount=Decimal("100"),
            )
        )
        session.commit()
    dunning = ("record_dunning", {"open_item_id": 1, "level": 1, "begruendung": "Überfällig."})
    client = browser(app)
    model = FakeModel([booking(), dunning], "# Bericht\n<script>alert(1)</script>")
    with patch("app.services.chat_llm._post_json", model):
        started = client.post("/agenten/belegabgleich/start", data={"company_id": 1})
    page = client.get(started.headers["Location"]).get_data(as_text=True)
    assert "&lt;script&gt;" in page and "<script>alert" not in page
    assert "4920 Telefon" in page and "RE-1, Kunde, offen 100,00 €" in page

    url = "/agenten/laeufe/1/vorschlaege"
    empty = client.post(url, data={"decision": "confirm"}, follow_redirects=True)
    assert "mindestens einen Vorschlag" in empty.get_data(as_text=True)
    done = client.post(
        url, data={"decision": "confirm", "proposal_id": ["1", "2"]}, follow_redirects=True
    ).get_data(as_text=True)
    assert "2 Vorschläge ausgeführt." in done
    with db(app) as session:
        assert session.get(OpenItem, 1).dunning_level == 1

    chat = client.post("/agenten/laeufe/1/besprechen")
    assert "/chat" in chat.headers["Location"]
    with db(app) as session:
        conversation = session.query(ChatConversation).one()
        assert [message.role for message in conversation.messages] == ["user", "assistant"]
        assert conversation.user_id is not None
    assert client.get("/agenten/laeufe/1/stand").get_json() == {
        "status": "done",
        "progress": None,
    }


def test_running_page_polls(app):
    with db(app) as session:
        agent = Agent(tenant_id=1, company_id=1, name="A", instructions="x", created_by="t")
        session.add(agent)
        session.flush()
        session.add(
            AgentRun(
                tenant_id=1, company_id=1, agent_id=agent.id, agent_name="A", started_by="t",
                progress="Denkt nach …",
            )
        )
        session.commit()
    client = browser(app)
    page = client.get("/agenten/laeufe/1").get_data(as_text=True)
    assert "data-agent-run-status" in page and "Denkt nach …" in page
    assert "Läuft gerade" in client.get("/agenten").get_data(as_text=True)


def test_demo_blocks_schedules_but_not_runs(app):
    from app.services.demo import _DEMO_BLOCKED

    def blocked(path):
        return any(pattern.search(path) for pattern, _reason in _DEMO_BLOCKED)

    assert blocked("/agenten/belegabgleich/zeitplan")
    assert blocked("/api/v1/agents/belegabgleich/schedule")
    assert not blocked("/agenten/belegabgleich/start")
