"""Täglicher automatischer Abruf des ELSTER-Postfachs je Gesellschaft (ADR-011).

Ein elektronisch bereitgestellter Bescheid gilt am vierten Tag nach der Bereitstellung als
bekannt gegeben, auch wenn ihn niemand abruft (§ 122a Abs. 4 AO). Der Abruf auf Knopfdruck reicht
deshalb nicht: Je Gesellschaft schaltet ein Benutzer den täglichen Abruf ein (Tabelle
``elster_postbox_auto_fetch``). Der Dienst ``flask elster-postbox-fetch --loop`` (Compose-Dienst
``elster-postbox`` im ERiC-Overlay) ruft ab ``ELSTER_POSTBOX_FETCH_TIME`` (Europe/Berlin) einmal
am Tag alle eingeschalteten Gesellschaften ab, die heute noch nicht dran waren; ein Neustart holt
einen verpassten Lauf nach. Ein gescheiterter Lauf wird nach ``RETRY_AFTER`` wiederholt.

Der Lauf nutzt denselben Abruf wie der Knopf (``elster_postbox.fetch_postbox``): Dokumente werden
als Belege abgelegt und committet, erst danach wird ELSTER der Empfang bestätigt. Scheitert der
Lauf vorher, ist nichts bestätigt. Er läuft im Namen des Benutzers, der ihn eingeschaltet hat;
dessen Bestätigung der ELSTER-Hinweise ist Voraussetzung. Jeder Lauf steht mit Ergebnis in
``elster_postbox_run``.
"""

from __future__ import annotations

import logging
from collections.abc import Callable, Mapping
from datetime import date, datetime, time, timedelta, timezone
from typing import Any
from zoneinfo import ZoneInfo

from sqlalchemy import delete, select
from sqlalchemy.orm import Session

from app.services.audit_log import log_audit_event
from app.services.elster import ElsterError
from app.services.elster_access import open_elster_access
from app.services.elster_postbox import fetch_postbox
from app.services.elster_xml import ElsterXmlError, elster_tax_number
from app.services.push import notify_elster_postbox
from domain.models import Company, ElsterPostboxAutoFetch, ElsterPostboxRun, User

logger = logging.getLogger(__name__)

STATUS_OK = "ok"
STATUS_ERROR = "error"
STATUS_LABELS = {STATUS_OK: "erfolgreich", STATUS_ERROR: "Fehler"}

AUDIT_ENTITY = "elster_postbox_auto_fetch"
FETCH_TIMEZONE = ZoneInfo("Europe/Berlin")
DEFAULT_FETCH_TIME = "07:00"
# Abstand der Prüfungen im Dauerbetrieb.
CHECK_INTERVAL_SECONDS = 300
# Ein gescheiterter Lauf wird am selben Tag wiederholt, aber nicht bei jeder Prüfung.
RETRY_AFTER = timedelta(hours=3)
# Ein Abruf holt höchstens 20 Dokumente; so viele Runden hängt ein Lauf aneinander.
MAX_ROUNDS = 10
RUNS_KEPT = 90
RUNS_SHOWN = 10
# Ohne Lauf seit so langer Zeit läuft der Dienst offenbar nicht.
STALE_AFTER = timedelta(hours=30)
MESSAGE_LIMIT = 1000


class PostboxAutoFetchError(ElsterError):
    """Der automatische Abruf lässt sich so nicht einschalten."""


# ---------------------------------------------------------------------------
# Zeitplan
# ---------------------------------------------------------------------------


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _aware(value: datetime) -> datetime:
    # SQLite liefert naive Zeitstempel (UTC).
    return value if value.tzinfo else value.replace(tzinfo=timezone.utc)


def today_local(now: datetime | None = None) -> date:
    return (now or _now()).astimezone(FETCH_TIMEZONE).date()


def fetch_time(config: Mapping[str, Any] | None) -> time:
    """Uhrzeit (Europe/Berlin), ab der der tägliche Abruf läuft."""
    raw = str((config or {}).get("ELSTER_POSTBOX_FETCH_TIME") or DEFAULT_FETCH_TIME).strip()
    try:
        hour, minute = (int(part) for part in raw.split(":"))
        return time(hour, minute)
    except ValueError as exc:
        raise PostboxAutoFetchError(
            f"ELSTER_POSTBOX_FETCH_TIME „{raw}“ ist keine Uhrzeit im Format HH:MM."
        ) from exc


def due_now(config: Mapping[str, Any], now: datetime | None = None) -> bool:
    """Ist die tägliche Abrufzeit heute schon erreicht?"""
    local = (now or _now()).astimezone(FETCH_TIMEZONE)
    return local.time() >= fetch_time(config)


def _due(last: ElsterPostboxRun | None, at: datetime) -> bool:
    if last is None:
        return True
    started = _aware(last.started_at)
    if started.astimezone(FETCH_TIMEZONE).date() < today_local(at):
        return True
    return last.status == STATUS_ERROR and at - started >= RETRY_AFTER


# ---------------------------------------------------------------------------
# Einschalten, ausschalten, Stand
# ---------------------------------------------------------------------------


def get_auto_fetch(session: Session, company_id: int) -> ElsterPostboxAutoFetch | None:
    return session.scalar(
        select(ElsterPostboxAutoFetch).where(ElsterPostboxAutoFetch.company_id == company_id)
    )


def list_postbox_runs(
    session: Session, company_id: int, *, limit: int = RUNS_SHOWN
) -> list[ElsterPostboxRun]:
    return list(
        session.scalars(
            select(ElsterPostboxRun)
            .where(ElsterPostboxRun.company_id == company_id)
            .order_by(ElsterPostboxRun.started_at.desc(), ElsterPostboxRun.id.desc())
            .limit(limit)
        )
    )


def _audit(session: Session, setting: ElsterPostboxAutoFetch, action: str, changed_by: str) -> None:
    log_audit_event(
        session=session,
        tenant_id=setting.tenant_id,
        company_id=setting.company_id,
        entity_type=AUDIT_ENTITY,
        entity_id=str(setting.id),
        action=action,
        changed_by=changed_by,
        payload={"user_id": setting.user_id},
    )


def enable_postbox_auto_fetch(
    *,
    session: Session,
    company_id: int,
    user_id: int | None,
    changed_by: str,
    config: Mapping[str, object],
) -> ElsterPostboxAutoFetch:
    """Schaltet den täglichen Abruf ein. Mit Commit.

    Geprüft wird, was der Lauf später braucht: ERiC, Zertifikat, Steuernummer und die Bestätigung
    der ELSTER-Hinweise durch den Benutzer, in dessen Namen der Abruf läuft.
    """
    company = session.get(Company, company_id)
    if company is None:
        raise PostboxAutoFetchError("Gesellschaft nicht gefunden.")
    user = session.get(User, user_id) if user_id is not None else None
    if user is None or not user.is_active:
        raise PostboxAutoFetchError(
            "Der automatische Abruf braucht einen persönlichen Zugang: Er läuft im Namen des "
            "Benutzers, der ihn einschaltet."
        )
    open_elster_access(session, company_id, user.username, config)
    try:
        elster_tax_number(company.tax_number, company.tax_office_number)
    except ElsterXmlError as exc:
        raise PostboxAutoFetchError(
            f"{exc} Ohne sie lassen sich die Dokumente der Gesellschaft nicht zuordnen."
        ) from exc
    setting = get_auto_fetch(session, company_id)
    if setting is None:
        setting = ElsterPostboxAutoFetch(tenant_id=company.tenant_id, company_id=company.id)
        session.add(setting)
    setting.is_active = True
    setting.user_id = user.id
    setting.changed_by = changed_by[:120]
    setting.changed_at = _now()
    session.flush()
    _audit(session, setting, "enabled", changed_by)
    session.commit()
    return setting


def disable_postbox_auto_fetch(
    *, session: Session, company_id: int, changed_by: str
) -> ElsterPostboxAutoFetch | None:
    """Schaltet den täglichen Abruf aus. Mit Commit."""
    setting = get_auto_fetch(session, company_id)
    if setting is None or not setting.is_active:
        return setting
    setting.is_active = False
    setting.changed_by = changed_by[:120]
    setting.changed_at = _now()
    _audit(session, setting, "disabled", changed_by)
    session.commit()
    return setting


def serialize_postbox_run(run: ElsterPostboxRun) -> dict[str, Any]:
    return {
        "id": run.id,
        "started_at": _aware(run.started_at).isoformat(),
        "finished_at": _aware(run.finished_at).isoformat(),
        "status": run.status,
        "status_label": STATUS_LABELS.get(run.status, run.status),
        "message": run.message,
        "stored": run.stored,
        "noted": run.noted,
        "unconfirmed": run.unconfirmed,
    }


def auto_fetch_status(
    session: Session,
    company_id: int,
    config: Mapping[str, Any],
    *,
    now: datetime | None = None,
) -> dict[str, Any]:
    """Schalter, letzter Lauf und die jüngsten Läufe; für Oberfläche, REST und MCP."""
    at = now or _now()
    setting = get_auto_fetch(session, company_id)
    runs = list_postbox_runs(session, company_id)
    enabled = bool(setting and setting.is_active)
    last = runs[0] if runs else None
    last_ok = session.scalar(
        select(ElsterPostboxRun.started_at)
        .where(ElsterPostboxRun.company_id == company_id, ElsterPostboxRun.status == STATUS_OK)
        .order_by(ElsterPostboxRun.started_at.desc())
        .limit(1)
    )
    # Eingeschaltet, aber seit über einem Tag kein Lauf: Der Dienst läuft nicht.
    reference = None
    if enabled:
        reference = _aware(setting.changed_at)
        if last is not None:
            reference = max(reference, _aware(last.started_at))
    try:
        start = f"{fetch_time(config):%H:%M}"
    except PostboxAutoFetchError:
        start = DEFAULT_FETCH_TIME
    return {
        "company_id": company_id,
        "enabled": enabled,
        "user": setting.user.username if setting and setting.user else None,
        "changed_by": setting.changed_by if setting else None,
        "changed_at": _aware(setting.changed_at).isoformat() if setting else None,
        "fetch_time": start,
        "last_run": serialize_postbox_run(last) if last else None,
        "last_success_at": _aware(last_ok).isoformat() if last_ok else None,
        "stale": bool(reference and at - reference > STALE_AFTER),
        "runs": [serialize_postbox_run(run) for run in runs],
    }


def auto_fetch_failing(session: Session, company_id: int, *, now: datetime | None = None) -> bool:
    """Eingeschaltet, aber der letzte Lauf ist gescheitert oder es läuft seit über einem Tag
    keiner mehr."""
    setting = get_auto_fetch(session, company_id)
    if setting is None or not setting.is_active:
        return False
    last = next(iter(list_postbox_runs(session, company_id, limit=1)), None)
    reference = _aware(setting.changed_at)
    if last is not None:
        if last.status == STATUS_ERROR:
            return True
        reference = max(reference, _aware(last.started_at))
    return (now or _now()) - reference > STALE_AFTER


# ---------------------------------------------------------------------------
# Lauf
# ---------------------------------------------------------------------------


def _summary(stored: int, noted: int) -> str:
    parts = [f"{stored} Dokument(e) als Beleg abgelegt." if stored else "Keine neuen Belege."]
    if noted:
        parts.append(
            f"{noted} weitere(s) neu im Postfach (Zuordnung prüfen oder Nachricht ohne Datei)."
        )
    return " ".join(parts)


def _record(
    session: Session,
    *,
    tenant_id: int,
    company_id: int,
    started_at: datetime,
    stored: int,
    noted: int,
    unconfirmed: int,
    problems: list[str],
    config: Mapping[str, Any],
) -> ElsterPostboxRun:
    # Nach einem Fehler nur nennen, was trotzdem ankam.
    parts = [*problems, _summary(stored, noted)] if stored or noted or not problems else problems
    message = " ".join(parts)
    run = ElsterPostboxRun(
        tenant_id=tenant_id,
        company_id=company_id,
        started_at=started_at,
        finished_at=_now(),
        status=STATUS_ERROR if problems else STATUS_OK,
        message=message[:MESSAGE_LIMIT],
        stored=stored,
        noted=noted,
        unconfirmed=unconfirmed,
    )
    session.add(run)
    session.flush()
    keep = select(ElsterPostboxRun.id).where(ElsterPostboxRun.company_id == company_id)
    keep = keep.order_by(ElsterPostboxRun.started_at.desc(), ElsterPostboxRun.id.desc())
    session.execute(
        delete(ElsterPostboxRun).where(
            ElsterPostboxRun.company_id == company_id,
            ElsterPostboxRun.id.not_in(list(session.scalars(keep.limit(RUNS_KEPT)))),
        )
    )
    notify_elster_postbox(session, company_id=company_id, count=stored + noted, config=config)
    session.commit()
    return run


def _run_company(
    session: Session, setting: ElsterPostboxAutoFetch, config: Mapping[str, Any], at: datetime
) -> ElsterPostboxRun:
    tenant_id, company_id = setting.tenant_id, setting.company_id
    user = setting.user
    username = user.username if user is not None and user.is_active else None
    stored = noted = unconfirmed = remaining = 0
    problems: dict[str, None] = {}
    if username is None:
        problems[
            "Der Benutzer, der den Abruf eingeschaltet hat, ist nicht mehr aktiv. Bitte den "
            "automatischen Abruf neu einschalten."
        ] = None
    else:
        try:
            for _ in range(MAX_ROUNDS):
                result = fetch_postbox(
                    session=session,
                    company_id=company_id,
                    changed_by=f"{username} (automatisch)"[:120],
                    config=config,
                    notice_user=username,
                )
                stored += len(result.stored)
                noted += result.noted
                unconfirmed, remaining = result.unconfirmed, result.remaining
                for error in result.errors:
                    problems[f"Nicht abgelegt: {error}"] = None
                # Weiter nur, solange noch etwas bereitliegt und die Runde vorankam.
                if not remaining or not result.stored:
                    break
        except ElsterError as exc:
            session.rollback()
            problems[f"Abruf nicht möglich: {exc}"] = None
        except Exception:  # ein Fehler darf die anderen Gesellschaften nie aufhalten
            logger.exception("Automatischer ELSTER-Postfachabruf %s fehlgeschlagen", company_id)
            session.rollback()
            problems["Unerwarteter Fehler beim Abruf. Details stehen im Server-Log."] = None
        if remaining:
            problems[f"{remaining} Dokument(e) liegen noch bereit."] = None
        if unconfirmed:
            problems[
                f"Für {unconfirmed} Dokument(e) fehlt die Empfangsbestätigung an ELSTER; der "
                "nächste Lauf holt sie nach."
            ] = None
    return _record(
        session,
        tenant_id=tenant_id,
        company_id=company_id,
        started_at=at,
        stored=stored,
        noted=noted,
        unconfirmed=unconfirmed,
        problems=list(problems),
        config=config,
    )


def run_postbox_auto_fetches(
    session_factory: Callable[[], Session],
    *,
    config: Mapping[str, Any],
    company_id: int | None = None,
    only_due: bool = False,
    now: datetime | None = None,
) -> list[dict[str, Any]]:
    """Ruft das Postfach aller eingeschalteten Gesellschaften ab, jede in eigener Sitzung.

    ``only_due``: nur Gesellschaften ohne Lauf heute (Europe/Berlin) oder mit einem gescheiterten
    Lauf, der mindestens ``RETRY_AFTER`` zurückliegt. Liefert je Lauf ``serialize_postbox_run``
    samt ``company_id``.
    """
    at = now or _now()
    with session_factory() as session:
        query = select(ElsterPostboxAutoFetch).where(ElsterPostboxAutoFetch.is_active.is_(True))
        if company_id is not None:
            query = query.where(ElsterPostboxAutoFetch.company_id == company_id)
        company_ids = [
            setting.company_id
            for setting in session.scalars(query.order_by(ElsterPostboxAutoFetch.id))
            if not only_due
            or _due(next(iter(list_postbox_runs(session, setting.company_id, limit=1)), None), at)
        ]

    runs: list[dict[str, Any]] = []
    for current in company_ids:
        with session_factory() as session:
            setting = get_auto_fetch(session, current)
            if setting is None or not setting.is_active:
                continue
            run = _run_company(session, setting, config, at)
            logger.info(
                "Automatischer ELSTER-Postfachabruf Gesellschaft %s: %s – %s",
                current,
                run.status,
                run.message,
            )
            runs.append({"company_id": current, **serialize_postbox_run(run)})
    return runs
