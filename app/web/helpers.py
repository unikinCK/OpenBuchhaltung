"""Gemeinsame Helfer für alle UI-Routenmodule des main-Blueprints."""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass
from datetime import date
from decimal import Decimal
from itertools import zip_longest
from pathlib import Path

from flask import abort, current_app, g, request

from app.auth import current_tenant_id, current_user
from app.services.documents import (
    DOCUMENT_SIGNATURE_PROBE_BYTES,
    document_content_error_code,
)
from app.services.incoming_invoice import InvoiceTaxSplit, parse_tax_splits
from app.services.journal_entries import parse_decimal
from app.services.scoping import scoped_select
from domain.formatting import plain_number
from domain.models import Company, FiscalYear, Period

ALLOWED_DOCUMENT_EXTENSIONS = {".pdf", ".jpg", ".jpeg", ".png"}
ALLOWED_DOCUMENT_MIME_TYPES = {"application/pdf", "image/jpeg", "image/png"}

MONTH_NAMES = [
    "Januar",
    "Februar",
    "März",
    "April",
    "Mai",
    "Juni",
    "Juli",
    "August",
    "September",
    "Oktober",
    "November",
    "Dezember",
]


def get_session_factory():
    session_factory = current_app.extensions.get("db_session_factory")
    if session_factory is None:
        raise RuntimeError("DB session factory is not configured")
    return session_factory


def require_company_access(session, company_id: int) -> Company:
    """Load a company and enforce that it belongs to the user's tenant scope."""
    company = session.get(Company, company_id)
    if company is None:
        abort(404)
    tenant_id = current_tenant_id()
    if tenant_id is not None and company.tenant_id != tenant_id:
        abort(404)
    return company


def require_period_access(session, period_id: int) -> Period:
    period = session.get(Period, period_id)
    if period is None:
        abort(404)
    fiscal_year = session.get(FiscalYear, period.fiscal_year_id)
    require_company_access(session, fiscal_year.company_id)
    return period


DEFAULT_PAGE_SIZE = 100
MAX_PAGE_SIZE = 500


def pagination_args(
    default: int = DEFAULT_PAGE_SIZE, maximum: int = MAX_PAGE_SIZE
) -> tuple[int, int]:
    """Liest limit/offset aus der Query, geclampt auf sinnvolle Grenzen."""
    limit = request.args.get("limit", type=int)
    limit = default if limit is None else max(1, min(limit, maximum))
    offset = max(0, request.args.get("offset", type=int) or 0)
    return limit, offset


@dataclass(frozen=True)
class SortState:
    """Spaltensortierung einer paginierten Liste (``?sort=<Spalte>&dir=asc|desc``)."""

    key: str
    descending: bool
    explicit: bool = False

    @property
    def direction(self) -> str:
        return "desc" if self.descending else "asc"

    @property
    def url_args(self) -> dict[str, str]:
        """Für Paginierungs- und Filterlinks; leer, solange die Standardsortierung gilt."""
        return {"sort": self.key, "dir": self.direction} if self.explicit else {}

    def order_by(self, *expressions, tiebreak=(), then=()) -> list:
        """ORDER-BY-Klauseln in Sortierrichtung, danach ``tiebreak`` (ebenfalls in
        Sortierrichtung) und ``then`` (unverändert) für eine stabile Reihenfolge.
        Leere Werte stehen in beiden Richtungen am Ende."""
        clauses = [
            (expression.desc() if self.descending else expression.asc()).nulls_last()
            for expression in expressions
        ]
        clauses += [
            expression.desc() if self.descending else expression.asc() for expression in tiebreak
        ]
        return [*clauses, *then]

    def sort_list(self, items: list, key) -> list:
        """Sortiert bereits geladene Zeilen; ``None``-Schlüssel stehen am Ende."""
        present = [item for item in items if key(item) is not None]
        missing = [item for item in items if key(item) is None]
        return sorted(present, key=key, reverse=self.descending) + missing


def sort_args(columns: Iterable[str], default: str, *, descending: bool = False) -> SortState:
    """Sortierspalte aus der Query; unbekannte Spalten fallen auf ``default`` zurück."""
    key = (request.args.get("sort") or "").strip()
    if key not in columns:
        return SortState(key=default, descending=descending)
    return SortState(key=key, descending=request.args.get("dir") == "desc", explicit=True)


def search_args() -> tuple[str | None, date | None, date | None]:
    """Suchbegriff und Datumsbereich aus der Query (ungültige Daten -> None)."""
    query = (request.args.get("q") or "").strip() or None

    def parse(name: str) -> date | None:
        raw = (request.args.get(name) or "").strip()
        if not raw:
            return None
        try:
            return date.fromisoformat(raw)
        except ValueError:
            return None

    return query, parse("date_from"), parse("date_to")


def filter_url_args(
    query: str | None, date_from, date_to, **extra: object
) -> dict[str, object]:
    """Nicht-leere Filterwerte als url_for-Parameter (für Paginierungslinks)."""
    args: dict[str, object] = {}
    if query:
        args["q"] = query
    if date_from:
        args["date_from"] = date_from.isoformat()
    if date_to:
        args["date_to"] = date_to.isoformat()
    args.update({key: value for key, value in extra.items() if value})
    return args


def changed_by() -> str:
    user = current_user()
    return user["username"] if user else "web-form"


# Zuletzt angezeigte Gesellschaft. Eigener Cookie statt Flask-Session, damit die Auswahl
# Abmeldung und Sitzungsablauf übersteht. Der Wert ist nur eine Vorauswahl:
# ``company_context`` prüft ihn bei jedem Aufruf gegen die erlaubten Gesellschaften.
COMPANY_COOKIE = "obh_company"
COMPANY_COOKIE_MAX_AGE = 365 * 24 * 60 * 60


def note_shown_company(_sender, context, **_extra) -> None:
    """``template_rendered``-Empfänger: merkt sich, welche Gesellschaft die Seite zeigt.

    Maßgeblich ist die Anzeige und nicht ``?company_id=``: Detailseiten (Partner, Konto,
    Rechnung …) ergeben ihre Gesellschaft aus dem Datensatz.
    """
    company_id = context.get("selected_company_id")
    if request and request.blueprint == "main" and isinstance(company_id, int):
        g.shown_company_id = company_id


def remember_shown_company(response):
    """after_request-Hook: schreibt die angezeigte Gesellschaft in den Cookie."""
    company_id = g.get("shown_company_id")
    if company_id is not None and request.cookies.get(COMPANY_COOKIE) != str(company_id):
        response.set_cookie(
            COMPANY_COOKIE,
            str(company_id),
            max_age=COMPANY_COOKIE_MAX_AGE,
            secure=bool(current_app.config.get("SESSION_COOKIE_SECURE")),
            httponly=True,
            samesite="Lax",
        )
    return response


def company_context(session) -> tuple[list[Company], int | None]:
    """Companies im Tenant-Scope plus validierte Auswahl.

    Reihenfolge: ``?company_id=``, bei POST das Formularfeld ``company_id``, dann die
    zuletzt angezeigte Gesellschaft, sonst die erste nach Name.
    """
    tenant_scope = current_tenant_id()
    companies = (
        session.execute(scoped_select(Company, tenant_id=tenant_scope).order_by(Company.name))
        .scalars()
        .all()
    )

    accessible_ids = {company.id for company in companies}
    for source in (request.args, request.form, request.cookies):
        key = COMPANY_COOKIE if source is request.cookies else "company_id"
        company_id = source.get(key, type=int)
        if company_id in accessible_ids:
            return companies, company_id
    return companies, companies[0].id if companies else None


def _uploaded_file_size(uploaded_file) -> int | None:
    stream = uploaded_file.stream
    if not hasattr(stream, "tell") or not hasattr(stream, "seek"):
        return None
    current_position = stream.tell()
    stream.seek(0, 2)
    size = stream.tell()
    stream.seek(current_position)
    return size


def _uploaded_file_head(uploaded_file, num_bytes: int) -> bytes | None:
    stream = uploaded_file.stream
    if not hasattr(stream, "tell") or not hasattr(stream, "seek"):
        return None
    current_position = stream.tell()
    stream.seek(0)
    head = stream.read(num_bytes)
    stream.seek(current_position)
    return head


DOCUMENT_UPLOAD_ERROR_MESSAGES = {
    "too_large": "Der Beleg ist zu groß.",
    "too_small": (
        "Der Beleg ist zu klein und wirkt unvollständig – bitte die Originaldatei "
        "ohne zusätzliche Komprimierung hochladen."
    ),
    "signature_mismatch": (
        "Der Dateiinhalt passt nicht zum Dateityp – der Beleg ist vermutlich "
        "beschädigt oder wurde beim Verkleinern zerstört."
    ),
}


def document_upload_error(uploaded_file, file_name: str) -> str | None:
    extension = Path(file_name).suffix.lower()
    if extension not in ALLOWED_DOCUMENT_EXTENSIONS:
        return "Nur PDF-, JPG- und PNG-Belege dürfen hochgeladen werden."

    mimetype = uploaded_file.mimetype or "application/octet-stream"
    if mimetype not in ALLOWED_DOCUMENT_MIME_TYPES:
        return "Der Dateityp des Belegs ist nicht erlaubt."

    file_size = _uploaded_file_size(uploaded_file)
    if file_size is None:
        return None
    head = _uploaded_file_head(uploaded_file, DOCUMENT_SIGNATURE_PROBE_BYTES)
    error_code = document_content_error_code(
        mime_type=mimetype,
        content_head=head or b"",
        content_size=file_size,
        max_bytes=current_app.config.get("DOCUMENT_MAX_UPLOAD_BYTES"),
        min_bytes=current_app.config.get("DOCUMENT_MIN_UPLOAD_BYTES"),
    )
    if error_code:
        return DOCUMENT_UPLOAD_ERROR_MESSAGES[error_code]

    return None


def parse_form_amount(raw: str) -> Decimal:
    """Betrag aus einem Formularfeld, deutsch (``1.234,56``, ``300.000``) oder ``1234.56``."""
    return parse_decimal(plain_number(raw))


def optional_form_amount(raw: str | None) -> Decimal | None:
    """Wie ``parse_form_amount``; ein leeres Feld ergibt ``None``."""
    raw = (raw or "").strip()
    return parse_form_amount(raw) if raw else None


def optional_form_rate(raw: str | None) -> Decimal | None:
    """Prozentsatz mit Komma oder Punkt (``23,0769``, ``23.0769``); leer ergibt ``None``.

    Anders als bei Beträgen ist ein Punkt hier nie ein Tausenderpunkt: ``14.600`` sind 14,6.
    """
    raw = (raw or "").strip()
    return parse_decimal(raw.replace(",", "."), places=None) if raw else None


def optional_form_quantity(raw: str | None) -> Decimal | None:
    """Menge in deutscher Schreibweise wie ein Betrag, aber ohne Cent-Prüfung."""
    raw = (raw or "").strip()
    return parse_decimal(plain_number(raw), places=None) if raw else None


def form_tax_splits(form) -> list[InvoiceTaxSplit] | None:
    """Aufteilung je Steuersatz aus den Zeilen der Belegbuchungsmaske.

    Beträge dürfen deutsch oder technisch geschrieben sein; leere Zeilen
    entfallen. Ungültige Eingaben lösen ``ValueError`` aus.
    """
    rows = zip_longest(
        form.getlist("split_net_amount"),
        form.getlist("split_tax_amount"),
        form.getlist("split_tax_code_id"),
        form.getlist("split_expense_account_id"),
        fillvalue="",
    )
    return parse_tax_splits(
        [
            {
                "net_amount": str(parse_form_amount(net)) if net.strip() else "0",
                "tax_amount": str(parse_form_amount(tax)) if tax.strip() else "0",
                "tax_code_id": tax_code_id.strip(),
                "expense_account_id": account_id.strip(),
            }
            for net, tax, tax_code_id, account_id in rows
        ]
    )


def form_tip_amount(form) -> Decimal | None:
    """Trinkgeld aus der Belegbuchungsmaske (leer = keins)."""
    return optional_form_amount(form.get("tip_amount"))

