"""UI-Routen für Agenten (ADR-017)."""

from __future__ import annotations

from flask import abort, flash, jsonify, redirect, render_template, request, url_for

from app.auth import WRITE_ROLES, current_tenant_id, current_user
from app.services.agent_catalog import TEMPLATES_BY_KEY
from app.services.agents import (
    DEFAULT_SCHEDULE_TIME,
    MAX_INSTRUCTIONS_LENGTH,
    WEEKDAYS,
    AgentError,
    AgentNotFound,
    agent_ref,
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
from app.web.blueprint import main_bp
from app.web.helpers import (
    changed_by,
    company_context,
    get_session_factory,
    require_company_access,
)
from domain.models import Company


def _form_company(session) -> Company:
    company_id = request.form.get("company_id", type=int)
    if company_id is None:
        abort(400)
    return require_company_access(session, company_id)


def _can_write() -> bool:
    return (current_user() or {}).get("role") in WRITE_ROLES


def _agent_page(ref: str, company_id: int):
    return redirect(url_for("main.agent_page", ref=ref, company_id=company_id))


def _run_page(run_id: int):
    return redirect(url_for("main.agent_run_page", run_id=run_id))


def _load_run(session, run_id: int):
    try:
        return get_run(session, run_id, tenant_id=current_tenant_id())
    except AgentNotFound:
        abort(404)


def _form_fields() -> dict:
    return {
        "name": request.form.get("name"),
        "description": request.form.get("description"),
        "instructions": request.form.get("instructions"),
        "tool_groups": request.form.getlist("tool_groups"),
        "allow_proposals": request.form.get("allow_proposals") == "1",
    }


@main_bp.get("/agenten")
def agents_page():
    with get_session_factory()() as session:
        companies, selected_company_id = company_context(session)
        agents, runs = [], []
        if selected_company_id is not None:
            company = session.get(Company, selected_company_id)
            agents = list_agents(session, company)
            runs = [run_summary(run) for run in list_runs(session, company, limit=10)]
    return render_template(
        "agenten.html",
        companies=companies,
        selected_company_id=selected_company_id,
        predefined=[agent for agent in agents if agent["predefined"]],
        own=[agent for agent in agents if not agent["predefined"]],
        runs=runs,
        can_write=_can_write(),
    )


def _render_form(companies, selected_company_id, agent: dict, *, ref: str | None, status=200):
    return (
        render_template(
            "agent_formular.html",
            companies=companies,
            selected_company_id=selected_company_id,
            agent=agent,
            ref=ref,
            tool_groups=tool_group_choices(),
            max_instructions=MAX_INSTRUCTIONS_LENGTH,
        ),
        status,
    )


@main_bp.get("/agenten/neu")
def new_agent_page():
    """Leeres Formular oder, mit ``vorlage``, die Kopie eines vorhandenen Agenten."""
    with get_session_factory()() as session:
        companies, selected_company_id = company_context(session)
        agent = {"tool_groups": [], "allow_proposals": True}
        source_ref = request.args.get("vorlage")
        if source_ref and selected_company_id is not None:
            company = session.get(Company, selected_company_id)
            try:
                source = agent_view(*find_agent(session, company, source_ref))
            except AgentNotFound:
                abort(404)
            agent = {**source, "name": f"{source['name']} (eigener)"}
            if source["extra_instructions"]:
                agent["instructions"] += "\n\n" + source["extra_instructions"]
        return _render_form(companies, selected_company_id, agent, ref=None)


@main_bp.post("/agenten/neu")
def create_agent_action():
    with get_session_factory()() as session:
        company = _form_company(session)
        try:
            view = create_agent(session, company, _form_fields(), actor=changed_by())
        except AgentError as exc:
            flash(str(exc), "error")
            companies, selected_company_id = company_context(session)
            return _render_form(
                companies, selected_company_id, _form_fields(), ref=None, status=400
            )
        flash(f"Agent „{view['name']}“ angelegt.", "success")
        return _agent_page(view["ref"], company.id)


@main_bp.get("/agenten/<ref>")
def agent_page(ref: str):
    with get_session_factory()() as session:
        companies, selected_company_id = company_context(session)
        if selected_company_id is None:
            return redirect(url_for("main.agents_page"))
        company = session.get(Company, selected_company_id)
        try:
            agent = agent_view(*find_agent(session, company, ref))
            runs = [run_summary(run) for run in list_runs(session, company, ref=ref)]
        except AgentNotFound:
            # Beim Wechsel der Gesellschaft gibt es deren eigene Agenten nicht mehr.
            return redirect(url_for("main.agents_page", company_id=selected_company_id))
    titles = {choice["key"]: choice["title"] for choice in tool_group_choices()}
    return render_template(
        "agent_detail.html",
        companies=companies,
        selected_company_id=selected_company_id,
        agent=agent,
        group_titles=[titles[key] for key in agent["tool_groups"] if key in titles],
        runs=runs,
        weekdays=WEEKDAYS,
        default_time=DEFAULT_SCHEDULE_TIME,
        max_instructions=MAX_INSTRUCTIONS_LENGTH,
        can_write=_can_write(),
    )


@main_bp.get("/agenten/<ref>/bearbeiten")
def edit_agent_page(ref: str):
    with get_session_factory()() as session:
        companies, selected_company_id = company_context(session)
        if selected_company_id is None or ref in TEMPLATES_BY_KEY:
            abort(404)
        company = session.get(Company, selected_company_id)
        try:
            agent = agent_view(*find_agent(session, company, ref))
        except AgentNotFound:
            abort(404)
        return _render_form(companies, selected_company_id, agent, ref=ref)


@main_bp.post("/agenten/<ref>/bearbeiten")
def update_agent_action(ref: str):
    predefined = ref in TEMPLATES_BY_KEY
    fields = (
        {"extra_instructions": request.form.get("extra_instructions")}
        if predefined
        else _form_fields()
    )
    with get_session_factory()() as session:
        company = _form_company(session)
        try:
            update_agent(session, company, ref, fields, actor=changed_by())
        except AgentNotFound:
            abort(404)
        except AgentError as exc:
            flash(str(exc), "error")
            if predefined:
                return _agent_page(ref, company.id)
            companies, selected_company_id = company_context(session)
            return _render_form(companies, selected_company_id, fields, ref=ref, status=400)
        flash("Gespeichert.", "success")
        return _agent_page(ref, company.id)


@main_bp.post("/agenten/<ref>/loeschen")
def delete_agent_action(ref: str):
    with get_session_factory()() as session:
        company = _form_company(session)
        try:
            delete_agent(session, company, ref, actor=changed_by())
        except AgentError as exc:
            flash(str(exc), "error")
        else:
            flash("Agent gelöscht. Seine Läufe bleiben nachlesbar.", "success")
        return redirect(url_for("main.agents_page", company_id=company.id))


@main_bp.post("/agenten/<ref>/zeitplan")
def agent_schedule_action(ref: str):
    with get_session_factory()() as session:
        company = _form_company(session)
        try:
            view = set_agent_schedule(
                session,
                company,
                ref,
                schedule=request.form.get("schedule"),
                weekday=request.form.get("weekday"),
                day=request.form.get("day"),
                at=request.form.get("time"),
                api_user=current_user(),
                actor=changed_by(),
            )
        except AgentError as exc:
            flash(str(exc), "error")
        else:
            flash(f"Zeitplan: {view['schedule_label']}.", "success")
        return _agent_page(ref, company.id)


@main_bp.post("/agenten/<ref>/start")
def start_agent_action(ref: str):
    session_factory = get_session_factory()
    with session_factory() as session:
        company = _form_company(session)
        try:
            run_id = start_agent_run(
                session_factory, company, ref, api_user=current_user(), actor=changed_by()
            )
        except AgentError as exc:
            flash(str(exc), "error")
            return redirect(url_for("main.agents_page", company_id=company.id))
    return _run_page(run_id)


@main_bp.get("/agenten/laeufe/<int:run_id>")
def agent_run_page(run_id: int):
    with get_session_factory()() as session:
        run = _load_run(session, run_id)
        companies, _selected = company_context(session)
        view = run_view(run)
        agent_available = run.agent.deleted_at is None
        ref = agent_ref(run.agent)
    decidable = [proposal for proposal in view["proposals"] if proposal["decidable"]]
    return render_template(
        "agent_lauf.html",
        companies=companies,
        selected_company_id=view["company_id"],
        run=view,
        decidable=len(decidable),
        ref=ref if agent_available else None,
        can_write=_can_write(),
    )


@main_bp.get("/agenten/laeufe/<int:run_id>/stand")
def agent_run_status(run_id: int):
    """Zwischenstand für die Abfrage durch agents.js."""
    with get_session_factory()() as session:
        view = run_summary(_load_run(session, run_id))
    return jsonify({"status": view["status"], "progress": view["progress"]})


@main_bp.post("/agenten/laeufe/<int:run_id>/abbrechen")
def cancel_agent_run_action(run_id: int):
    with get_session_factory()() as session:
        run = _load_run(session, run_id)
        try:
            request_cancel(session, run)
        except AgentError as exc:
            flash(str(exc), "error")
        else:
            flash("Der Lauf hält vor dem nächsten Schritt an.", "success")
    return _run_page(run_id)


@main_bp.post("/agenten/laeufe/<int:run_id>/besprechen")
def discuss_agent_run_action(run_id: int):
    with get_session_factory()() as session:
        run = _load_run(session, run_id)
        company_id = run.company_id
        try:
            conversation_id = discuss_run(session, run, user_id=current_user()["id"])
        except AgentError as exc:
            flash(str(exc), "error")
            return _run_page(run_id)
    return redirect(
        url_for("main.chat_page", company_id=company_id, conversation_id=conversation_id)
    )


@main_bp.post("/agenten/laeufe/<int:run_id>/vorschlaege")
def decide_agent_proposals_action(run_id: int):
    """Gibt die angehakten Vorschläge frei oder lehnt sie ab."""
    decision = request.form.get("decision")
    if decision not in {"confirm", "reject"}:
        abort(400)
    session_factory = get_session_factory()
    user = current_user()
    with session_factory() as session:
        own = {proposal.id for proposal in _load_run(session, run_id).proposals}
    selected = [
        proposal_id
        for proposal_id in request.form.getlist("proposal_id", type=int)
        if proposal_id in own
    ]
    if not selected:
        flash("Bitte mindestens einen Vorschlag anhaken.", "error")
        return _run_page(run_id)
    done, problems = 0, []
    for proposal_id in selected:
        try:
            view = decide_proposal(
                session_factory,
                proposal_id,
                approve=decision == "confirm",
                api_user=user,
                global_access=user.get("tenant_id") is None,
                actor=changed_by(),
            )
        except AgentError as exc:
            problems.append(str(exc))
            continue
        if view["status"] == "failed":
            problems.append(f"{view['title']}: {(view['result'] or 'Fehler')[:300]}")
        else:
            done += 1
    if done:
        verb = "ausgeführt" if decision == "confirm" else "abgelehnt"
        flash(f"{done} {'Vorschlag' if done == 1 else 'Vorschläge'} {verb}.", "success")
    for problem in problems[:5]:
        flash(problem, "error")
    if len(problems) > 5:
        flash(f"{len(problems) - 5} weitere Fehler stehen bei den Vorschlägen.", "error")
    return _run_page(run_id)
