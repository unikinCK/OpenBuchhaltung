"""REST-API für Agenten (ADR-017).

``agent`` ist überall der Schlüssel eines vordefinierten Agenten (z. B. ``belegabgleich``)
oder die ID eines eigenen; dazu gehört immer ``company_id``. Läufe arbeiten im Hintergrund:
``POST /agents/<agent>/run`` antwortet sofort, den Stand liefert ``GET /agent-runs/<id>``.
"""

from __future__ import annotations

from flask import jsonify, request

from app.api.blueprint import api_bp
from app.api.helpers import (
    api_can_write,
    api_scoped_company,
    bool_arg,
    forbidden,
    get_session_factory,
    validation_error,
)
from app.auth import api_has_global_access, current_api_tenant_id, current_api_user
from app.services.agents import (
    AgentError,
    AgentNotFound,
    agent_view,
    create_agent,
    decide_proposal,
    delete_agent,
    discuss_run,
    find_agent,
    get_run,
    list_agents,
    list_runs,
    request_cancel,
    run_summary,
    run_view,
    set_agent_schedule,
    start_agent_run,
    tool_group_choices,
    update_agent,
)

AGENT_FIELDS = ("name", "description", "instructions", "tool_groups", "allow_proposals")
MAX_RUNS = 100


def _actor() -> str:
    return (current_api_user() or {}).get("username", "api")


def _payload() -> dict:
    payload = request.get_json(silent=True)
    return payload if isinstance(payload, dict) else {}


def _error(exc: AgentError):
    if isinstance(exc, AgentNotFound):
        return jsonify({"error": str(exc)}), 404
    return validation_error(str(exc))


def _company(session, company_id):
    """Gesellschaft im Zugriffsbereich oder die passende Fehlerantwort."""
    if not isinstance(company_id, int) or isinstance(company_id, bool):
        return None, (jsonify({"error": "company_id is required."}), 400)
    company = api_scoped_company(session, company_id)
    if company is None:
        return None, (jsonify({"error": "Company not found."}), 404)
    return company, None


@api_bp.get("/agents")
def list_agents_via_api():
    with get_session_factory()() as session:
        company, error = _company(session, request.args.get("company_id", type=int))
        if error:
            return error
        return jsonify(
            {
                "company_id": company.id,
                "agents": list_agents(session, company),
                "tool_groups": tool_group_choices(),
            }
        )


@api_bp.get("/agents/<agent>")
def get_agent_via_api(agent: str):
    with get_session_factory()() as session:
        company, error = _company(session, request.args.get("company_id", type=int))
        if error:
            return error
        try:
            return jsonify(agent_view(*find_agent(session, company, agent)))
        except AgentError as exc:
            return _error(exc)


@api_bp.post("/agents")
def create_agent_via_api():
    if not api_can_write():
        return forbidden()
    payload = _payload()
    with get_session_factory()() as session:
        company, error = _company(session, payload.get("company_id"))
        if error:
            return error
        fields = {key: payload[key] for key in AGENT_FIELDS if key in payload}
        try:
            return jsonify(create_agent(session, company, fields, actor=_actor())), 201
        except AgentError as exc:
            return _error(exc)


@api_bp.patch("/agents/<agent>")
def update_agent_via_api(agent: str):
    if not api_can_write():
        return forbidden()
    payload = _payload()
    with get_session_factory()() as session:
        company, error = _company(session, payload.get("company_id"))
        if error:
            return error
        fields = {
            key: payload[key] for key in (*AGENT_FIELDS, "extra_instructions") if key in payload
        }
        if not fields:
            return validation_error("Keine Änderung angegeben.")
        try:
            return jsonify(update_agent(session, company, agent, fields, actor=_actor()))
        except AgentError as exc:
            return _error(exc)


@api_bp.post("/agents/<agent>/delete")
def delete_agent_via_api(agent: str):
    if not api_can_write():
        return forbidden()
    with get_session_factory()() as session:
        company, error = _company(session, _payload().get("company_id"))
        if error:
            return error
        try:
            delete_agent(session, company, agent, actor=_actor())
        except AgentError as exc:
            return _error(exc)
        return jsonify({"status": "deleted", "agent": agent})


@api_bp.post("/agents/<agent>/schedule")
def set_agent_schedule_via_api(agent: str):
    if not api_can_write():
        return forbidden()
    payload = _payload()
    with get_session_factory()() as session:
        company, error = _company(session, payload.get("company_id"))
        if error:
            return error
        try:
            return jsonify(
                set_agent_schedule(
                    session,
                    company,
                    agent,
                    schedule=payload.get("schedule"),
                    weekday=payload.get("weekday"),
                    day=payload.get("day"),
                    at=payload.get("time"),
                    api_user=current_api_user(),
                    actor=_actor(),
                )
            )
        except AgentError as exc:
            return _error(exc)


@api_bp.post("/agents/<agent>/run")
def run_agent_via_api(agent: str):
    if not api_can_write():
        return forbidden()
    session_factory = get_session_factory()
    with session_factory() as session:
        company, error = _company(session, _payload().get("company_id"))
        if error:
            return error
        try:
            run_id = start_agent_run(
                session_factory, company, agent, api_user=current_api_user(), actor=_actor()
            )
        except AgentError as exc:
            return _error(exc)
        run = get_run(session, run_id, tenant_id=current_api_tenant_id())
        return jsonify(run_summary(run)), 202


@api_bp.get("/agent-runs")
def list_agent_runs_via_api():
    limit = request.args.get("limit", default=20, type=int)
    with get_session_factory()() as session:
        company, error = _company(session, request.args.get("company_id", type=int))
        if error:
            return error
        try:
            runs = list_runs(
                session,
                company,
                ref=request.args.get("agent") or None,
                limit=max(1, min(limit, MAX_RUNS)),
            )
        except AgentError as exc:
            return _error(exc)
        return jsonify({"company_id": company.id, "runs": [run_summary(run) for run in runs]})


@api_bp.get("/agent-runs/<int:run_id>")
def get_agent_run_via_api(run_id: int):
    with get_session_factory()() as session:
        try:
            run = get_run(session, run_id, tenant_id=current_api_tenant_id())
        except AgentError as exc:
            return _error(exc)
        return jsonify(run_view(run, include_steps=bool_arg("include_steps")))


@api_bp.post("/agent-runs/<int:run_id>/cancel")
def cancel_agent_run_via_api(run_id: int):
    if not api_can_write():
        return forbidden()
    with get_session_factory()() as session:
        try:
            run = get_run(session, run_id, tenant_id=current_api_tenant_id())
            request_cancel(session, run)
        except AgentError as exc:
            return _error(exc)
        return jsonify(run_summary(run))


@api_bp.post("/agent-runs/<int:run_id>/discuss")
def discuss_agent_run_via_api(run_id: int):
    """Unterhaltung im KI-Chat, die mit dem Bericht des Laufs beginnt."""
    if not api_can_write():
        return forbidden()
    with get_session_factory()() as session:
        try:
            run = get_run(session, run_id, tenant_id=current_api_tenant_id())
            conversation_id = discuss_run(
                session, run, user_id=(current_api_user() or {}).get("id")
            )
        except AgentError as exc:
            return _error(exc)
        return jsonify({"conversation_id": conversation_id}), 201


def _decide(proposal_id: int, *, approve: bool):
    if not api_can_write():
        return forbidden()
    try:
        view = decide_proposal(
            get_session_factory(),
            proposal_id,
            approve=approve,
            api_user=current_api_user(),
            global_access=api_has_global_access(),
            actor=_actor(),
        )
    except AgentError as exc:
        return _error(exc)
    return jsonify(view)


@api_bp.post("/agent-proposals/<int:proposal_id>/confirm")
def confirm_agent_proposal_via_api(proposal_id: int):
    """Führt einen Vorschlag aus; ``status`` ist danach ``done`` oder ``failed``."""
    return _decide(proposal_id, approve=True)


@api_bp.post("/agent-proposals/<int:proposal_id>/reject")
def reject_agent_proposal_via_api(proposal_id: int):
    return _decide(proposal_id, approve=False)
