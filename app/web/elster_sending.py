"""Gemeinsame Teile der ELSTER-Sendeseiten: Prüfergebnis anzeigen, bestätigen, senden.

Jede Meldung hat eigene Routen und eine eigene Vorlage, die ``elster_senden.html`` erweitert;
Schutz und Wortlaut beim Senden sind für alle gleich (ADR-011).
"""

from __future__ import annotations

from collections.abc import Callable

from flask import current_app, flash, redirect, render_template, request, url_for

from app.auth import WRITE_ROLES, current_user
from app.services.elster import (
    ALREADY_FILED,
    CORRECTION_NOTE,
    ELSTER_PROCEDURE_ZM,
    ElsterError,
    ElsterNoticeRequiredError,
    elster_readiness,
    filed_submission,
)
from app.services.elster_notices import NOTICE_REQUIRED_MESSAGE, eric_notice_missing
from app.web.helpers import changed_by
from domain.models import ElsterSubmission

# Meldungen des ELSTER-Dienstes, die ein Benutzer der Oberfläche verstehen muss.
ELSTER_ERROR_TEXTS = {
    "Production ELSTER is not ready.": (
        "Für echte Meldungen fehlt noch etwas, siehe Umsatzsteuer → ELSTER-Konfiguration."
    ),
    "Production submissions require ELSTER_ENVIRONMENT=production.": (
        "Diese Instanz läuft im Testmodus und gibt keine echten Meldungen ab."
    ),
    "ERiC library is not configured.": "ERiC ist auf dieser Instanz nicht eingerichtet.",
    "ERiC command is not configured.": "ERiC ist auf dieser Instanz nicht eingerichtet.",
    "ELSTER certificate is not configured.": "Es ist kein ELSTER-Zertifikat hinterlegt.",
    "The company's ELSTER certificate has expired.": (
        "Das ELSTER-Zertifikat der Gesellschaft ist abgelaufen."
    ),
    "ERiC command timed out.": (
        "ERiC hat nicht rechtzeitig geantwortet. Ob die Meldung angekommen ist, ist offen: "
        "Bitte vor einem neuen Versuch in Mein ELSTER nachsehen."
    ),
}
# Flash-Meldungen liegen im Session-Cookie; das vollständige Protokoll steht auf der Seite.
MAX_FLASH_LENGTH = 400


def elster_error_text(message: str) -> str:
    text = ELSTER_ERROR_TEXTS.get(message, message)
    return text if len(text) <= MAX_FLASH_LENGTH else text[:MAX_FLASH_LENGTH] + " …"


def flash_submission_result(submission: ElsterSubmission) -> None:
    """Ergebnis eines Versuchs; ELSTER kann ablehnen, ohne dass ein Fehler geworfen wird."""
    if submission.status != "transmitted":
        flash(
            "ELSTER hat die Meldung nicht angenommen: "
            f"{elster_error_text(submission.response_protocol or '')}",
            "error",
        )
    elif submission.transport != "eric":
        flash(f"ELSTER-Testübermittlung protokolliert: {submission.transfer_ticket}", "success")
    elif submission.environment == "production":
        flash(
            f"Das {recipient_name(submission.procedure)} hat die Meldung erhalten. "
            f"Transferticket: {submission.transfer_ticket}",
            "success",
        )
    else:
        flash(
            "ELSTER hat die Testmeldung angenommen. "
            f"Beim {recipient_name(submission.procedure)} gilt sie nicht als abgegeben. "
            f"Transferticket: {submission.transfer_ticket}",
            "success",
        )


def transmission_label(status: str, submissions) -> str:
    """Was mit dem Snapshot passiert ist; Tests zählen nicht als Abgabe."""
    accepted = [item for item in submissions if item.status == "transmitted"]
    if any(item.environment == "production" for item in accepted):
        return "übermittelt"
    if accepted:
        return "nur getestet"
    return "übermittelt" if status == "uebermittelt" else "erstellt"


def recipient_name(procedure: str) -> str:
    """Empfänger der Meldung (sächlich: „das“, „beim“)."""
    return "Bundeszentralamt für Steuern" if procedure == ELSTER_PROCEDURE_ZM else "Finanzamt"


def instance_environment() -> str:
    return elster_readiness(current_app.config)["environment"]


def notices_redirect(session, company_id: int):
    """Weiterleitung zu den Pflichthinweisen, solange der Benutzer sie nicht bestätigt hat."""
    if not eric_notice_missing(session, changed_by(), current_app.config):
        return None
    flash(NOTICE_REQUIRED_MESSAGE, "warning")
    return redirect(url_for("main.elster_notices_page", company_id=company_id))


def render_send_page(
    session,
    template: str,
    *,
    record,
    result: dict,
    display_name: str,
    procedure: str,
    send_url: str,
    hidden_inputs: dict[str, str] | None = None,
    open_input: str | None = None,
    back_url: str | None = None,
    back_label: str = "Zurück zur Umsatzsteuer",
    correction_note: str = CORRECTION_NOTE,
    **context,
):
    """Sendeseite zum Ergebnis des ERiC-Preflights.

    ``hidden_inputs`` gehen mit beiden Sendeformularen mit; ``open_input`` nennt eine Angabe, die
    vor dem Senden noch fehlt.
    """
    environment = result["environment"]
    readiness = result["readiness"]
    validation = result["eric_validation"] or {}
    findings = validation.get("findings") or []
    already_sent = filed_submission(session, record)
    # Fehlendes Zertifikat und frühere Abgabe haben auf der Seite einen eigenen Platz.
    problems = [
        ELSTER_ERROR_TEXTS.get(error, error)
        for error in result["errors"]
        if error != "ERiC transport is not configured."
        and not error.startswith(ALREADY_FILED)
        and not (findings and error.startswith("ERiC-Prüfung fehlgeschlagen"))
    ] + findings
    if not readiness["eric_validation_available"]:
        problems.append(ELSTER_ERROR_TEXTS["ERiC library is not configured."])
    user = current_user()
    submissions = sorted(record.elster_submissions, key=lambda item: item.id, reverse=True)
    return render_template(
        template,
        record=record,
        company=record.company,
        display_name=display_name,
        recipient=recipient_name(procedure),
        send_url=send_url,
        back_url=back_url
        or url_for(
            "main.vat_returns_page", company_id=record.company_id, period=record.period_label
        ),
        back_label=back_label,
        correction_note=correction_note,
        environment=environment,
        production=environment == "production",
        validated=validation.get("status") == "validated",
        problems=problems,
        hints=validation.get("hints") or [],
        certificate_missing=not readiness["certificate_exists"],
        certificate_name=readiness["certificate_alias"] or "Zertifikat der Instanz",
        can_send=result["ok"] and validation.get("status") == "validated",
        # Der Testversand braucht nur einen gültigen Datensatz und ein Zertifikat, nicht das
        # Ende des Zeitraums. Nach der Abgabe hätte er keinen Zweck mehr.
        can_test=environment == "production"
        and validation.get("status") == "validated"
        and readiness["eric_transport_available"]
        and already_sent is None
        and open_input is None,
        can_write=user is None or user["role"] in WRITE_ROLES,
        already_sent=already_sent,
        hidden_inputs=hidden_inputs or {},
        open_input=open_input,
        submissions=[item for item in submissions if item.transport == "eric"],
        **context,
    )


def handle_send(page, *, company_id: int, submit: Callable[[str], ElsterSubmission]):
    """Prüft Bestätigung und Umgebung, sendet dann mit ``submit(environment)``."""
    environment = instance_environment()
    if request.form.get("confirmed") != "1":
        flash("Bitte bestätigen Sie das Senden.", "error")
        return page
    if request.form.get("environment") == "test":
        # Mit Testmerker geht es auch im Echtbetrieb; eine Abgabe wird daraus nie.
        environment = "test"
    if request.form.get("environment") != environment:
        # Bestätigt wurde Test oder Echtbetrieb; dazwischen darf nichts wechseln.
        flash("Die ELSTER-Umgebung hat sich geändert. Bitte erneut bestätigen.", "error")
        return page
    try:
        submission = submit(environment)
    except ElsterNoticeRequiredError as exc:
        flash(str(exc), "warning")
        return redirect(url_for("main.elster_notices_page", company_id=company_id))
    except ElsterError as exc:
        # Protokollierte Versuche tragen den eigentlichen Fehler als Ursache.
        flash(f"Nicht übermittelt: {elster_error_text(str(exc.__cause__ or exc))}", "error")
        return page
    flash_submission_result(submission)
    return page
