"""Tests für die UStVA-Kennziffern-Berechnung und Snapshots."""

from __future__ import annotations

from datetime import date
from decimal import Decimal
from pathlib import Path

import pytest
from sqlalchemy import create_engine, event, select
from sqlalchemy.orm import Session

from app import create_app
from app.auth import hash_password
from app.services.elster import (
    ElsterError,
    EricElsterTransport,
    MockElsterTransport,
    elster_readiness,
    elster_submission_summary,
    list_elster_submissions,
    preflight_vat_return,
    retry_elster_submission,
    submit_vat_return,
)
from app.services.elster_notices import NOTICE_VERSION, acknowledge_notices
from app.services.journal_entries import (
    JournalEntryInput,
    JournalLineInput,
    create_journal_entry,
    reverse_journal_entry,
)
from app.services.vat_returns import (
    VatReturnError,
    compute_vat_return,
    compute_vat_return_details,
    list_vat_returns,
    period_bounds,
    save_vat_return,
)
from domain.models import (
    Account,
    AuditLog,
    Base,
    Company,
    FiscalYear,
    TaxCode,
    Tenant,
    User,
    VatReturn,
)


@pytest.fixture()
def session() -> Session:
    engine = create_engine("sqlite+pysqlite:///:memory:")

    @event.listens_for(engine, "connect")
    def set_sqlite_pragma(dbapi_connection, connection_record):  # type: ignore[no-untyped-def]
        del connection_record
        cursor = dbapi_connection.cursor()
        cursor.execute("PRAGMA foreign_keys=ON")
        cursor.close()

    Base.metadata.create_all(engine)
    with Session(engine) as test_session:
        yield test_session


def _seed(session: Session) -> Company:
    tenant = Tenant(name="UStVA Tenant")
    company = Company(
        tenant=tenant,
        name="UStVA GmbH",
        currency_code="EUR",
        street="Teststraße 1",
        postal_code="12345",
        city="Teststadt",
        # Teststeuernummer aus der ERiC-Dokumentation (Testfinanzamt).
        tax_number="1096081508187",
    )
    session.add_all([tenant, company])
    session.flush()

    accounts = {
        "1200": ("Bank", "asset"),
        "1400": ("Forderungen", "asset"),
        "1576": ("Abziehbare Vorsteuer 19 %", "asset"),
        "1776": ("Umsatzsteuer 19 %", "liability"),
        "1771": ("Umsatzsteuer 7 %", "liability"),
        "1600": ("Verbindlichkeiten", "liability"),
        "4200": ("Miete", "expense"),
        "8400": ("Erlöse 19 %", "revenue"),
        "8300": ("Erlöse 7 %", "revenue"),
        "8100": ("Steuerfreie Erlöse", "revenue"),
    }
    for code, (name, account_type) in accounts.items():
        session.add(
            Account(
                tenant_id=tenant.id,
                company_id=company.id,
                code=code,
                name=name,
                account_type=account_type,
            )
        )
    session.flush()

    def account_id(code: str) -> int:
        return session.scalar(
            select(Account.id).where(Account.company_id == company.id, Account.code == code)
        )

    session.add_all(
        [
            TaxCode(
                tenant_id=tenant.id,
                company_id=company.id,
                code="USt19",
                rate=Decimal("19.00"),
                vat_account_id=account_id("1776"),
            ),
            TaxCode(
                tenant_id=tenant.id,
                company_id=company.id,
                code="USt7",
                rate=Decimal("7.00"),
                vat_account_id=account_id("1771"),
            ),
            TaxCode(
                tenant_id=tenant.id,
                company_id=company.id,
                code="VSt19",
                kind="input",
                rate=Decimal("19.00"),
                vat_account_id=account_id("1576"),
            ),
            TaxCode(
                tenant_id=tenant.id,
                company_id=company.id,
                code="frei",
                rate=Decimal("0.00"),
            ),
        ]
    )
    session.commit()
    return company


def _acknowledge_notices(session: Session, username: str = "pytest") -> None:
    """Benutzer mit bestätigten ELSTER-Hinweisen; ohne sie ist ERiC gesperrt."""
    user = User(username=username, password_hash="x", role="Buchhalter", tenant_id=None)
    session.add(user)
    session.flush()
    acknowledge_notices(
        session=session, user_id=user.id, version=NOTICE_VERSION, confirmed=True
    )


def _create_test_app(tmp_path: Path):
    return create_app(
        {
            "TESTING": True,
            "DATABASE_URL": f"sqlite+pysqlite:///{tmp_path / 'test_elster.db'}",
        }
    )


def _make_eric_config(tmp_path: Path, *, status: str = "transmitted") -> dict[str, str]:
    eric_library = tmp_path / "libericapi.dylib"
    certificate = tmp_path / "certificate.pfx"
    command = tmp_path / "eric-runner.py"
    eric_library.write_text("fake", encoding="utf-8")
    certificate.write_text("fake", encoding="utf-8")
    command.write_text(
        "#!/usr/bin/env python3\n"
        "import json\n"
        "import os\n"
        f"status = {status!r}\n"
        "if os.environ['ELSTER_ERIC_MODE'] == 'validate':\n"
        "    status = 'validated' if status == 'transmitted' else status\n"
        "ticket = 'ERIC-' + os.environ['ELSTER_PAYLOAD_SHA256'][:12].upper()\n"
        "response = {\n"
        "    'status': status,\n"
        "    'transfer_ticket': ticket if status == 'transmitted' else '',\n"
        "    'response_protocol': 'ERiC runner ' + status + ' ' + "
        "os.environ['ELSTER_PERIOD_LABEL'],\n"
        "}\n"
        "with open(os.environ['ELSTER_RESPONSE_JSON'], 'w', encoding='utf-8') as handle:\n"
        "    json.dump(response, handle)\n",
        encoding="utf-8",
    )
    command.chmod(0o755)
    return {
        "ELSTER_ENVIRONMENT": "production",
        "ELSTER_HERSTELLER_ID": "12345",
        "ELSTER_ERIC_LIBRARY_PATH": str(eric_library),
        "ELSTER_CERTIFICATE_PATH": str(certificate),
        "ELSTER_CERTIFICATE_PIN": "123456",
        "ELSTER_CERTIFICATE_ALIAS": "prod-cert",
        "ELSTER_ERIC_COMMAND": str(command),
    }


def _account_id(session: Session, company: Company, code: str) -> int:
    return session.scalar(
        select(Account.id).where(Account.company_id == company.id, Account.code == code)
    )


def _tax_code_id(session: Session, company: Company, code: str) -> int:
    return session.scalar(
        select(TaxCode.id).where(TaxCode.company_id == company.id, TaxCode.code == code)
    )


def _book(session: Session, company: Company, *, entry_date, description, lines) -> None:
    create_journal_entry(
        session=session,
        payload=JournalEntryInput(
            company_id=company.id,
            entry_date=entry_date,
            description=description,
            status="posted",
            changed_by="pytest",
            lines=lines,
        ),
    )


def _seed_bookings(session: Session, company: Company) -> None:
    """Mai 2026: 1.000,50 € netto zu 19 %, 200 € netto zu 7 %, 100 € steuerfrei,
    Eingangsrechnung 500 € netto mit 19 % Vorsteuer."""
    _book(
        session,
        company,
        entry_date=date(2026, 5, 5),
        description="Ausgangsrechnung 19 %",
        lines=[
            JournalLineInput(
                account_id=_account_id(session, company, "1400"),
                debit_amount=Decimal("1190.60"),
            ),
            JournalLineInput(
                account_id=_account_id(session, company, "8400"),
                credit_amount=Decimal("1000.50"),
                tax_code_id=_tax_code_id(session, company, "USt19"),
            ),
        ],
    )
    _book(
        session,
        company,
        entry_date=date(2026, 5, 12),
        description="Ausgangsrechnung 7 %",
        lines=[
            JournalLineInput(
                account_id=_account_id(session, company, "1400"),
                debit_amount=Decimal("214.00"),
            ),
            JournalLineInput(
                account_id=_account_id(session, company, "8300"),
                credit_amount=Decimal("200.00"),
                tax_code_id=_tax_code_id(session, company, "USt7"),
            ),
        ],
    )
    _book(
        session,
        company,
        entry_date=date(2026, 5, 20),
        description="Steuerfreier Umsatz",
        lines=[
            JournalLineInput(
                account_id=_account_id(session, company, "1200"),
                debit_amount=Decimal("100.00"),
            ),
            JournalLineInput(
                account_id=_account_id(session, company, "8100"),
                credit_amount=Decimal("100.00"),
                tax_code_id=_tax_code_id(session, company, "frei"),
            ),
        ],
    )
    _book(
        session,
        company,
        entry_date=date(2026, 5, 25),
        description="Eingangsrechnung Miete",
        lines=[
            JournalLineInput(
                account_id=_account_id(session, company, "4200"),
                debit_amount=Decimal("500.00"),
                tax_code_id=_tax_code_id(session, company, "VSt19"),
            ),
            JournalLineInput(
                account_id=_account_id(session, company, "1600"),
                credit_amount=Decimal("595.00"),
            ),
        ],
    )
    # Juni-Buchung: darf im Mai nicht auftauchen.
    _book(
        session,
        company,
        entry_date=date(2026, 6, 2),
        description="Ausgangsrechnung Juni",
        lines=[
            JournalLineInput(
                account_id=_account_id(session, company, "1400"),
                debit_amount=Decimal("119.00"),
            ),
            JournalLineInput(
                account_id=_account_id(session, company, "8400"),
                credit_amount=Decimal("100.00"),
                tax_code_id=_tax_code_id(session, company, "USt19"),
            ),
        ],
    )


def _amounts_by_kz(rows) -> dict[str, Decimal]:
    return {row.kennziffer: row.amount for row in rows}


def test_period_bounds() -> None:
    assert period_bounds("2026-05") == (date(2026, 5, 1), date(2026, 5, 31), "2026-05")
    assert period_bounds("2026-q2") == (date(2026, 4, 1), date(2026, 6, 30), "2026-Q2")
    assert period_bounds("2026-12") == (date(2026, 12, 1), date(2026, 12, 31), "2026-12")
    assert period_bounds("2026-h1") == (date(2026, 1, 1), date(2026, 6, 30), "2026-H1")
    assert period_bounds("2026-H2") == (date(2026, 7, 1), date(2026, 12, 31), "2026-H2")
    assert period_bounds("2026") == (date(2026, 1, 1), date(2026, 12, 31), "2026")
    assert period_bounds(" 2026 ") == (date(2026, 1, 1), date(2026, 12, 31), "2026")
    with pytest.raises(VatReturnError):
        period_bounds("2026-13")
    with pytest.raises(VatReturnError):
        period_bounds("2026-Q5")
    with pytest.raises(VatReturnError):
        period_bounds("2026-H3")
    with pytest.raises(VatReturnError):
        period_bounds("2026-H0")
    with pytest.raises(VatReturnError):
        period_bounds("Mai 2026")


def test_compute_vat_return_monthly(session: Session) -> None:
    company = _seed(session)
    _seed_bookings(session, company)

    rows = compute_vat_return(
        session=session,
        company_id=company.id,
        date_from=date(2026, 5, 1),
        date_to=date(2026, 5, 31),
    )
    amounts = _amounts_by_kz(rows)

    # Bemessungsgrundlagen in vollen Euro abgerundet (1000,50 -> 1000).
    assert amounts["81"] == Decimal("1000")
    assert amounts["86"] == Decimal("200")
    assert amounts["48"] == Decimal("100")
    # Gebuchte Steuer: 19 % von 1000,50 = 190,10 (halb-auf) + 7 % von 200 = 14,00.
    assert amounts["USt"] == Decimal("204.10")
    assert amounts["66"] == Decimal("95.00")
    assert amounts["83"] == Decimal("109.10")


def test_compute_vat_return_quarter_includes_june(session: Session) -> None:
    company = _seed(session)
    _seed_bookings(session, company)

    date_from, date_to, label = period_bounds("2026-Q2")
    amounts = _amounts_by_kz(
        compute_vat_return(
            session=session, company_id=company.id, date_from=date_from, date_to=date_to
        )
    )
    assert label == "2026-Q2"
    assert amounts["81"] == Decimal("1100")  # 1000,50 + 100 -> abgerundet
    assert amounts["83"] == Decimal("128.10")


def test_storno_neutralizes_vat_return(session: Session) -> None:
    company = _seed(session)
    _seed_bookings(session, company)

    before = _amounts_by_kz(
        compute_vat_return(
            session=session,
            company_id=company.id,
            date_from=date(2026, 5, 1),
            date_to=date(2026, 5, 31),
        )
    )
    assert before["81"] == Decimal("1000")

    # Die 19 %-Ausgangsrechnung im Mai stornieren (Storno im selben Zeitraum).
    from domain.models import JournalEntry

    entry_id = session.scalar(
        select(JournalEntry.id).where(
            JournalEntry.company_id == company.id,
            JournalEntry.description == "Ausgangsrechnung 19 %",
        )
    )
    reverse_journal_entry(
        session=session,
        journal_entry_id=entry_id,
        reversal_date=date(2026, 5, 28),
        changed_by="pytest",
    )

    after = _amounts_by_kz(
        compute_vat_return(
            session=session,
            company_id=company.id,
            date_from=date(2026, 5, 1),
            date_to=date(2026, 5, 31),
        )
    )
    assert after["81"] == Decimal("0")
    assert after["USt"] == Decimal("14.00")
    assert after["83"] == Decimal("-81.00")


def test_save_vat_return_snapshot_and_duplicate(session: Session) -> None:
    company = _seed(session)
    _seed_bookings(session, company)

    vat_return = save_vat_return(
        session=session, company_id=company.id, period_label="2026-05", changed_by="pytest"
    )
    assert vat_return.period_label == "2026-05"
    assert vat_return.status == "erstellt"
    amounts = {row["kennziffer"]: row["amount"] for row in vat_return.kennzahlen}
    assert amounts["83"] == "109.10"

    audit = session.execute(
        select(AuditLog).where(
            AuditLog.entity_type == "vat_return",
            AuditLog.entity_id == str(vat_return.id),
            AuditLog.action == "created",
        )
    ).scalar_one()
    assert audit.payload["period_label"] == "2026-05"

    with pytest.raises(VatReturnError, match="bereits eine UStVA"):
        save_vat_return(
            session=session, company_id=company.id, period_label="2026-05", changed_by="pytest"
        )

    items = list_vat_returns(session=session, company_id=company.id)
    assert [item.period_label for item in items] == ["2026-05"]


def test_save_vat_return_normalizes_label(session: Session) -> None:
    company = _seed(session)
    vat_return = save_vat_return(
        session=session, company_id=company.id, period_label="2026-q2", changed_by="pytest"
    )
    assert vat_return.period_label == "2026-Q2"


def test_compute_vat_return_half_year_and_year(session: Session) -> None:
    company = _seed(session)
    _seed_bookings(session, company)

    # H1 (Jan–Jun) enthält Mai- und Juni-Buchungen: 1000,50 + 100 = 1100 (abgerundet).
    date_from, date_to, label = period_bounds("2026-H1")
    amounts = _amounts_by_kz(
        compute_vat_return(
            session=session, company_id=company.id, date_from=date_from, date_to=date_to
        )
    )
    assert label == "2026-H1"
    assert amounts["81"] == Decimal("1100")
    assert amounts["83"] == Decimal("128.10")

    # H2 (Jul–Dez) ist leer.
    date_from, date_to, _ = period_bounds("2026-H2")
    amounts_h2 = _amounts_by_kz(
        compute_vat_return(
            session=session, company_id=company.id, date_from=date_from, date_to=date_to
        )
    )
    assert amounts_h2["81"] == Decimal("0")
    assert amounts_h2["83"] == Decimal("0.00")

    # Jahr = H1 + H2.
    date_from, date_to, label = period_bounds("2026")
    amounts_year = _amounts_by_kz(
        compute_vat_return(
            session=session, company_id=company.id, date_from=date_from, date_to=date_to
        )
    )
    assert label == "2026"
    assert amounts_year["81"] == amounts["81"]
    assert amounts_year["83"] == amounts["83"]


def test_save_vat_return_half_year_and_year_snapshots(session: Session) -> None:
    company = _seed(session)
    _seed_bookings(session, company)

    half = save_vat_return(
        session=session, company_id=company.id, period_label="2026-h1", changed_by="pytest"
    )
    assert half.period_label == "2026-H1"
    assert (half.date_from, half.date_to) == (date(2026, 1, 1), date(2026, 6, 30))

    year = save_vat_return(
        session=session, company_id=company.id, period_label="2026", changed_by="pytest"
    )
    assert year.period_label == "2026"
    assert (year.date_from, year.date_to) == (date(2026, 1, 1), date(2026, 12, 31))

    # Halbjahr und Jahr sind eigenständige Zeiträume — kein Unique-Konflikt,
    # aber dasselbe Label erneut festhalten ist verboten.
    with pytest.raises(VatReturnError, match="bereits eine UStVA"):
        save_vat_return(
            session=session, company_id=company.id, period_label="2026-H1", changed_by="pytest"
        )


def test_elster_mock_submission_updates_vat_return_and_audit(session: Session) -> None:
    company = _seed(session)
    _seed_bookings(session, company)
    vat_return = save_vat_return(
        session=session, company_id=company.id, period_label="2026-05", changed_by="pytest"
    )

    preflight = preflight_vat_return(
        session=session,
        vat_return_id=vat_return.id,
        environment="test",
        transport="mock",
        config={},
    )
    assert preflight["ok"] is True
    assert preflight["period_label"] == "2026-05"
    assert len(preflight["payload_hash"]) == 64
    assert preflight["payload_size"] > 0
    assert preflight["payload"]["root_tag"] == "OpenBuchhaltungElster"
    assert preflight["payload"]["version"] == "1"
    assert preflight["payload"]["procedure"] == "ustva"
    assert preflight["payload"]["kennzahlen_count"] > 0
    assert "83" in preflight["payload"]["kennzahl_codes"]

    oversized = preflight_vat_return(
        session=session,
        vat_return_id=vat_return.id,
        environment="test",
        transport="mock",
        config={"ELSTER_MAX_PAYLOAD_BYTES": 1},
    )
    assert oversized["ok"] is False
    assert "ELSTER payload exceeds ELSTER_MAX_PAYLOAD_BYTES." in oversized["errors"]

    submission = submit_vat_return(
        session=session,
        vat_return_id=vat_return.id,
        environment="test",
        transport="mock",
        changed_by="pytest",
    )
    assert submission.status == "transmitted"
    assert submission.transfer_ticket.startswith("MOCK-USTVA-2026-05-")
    assert len(submission.payload_hash) == 64
    assert "<Period>2026-05</Period>" in submission.payload_xml
    assert session.get(VatReturn, vat_return.id).status == "uebermittelt"
    repeated_preflight = preflight_vat_return(
        session=session,
        vat_return_id=vat_return.id,
        environment="test",
        transport="mock",
        config={},
    )
    assert "UStVA was already transmitted." in repeated_preflight["warnings"]

    submissions = list_elster_submissions(session=session, company_id=company.id)
    assert [item.id for item in submissions] == [submission.id]
    audit_actions = {
        audit.action
        for audit in session.execute(select(AuditLog).where(AuditLog.company_id == company.id))
        .scalars()
        .all()
    }
    assert {"transmitted", "elster_transmitted"}.issubset(audit_actions)


def test_elster_annual_vat_return_uses_annual_procedure(session: Session) -> None:
    company = _seed(session)
    _seed_bookings(session, company)
    vat_return = save_vat_return(
        session=session, company_id=company.id, period_label="2026", changed_by="pytest"
    )

    preflight = preflight_vat_return(
        session=session,
        vat_return_id=vat_return.id,
        environment="test",
        transport="mock",
        config={},
    )
    assert preflight["ok"] is True
    assert preflight["period_label"] == "2026"
    assert preflight["declaration_type"] == "annual"
    assert preflight["payload"]["procedure"] == "ust_jahreserklaerung"
    assert preflight["payload"]["declaration_type"] == "annual"

    submission = submit_vat_return(
        session=session,
        vat_return_id=vat_return.id,
        environment="test",
        transport="mock",
        changed_by="pytest",
    )
    assert submission.status == "transmitted"
    assert submission.procedure == "ust_jahreserklaerung"
    assert submission.transfer_ticket.startswith("MOCK-UST-JAHR-2026-")
    assert "<DeclarationType>annual</DeclarationType>" in submission.payload_xml
    assert "<Period>2026</Period>" in submission.payload_xml
    assert session.get(VatReturn, vat_return.id).status == "uebermittelt"


def test_elster_transport_adapters(session: Session) -> None:
    company = _seed(session)
    vat_return = save_vat_return(
        session=session, company_id=company.id, period_label="2026-05", changed_by="pytest"
    )
    payload_hash = "a" * 64

    mock_result = MockElsterTransport().transmit(
        payload_xml="<xml />", payload_hash=payload_hash, vat_return=vat_return
    )
    assert mock_result.status == "transmitted"
    assert mock_result.transfer_ticket.startswith("MOCK-USTVA-2026-05-")

    with pytest.raises(ElsterError, match="ERiC library"):
        EricElsterTransport(eric_library_path=None, certificate_path=None).transmit(
            payload_xml="<xml />", payload_hash=payload_hash, vat_return=vat_return
        )


def test_elster_mock_rejects_production(session: Session) -> None:
    company = _seed(session)
    vat_return = save_vat_return(
        session=session, company_id=company.id, period_label="2026-05", changed_by="pytest"
    )

    with pytest.raises(ElsterError, match="test environment"):
        submit_vat_return(
            session=session,
            vat_return_id=vat_return.id,
            environment="production",
            transport="mock",
            changed_by="pytest",
        )


def test_elster_failed_submission_is_recorded(session: Session) -> None:
    company = _seed(session)
    vat_return = save_vat_return(
        session=session,
        company_id=company.id,
        period_label="2026-05",
        changed_by="pytest",
    )

    with pytest.raises(ElsterError, match="recorded as failed"):
        submit_vat_return(
            session=session,
            vat_return_id=vat_return.id,
            environment="production",
            transport="eric",
            changed_by="pytest",
            config={},
        )

    session.refresh(vat_return)
    assert vat_return.status == "erstellt"
    submissions = list_elster_submissions(session=session, company_id=company.id)
    assert len(submissions) == 1
    failed = submissions[0]
    assert failed.status == "failed"
    assert failed.transport == "eric"
    assert failed.submitted_at is None
    assert "Hersteller-ID" in failed.response_protocol
    assert "<Period>2026-05</Period>" in failed.payload_xml
    assert list_elster_submissions(
        session=session,
        company_id=company.id,
        status="failed",
        transport="eric",
        environment="production",
    ) == [failed]
    assert (
        list_elster_submissions(
            session=session,
            company_id=company.id,
            status="transmitted",
        )
        == []
    )
    summary = elster_submission_summary(session=session, company_id=company.id)
    assert summary["total"] == 1
    assert summary["by_status"]["failed"] == 1
    assert summary["by_transport"]["eric"] == 1
    assert summary["by_environment"]["production"] == 1
    assert summary["latest"]["id"] == failed.id

    with pytest.raises(ElsterError, match="recorded as failed"):
        retry_elster_submission(
            session=session,
            submission_id=failed.id,
            changed_by="pytest",
            config={},
        )
    retried_failures = list_elster_submissions(
        session=session,
        company_id=company.id,
        status="failed",
        transport="eric",
        environment="production",
    )
    assert len(retried_failures) == 2

    audit_actions = {
        item.action
        for item in session.scalars(
            select(AuditLog).where(AuditLog.company_id == company.id)
        )
    }
    assert "failed" in audit_actions
    assert "elster_transmitted" not in audit_actions


def test_elster_eric_command_transport_records_transmission(
    session: Session, tmp_path: Path
) -> None:
    company = _seed(session)
    _acknowledge_notices(session)
    _seed_bookings(session, company)
    vat_return = save_vat_return(
        session=session,
        company_id=company.id,
        period_label="2026-05",
        changed_by="pytest",
    )
    config = _make_eric_config(tmp_path)

    preflight = preflight_vat_return(
        session=session,
        vat_return_id=vat_return.id,
        environment="production",
        transport="eric",
        requested_by="pytest",
        config=config,
    )
    assert preflight["ok"] is True
    assert preflight["readiness"]["eric_command_exists"] is True
    assert preflight["elster_xml"]["ok"] is True
    assert preflight["elster_xml"]["datenart_version"] == "UStVA_2026"
    assert preflight["elster_xml"]["testmerker"] is False
    assert preflight["eric_validation"]["status"] == "validated"

    submission = submit_vat_return(
        session=session,
        vat_return_id=vat_return.id,
        environment="production",
        transport="eric",
        changed_by="pytest",
        config=config,
    )

    assert submission.status == "transmitted"
    assert submission.transport == "eric"
    assert submission.environment == "production"
    assert submission.certificate_alias == "prod-cert"
    assert submission.transfer_ticket.startswith("ERIC-")
    assert submission.response_protocol == "ERiC runner transmitted 2026-05"
    assert session.get(VatReturn, vat_return.id).status == "uebermittelt"
    # Übermittelt und protokolliert wird der amtliche ElsterXML-Datensatz.
    assert submission.payload_xml.startswith('<?xml version="1.0" encoding="UTF-8"?>\n<Elster ')
    assert "<Zeitraum>05</Zeitraum>" in submission.payload_xml
    assert "<Steuernummer>1096081508187</Steuernummer>" in submission.payload_xml
    assert "Testmerker" not in submission.payload_xml


def test_elster_eric_preflight_reports_validation_errors(
    session: Session, tmp_path: Path
) -> None:
    company = _seed(session)
    _acknowledge_notices(session)
    _seed_bookings(session, company)
    vat_return = save_vat_return(
        session=session, company_id=company.id, period_label="2026-05", changed_by="pytest"
    )
    config = {**_make_eric_config(tmp_path, status="failed"), "ELSTER_ENVIRONMENT": "test"}

    preflight = preflight_vat_return(
        session=session,
        vat_return_id=vat_return.id,
        environment="test",
        transport="eric",
        requested_by="pytest",
        config=config,
    )
    assert preflight["ok"] is False
    assert preflight["elster_xml"]["testmerker"] is True
    assert preflight["eric_validation"]["status"] == "failed"
    assert any(error.startswith("ERiC-Prüfung fehlgeschlagen") for error in preflight["errors"])

    company.tax_number = None
    session.flush()
    missing = preflight_vat_return(
        session=session,
        vat_return_id=vat_return.id,
        environment="test",
        transport="eric",
        requested_by="pytest",
        config=config,
    )
    assert missing["elster_xml"] == {
        "ok": False,
        "error": "Für ELSTER fehlt die Steuernummer der Gesellschaft.",
    }
    assert missing["eric_validation"] is None


def test_elster_eric_rejects_annual_return_for_now(session: Session, tmp_path: Path) -> None:
    company = _seed(session)
    _acknowledge_notices(session)
    _seed_bookings(session, company)
    vat_return = save_vat_return(
        session=session, company_id=company.id, period_label="2026", changed_by="pytest"
    )
    with pytest.raises(ElsterError, match="Jahreserklärung kann noch nicht"):
        submit_vat_return(
            session=session,
            vat_return_id=vat_return.id,
            environment="production",
            transport="eric",
            changed_by="pytest",
            config=_make_eric_config(tmp_path),
        )


def test_elster_eric_failed_result_keeps_vat_return_open(
    session: Session, tmp_path: Path
) -> None:
    company = _seed(session)
    _acknowledge_notices(session)
    _seed_bookings(session, company)
    vat_return = save_vat_return(
        session=session,
        company_id=company.id,
        period_label="2026-05",
        changed_by="pytest",
    )

    submission = submit_vat_return(
        session=session,
        vat_return_id=vat_return.id,
        environment="production",
        transport="eric",
        changed_by="pytest",
        config=_make_eric_config(tmp_path, status="failed"),
    )

    assert submission.status == "failed"
    assert submission.transfer_ticket == ""
    assert submission.response_protocol == "ERiC runner failed 2026-05"
    assert session.get(VatReturn, vat_return.id).status == "erstellt"


def test_elster_readiness_reports_configured_production(tmp_path: Path) -> None:
    readiness = elster_readiness(_make_eric_config(tmp_path))
    assert readiness["production_ready"] is True
    assert readiness["eric_transport_available"] is True
    assert readiness["certificate_alias"] == "prod-cert"
    assert readiness["eric_command_exists"] is True
    assert readiness["missing_production_requirements"] == []
    required_checks = [
        item for item in readiness["checks"] if item["required_for_production"]
    ]
    assert required_checks
    assert all(item["ok"] for item in required_checks)
    assert readiness["warnings"] == []


def test_elster_api_submits_vat_return(tmp_path: Path) -> None:
    app = _create_test_app(tmp_path)
    with app.extensions["db_session_factory"]() as session:
        company = _seed(session)
        session.add(
            User(
                username="admin",
                password_hash=hash_password("admin123"),
                role="Admin",
                tenant_id=None,
            )
        )
        vat_return = save_vat_return(
            session=session,
            company_id=company.id,
            period_label="2026-05",
            changed_by="pytest",
        )
        vat_return_id = vat_return.id

    client = app.test_client()
    preflight_response = client.post(
        "/api/v1/elster/ustva/preflight",
        json={"vat_return_id": vat_return_id, "environment": "test", "transport": "mock"},
    )
    assert preflight_response.status_code == 200
    preflight_payload = preflight_response.get_json()
    assert preflight_payload["ok"] is True
    assert preflight_payload["period_label"] == "2026-05"
    assert len(preflight_payload["payload_hash"]) == 64
    assert preflight_payload["payload"]["procedure"] == "ustva"
    assert "83" in preflight_payload["payload"]["kennzahl_codes"]

    failed_preflight = client.post(
        "/api/v1/elster/ustva/preflight",
        json={
            "vat_return_id": vat_return_id,
            "environment": "production",
            "transport": "mock",
        },
    )
    assert failed_preflight.status_code == 422
    assert failed_preflight.get_json()["ok"] is False

    response = client.post(
        "/api/v1/elster/ustva/submit",
        json={"vat_return_id": vat_return_id, "environment": "test", "transport": "mock"},
    )
    assert response.status_code == 201
    payload = response.get_json()
    assert payload["status"] == "transmitted"
    assert payload["transfer_ticket"].startswith("MOCK-USTVA-2026-05-")
    assert payload["payload_hash_valid"] is True

    listed = client.get(
        "/api/v1/elster/submissions",
        query_string={"company_id": payload["company_id"], "vat_return_id": vat_return_id},
    )
    assert listed.status_code == 200
    assert [item["id"] for item in listed.get_json()["submissions"]] == [payload["id"]]
    assert listed.get_json()["filters"]["vat_return_id"] == vat_return_id

    filtered = client.get(
        "/api/v1/elster/submissions",
        query_string={
            "company_id": payload["company_id"],
            "status": "transmitted",
            "transport": "mock",
            "environment": "test",
        },
    )
    assert filtered.status_code == 200
    assert [item["id"] for item in filtered.get_json()["submissions"]] == [payload["id"]]

    summary_response = client.get(
        "/api/v1/elster/submissions/summary",
        query_string={"company_id": payload["company_id"]},
    )
    assert summary_response.status_code == 200
    summary = summary_response.get_json()
    assert summary["total"] == 1
    assert summary["by_status"]["transmitted"] == 1
    assert summary["by_transport"]["mock"] == 1
    assert summary["by_environment"]["test"] == 1
    assert summary["latest"]["id"] == payload["id"]

    invalid_filter = client.get(
        "/api/v1/elster/submissions",
        query_string={"company_id": payload["company_id"], "status": "bogus"},
    )
    assert invalid_filter.status_code == 400
    assert "status must" in invalid_filter.get_json()["error"]

    detail = client.get(f"/api/v1/elster/submissions/{payload['id']}")
    assert detail.status_code == 200
    detail_payload = detail.get_json()
    assert detail_payload["id"] == payload["id"]
    assert detail_payload["payload_hash"] == payload["payload_hash"]
    assert detail_payload["payload_hash_valid"] is True
    assert "<Period>2026-05</Period>" in detail_payload["payload_xml"]

    payload_download = client.get(f"/api/v1/elster/submissions/{payload['id']}/payload.xml")
    assert payload_download.status_code == 200
    assert payload_download.content_type == "application/xml; charset=utf-8"
    assert "elster-ustva-2026-05-" in payload_download.headers["Content-Disposition"]
    assert b"<Period>2026-05</Period>" in payload_download.data


def test_vat_annual_return_api_and_elster_flow(tmp_path: Path) -> None:
    app = _create_test_app(tmp_path)
    with app.extensions["db_session_factory"]() as session:
        company = _seed(session)
        session.add(
            User(
                username="admin",
                password_hash=hash_password("admin123"),
                role="Admin",
                tenant_id=None,
            )
        )
        company_id = company.id

    client = app.test_client()
    preview = client.get(
        "/api/v1/vat-annual-return",
        query_string={"company_id": company_id, "year": 2026},
    )
    assert preview.status_code == 200
    preview_payload = preview.get_json()
    assert preview_payload["period"] == "2026"
    assert preview_payload["declaration_type"] == "annual"

    created = client.post(
        "/api/v1/vat-annual-returns",
        json={"company_id": company_id, "year": 2026},
    )
    assert created.status_code == 201
    created_payload = created.get_json()
    assert created_payload["period_label"] == "2026"
    assert created_payload["declaration_type"] == "annual"
    vat_return_id = created_payload["id"]

    preflight = client.post(
        "/api/v1/elster/ust-jahreserklaerung/preflight",
        json={"vat_return_id": vat_return_id, "environment": "test", "transport": "mock"},
    )
    assert preflight.status_code == 200
    preflight_payload = preflight.get_json()
    assert preflight_payload["payload"]["procedure"] == "ust_jahreserklaerung"
    assert preflight_payload["payload"]["declaration_type"] == "annual"

    submitted = client.post(
        "/api/v1/elster/ust-jahreserklaerung/submit",
        json={"vat_return_id": vat_return_id, "environment": "test", "transport": "mock"},
    )
    assert submitted.status_code == 201
    submitted_payload = submitted.get_json()
    assert submitted_payload["procedure"] == "ust_jahreserklaerung"
    assert submitted_payload["transfer_ticket"].startswith("MOCK-UST-JAHR-2026-")

    monthly = client.post(
        "/api/v1/vat-returns",
        json={"company_id": company_id, "period": "2026-05"},
    )
    assert monthly.status_code == 201
    monthly_guard = client.post(
        "/api/v1/elster/ust-jahreserklaerung/preflight",
        json={
            "vat_return_id": monthly.get_json()["id"],
            "environment": "test",
            "transport": "mock",
        },
    )
    assert monthly_guard.status_code == 422


def test_elster_api_retries_failed_submission(tmp_path: Path) -> None:
    app = _create_test_app(tmp_path)
    with app.extensions["db_session_factory"]() as session:
        company = _seed(session)
        vat_return = save_vat_return(
            session=session,
            company_id=company.id,
            period_label="2026-05",
            changed_by="pytest",
        )
        with pytest.raises(ElsterError, match="recorded as failed"):
            submit_vat_return(
                session=session,
                vat_return_id=vat_return.id,
                environment="production",
                transport="eric",
                changed_by="pytest",
                config={},
            )
        failed_submission_id = list_elster_submissions(
            session=session, company_id=company.id
        )[0].id
        company_id = company.id

    client = app.test_client()
    response = client.post(f"/api/v1/elster/submissions/{failed_submission_id}/retry")

    assert response.status_code == 422
    assert "recorded as failed" in response.get_json()["error"]
    with app.extensions["db_session_factory"]() as session:
        failed_submissions = list_elster_submissions(
            session=session,
            company_id=company_id,
            status="failed",
            transport="eric",
            environment="production",
        )
        assert len(failed_submissions) == 2


def test_elster_submission_history_is_visible_on_ustva_page(tmp_path: Path) -> None:
    app = _create_test_app(tmp_path)
    with app.extensions["db_session_factory"]() as session:
        company = _seed(session)
        session.add(
            User(
                username="admin",
                password_hash=hash_password("admin123"),
                role="Admin",
                tenant_id=None,
            )
        )
        vat_return = save_vat_return(
            session=session,
            company_id=company.id,
            period_label="2026-05",
            changed_by="pytest",
        )
        first_submission = submit_vat_return(
            session=session,
            vat_return_id=vat_return.id,
            environment="test",
            transport="mock",
            changed_by="pytest",
        )
        submit_vat_return(
            session=session,
            vat_return_id=vat_return.id,
            environment="test",
            transport="mock",
            changed_by="pytest",
        )
        company_id = company.id
        vat_return_id = vat_return.id
        submission_id = first_submission.id

    client = app.test_client()
    client.post("/auth/login", data={"username": "admin", "password": "admin123"})
    response = client.get("/ustva", query_string={"company_id": company_id})

    assert response.status_code == 200
    html = response.get_data(as_text=True)
    assert "Übermittlungen:" in html
    assert "ok 2" in html
    assert "2 Übermittlungen" in html
    assert "ELSTER mock transport accepted UStVA 2026-05" in html
    assert html.count("MOCK-USTVA-2026-05-") == 3
    assert "Produktions-Checkliste" in html
    assert "ELSTER_HERSTELLER_ID" in html
    assert "Hash ok" in html
    assert "Payload-XML" in html
    assert "Preflight" in html

    preflight = client.post(
        f"/ustva/{vat_return_id}/elster-preflight",
        follow_redirects=True,
    )
    assert preflight.status_code == 200
    assert "ELSTER-Preflight ok" in preflight.get_data(as_text=True)

    download = client.get(f"/ustva/elster-submissions/{submission_id}/payload.xml")
    assert download.status_code == 200
    assert download.content_type == "application/xml; charset=utf-8"
    assert b"<Period>2026-05</Period>" in download.data


def test_elster_submission_history_filters_and_retries_failed(tmp_path: Path) -> None:
    app = _create_test_app(tmp_path)
    with app.extensions["db_session_factory"]() as session:
        company = _seed(session)
        session.add(
            User(
                username="admin",
                password_hash=hash_password("admin123"),
                role="Admin",
                tenant_id=None,
            )
        )
        vat_return = save_vat_return(
            session=session,
            company_id=company.id,
            period_label="2026-05",
            changed_by="pytest",
        )
        with pytest.raises(ElsterError, match="recorded as failed"):
            submit_vat_return(
                session=session,
                vat_return_id=vat_return.id,
                environment="production",
                transport="eric",
                changed_by="pytest",
                config={},
            )
        company_id = company.id
        failed_submission_id = list_elster_submissions(
            session=session, company_id=company.id
        )[0].id

    client = app.test_client()
    client.post("/auth/login", data={"username": "admin", "password": "admin123"})
    response = client.get(
        "/ustva",
        query_string={
            "company_id": company_id,
            "elster_status": "failed",
            "elster_transport": "eric",
            "elster_environment": "production",
        },
    )

    assert response.status_code == 200
    html = response.get_data(as_text=True)
    assert "fehlgeschlagen 1" in html
    assert "failed" in html
    assert "Retry" in html
    assert "production" in html
    assert "eric" in html

    retry = client.post(
        f"/ustva/elster-submissions/{failed_submission_id}/retry",
        follow_redirects=False,
    )
    assert retry.status_code == 302

    with app.extensions["db_session_factory"]() as session:
        failed_submissions = list_elster_submissions(
            session=session,
            company_id=company_id,
            status="failed",
            transport="eric",
            environment="production",
        )
        assert len(failed_submissions) == 2


def test_elster_readiness_api(tmp_path: Path) -> None:
    app = create_app(
        {
            "TESTING": True,
            "DATABASE_URL": f"sqlite+pysqlite:///{tmp_path / 'test_elster_ready.db'}",
            "ELSTER_ENVIRONMENT": "production",
        }
    )
    client = app.test_client()

    response = client.get("/api/v1/elster/readiness")
    assert response.status_code == 200
    payload = response.get_json()
    assert payload["environment"] == "production"
    assert payload["production_ready"] is False
    assert "ELSTER_HERSTELLER_ID" in payload["missing_production_requirements"]
    assert "ELSTER_CERTIFICATE_PIN" in payload["missing_production_requirements"]
    # Ohne eigenen Befehl läuft der integrierte Runner.
    assert "ELSTER_ERIC_COMMAND" not in payload["missing_production_requirements"]
    runner = next(item for item in payload["checks"] if item["id"] == "eric_command")
    assert runner["ok"] is True
    assert "ELSTER_HERSTELLER_ID is not configured." in payload["warnings"]
    assert (
        "Production ELSTER requires Hersteller-ID, ERiC library and certificate."
        in payload["warnings"]
    )


def test_compute_vat_return_without_tax_codes_on_lines(session: Session) -> None:
    """Importierte/manuelle Buchungen ohne Steuercode an den Zeilen müssen in der
    UStVA landen: Steuerzeilen über die Steuerkonten der Steuercodes, der
    Steuersatz aus dem Verhältnis USt/Bemessungsgrundlage."""
    company = _seed(session)

    # Ausgangsrechnung 19 % – alle Zeilen ohne tax_code_id, USt direkt auf 1776.
    _book(
        session,
        company,
        entry_date=date(2026, 6, 1),
        description="Ausgangsrechnung ohne Steuercode",
        lines=[
            JournalLineInput(
                account_id=_account_id(session, company, "1400"),
                debit_amount=Decimal("1190.60"),
            ),
            JournalLineInput(
                account_id=_account_id(session, company, "8400"),
                credit_amount=Decimal("1000.50"),
            ),
            JournalLineInput(
                account_id=_account_id(session, company, "1776"),
                credit_amount=Decimal("190.10"),
            ),
        ],
    )
    # Steuerfreier Erlös ohne Steuercode und ohne USt-Zeile.
    _book(
        session,
        company,
        entry_date=date(2026, 6, 10),
        description="Steuerfreier Erlös ohne Steuercode",
        lines=[
            JournalLineInput(
                account_id=_account_id(session, company, "1400"),
                debit_amount=Decimal("100.00"),
            ),
            JournalLineInput(
                account_id=_account_id(session, company, "8100"),
                credit_amount=Decimal("100.00"),
            ),
        ],
    )
    # Eingangsrechnung mit Vorsteuer direkt auf 1576, ohne Steuercode.
    _book(
        session,
        company,
        entry_date=date(2026, 6, 15),
        description="Eingangsrechnung ohne Steuercode",
        lines=[
            JournalLineInput(
                account_id=_account_id(session, company, "4200"),
                debit_amount=Decimal("500.00"),
            ),
            JournalLineInput(
                account_id=_account_id(session, company, "1576"),
                debit_amount=Decimal("95.00"),
            ),
            JournalLineInput(
                account_id=_account_id(session, company, "1600"),
                credit_amount=Decimal("595.00"),
            ),
        ],
    )

    amounts = _amounts_by_kz(
        compute_vat_return(
            session=session,
            company_id=company.id,
            date_from=date(2026, 6, 1),
            date_to=date(2026, 6, 30),
        )
    )
    assert amounts["81"] == Decimal("1000")
    assert amounts["48"] == Decimal("100")
    assert amounts["USt"] == Decimal("190.10")
    assert amounts["66"] == Decimal("95.00")
    assert amounts["83"] == Decimal("95.10")


def test_compute_vat_return_mixes_tagged_and_untagged_lines(session: Session) -> None:
    company = _seed(session)
    # Getaggte Buchung (Steuerzeile wird vom Service erzeugt) ...
    _book(
        session,
        company,
        entry_date=date(2026, 6, 3),
        description="Ausgangsrechnung mit Steuercode",
        lines=[
            JournalLineInput(
                account_id=_account_id(session, company, "1400"),
                debit_amount=Decimal("119.00"),
            ),
            JournalLineInput(
                account_id=_account_id(session, company, "8400"),
                credit_amount=Decimal("100.00"),
                tax_code_id=_tax_code_id(session, company, "USt19"),
            ),
        ],
    )
    # ... plus ungetaggte Buchung im selben Zeitraum.
    _book(
        session,
        company,
        entry_date=date(2026, 6, 5),
        description="Ausgangsrechnung ohne Steuercode",
        lines=[
            JournalLineInput(
                account_id=_account_id(session, company, "1400"),
                debit_amount=Decimal("238.00"),
            ),
            JournalLineInput(
                account_id=_account_id(session, company, "8400"),
                credit_amount=Decimal("200.00"),
            ),
            JournalLineInput(
                account_id=_account_id(session, company, "1776"),
                credit_amount=Decimal("38.00"),
            ),
        ],
    )

    amounts = _amounts_by_kz(
        compute_vat_return(
            session=session,
            company_id=company.id,
            date_from=date(2026, 6, 1),
            date_to=date(2026, 6, 30),
        )
    )
    assert amounts["81"] == Decimal("300")
    assert amounts["USt"] == Decimal("57.00")


def _seed_without_tax_codes(session: Session) -> Company:
    """SKR03-Buchhaltung ohne Steuercodes, mit Steuerkonten aus dem alten SKR04-Import."""
    tenant = Tenant(name="Ohne Steuercodes")
    company = Company(tenant=tenant, name="Ohne Steuercodes GmbH", currency_code="EUR")
    session.add_all([tenant, company])
    session.flush()
    for code, name, account_type in (
        ("1200", "Bank", "asset"),
        ("1401", "Forderungen Kunde Nord", "asset"),  # SKR03: reserviert, frei zuteilbar
        ("1406", "Abziehbare Vorsteuer 19 %", "asset"),  # SKR04-Nummer
        ("1576", "Abziehbare Vorsteuer 19 %", "asset"),
        ("1776", "Umsatzsteuer 19 %", "liability"),
        ("3806", "Umsatzsteuer 19 %", "liability"),  # SKR04-Nummer
        ("4930", "Bürobedarf", "expense"),
        ("8000", "Erlöse 19 % USt", "income"),
    ):
        session.add(
            Account(
                tenant_id=tenant.id,
                company_id=company.id,
                code=code,
                name=name,
                account_type=account_type,
            )
        )
    session.commit()
    return company


def _book_codes(session: Session, company: Company, description: str, *lines) -> None:
    _book(
        session,
        company,
        entry_date=date(2026, 9, 10),
        description=description,
        lines=[
            JournalLineInput(
                account_id=_account_id(session, company, code),
                debit_amount=Decimal(debit),
                credit_amount=Decimal(credit),
            )
            for code, debit, credit in lines
        ],
    )


def test_compute_vat_return_without_any_tax_codes(session: Session) -> None:
    """Ohne Steuercodes erkennt die UStVA die Standard-Steuerkonten beider
    Kontenrahmen – die Steuer funktioniert auch ohne DATEV."""
    company = _seed_without_tax_codes(session)
    _book_codes(
        session,
        company,
        "Ausgangsrechnung, USt auf SKR04-Konto",
        ("1200", "1190.00", "0"),
        ("8000", "0", "1000.00"),
        ("3806", "0", "190.00"),
    )
    _book_codes(
        session,
        company,
        "Ausgangsrechnung, USt auf SKR03-Konto",
        ("1200", "119.00", "0"),
        ("8000", "0", "100.00"),
        ("1776", "0", "19.00"),
    )
    _book_codes(
        session,
        company,
        "Bürobedarf, VSt auf SKR04-Konto",
        ("4930", "100.00", "0"),
        ("1406", "19.00", "0"),
        ("1200", "0", "119.00"),
    )
    # Bereinigung: Saldo von SKR04 3806 auf SKR03 1776 umbuchen – für die UStVA neutral.
    _book_codes(session, company, "Umbuchung USt", ("3806", "190.00", "0"), ("1776", "0", "190.00"))

    amounts = _amounts_by_kz(
        compute_vat_return(
            session=session,
            company_id=company.id,
            date_from=date(2026, 9, 1),
            date_to=date(2026, 9, 30),
        )
    )
    assert amounts["81"] == Decimal("1100")
    assert amounts["48"] == Decimal("0")
    assert amounts["USt"] == Decimal("209.00")
    assert amounts["66"] == Decimal("19.00")
    assert amounts["83"] == Decimal("190.00")


def test_standard_tax_numbers_need_a_tax_account(session: Session) -> None:
    # SKR03 1401 als Forderungskonto ist keine Vorsteuer, trotz Standardnummer.
    company = _seed_without_tax_codes(session)
    _book_codes(
        session,
        company,
        "Steuerfreier Erlös an Kunde Nord",
        ("1401", "500.00", "0"),
        ("8000", "0", "500.00"),
    )

    result = compute_vat_return_details(
        session=session,
        company_id=company.id,
        date_from=date(2026, 9, 1),
        date_to=date(2026, 9, 30),
    )
    amounts = _amounts_by_kz(result.rows)
    assert amounts["66"] == Decimal("0.00")
    # 8000 hat im SKR03 keine UStVA-Funktion: kein Kz 48 mehr, sondern ein Hinweis.
    assert amounts["48"] == Decimal("0")
    assert [(item["account_code"], item["amount"]) for item in result.unassigned] == [
        ("8000", "500.00")
    ]
    assert result.warnings and result.warnings[0].startswith("Nicht in der UStVA")


def test_year_end_close_does_not_distort_vat_return(session: Session) -> None:
    from app.services.periods import close_fiscal_year

    company = _seed(session)
    session.add(
        Account(
            tenant_id=company.tenant_id,
            company_id=company.id,
            code="0860",
            name="Gewinnvortrag vor Verwendung",
            account_type="equity",
        )
    )
    session.commit()
    _seed_bookings(session, company)
    # Abschlussbuchung in Periode 13 mit steuerfreiem Erlös (z. B. Abgrenzung).
    create_journal_entry(
        session=session,
        payload=JournalEntryInput(
            company_id=company.id,
            entry_date=date(2026, 12, 31),
            description="Abgrenzung",
            status="posted",
            changed_by="pytest",
            post_to_closing_period=True,
            lines=[
                JournalLineInput(
                    account_id=_account_id(session, company, "1200"),
                    debit_amount=Decimal("40.00"),
                ),
                JournalLineInput(
                    account_id=_account_id(session, company, "8100"),
                    credit_amount=Decimal("40.00"),
                    tax_code_id=_tax_code_id(session, company, "frei"),
                ),
            ],
        ),
    )

    def kz(include: bool) -> dict[str, Decimal]:
        rows = compute_vat_return(
            session=session,
            company_id=company.id,
            date_from=date(2026, 1, 1),
            date_to=date(2026, 12, 31),
            include_closing_entries=include,
        )
        return {row.kennziffer: row.amount for row in rows}

    before = kz(False)
    assert before["48"] == Decimal("100")
    assert kz(True)["48"] == Decimal("140")

    fiscal_year = session.execute(select(FiscalYear)).scalar_one()
    close_fiscal_year(session=session, fiscal_year_id=fiscal_year.id, changed_by="pytest")

    # Der Ergebnisvortrag (Erlöskonten im Soll, ohne Steuercode) ist kein Umsatz:
    # Kz 48 bleibt positiv, Kz 81 und Kz 83 unverändert.
    assert kz(False) == before
    assert kz(True)["48"] == Decimal("140")
