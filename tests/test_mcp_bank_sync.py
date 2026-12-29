"""Bankumsätze über den MCP-Server der Bank (Finom) – ohne KI.

Der Fake verhält sich wie der Finom-MCP-Server: höchstens 10 Umsätze je Aufruf, neueste
zuerst, ``limitReached`` statt Cursor, Filter über ``dateFrom``/``dateBefore`` (UTC).
"""

from __future__ import annotations

import uuid
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal

import pytest
from sqlalchemy import create_engine, select
from sqlalchemy.orm import Session
from test_mcp_connections import (  # noqa: F401 – fake_mcp ist eine Fixture
    _auth,
    _create_app,
    _create_server,
    _login,
    _user_id,
    fake_mcp,
)

from app.services import mcp_bank_sync
from app.services.bank_statement import (
    BankStatementRow,
    BankStatementRowError,
    row_from_finom_mcp_transaction,
)
from app.services.mcp_bank_sync import (
    McpBankSyncError,
    bank_account_for_iban,
    default_sync_range,
    fetch_transactions,
    sync_mcp_bank_transactions,
)
from app.services.mcp_client import McpToolResult
from app.services.mcp_connections import McpConnectionError, server_toolbox
from domain.models import (
    Account,
    AuditLog,
    BankTransaction,
    Base,
    Company,
    McpServer,
    OpenBankingConnection,
    Tenant,
)

WALLET = {
    "id": "11111111-1111-4111-8111-111111111111",
    "name": "Hauptkonto",
    "currency": "EUR",
    "iban": "DE89370400440532013000",
    "isDefault": True,
    "isClosed": False,
}
TAX_WALLET = {
    "id": "22222222-2222-4222-8222-222222222222",
    "name": "Steuerrücklage",
    "currency": "EUR",
    "iban": "DE02120300000000202051",
    "isDefault": False,
    "isClosed": False,
}
FINOM_TOOLS = [
    {"name": "transactions__listWallets", "annotations": {"readOnlyHint": True}},
    {"name": "transactions__listTransactions", "annotations": {"readOnlyHint": True}},
]


def _tx(
    executed: str,
    amount: float,
    direction: str = "Outgoing",
    *,
    wallet: str = WALLET["id"],
    status: str = "Completed",
    payment_type: str = "Payment",
    description: str | None = "Rechnung 42",
    name: str | None = "Lieferant GmbH",
    tx_id: str | None = None,
) -> dict:
    return {
        "id": tx_id or str(uuid.uuid4()),
        "executed": executed,
        "created": executed,
        "amount": amount,
        "currency": "EUR",
        "direction": direction,
        "status": status,
        "paymentType": payment_type,
        "description": description,
        "accountId": wallet,
        "participantName": name,
        "participantIban": "DE02120300000000202051" if name else None,
    }


def _moment(value: str) -> datetime:
    text = value[:-1] + "+00:00" if value.endswith("Z") else value
    parsed = datetime.fromisoformat(text)
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)


class FakeFinom:
    """Toolbox-Ersatz mit dem Verhalten des Finom-MCP-Servers."""

    PAGE_CAP = 10

    def __init__(self, transactions: list[dict], wallets: list[dict] | None = None):
        self.transactions = transactions
        self.wallets = wallets if wallets is not None else [WALLET, TAX_WALLET]
        self.calls: list[tuple[str, dict]] = []
        self.closed = False

    def call_remote(self, server_id, name, arguments):
        self.calls.append((name, dict(arguments)))
        if name == "transactions__listWallets":
            return McpToolResult(
                content=[{"type": "text", "text": "…"}],
                structured_content={"wallets": self.wallets},
            )
        assert name == "transactions__listTransactions"
        lower = _moment(arguments["dateFrom"]) if arguments.get("dateFrom") else None
        before = _moment(arguments["dateBefore"]) if arguments.get("dateBefore") else None
        matching = [
            item
            for item in self.transactions
            if item["accountId"] in (arguments.get("accountIds") or [item["accountId"]])
            and item["status"] in (arguments.get("statuses") or [item["status"]])
            and (lower is None or _moment(item["executed"]) >= lower)
            and (before is None or _moment(item["executed"]) < before)
        ]
        matching.sort(key=lambda item: _moment(item["executed"]), reverse=True)
        limit = min(arguments.get("limit") or self.PAGE_CAP, self.PAGE_CAP)
        return McpToolResult(
            content=[{"type": "text", "text": "…"}],
            structured_content={
                "transactions": matching[:limit],
                "limitReached": len(matching) > limit,
                "limit": limit,
            },
        )

    def close(self):
        self.closed = True


def _caller(fake: FakeFinom):
    return lambda tool, arguments: mcp_bank_sync._result_json(
        fake.call_remote(1, tool, arguments), tool
    )


# ---------------------------------------------------------------------------
# Zuordnung eines Umsatzes
# ---------------------------------------------------------------------------


def test_row_mapping_signs_amount_and_builds_purpose_like_the_csv_import():
    incoming = row_from_finom_mcp_transaction(
        1, _tx("2026-11-15T10:17:28.310534", 18143.0, "Incoming", name="Kunde AG", tx_id="a-1")
    )
    assert isinstance(incoming, BankStatementRow)
    assert incoming.amount == Decimal("18143.00")
    assert incoming.booking_date == date(2026, 11, 15)
    assert (incoming.purpose, incoming.counterparty) == ("Rechnung 42", "Kunde AG")
    assert incoming.bank_reference == "a-1"
    assert incoming.counterparty_iban == "DE02120300000000202051"
    assert incoming.currency_code == "EUR"

    card = row_from_finom_mcp_transaction(
        2, _tx("2026-11-14T08:00:00", 12.5, payment_type="CardPayment", name="Bäckerei")
    )
    assert card.amount == Decimal("-12.50")
    assert card.purpose == "Kartenzahlung Bäckerei"

    fee = row_from_finom_mcp_transaction(
        3, _tx("2026-11-14T08:00:00", 9.0, payment_type="Fee", description="", name="Finom")
    )
    assert fee.purpose == "Fee Finom"


def test_row_mapping_uses_the_berlin_day_and_rejects_unclear_rows():
    # 22:30 UTC am 31.3. ist in Berlin (Sommerzeit) schon der 1.4.
    late = row_from_finom_mcp_transaction(1, _tx("2026-03-31T22:30:00Z", 5.0))
    assert late.booking_date == date(2026, 4, 1)
    winter = row_from_finom_mcp_transaction(1, _tx("2026-01-15T22:30:00", 5.0))
    assert winter.booking_date == date(2026, 1, 15)

    pending = row_from_finom_mcp_transaction(1, _tx("2026-11-15T10:00:00", 5.0, status="ToPay"))
    assert isinstance(pending, BankStatementRowError)
    unknown = row_from_finom_mcp_transaction(1, _tx("2026-11-15T10:00:00", 5.0, direction="?"))
    assert isinstance(unknown, BankStatementRowError)
    no_time = row_from_finom_mcp_transaction(1, {**_tx("x", 5.0), "executed": None, "created": ""})
    assert isinstance(no_time, BankStatementRowError)


# ---------------------------------------------------------------------------
# Blättern
# ---------------------------------------------------------------------------


def test_fetch_pages_backwards_through_the_window_without_losing_ties():
    base = datetime(2026, 10, 1, 9, 0, tzinfo=timezone.utc)
    transactions = [
        _tx((base + timedelta(hours=index)).isoformat(), 10 + index) for index in range(23)
    ]
    # Drei Umsätze mit demselben Zeitpunkt genau an einer Seitengrenze.
    tie = (base + timedelta(hours=12)).isoformat()
    transactions += [_tx(tie, 99), _tx(tie, 98)]
    transactions.append(_tx("2026-10-01T09:00:00", 1.0, wallet=TAX_WALLET["id"]))
    transactions.append(_tx("2026-10-01T09:30:00", 1.0, status="Declined"))
    fake = FakeFinom(transactions)

    fetched = fetch_transactions(
        _caller(fake),
        wallet_id=WALLET["id"],
        from_date=date(2026, 10, 1),
        to_date=date(2026, 10, 31),
    )

    assert sorted(item["id"] for item in fetched) == sorted(
        item["id"] for item in transactions[:25]
    )
    first = fake.calls[0][1]
    assert first["accountIds"] == [WALLET["id"]] and first["statuses"] == ["Completed"]
    # Tage gelten in Europe/Berlin: 1.10. 00:00 MESZ = 30.9. 22:00 UTC.
    assert first["dateFrom"] == "2026-09-30T22:00:00.000000Z"
    assert first["dateBefore"] == "2026-10-31T23:00:00.000000Z"
    assert len(fake.calls) >= 3


def test_fetch_aborts_when_the_server_does_not_get_further():
    same = "2026-10-05T12:00:00"
    fake = FakeFinom([_tx(same, 1 + index) for index in range(11)])
    with pytest.raises(McpBankSyncError, match="keine weiteren Umsätze"):
        fetch_transactions(
            _caller(fake),
            wallet_id=WALLET["id"],
            from_date=date(2026, 10, 1),
            to_date=date(2026, 10, 31),
        )


# ---------------------------------------------------------------------------
# Zeitraum und Import
# ---------------------------------------------------------------------------


@pytest.fixture()
def session() -> Session:
    engine = create_engine("sqlite+pysqlite:///:memory:")
    Base.metadata.create_all(engine)
    with Session(engine) as test_session:
        yield test_session


def _seed(session: Session) -> tuple[Company, Account, McpServer]:
    tenant = Tenant(name="Bank-MCP")
    company = Company(tenant=tenant, name="Bank-MCP GmbH", currency_code="EUR")
    session.add_all([tenant, company])
    session.flush()
    bank = Account(
        tenant_id=tenant.id, company_id=company.id, code="1230", name="Bank", account_type="asset"
    )
    server = McpServer(
        tenant_id=tenant.id,
        name="Finom",
        tool_prefix="finom",
        url="https://bank.example/mcp",
        auth_type="none",
        credential_scope="global",
        tools_cache=FINOM_TOOLS,
        created_by="test",
    )
    session.add_all([bank, server])
    session.commit()
    return company, bank, server


def _existing(session, company, bank, booking_date: date, reference: str | None, amount="1.00"):
    session.add(
        BankTransaction(
            tenant_id=company.tenant_id,
            company_id=company.id,
            bank_account_id=bank.id,
            booking_date=booking_date,
            amount=Decimal(amount),
            currency_code="EUR",
            purpose="Altbestand",
            dedup_hash=uuid.uuid4().hex,
            bank_reference=reference,
        )
    )
    session.commit()


def test_default_range_respects_rows_that_cannot_be_deduplicated(session):
    company, bank, _ = _seed(session)
    today = date(2026, 11, 15)
    kwargs = dict(company_id=company.id, bank_account_id=bank.id, today=today)
    assert default_sync_range(session, **kwargs) == (date(2026, 8, 17), today)

    _existing(session, company, bank, date(2026, 10, 9), None)
    assert default_sync_range(session, **kwargs) == (date(2026, 10, 10), today)

    # UUID-Referenzen anderer Quellen (z. B. Open Banking) lösen beim ersten Abruf keine
    # Überlappung aus: Erst ein früherer MCP-Abruf erlaubt sie.
    _existing(session, company, bank, date(2026, 11, 1), str(uuid.uuid4()))
    assert default_sync_range(session, **kwargs) == (date(2026, 11, 2), today)

    from app.services.audit_log import log_audit_event

    log_audit_event(
        session=session, tenant_id=company.tenant_id, company_id=company.id,
        entity_type="bank_mcp_sync", entity_id=str(bank.id), action="synced",
        changed_by="test", payload={"server_id": 1, "wallet_id": "w", "to_date": "2026-11-01"},
    )
    session.commit()
    assert default_sync_range(session, **kwargs) == (date(2026, 10, 25), today)

    # Ein späterer Umsatz ohne UUID-Referenz (z. B. CAMT) begrenzt die Überlappung.
    _existing(session, company, bank, date(2026, 10, 28), "CAMT-REF-1")
    assert default_sync_range(session, **kwargs) == (date(2026, 10, 29), today)


def test_sync_imports_new_rows_skips_known_ids_and_remembers_the_wallet(session):
    company, bank, server = _seed(session)
    known = str(uuid.uuid4())
    _existing(session, company, bank, date(2026, 11, 2), known, amount="-5.00")
    fake = FakeFinom(
        [
            _tx("2026-11-02T08:00:00", 5.0, tx_id=known, description="anderer Text"),
            _tx("2026-11-03T08:00:00", 100.0, "Incoming", name="Kunde AG"),
            _tx("2026-11-04T08:00:00", 20.0, payment_type="CardPayment", name="Tankstelle"),
        ]
    )

    with pytest.raises(McpBankSyncError, match="Wallet wählen"):
        # Zwei offene Wallets, keine Standard-Wallet und noch kein Abruf: nicht raten.
        sync_mcp_bank_transactions(
            session=session,
            caller=_caller(FakeFinom([], wallets=[{**WALLET, "isDefault": False}, TAX_WALLET])),
            company=company,
            server=server,
            bank_account_id=bank.id,
            changed_by="test",
        )

    preview = sync_mcp_bank_transactions(
        session=session,
        caller=_caller(fake),
        company=company,
        server=server,
        bank_account_id=bank.id,
        wallet_id=WALLET["id"],
        from_date=date(2026, 11, 1),
        to_date=date(2026, 11, 15),
        dry_run=True,
        changed_by="test",
    )
    assert (preview.fetched, preview.known, len(preview.new_rows)) == (3, 1, 2)
    assert preview.to_dict()["rows"][0]["purpose"] == "Rechnung 42"
    assert session.execute(select(BankTransaction)).scalars().all().__len__() == 1

    result = sync_mcp_bank_transactions(
        session=session,
        caller=_caller(fake),
        company=company,
        server=server,
        bank_account_id=bank.id,
        wallet_id=WALLET["id"],
        from_date=date(2026, 11, 1),
        to_date=date(2026, 11, 15),
        changed_by="test",
    )
    assert result.report.imported_rows == 2
    rows = session.execute(
        select(BankTransaction).order_by(BankTransaction.booking_date)
    ).scalars().all()
    assert [str(row.amount) for row in rows] == ["-5.00", "100.00", "-20.00"]
    assert rows[2].purpose == "Kartenzahlung Tankstelle"
    entry = session.execute(
        select(AuditLog).where(AuditLog.entity_type == "bank_mcp_sync")
    ).scalar_one()
    assert entry.payload["wallet_id"] == WALLET["id"] and entry.payload["imported"] == 2

    # Zweiter Lauf ohne Wallet und Zeitraum: zuletzt genutzte Wallet, nichts doppelt.
    again = sync_mcp_bank_transactions(
        session=session,
        caller=_caller(fake),
        company=company,
        server=server,
        bank_account_id=bank.id,
        changed_by="test",
    )
    assert again.wallet.id == WALLET["id"]
    # 7 Tage vor dem Ende des letzten Abrufs (15.11.).
    assert again.from_date == date(2026, 11, 8)
    assert again.report.imported_rows == 0

    wide = sync_mcp_bank_transactions(
        session=session,
        caller=_caller(fake),
        company=company,
        server=server,
        bank_account_id=bank.id,
        from_date=date(2026, 11, 1),
        to_date=date(2026, 11, 15),
        changed_by="test",
    )
    assert wide.known == 3 and wide.report.imported_rows == 0


def test_sync_skips_zero_amount_rows_instead_of_reporting_errors(session):
    # Finom meldet Kartenprüfungen als abgeschlossene Umsätze über 0,00 €: kein Geldfluss,
    # nichts zu buchen – und bei jedem Abruf wieder dabei. Kein Fehler, nur übersprungen.
    company, bank, server = _seed(session)
    fake = FakeFinom(
        [
            _tx("2026-11-03T08:00:00", 100.0, "Incoming", name="Kunde AG"),
            _tx("2026-11-04T08:00:00", 0.0, payment_type="CardPayment", name="Händler"),
        ]
    )
    kwargs = dict(
        session=session,
        caller=_caller(fake),
        company=company,
        server=server,
        bank_account_id=bank.id,
        wallet_id=WALLET["id"],
        from_date=date(2026, 11, 1),
        to_date=date(2026, 11, 15),
        changed_by="test",
    )

    preview = sync_mcp_bank_transactions(**kwargs, dry_run=True)
    assert (preview.fetched, preview.known, preview.zero_amount) == (2, 0, 1)
    assert len(preview.new_rows) == 1 and preview.errors == []
    assert preview.to_dict()["skipped_zero_amount"] == 1

    for _ in range(2):
        result = sync_mcp_bank_transactions(**kwargs)
        assert result.zero_amount == 1 and result.report.error_rows == 0
    assert result.known == 1
    assert len(session.execute(select(BankTransaction)).scalars().all()) == 1


def _bank_account(session, company, code: str, name: str, **fields) -> Account:
    account = Account(
        tenant_id=company.tenant_id,
        company_id=company.id,
        code=code,
        name=name,
        account_type="asset",
        **fields,
    )
    session.add(account)
    session.commit()
    return account


def test_bank_account_for_iban_prefers_connections_then_the_account_name(session):
    """Die IBAN der Wallet findet das Unterkonto, nicht das Sammelkonto „Bank“."""
    company, collective, _ = _seed(session)
    named = _bank_account(session, company, "1235", "Hauptkonto (DE89 3704 0044 0532 0130 00)")
    _bank_account(
        session, company, "1236", "Altkonto DE89370400440532013000", is_active=False
    )
    iban = WALLET["iban"]

    assert bank_account_for_iban(session, company_id=company.id, iban=iban) == named.id
    assert bank_account_for_iban(session, company_id=company.id, iban=TAX_WALLET["iban"]) is None
    assert bank_account_for_iban(session, company_id=company.id, iban=None) is None
    assert bank_account_for_iban(session, company_id=company.id + 1, iban=iban) is None

    # Zwei Konten mit derselben IBAN im Namen: nicht raten.
    _bank_account(session, company, "1237", "Zweitname DE89 3704 0044 0532 0130 00")
    assert bank_account_for_iban(session, company_id=company.id, iban=iban) is None

    # Ein Open-Banking-Zugang mit dieser IBAN entscheidet.
    session.add(
        OpenBankingConnection(
            tenant_id=company.tenant_id,
            company_id=company.id,
            bank_account_id=collective.id,
            name="Zugang",
            aspsp_name="Bank",
            aspsp_country="DE",
            iban="de89 3704 0044 0532 0130 00",
        )
    )
    session.commit()
    assert bank_account_for_iban(session, company_id=company.id, iban=iban) == collective.id


def test_preview_flags_rows_already_on_another_bank_account(session):
    """Abruf auf das Sammelkonto, obwohl die Umsätze schon auf dem Unterkonto liegen: Die
    Vorschau zeigt sie als vermutliche Dubletten; jeder vorhandene Umsatz deckt nur eine Zeile."""
    company, bank, server = _seed(session)
    sub = _bank_account(session, company, "1231", "Unterkonto")
    session.add(
        BankTransaction(
            tenant_id=company.tenant_id,
            company_id=company.id,
            bank_account_id=sub.id,
            booking_date=date(2026, 11, 3),
            amount=Decimal("-5.00"),
            currency_code="EUR",
            purpose="RECHNUNG  42",
            counterparty="anderer Name",
            dedup_hash=uuid.uuid4().hex,
        )
    )
    session.commit()
    fake = FakeFinom(
        [
            _tx("2026-11-03T08:00:00", 5.0),
            _tx("2026-11-03T09:00:00", 5.0),
            _tx("2026-11-03T10:00:00", 6.0),
        ]
    )

    preview = sync_mcp_bank_transactions(
        session=session,
        caller=_caller(fake),
        company=company,
        server=server,
        bank_account_id=bank.id,
        wallet_id=WALLET["id"],
        from_date=date(2026, 11, 1),
        to_date=date(2026, 11, 15),
        dry_run=True,
        changed_by="test",
    )

    assert preview.elsewhere == {0: "1231"}
    body = preview.to_dict()
    assert (body["on_other_bank_accounts"], body["other_bank_account_codes"]) == (1, ["1231"])
    assert [row["on_other_bank_account"] for row in body["rows"]] == ["1231", None, None]

    # Auf dem Unterkonto selbst ist nichts doppelt.
    on_sub = sync_mcp_bank_transactions(
        session=session,
        caller=_caller(fake),
        company=company,
        server=server,
        bank_account_id=sub.id,
        wallet_id=WALLET["id"],
        from_date=date(2026, 11, 1),
        to_date=date(2026, 11, 15),
        dry_run=True,
        changed_by="test",
    )
    assert on_sub.elsewhere == {}


def test_sync_rejects_foreign_accounts_and_unknown_wallets(session):
    company, bank, server = _seed(session)
    receivables = Account(
        tenant_id=company.tenant_id,
        company_id=company.id,
        code="1400",
        name="Forderungen",
        account_type="asset",
        subledger="debtor",
    )
    session.add(receivables)
    session.commit()
    for account_id, wallet_id, message in (
        (receivables.id, WALLET["id"], "Bankkonto nicht gefunden"),
        (bank.id, "unbekannt", "Wallet gibt es"),
    ):
        with pytest.raises(McpBankSyncError, match=message):
            sync_mcp_bank_transactions(
                session=session,
                caller=_caller(FakeFinom([])),
                company=company,
                server=server,
                bank_account_id=account_id,
                wallet_id=wallet_id,
                changed_by="test",
            )


def test_server_needs_both_finom_tools_released_for_obi(session):
    company, _, server = _seed(session)
    assert mcp_bank_sync.bank_adapter(server) == "finom"
    server.allowed_tools = ["transactions__listTransactions"]
    assert mcp_bank_sync.bank_adapter(server) is None
    assert mcp_bank_sync.bank_sync_servers(session, tenant_id=company.tenant_id) == []
    with pytest.raises(McpBankSyncError, match="keinen Umsatzabruf"):
        mcp_bank_sync.resolve_server(session, company, server.id)


# ---------------------------------------------------------------------------
# REST, MCP-Werkzeug und Weboberfläche
# ---------------------------------------------------------------------------


@pytest.fixture()
def bank_app(tmp_path, monkeypatch):
    app = _create_app(tmp_path)
    company_id = app.config["_TEST_COMPANY_ID"]
    tenant_id = app.config["_TEST_TENANT_ID"]
    with app.extensions["db_session_factory"]() as db:
        bank = Account(
            tenant_id=tenant_id, company_id=company_id, code="1230", name="Bank Finom",
            account_type="asset",
        )
        server = McpServer(
            tenant_id=tenant_id,
            name="Finom",
            tool_prefix="finom",
            url="https://bank.example/mcp",
            auth_type="none",
            credential_scope="global",
            tools_cache=FINOM_TOOLS,
            created_by="test",
        )
        iban_account = Account(
            tenant_id=tenant_id, company_id=company_id, code="1235",
            name="Hauptkonto (DE89 3704 0044 0532 0130 00)", account_type="asset",
        )
        db.add_all([bank, iban_account, server])
        db.commit()
        ids = {
            "company": company_id,
            "bank": bank.id,
            "server": server.id,
            "iban_account": iban_account.id,
        }
    fake = FakeFinom(
        [
            _tx("2026-11-03T08:00:00", 100.0, "Incoming", name="Kunde AG"),
            _tx("2026-11-04T08:00:00", 20.0, payment_type="CardPayment", name="Tankstelle"),
        ]
    )
    used: list[dict] = []

    def fake_toolbox(**kwargs):
        used.append(kwargs)
        return fake

    monkeypatch.setattr(mcp_bank_sync, "server_toolbox", fake_toolbox)
    return app, ids, fake, used


def test_api_lists_sources_wallets_previews_and_imports(bank_app):
    app, ids, fake, used = bank_app
    client = app.test_client()
    headers = _auth("anna")

    sources = client.get(
        "/api/v1/mcp-bank-sources", query_string={"company_id": ids["company"]}, headers=headers
    )
    assert sources.status_code == 200, sources.get_json()
    assert sources.get_json()["sources"] == [
        {
            "server_id": ids["server"],
            "name": "Finom",
            "adapter": "finom",
            "tools_complete": True,
            "hint": None,
        }
    ]

    wallets = client.get(
        f"/api/v1/mcp-servers/{ids['server']}/bank-wallets",
        query_string={"company_id": ids["company"], "bank_account_id": ids["bank"]},
        headers=headers,
    )
    assert wallets.status_code == 200, wallets.get_json()
    body = wallets.get_json()
    assert [wallet["id"] for wallet in body["wallets"]] == [WALLET["id"], TAX_WALLET["id"]]
    assert body["suggested_wallet_id"] == WALLET["id"]
    # Je Wallet das Bankkonto zur IBAN; ohne Treffer und ohne früheren Abruf keins.
    assert [wallet["suggested_bank_account_id"] for wallet in body["wallets"]] == [
        ids["iban_account"],
        None,
    ]
    assert used[-1]["user"]["username"] == "anna"

    preview = client.get(
        f"/api/v1/bank-accounts/{ids['bank']}/mcp-sync/preview",
        query_string={
            "server_id": ids["server"],
            "wallet_id": WALLET["id"],
            "from_date": "2026-11-01",
            "to_date": "2026-11-15",
        },
        headers=headers,
    )
    assert preview.status_code == 200, preview.get_json()
    assert preview.get_json()["status"] == "preview" and preview.get_json()["new_rows"] == 2

    synced = client.post(
        f"/api/v1/bank-accounts/{ids['bank']}/mcp-sync",
        json={"server_id": ids["server"], "from_date": "2026-11-01", "to_date": "2026-11-15"},
        headers=headers,
    )
    assert synced.status_code == 200, synced.get_json()
    assert synced.get_json()["report"]["imported_rows"] == 2
    assert fake.closed

    bad = client.post(
        f"/api/v1/bank-accounts/{ids['bank']}/mcp-sync",
        json={"server_id": ids["server"], "from_date": "gestern"},
        headers=headers,
    )
    assert bad.status_code == 422
    assert client.post(
        f"/api/v1/bank-accounts/{ids['bank']}/mcp-sync", json={}, headers=headers
    ).status_code == 400
    # Prüfer dürfen Bankdaten des Anbieters nicht abrufen.
    assert client.get(
        "/api/v1/mcp-bank-sources", query_string={"company_id": ids["company"]},
        headers=_auth("paula"),
    ).status_code == 403


def test_mcp_tools_reach_the_endpoints(bank_app):
    app, ids, _fake, _used = bank_app
    response = app.test_client().post(
        "/api/v1/mcp/call",
        headers=_auth("anna"),
        json={
            "method": "tools/call",
            "params": {
                "name": "preview_mcp_bank_transactions",
                "arguments": {
                    "bank_account_id": ids["bank"],
                    "server_id": ids["server"],
                    "wallet_id": WALLET["id"],
                    "from_date": "2026-11-01",
                },
            },
        },
    )
    assert response.status_code == 200, response.get_data(as_text=True)
    result = response.get_json()["result"]
    assert result.get("isError") is not True, result
    assert '"new_rows": 2' in result["content"][0]["text"].replace("\n", " ") or (
        '"new_rows":2' in result["content"][0]["text"]
    )


def test_web_page_shows_wallets_preview_and_imports(bank_app):
    app, ids, _fake, _used = bank_app
    client = _login(app, "anna")

    bank_page = client.get(f"/bank?company_id={ids['company']}").get_data(as_text=True)
    assert "Umsätze von Finom abrufen" in bank_page

    page = client.get(
        "/bank/mcp-abruf", query_string={"company_id": ids["company"]}
    ).get_data(as_text=True)
    assert "Hauptkonto" in page and "Steuerrücklage" in page
    # Die IBAN der Wallet im Kontonamen schlägt das Standard-Bankkonto vor.
    assert f'<option value="{ids["iban_account"]}" selected>' in page

    preview = client.get(
        "/bank/mcp-abruf",
        query_string={
            "company_id": ids["company"],
            "server_id": ids["server"],
            "wallet_id": WALLET["id"],
            "bank_account_id": ids["bank"],
            "from_date": "2026-11-01",
            "to_date": "2026-11-15",
        },
    ).get_data(as_text=True)
    assert "2 neu" in preview and "Kartenzahlung Tankstelle" in preview
    assert "2 Umsätze übernehmen" in preview

    imported = client.post(
        "/bank/mcp-abruf/uebernehmen",
        data={
            "company_id": ids["company"],
            "server_id": ids["server"],
            "wallet_id": WALLET["id"],
            "bank_account_id": ids["bank"],
            "from_date": "2026-11-01",
            "to_date": "2026-11-15",
        },
        follow_redirects=True,
    ).get_data(as_text=True)
    assert "2 neu" in imported
    with app.extensions["db_session_factory"]() as db:
        assert len(db.execute(select(BankTransaction)).scalars().all()) == 2


# ---------------------------------------------------------------------------
# Werkzeugkasten eines Servers (echter MCP-Client gegen den Fake-Server)
# ---------------------------------------------------------------------------


def test_server_toolbox_calls_by_remote_name_with_the_effective_login(
    tmp_path, fake_mcp  # noqa: F811
):
    app = _create_app(tmp_path)
    fake_mcp.state.update(auth_header="Authorization", required_auth="Bearer zentral-1")
    server_id = _create_server(app, fake_mcp, auth_type="token", credential_scope="global")
    app.test_client().post(
        f"/api/v1/mcp-servers/{server_id}/credential",
        json={"token": "zentral-1"},
        headers=_auth("admin"),
    )
    app.test_client().post(f"/api/v1/mcp-servers/{server_id}/tools/refresh", headers=_auth("admin"))
    factory = app.extensions["db_session_factory"]
    tenant_id = app.config["_TEST_TENANT_ID"]
    with app.app_context():
        toolbox = server_toolbox(
            session_factory=factory,
            server_id=server_id,
            tenant_id=tenant_id,
            company_id=app.config["_TEST_COMPANY_ID"],
            user={"id": 1, "username": "anna", "role": "Buchhalter", "tenant_id": tenant_id},
        )
        try:
            result = toolbox.call_remote(server_id, "search_documents", {"query": "x"})
            assert result.is_error is False
            assert fake_mcp.state["calls"][-1]["auth"] == "Bearer zentral-1"
            with pytest.raises(McpConnectionError, match="nicht verfügbar"):
                toolbox.call_remote(server_id, "gibt_es_nicht", {})
        finally:
            toolbox.close()
        # Ohne eigene Anmeldung bei einem Server mit Zugang je Benutzer: Hinweis statt Aufruf.
        with factory() as db:
            db.get(McpServer, server_id).credential_scope = "user"
            db.commit()
        with pytest.raises(McpConnectionError, match="nicht angemeldet"):
            server_toolbox(
                session_factory=factory,
                server_id=server_id,
                tenant_id=tenant_id,
                company_id=None,
                user={"id": 1, "username": "anna", "role": "Buchhalter", "tenant_id": tenant_id},
            )
        with factory() as db:
            db.get(McpServer, server_id).is_active = False
            db.commit()
        with pytest.raises(McpConnectionError, match="nicht \\(mehr\\) verfügbar"):
            server_toolbox(
                session_factory=factory,
                server_id=server_id,
                tenant_id=tenant_id,
                company_id=None,
                user=None,
            )


# ---------------------------------------------------------------------------
# Unvollständige Werkzeugliste: einmal neu abrufen
# ---------------------------------------------------------------------------

PARTIAL_TOOLS = FINOM_TOOLS[:1]


def live_bank(tmp_path, fake, *, cache=PARTIAL_TOOLS, scope="global", users=(), allowed=None):
    """App mit Bank-MCP-Server (echtes HTTP), dessen frisch geprüfte Werkzeugliste ``cache`` ist."""
    app = _create_app(tmp_path)
    finom = FakeFinom([_tx("2026-11-03T08:00:00", 100.0, "Incoming", name="Kunde AG")])
    fake.state.update(
        tools=FINOM_TOOLS,
        tool_handler=lambda name, arguments: finom.call_remote(0, name, arguments),
        auth_header="Authorization",
        required_auth="Bearer bank-token",
    )
    server_id = _create_server(
        app, fake, name="Bankserver", tool_prefix="bank", auth_type="token", credential_scope=scope
    )
    for username in users:
        response = app.test_client().post(
            f"/api/v1/mcp-servers/{server_id}/credential",
            json={"token": "bank-token"},
            headers=_auth(username),
        )
        assert response.status_code == 200, response.get_json()
    with app.extensions["db_session_factory"]() as db:
        bank = Account(
            tenant_id=app.config["_TEST_TENANT_ID"], company_id=app.config["_TEST_COMPANY_ID"],
            code="1230", name="Bank", account_type="asset",
        )
        db.add(bank)
        server = db.get(McpServer, server_id)
        server.tools_cache = cache
        server.allowed_tools = allowed
        # Gerade erst geprüft: Die stündliche Erneuerung greift nicht.
        server.tools_checked_at = datetime.now(timezone.utc)
        server.last_error = None
        db.commit()
        ids = {"company": app.config["_TEST_COMPANY_ID"], "bank": bank.id, "server": server_id}
    fake.state["requests"].clear()
    return app, ids


def list_calls(fake) -> int:
    return [entry["method"] for entry in fake.state["requests"]].count("tools/list")


def cached_names(app, server_id: int) -> list[str]:
    with app.extensions["db_session_factory"]() as db:
        return [tool["name"] for tool in db.get(McpServer, server_id).tools_cache or []]


def _sync(app, ids, username="anna"):
    return app.test_client().post(
        f"/api/v1/bank-accounts/{ids['bank']}/mcp-sync",
        json={"server_id": ids["server"], "from_date": "2026-11-01", "to_date": "2026-11-15"},
        headers=_auth(username),
    )


ALL_NAMES = [tool["name"] for tool in FINOM_TOOLS]


@pytest.mark.parametrize("cache", [PARTIAL_TOOLS, [], None])
def test_incomplete_tool_list_is_refreshed_once_and_stored(tmp_path, fake_mcp, cache):  # noqa: F811
    app, ids = live_bank(tmp_path, fake_mcp, cache=cache, users=("admin",))
    response = _sync(app, ids)
    assert response.status_code == 200, response.get_json()
    assert response.get_json()["report"]["imported_rows"] == 1
    assert list_calls(fake_mcp) == 1
    assert cached_names(app, ids["server"]) == ALL_NAMES
    # Danach reicht die gespeicherte Liste.
    assert _sync(app, ids).status_code == 200
    assert list_calls(fake_mcp) == 1


def test_complete_tool_list_is_not_refreshed(tmp_path, fake_mcp):  # noqa: F811
    app, ids = live_bank(tmp_path, fake_mcp, cache=FINOM_TOOLS, users=("admin",))
    assert _sync(app, ids).status_code == 200
    assert list_calls(fake_mcp) == 0


def test_personal_login_uses_the_fresh_list_without_storing_it(tmp_path, fake_mcp):  # noqa: F811
    app, ids = live_bank(tmp_path, fake_mcp, scope="user", users=("anna", "chef"))
    response = _sync(app, ids, "anna")
    assert response.status_code == 200, response.get_json()
    assert response.get_json()["report"]["imported_rows"] == 1
    assert list_calls(fake_mcp) == 1
    assert cached_names(app, ids["server"]) == ALL_NAMES[:1]
    with app.extensions["db_session_factory"]() as db:
        entry = db.execute(
            select(AuditLog).where(AuditLog.entity_type == "bank_import")
        ).scalar_one()
        assert entry.payload["source"] == "mcp_finom"


def test_still_incomplete_list_names_the_refresh_and_the_missing_tool(
    tmp_path, fake_mcp  # noqa: F811
):
    app, ids = live_bank(tmp_path, fake_mcp, users=("admin",))
    fake_mcp.state["tools"] = PARTIAL_TOOLS
    response = _sync(app, ids)
    assert response.status_code == 422
    error = response.get_json()["error"]
    assert "gerade neu abgerufen" in error and "transactions__listTransactions" in error
    assert "transactions__listWallets" not in error
    assert list_calls(fake_mcp) == 1 and fake_mcp.state["calls"] == []

    # Auch beim Einschalten des täglichen Abrufs nur ein Neuabruf.
    fake_mcp.state["requests"].clear()
    enable = app.test_client().post(
        f"/api/v1/bank-accounts/{ids['bank']}/mcp-auto-sync",
        json={"server_id": ids["server"], "wallet_id": WALLET["id"]},
        headers=_auth("anna"),
    )
    assert enable.status_code == 422 and "gerade neu abgerufen" in enable.get_json()["error"]
    assert list_calls(fake_mcp) == 1


def test_failed_refresh_is_named(tmp_path, fake_mcp):  # noqa: F811
    app, ids = live_bank(tmp_path, fake_mcp, users=("admin",))
    fake_mcp.state["fail_tools_list"] = True
    response = _sync(app, ids)
    assert response.status_code == 422
    assert "Neuabruf der Liste ist gerade fehlgeschlagen" in response.get_json()["error"]
    assert cached_names(app, ids["server"]) == ALL_NAMES[:1]


@pytest.mark.parametrize("scope", ["global", "user"])
def test_missing_login_is_reported_without_a_refresh(tmp_path, fake_mcp, scope):  # noqa: F811
    app, ids = live_bank(tmp_path, fake_mcp, scope=scope)
    response = _sync(app, ids)
    assert response.status_code == 422
    expected = "zentrale Anmeldung" if scope == "global" else "nicht angemeldet"
    assert expected in response.get_json()["error"]
    assert fake_mcp.state["requests"] == []


@pytest.mark.parametrize("cache", [PARTIAL_TOOLS, FINOM_TOOLS])
def test_tools_not_released_are_neither_refreshed_nor_called(
    tmp_path, fake_mcp, cache  # noqa: F811
):
    app, ids = live_bank(
        tmp_path, fake_mcp, cache=cache, users=("admin",), allowed=["transactions__listWallets"]
    )
    response = _sync(app, ids)
    assert response.status_code == 422
    error = response.get_json()["error"]
    assert "transactions__listTransactions nicht für Obi freigegeben" in error
    assert "neu abgerufen" not in error
    # Auch der Verbindungsaufbau selbst (ohne resolve_server davor) hält die Sperre ein.
    with app.app_context(), pytest.raises(McpBankSyncError, match="nicht für Obi freigegeben"):
        mcp_bank_sync.ServerCaller(
            session_factory=app.extensions["db_session_factory"],
            server_id=ids["server"],
            tenant_id=app.config["_TEST_TENANT_ID"],
            company_id=ids["company"],
            user={"id": _user_id(app, "admin"), "username": "admin", "role": "Admin",
                  "tenant_id": None},
        )
    assert fake_mcp.state["requests"] == [] and fake_mcp.state["calls"] == []
    assert cached_names(app, ids["server"]) == [tool["name"] for tool in cache]


def test_incomplete_server_stays_listed_with_a_hint(tmp_path, fake_mcp):  # noqa: F811
    app, ids = live_bank(tmp_path, fake_mcp, users=("admin",))
    client = app.test_client()

    def sources():
        return client.get(
            "/api/v1/mcp-bank-sources", query_string={"company_id": ids["company"]},
            headers=_auth("anna"),
        ).get_json()["sources"]

    (source,) = sources()
    assert source["server_id"] == ids["server"] and source["adapter"] is None
    assert source["tools_complete"] is False
    assert "transactions__listTransactions" in source["hint"]
    assert "Werkzeuge abrufen" in source["hint"]

    called = client.post(
        "/api/v1/mcp/call",
        headers=_auth("anna"),
        json={
            "method": "tools/call",
            "params": {
                "name": "list_mcp_bank_sources", "arguments": {"company_id": ids["company"]}
            },
        },
    ).get_json()["result"]
    assert "tools_complete" in called["content"][0]["text"]

    web = _login(app, "anna")
    bank_page = web.get(f"/bank?company_id={ids['company']}").get_data(as_text=True)
    assert "Umsätze von Bankserver abrufen" in bank_page
    assert "Gespeicherte Werkzeugliste unvollständig" in bank_page
    assert list_calls(fake_mcp) == 0
    # Der Weg über die Abrufseite repariert die Liste.
    page = web.get(
        "/bank/mcp-abruf", query_string={"company_id": ids["company"], "server_id": ids["server"]}
    ).get_data(as_text=True)
    assert "Hauptkonto" in page and list_calls(fake_mcp) == 1
    (source,) = sources()
    assert source["adapter"] == "finom" and source["hint"] is None


def test_only_recognizable_bank_servers_are_listed_without_their_tools(session):
    company, bank, server = _seed(session)
    server.tools_cache = []
    session.commit()

    def listed():
        return mcp_bank_sync.bank_sync_servers(session, tenant_id=company.tenant_id)

    # Ohne Werkzeuge, Freigabe und früheren Abruf könnte es jeder MCP-Server sein.
    assert listed() == []
    server.allowed_tools = ALL_NAMES
    assert listed() == [server]
    server.allowed_tools = None
    sync_mcp_bank_transactions(
        session=session, caller=_caller(FakeFinom([])), company=company, server=server,
        bank_account_id=bank.id, wallet_id=WALLET["id"], changed_by="test",
    )
    assert listed() == [server]
    server.allowed_tools = ["transactions__listWallets"]
    assert listed() == []
