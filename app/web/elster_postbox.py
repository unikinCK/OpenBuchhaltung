"""ELSTER-Postfach: Bescheide und Schreiben abrufen und als Belege ablegen."""

from __future__ import annotations

from flask import current_app, flash, redirect, render_template, request, url_for
from sqlalchemy import select

from app.auth import WRITE_ROLES, current_user
from app.services.elster import ElsterError, ElsterNoticeRequiredError, elster_readiness
from app.services.elster_certificates import (
    get_company_elster_certificate,
    serialize_company_elster_certificate,
)
from app.services.elster_notices import eric_notice_missing
from app.services.elster_postbox import (
    DOCUMENT_CATEGORY_NAME,
    PostboxResult,
    confirm_postbox,
    fetch_postbox,
    list_postbox_items,
    mark_postbox_items_seen,
)
from app.services.elster_postbox_auto import (
    auto_fetch_status,
    disable_postbox_auto_fetch,
    enable_postbox_auto_fetch,
)
from app.services.elster_postbox_deadlines import notice_deadlines
from app.services.elster_postbox_xml import DOCUMENT_TYPES
from app.services.tax_office_messages import OBJECTABLE_NOTICES
from app.web.blueprint import main_bp
from app.web.helpers import (
    changed_by,
    company_context,
    get_session_factory,
    require_company_access,
)
from domain.models import Document


@main_bp.get("/elster-postfach")
def elster_postbox_page():
    with get_session_factory()() as session:
        companies, company_id = company_context(session)
        company = require_company_access(session, company_id) if company_id else None
        items = list_postbox_items(session, company_id=company_id) if company_id else []
        document_ids = {document_id for item in items for document_id in item.document_ids}
        documents = (
            {
                document.id: document
                for document in session.scalars(
                    select(Document).where(
                        Document.company_id == company_id, Document.id.in_(document_ids)
                    )
                )
            }
            if document_ids
            else {}
        )
        certificate = (
            serialize_company_elster_certificate(
                get_company_elster_certificate(session, company_id), company_id=company_id
            )
            if company_id
            else None
        )
        user = current_user()
        return render_template(
            "elster_postfach.html",
            companies=companies,
            selected_company_id=company_id,
            company=company,
            readiness=elster_readiness(current_app.config, certificate),
            notice_missing=eric_notice_missing(session, changed_by(), current_app.config),
            can_write=user is None or user["role"] in WRITE_ROLES,
            auto_fetch=(
                auto_fetch_status(session, company_id, current_app.config) if company_id else None
            ),
            deadlines=(
                {
                    entry.item_id: entry
                    for entry in notice_deadlines(session, company_id, items=items)
                }
                if company_id
                else {}
            ),
            unseen=sum(item.seen_at is None for item in items),
            stored=[item for item in items if item.status == "stored"],
            review=[item for item in items if item.status == "review"],
            messages=[item for item in items if item.status == "message"],
            unconfirmed=sum(
                item.status == "stored" and item.confirmed_at is None for item in items
            ),
            documents=documents,
            type_labels=DOCUMENT_TYPES,
            objectable_types=OBJECTABLE_NOTICES,
            category_name=DOCUMENT_CATEGORY_NAME,
        )


def _flash_result(result: PostboxResult) -> None:
    if result.stored:
        flash(f"{len(result.stored)} Dokument(e) als Beleg abgelegt.", "success")
    elif not result.errors:
        flash("Keine neuen Dokumente für diese Gesellschaft.", "info")
    if result.remaining:
        flash(f"Es liegen noch {result.remaining} Dokumente bereit. Bitte erneut abrufen.", "info")
    if result.other_tax_numbers:
        flash(
            f"{result.other_tax_numbers} Dokument(e) gehören zu einer anderen Steuernummer und "
            "wurden nicht geladen.",
            "info",
        )
    for error in result.errors:
        flash(f"Nicht abgelegt: {error}", "error")


@main_bp.post("/elster-postfach/abrufen")
def elster_postbox_fetch_action():
    company_id = request.form.get("company_id", type=int)
    page = redirect(url_for("main.elster_postbox_page", company_id=company_id))
    with get_session_factory()() as session:
        require_company_access(session, company_id)
        arguments = {
            "session": session,
            "company_id": company_id,
            "changed_by": changed_by(),
            "config": current_app.config,
        }
        action = request.form.get("action")
        item_ids = request.form.getlist("item_id", type=int)
        if action == "take_over" and not item_ids:
            flash("Bitte mindestens ein Dokument auswählen.", "error")
            return page
        try:
            if action == "confirm":
                result = confirm_postbox(**arguments)
                if not result.unconfirmed:
                    flash("Der Empfang ist bei ELSTER bestätigt.", "success")
            else:
                result = fetch_postbox(
                    **arguments,
                    include_fetched=request.form.get("include_fetched") == "1",
                    take_over_ids=item_ids if action == "take_over" else (),
                )
                _flash_result(result)
        except ElsterNoticeRequiredError as exc:
            flash(str(exc), "warning")
            return redirect(url_for("main.elster_notices_page", company_id=company_id))
        except ElsterError as exc:
            flash(f"Abruf nicht möglich: {exc}", "error")
    return page


@main_bp.post("/elster-postfach/automatik")
def elster_postbox_auto_fetch_action():
    """Schaltet den täglichen automatischen Abruf der Gesellschaft ein oder aus."""
    company_id = request.form.get("company_id", type=int)
    page = redirect(
        url_for("main.elster_postbox_page", company_id=company_id, _anchor="automatik")
    )
    with get_session_factory()() as session:
        require_company_access(session, company_id)
        try:
            if request.form.get("action") == "disable":
                disable_postbox_auto_fetch(
                    session=session, company_id=company_id, changed_by=changed_by()
                )
                flash("Der automatische Abruf ist ausgeschaltet.", "success")
            else:
                enable_postbox_auto_fetch(
                    session=session,
                    company_id=company_id,
                    user_id=(current_user() or {}).get("id"),
                    changed_by=changed_by(),
                    config=current_app.config,
                )
                flash(
                    "Der automatische Abruf ist eingeschaltet. Er läuft täglich in Ihrem Namen.",
                    "success",
                )
        except ElsterNoticeRequiredError as exc:
            flash(str(exc), "warning")
            return redirect(url_for("main.elster_notices_page", company_id=company_id))
        except ElsterError as exc:
            flash(f"Einschalten nicht möglich: {exc}", "error")
    return page


@main_bp.post("/elster-postfach/gelesen")
def elster_postbox_seen_action():
    """Markiert einzelne oder alle neuen Dokumente als gelesen."""
    company_id = request.form.get("company_id", type=int)
    with get_session_factory()() as session:
        require_company_access(session, company_id)
        count = mark_postbox_items_seen(
            session=session,
            company_id=company_id,
            changed_by=changed_by(),
            item_ids=request.form.getlist("item_id", type=int),
        )
    flash(f"{count} Dokument(e) als gelesen markiert.", "success")
    return redirect(url_for("main.elster_postbox_page", company_id=company_id))
