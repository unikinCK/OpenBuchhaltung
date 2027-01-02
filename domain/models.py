from __future__ import annotations

from datetime import date, datetime, timezone
from decimal import Decimal
from typing import Any

from sqlalchemy import (
    JSON,
    BigInteger,
    Boolean,
    CheckConstraint,
    Date,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    LargeBinary,
    Numeric,
    String,
    Text,
    UniqueConstraint,
    false,
    text,
    true,
)
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column, relationship, validates


class Base(DeclarativeBase):
    """SQLAlchemy declarative base for all persistence entities."""


class Tenant(Base):
    __tablename__ = "tenant"
    __table_args__ = (
        CheckConstraint(
            "audit_sequence_number >= 0", name="ck_tenant_audit_sequence_non_negative"
        ),
        CheckConstraint(
            "length(audit_head_hash) = 64", name="ck_tenant_audit_head_hash_length"
        ),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    name: Mapped[str] = mapped_column(String(120), nullable=False, unique=True)
    audit_sequence_number: Mapped[int] = mapped_column(
        Integer, nullable=False, default=0, server_default="0"
    )
    audit_head_hash: Mapped[str] = mapped_column(
        String(64), nullable=False, default="0" * 64, server_default="0" * 64
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=lambda: datetime.now(timezone.utc)
    )

    companies: Mapped[list[Company]] = relationship(back_populates="tenant", cascade="all, delete")


class Company(Base):
    __tablename__ = "company"
    __table_args__ = (
        UniqueConstraint("tenant_id", "name", name="uq_company_tenant_name"),
        CheckConstraint(
            "fiscal_year_start_month BETWEEN 1 AND 12",
            name="ck_company_fiscal_year_start_month",
        ),
        CheckConstraint(
            "vat_filing_period IN ('monthly', 'quarterly', 'yearly')",
            name="ck_company_vat_filing_period",
        ),
        CheckConstraint(
            "wage_tax_filing_period IN ('monthly', 'quarterly', 'yearly')",
            name="ck_company_wage_tax_filing_period",
        ),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    tenant_id: Mapped[int] = mapped_column(
        ForeignKey("tenant.id", ondelete="CASCADE"), nullable=False
    )
    name: Mapped[str] = mapped_column(String(120), nullable=False)
    currency_code: Mapped[str] = mapped_column(String(3), nullable=False, default="EUR")
    # Erster Monat des Wirtschaftsjahres (1 = Januar = Kalenderjahr, sonst abweichendes WJ).
    fiscal_year_start_month: Mapped[int] = mapped_column(Integer, nullable=False, default=1)
    # Firmenwissen über den MCP-Zugang (externe KI-Clients) lesbar; Obi und REST bleiben offen.
    knowledge_mcp_enabled: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=True, server_default=true()
    )
    # Auftraggeber-Bankverbindung für SEPA-Zahlläufe (pain.001).
    iban: Mapped[str | None] = mapped_column(String(34))
    bic: Mapped[str | None] = mapped_column(String(11))
    # Istversteuerung (§ 20 UStG) in diesem Zeitraum; ohne ``from`` gilt Sollversteuerung.
    vat_cash_basis_from: Mapped[date | None] = mapped_column(Date)
    vat_cash_basis_until: Mapped[date | None] = mapped_column(Date)
    # Firmenstammdaten für Rechnungen und Schreiben (Pflege: app.services.company_master_data).
    street: Mapped[str | None] = mapped_column(String(255))
    postal_code: Mapped[str | None] = mapped_column(String(20))
    city: Mapped[str | None] = mapped_column(String(120))
    country_code: Mapped[str | None] = mapped_column(String(2))
    vat_id: Mapped[str | None] = mapped_column(String(20))
    tax_number: Mapped[str | None] = mapped_column(String(30))
    # Vierstellige Bundesfinanzamtsnummer: Empfänger und Präfix der
    # ELSTER-Steuernummer (ADR-011).
    tax_office_number: Mapped[str | None] = mapped_column(String(4))
    phone: Mapped[str | None] = mapped_column(String(50))
    email: Mapped[str | None] = mapped_column(String(255))
    website: Mapped[str | None] = mapped_column(String(255))
    register_court: Mapped[str | None] = mapped_column(String(120))
    register_number: Mapped[str | None] = mapped_column(String(50))
    managing_directors: Mapped[str | None] = mapped_column(String(255))
    bank_name: Mapped[str | None] = mapped_column(String(120))
    # Präfix des Rechnungsnummernkreises, z. B. RE-2026-0001.
    invoice_prefix: Mapped[str] = mapped_column(
        String(10), nullable=False, default="RE", server_default="RE"
    )
    # Kleinunternehmer nach § 19 UStG: Rechnungen ohne Umsatzsteuerausweis.
    is_small_business: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=False, server_default=false()
    )
    # Voranmeldungs- und Anmeldungszeitraum: monthly, quarterly, yearly; leer = nicht angegeben.
    vat_filing_period: Mapped[str | None] = mapped_column(String(10))
    # Dauerfristverlängerung (§ 46 UStDV): UStVA einen Monat später, ZM und Lohnsteuer nicht.
    vat_deadline_extension: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=False, server_default=false()
    )
    wage_tax_filing_period: Mapped[str | None] = mapped_column(String(10))
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=lambda: datetime.now(timezone.utc)
    )

    tenant: Mapped[Tenant] = relationship(back_populates="companies")
    fiscal_years: Mapped[list[FiscalYear]] = relationship(
        back_populates="company", cascade="all, delete"
    )
    accounts: Mapped[list[Account]] = relationship(back_populates="company", cascade="all, delete")
    tax_codes: Mapped[list[TaxCode]] = relationship(back_populates="company", cascade="all, delete")
    journal_entries: Mapped[list[JournalEntry]] = relationship(
        back_populates="company", cascade="all, delete"
    )
    payroll_employees: Mapped[list[PayrollEmployee]] = relationship(
        back_populates="company", cascade="all, delete-orphan"
    )
    payroll_runs: Mapped[list[PayrollRun]] = relationship(
        back_populates="company", cascade="all, delete-orphan"
    )
    income_tax_returns: Mapped[list[IncomeTaxReturn]] = relationship(
        back_populates="company", cascade="all, delete-orphan"
    )
    controlling_units: Mapped[list[ControllingUnit]] = relationship(
        back_populates="company", cascade="all, delete-orphan"
    )
    business_partners: Mapped[list[BusinessPartner]] = relationship(
        back_populates="company",
        cascade="all, delete-orphan",
        foreign_keys="BusinessPartner.company_id",
    )


class FiscalYear(Base):
    __tablename__ = "fiscal_year"
    __table_args__ = (
        UniqueConstraint("company_id", "label", name="uq_fiscal_year_company_label"),
        CheckConstraint("start_date < end_date", name="ck_fiscal_year_date_range"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    tenant_id: Mapped[int] = mapped_column(
        ForeignKey("tenant.id", ondelete="CASCADE"), nullable=False
    )
    company_id: Mapped[int] = mapped_column(
        ForeignKey("company.id", ondelete="CASCADE"), nullable=False
    )
    label: Mapped[str] = mapped_column(String(20), nullable=False)
    start_date: Mapped[date] = mapped_column(Date, nullable=False)
    end_date: Mapped[date] = mapped_column(Date, nullable=False)
    is_closed: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)

    company: Mapped[Company] = relationship(back_populates="fiscal_years")
    periods: Mapped[list[Period]] = relationship(
        back_populates="fiscal_year", cascade="all, delete"
    )
    journal_entries: Mapped[list[JournalEntry]] = relationship(
        back_populates="fiscal_year", cascade="all, delete"
    )
    income_tax_returns: Mapped[list[IncomeTaxReturn]] = relationship(
        back_populates="fiscal_year"
    )


class Period(Base):
    __tablename__ = "period"
    __table_args__ = (
        UniqueConstraint("fiscal_year_id", "period_number", name="uq_period_fiscal_year_number"),
        CheckConstraint("period_number BETWEEN 1 AND 13", name="ck_period_number_range"),
        CheckConstraint("start_date <= end_date", name="ck_period_date_range"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    tenant_id: Mapped[int] = mapped_column(
        ForeignKey("tenant.id", ondelete="CASCADE"), nullable=False
    )
    fiscal_year_id: Mapped[int] = mapped_column(
        ForeignKey("fiscal_year.id", ondelete="CASCADE"), nullable=False
    )
    period_number: Mapped[int] = mapped_column(Integer, nullable=False)
    start_date: Mapped[date] = mapped_column(Date, nullable=False)
    end_date: Mapped[date] = mapped_column(Date, nullable=False)
    status: Mapped[str] = mapped_column(String(20), nullable=False, default="open")
    # Abschlussperiode (Periode 13) fuer Jahresabschlussbuchungen; nicht datumsbasiert bebucht.
    is_closing: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)

    fiscal_year: Mapped[FiscalYear] = relationship(back_populates="periods")
    locks: Mapped[list[PeriodLock]] = relationship(back_populates="period", cascade="all, delete")
    journal_entries: Mapped[list[JournalEntry]] = relationship(
        back_populates="period", cascade="all, delete"
    )


class PostingNumberSequence(Base):
    """Nummernkreis für Buchungsnummern je Geschäftsjahr.

    Die Zeile wird beim Ziehen einer Nummer mit ``FOR UPDATE`` gesperrt, damit
    parallele Buchungen keine gleichen Nummern erhalten; ``last_number`` ist
    die zuletzt vergebene laufende Nummer.
    """

    __tablename__ = "posting_number_sequence"
    __table_args__ = (
        UniqueConstraint("fiscal_year_id", name="uq_posting_sequence_fiscal_year"),
        CheckConstraint("last_number >= 0", name="ck_posting_sequence_non_negative"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    tenant_id: Mapped[int] = mapped_column(
        ForeignKey("tenant.id", ondelete="CASCADE"), nullable=False
    )
    company_id: Mapped[int] = mapped_column(
        ForeignKey("company.id", ondelete="CASCADE"), nullable=False
    )
    fiscal_year_id: Mapped[int] = mapped_column(
        ForeignKey("fiscal_year.id", ondelete="CASCADE"), nullable=False
    )
    last_number: Mapped[int] = mapped_column(
        Integer, nullable=False, default=0, server_default="0"
    )


class PeriodLock(Base):
    __tablename__ = "period_lock"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    tenant_id: Mapped[int] = mapped_column(
        ForeignKey("tenant.id", ondelete="CASCADE"), nullable=False
    )
    period_id: Mapped[int] = mapped_column(
        ForeignKey("period.id", ondelete="CASCADE"), nullable=False
    )
    locked_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=lambda: datetime.now(timezone.utc)
    )
    reason: Mapped[str | None] = mapped_column(String(255))
    locked_by: Mapped[str] = mapped_column(String(120), nullable=False)

    period: Mapped[Period] = relationship(back_populates="locks")


# Sammelkonto-Kennzeichen (Nebenbuch): Auf Debitoren- bzw. Kreditoren-
# Sammelkonten (z. B. 1400/1600) dürfen Buchungszeilen einen Geschäftspartner
# tragen; dessen Personenkontonummer erscheint erst im DATEV-Export.
SUBLEDGER_DEBTOR = "debtor"
SUBLEDGER_CREDITOR = "creditor"
SUBLEDGER_TYPES = (SUBLEDGER_DEBTOR, SUBLEDGER_CREDITOR)


class Account(Base):
    __tablename__ = "account"
    __table_args__ = (
        UniqueConstraint("company_id", "code", name="uq_account_company_code"),
        CheckConstraint("hierarchy_level BETWEEN 1 AND 4", name="ck_account_hierarchy_level_range"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    tenant_id: Mapped[int] = mapped_column(
        ForeignKey("tenant.id", ondelete="CASCADE"), nullable=False
    )
    company_id: Mapped[int] = mapped_column(
        ForeignKey("company.id", ondelete="CASCADE"), nullable=False
    )
    code: Mapped[str] = mapped_column(String(20), nullable=False)
    name: Mapped[str] = mapped_column(String(255), nullable=False)
    account_type: Mapped[str] = mapped_column(String(30), nullable=False)
    # ``debtor``/``creditor`` für Sammelkonten, sonst leer (siehe SUBLEDGER_TYPES).
    subledger: Mapped[str | None] = mapped_column(String(10))
    hierarchy_level: Mapped[int] = mapped_column(Integer, nullable=False, default=4)
    level_1: Mapped[str] = mapped_column(String(1), nullable=False, default="0")
    level_2: Mapped[str] = mapped_column(String(1), nullable=False, default="0")
    level_3: Mapped[str] = mapped_column(String(1), nullable=False, default="0")
    level_4: Mapped[str] = mapped_column(String(1), nullable=False, default="0")
    parent_account_id: Mapped[int | None] = mapped_column(
        ForeignKey("account.id", ondelete="SET NULL")
    )
    is_active: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)

    company: Mapped[Company] = relationship(back_populates="accounts")
    journal_lines: Mapped[list[JournalEntryLine]] = relationship(back_populates="account")
    parent_account: Mapped[Account | None] = relationship(
        remote_side="Account.id", back_populates="child_accounts"
    )
    child_accounts: Mapped[list[Account]] = relationship(back_populates="parent_account")

    @validates("code")
    def _sync_hierarchy(self, key: str, value: str) -> str:
        del key
        normalized_code = (value or "").strip()
        self.level_1, self.level_2, self.level_3, self.level_4, self.hierarchy_level = (
            self.derive_hierarchy(normalized_code)
        )
        return normalized_code

    @staticmethod
    def derive_hierarchy(code: str) -> tuple[str, str, str, str, int]:
        digits = "".join(char for char in code if char.isdigit())
        padded = (digits[:4]).ljust(4, "0")
        if padded[3] != "0":
            level = 4
        elif padded[2] != "0":
            level = 3
        elif padded[1] != "0":
            level = 2
        else:
            level = 1
        return padded[0], padded[1], padded[2], padded[3], level


class ControllingUnit(Base):
    __tablename__ = "controlling_unit"
    __table_args__ = (
        UniqueConstraint(
            "company_id",
            "unit_type",
            "code",
            name="uq_controlling_unit_company_type_code",
        ),
        CheckConstraint(
            "unit_type IN ('cost_center', 'profit_center')",
            name="ck_controlling_unit_type",
        ),
        CheckConstraint(
            "valid_to IS NULL OR valid_from IS NULL OR valid_from <= valid_to",
            name="ck_controlling_unit_validity",
        ),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    tenant_id: Mapped[int] = mapped_column(
        ForeignKey("tenant.id", ondelete="CASCADE"), nullable=False
    )
    company_id: Mapped[int] = mapped_column(
        ForeignKey("company.id", ondelete="CASCADE"), nullable=False
    )
    unit_type: Mapped[str] = mapped_column(String(30), nullable=False)
    code: Mapped[str] = mapped_column(String(30), nullable=False)
    name: Mapped[str] = mapped_column(String(255), nullable=False)
    parent_id: Mapped[int | None] = mapped_column(
        ForeignKey("controlling_unit.id", ondelete="SET NULL")
    )
    valid_from: Mapped[date | None] = mapped_column(Date)
    valid_to: Mapped[date | None] = mapped_column(Date)
    is_active: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=lambda: datetime.now(timezone.utc)
    )

    company: Mapped[Company] = relationship(back_populates="controlling_units")
    parent: Mapped[ControllingUnit | None] = relationship(
        remote_side="ControllingUnit.id", back_populates="children"
    )
    children: Mapped[list[ControllingUnit]] = relationship(back_populates="parent")
    cost_center_lines: Mapped[list[JournalEntryLine]] = relationship(
        foreign_keys="JournalEntryLine.cost_center_id", back_populates="cost_center"
    )
    profit_center_lines: Mapped[list[JournalEntryLine]] = relationship(
        foreign_keys="JournalEntryLine.profit_center_id", back_populates="profit_center"
    )


PARTNER_KIND_ORGANIZATION = "organization"
PARTNER_KIND_PERSON = "person"
PARTNER_KINDS = (PARTNER_KIND_ORGANIZATION, PARTNER_KIND_PERSON)


class BusinessPartner(Base):
    """Geschäftspartner (Kunde und/oder Lieferant) einer Gesellschaft.

    Die Rolle ergibt sich aus den Personenkontonummern: Kunde = Debitorennummer,
    Lieferant = Kreditorennummer; ein Partner kann beides sein. Partner werden
    nicht gelöscht, sondern deaktiviert.
    """

    __tablename__ = "business_partner"
    __table_args__ = (
        UniqueConstraint(
            "company_id", "debtor_number", name="uq_business_partner_company_debtor"
        ),
        UniqueConstraint(
            "company_id", "creditor_number", name="uq_business_partner_company_creditor"
        ),
        CheckConstraint(
            "debtor_number IS NOT NULL OR creditor_number IS NOT NULL",
            name="ck_business_partner_role",
        ),
        CheckConstraint(
            "payment_term_days IS NULL OR payment_term_days >= 0",
            name="ck_business_partner_payment_term",
        ),
        CheckConstraint(
            "partner_kind IN ('organization', 'person')",
            name="ck_business_partner_kind",
        ),
        Index("ix_business_partner_company_active_name", "company_id", "is_active", "name"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    tenant_id: Mapped[int] = mapped_column(
        ForeignKey("tenant.id", ondelete="CASCADE"), nullable=False
    )
    company_id: Mapped[int] = mapped_column(
        ForeignKey("company.id", ondelete="CASCADE"), nullable=False
    )
    debtor_number: Mapped[str | None] = mapped_column(String(20))
    creditor_number: Mapped[str | None] = mapped_column(String(20))
    partner_kind: Mapped[str] = mapped_column(
        String(20), nullable=False, default=PARTNER_KIND_ORGANIZATION
    )
    name: Mapped[str] = mapped_column(String(255), nullable=False)
    street: Mapped[str | None] = mapped_column(String(255))
    postal_code: Mapped[str | None] = mapped_column(String(20))
    city: Mapped[str | None] = mapped_column(String(120))
    country_code: Mapped[str] = mapped_column(String(2), nullable=False, default="DE")
    vat_id: Mapped[str | None] = mapped_column(String(20))
    tax_number: Mapped[str | None] = mapped_column(String(30))
    email: Mapped[str | None] = mapped_column(String(255))
    phone: Mapped[str | None] = mapped_column(String(50))
    contact_person: Mapped[str | None] = mapped_column(String(255))
    # Bankverbindung nur über den eigenen Bankdaten-Endpunkt änderbar.
    iban: Mapped[str | None] = mapped_column(String(34))
    bic: Mapped[str | None] = mapped_column(String(11))
    # Zahlungsziel in Tagen: Vorbelegung der Fälligkeit offener Posten.
    payment_term_days: Mapped[int | None] = mapped_column(Integer)
    notes: Mapped[str | None] = mapped_column(Text)
    is_active: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)
    # Der Partner ist diese verbundene Gesellschaft (Konsolidierung, ADR-008).
    intercompany_company_id: Mapped[int | None] = mapped_column(
        ForeignKey("company.id", ondelete="SET NULL")
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=lambda: datetime.now(timezone.utc)
    )

    company: Mapped[Company] = relationship(
        back_populates="business_partners", foreign_keys=[company_id]
    )
    intercompany_company: Mapped[Company | None] = relationship(
        foreign_keys=[intercompany_company_id]
    )
    journal_lines: Mapped[list[JournalEntryLine]] = relationship(back_populates="partner")


# Richtung eines Steuercodes: Vorsteuer (Eingangsleistungen, Kz 66) oder
# Umsatzsteuer (Ausgangsumsätze, Kz 81/86/48).
TAX_KIND_INPUT = "input"
TAX_KIND_OUTPUT = "output"
TAX_CODE_KINDS = (TAX_KIND_INPUT, TAX_KIND_OUTPUT)


class TaxCode(Base):
    __tablename__ = "tax_code"
    __table_args__ = (
        UniqueConstraint("company_id", "code", name="uq_tax_code_company_code"),
        CheckConstraint("rate >= 0", name="ck_tax_code_rate_non_negative"),
        CheckConstraint("kind IN ('input', 'output')", name="ck_tax_code_kind_known"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    tenant_id: Mapped[int] = mapped_column(
        ForeignKey("tenant.id", ondelete="CASCADE"), nullable=False
    )
    company_id: Mapped[int] = mapped_column(
        ForeignKey("company.id", ondelete="CASCADE"), nullable=False
    )
    code: Mapped[str] = mapped_column(String(20), nullable=False)
    rate: Mapped[Decimal] = mapped_column(Numeric(5, 2), nullable=False)
    # "input" = Vorsteuer (Bemessungsgrundlage auf Aufwand/Anlagen),
    # "output" = Umsatzsteuer (Bemessungsgrundlage auf Erlösen).
    kind: Mapped[str] = mapped_column(
        String(10), nullable=False, default=TAX_KIND_OUTPUT, server_default=TAX_KIND_OUTPUT
    )
    description: Mapped[str | None] = mapped_column(String(255))
    vat_account_id: Mapped[int | None] = mapped_column(
        ForeignKey("account.id", ondelete="RESTRICT")
    )
    is_active: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)

    company: Mapped[Company] = relationship(back_populates="tax_codes")
    vat_account: Mapped[Account | None] = relationship(foreign_keys=[vat_account_id])
    journal_lines: Mapped[list[JournalEntryLine]] = relationship(back_populates="tax_code")


class JournalEntry(Base):
    __tablename__ = "journal_entry"
    __table_args__ = (
        UniqueConstraint("company_id", "posting_number", name="uq_journal_entry_company_no"),
        # Eine Buchung darf höchstens einmal storniert werden.
        UniqueConstraint("reversal_of_id", name="uq_journal_entry_reversal_of"),
        CheckConstraint(
            "((is_finalized = false AND content_hash IS NULL "
            "AND content_hash_version IS NULL) OR "
            "(is_finalized = true AND content_hash IS NOT NULL "
            "AND length(content_hash) = 64 AND content_hash_version IS NOT NULL "
            "AND content_hash_version IN (2, 3, 4, 5)))",
            name="ck_journal_entry_finalized_content_hash",
        ),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    tenant_id: Mapped[int] = mapped_column(
        ForeignKey("tenant.id", ondelete="CASCADE"), nullable=False
    )
    company_id: Mapped[int] = mapped_column(
        ForeignKey("company.id", ondelete="CASCADE"), nullable=False
    )
    fiscal_year_id: Mapped[int] = mapped_column(
        ForeignKey("fiscal_year.id", ondelete="RESTRICT"), nullable=False
    )
    period_id: Mapped[int] = mapped_column(
        ForeignKey("period.id", ondelete="RESTRICT"), nullable=False
    )
    posting_number: Mapped[str] = mapped_column(String(30), nullable=False)
    entry_date: Mapped[date] = mapped_column(Date, nullable=False)
    # Leistungsdatum (Tag der Lieferung/Leistung, bei Leistungszeiträumen deren Ende):
    # bestimmt den Umsatzsteuer-Meldezeitraum (app.services.tax_period); leer =
    # Buchungsdatum.
    service_date: Mapped[date | None] = mapped_column(Date)
    description: Mapped[str] = mapped_column(Text, nullable=False)
    source: Mapped[str] = mapped_column(String(30), nullable=False, default="manual")
    # GoBD-Festschreibung: festgeschriebene Buchungen sind unveränderbar;
    # Korrekturen erfolgen ausschließlich über Stornobuchungen.
    is_finalized: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    finalized_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    finalized_by: Mapped[str | None] = mapped_column(String(120))
    content_hash_version: Mapped[int | None] = mapped_column(Integer)
    content_hash: Mapped[str | None] = mapped_column(String(64))
    # Gesetzt auf der Stornobuchung: verweist auf die stornierte Originalbuchung.
    reversal_of_id: Mapped[int | None] = mapped_column(
        ForeignKey("journal_entry.id", ondelete="RESTRICT")
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=lambda: datetime.now(timezone.utc)
    )

    company: Mapped[Company] = relationship(back_populates="journal_entries")
    fiscal_year: Mapped[FiscalYear] = relationship(back_populates="journal_entries")
    period: Mapped[Period] = relationship(back_populates="journal_entries")
    lines: Mapped[list[JournalEntryLine]] = relationship(
        back_populates="journal_entry", cascade="all, delete-orphan"
    )
    documents: Mapped[list[Document]] = relationship(back_populates="journal_entry")
    reversal_of: Mapped[JournalEntry | None] = relationship(
        remote_side="JournalEntry.id", back_populates="reversed_by"
    )
    reversed_by: Mapped[JournalEntry | None] = relationship(
        back_populates="reversal_of", uselist=False
    )


class JournalEntryLine(Base):
    __tablename__ = "journal_entry_line"
    __table_args__ = (
        UniqueConstraint("journal_entry_id", "line_number", name="uq_je_line_number"),
        CheckConstraint("debit_amount >= 0", name="ck_je_line_debit_non_negative"),
        CheckConstraint("credit_amount >= 0", name="ck_je_line_credit_non_negative"),
        CheckConstraint(
            "((debit_amount = 0 AND credit_amount > 0) OR "
            "(credit_amount = 0 AND debit_amount > 0))",
            name="ck_je_line_single_side",
        ),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    tenant_id: Mapped[int] = mapped_column(
        ForeignKey("tenant.id", ondelete="CASCADE"), nullable=False
    )
    journal_entry_id: Mapped[int] = mapped_column(
        ForeignKey("journal_entry.id", ondelete="CASCADE"), nullable=False
    )
    line_number: Mapped[int] = mapped_column(Integer, nullable=False)
    account_id: Mapped[int] = mapped_column(
        ForeignKey("account.id", ondelete="RESTRICT"), nullable=False
    )
    tax_code_id: Mapped[int | None] = mapped_column(ForeignKey("tax_code.id", ondelete="RESTRICT"))
    cost_center_id: Mapped[int | None] = mapped_column(
        ForeignKey("controlling_unit.id", ondelete="RESTRICT")
    )
    profit_center_id: Mapped[int | None] = mapped_column(
        ForeignKey("controlling_unit.id", ondelete="RESTRICT")
    )
    # Nebenbuch: Geschäftspartner auf Zeilen eines Debitoren-/Kreditoren-Sammelkontos.
    partner_id: Mapped[int | None] = mapped_column(
        ForeignKey("business_partner.id", ondelete="RESTRICT")
    )
    description: Mapped[str | None] = mapped_column(String(255))
    debit_amount: Mapped[Decimal] = mapped_column(
        Numeric(14, 2), nullable=False, default=Decimal("0.00")
    )
    credit_amount: Mapped[Decimal] = mapped_column(
        Numeric(14, 2), nullable=False, default=Decimal("0.00")
    )
    currency_code: Mapped[str] = mapped_column(String(3), nullable=False, default="EUR")
    # Fremdwährung (ADR-010): Soll/Haben bleiben in Firmenwährung, Fremdbetrag und Kurs stehen
    # zusätzlich an der Zeile (Einheiten der Fremdwährung je 1 Einheit Firmenwährung).
    foreign_currency_code: Mapped[str | None] = mapped_column(String(3))
    foreign_amount: Mapped[Decimal | None] = mapped_column(Numeric(14, 2))
    exchange_rate: Mapped[Decimal | None] = mapped_column(Numeric(14, 6))

    journal_entry: Mapped[JournalEntry] = relationship(back_populates="lines")
    account: Mapped[Account] = relationship(back_populates="journal_lines")
    tax_code: Mapped[TaxCode | None] = relationship(back_populates="journal_lines")
    cost_center: Mapped[ControllingUnit | None] = relationship(
        foreign_keys=[cost_center_id], back_populates="cost_center_lines"
    )
    profit_center: Mapped[ControllingUnit | None] = relationship(
        foreign_keys=[profit_center_id], back_populates="profit_center_lines"
    )
    partner: Mapped[BusinessPartner | None] = relationship(back_populates="journal_lines")

    @validates("debit_amount", "credit_amount")
    def validate_debit_credit(self, key: str, value: Decimal) -> Decimal:
        if value < 0:
            raise ValueError(f"{key} must be non-negative")

        debit = value if key == "debit_amount" else self.debit_amount or Decimal("0.00")
        credit = value if key == "credit_amount" else self.credit_amount or Decimal("0.00")

        if debit > 0 and credit > 0:
            raise ValueError("Debit and credit cannot both be greater than zero")

        if debit == 0 and credit == 0:
            raise ValueError("Either debit or credit must be greater than zero")

        return value


class DocumentCategory(Base):
    """Belegkategorie (z. B. Rechnung, Zahlungsbeleg) je Gesellschaft.

    Die Standardkategorien (``is_default``) werden beim Anlegen einer
    Gesellschaft gesetzt; Admin und Buchhalter können weitere ergänzen.
    Kategorien werden nicht gelöscht, sondern deaktiviert, damit bestehende
    Belege ihre Zuordnung behalten.
    """

    __tablename__ = "document_category"
    __table_args__ = (
        UniqueConstraint("company_id", "name", name="uq_document_category_company_name"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    tenant_id: Mapped[int] = mapped_column(
        ForeignKey("tenant.id", ondelete="CASCADE"), nullable=False
    )
    company_id: Mapped[int] = mapped_column(
        ForeignKey("company.id", ondelete="CASCADE"), nullable=False
    )
    name: Mapped[str] = mapped_column(String(80), nullable=False)
    sort_order: Mapped[int] = mapped_column(Integer, nullable=False, default=100)
    is_default: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    is_active: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=lambda: datetime.now(timezone.utc)
    )

    documents: Mapped[list[Document]] = relationship(back_populates="category")


class Document(Base):
    __tablename__ = "document"
    __table_args__ = (
        UniqueConstraint("tenant_id", "storage_key", name="uq_document_tenant_storage_key"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    tenant_id: Mapped[int] = mapped_column(
        ForeignKey("tenant.id", ondelete="CASCADE"), nullable=False
    )
    company_id: Mapped[int] = mapped_column(
        ForeignKey("company.id", ondelete="CASCADE"), nullable=False
    )
    journal_entry_id: Mapped[int | None] = mapped_column(
        ForeignKey("journal_entry.id", ondelete="SET NULL")
    )
    category_id: Mapped[int | None] = mapped_column(
        ForeignKey("document_category.id", ondelete="SET NULL")
    )
    file_name: Mapped[str] = mapped_column(String(255), nullable=False)
    storage_key: Mapped[str] = mapped_column(String(255), nullable=False)
    mime_type: Mapped[str] = mapped_column(String(100), nullable=False)
    file_sha256: Mapped[str] = mapped_column(String(64), nullable=False, default="")
    file_size_bytes: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    version_number: Mapped[int] = mapped_column(Integer, nullable=False, default=1)
    is_current: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)
    replaces_document_id: Mapped[int | None] = mapped_column(
        ForeignKey("document.id", ondelete="SET NULL")
    )
    replaced_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    document_date: Mapped[date | None] = mapped_column(Date)
    uploaded_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=lambda: datetime.now(timezone.utc)
    )
    # Erfassungsweg (web, api, einvoice, mobile_scan, mobile_share, email …; leer = vor Einführung
    # erfasst), Aufnahmezeitpunkt auf dem Gerät und Gerätebezeichnung bei mobiler Erfassung.
    capture_source: Mapped[str | None] = mapped_column(String(30))
    captured_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    capture_device: Mapped[str | None] = mapped_column(String(100))

    journal_entry: Mapped[JournalEntry | None] = relationship(back_populates="documents")
    category: Mapped[DocumentCategory | None] = relationship(back_populates="documents")
    replaces_document: Mapped[Document | None] = relationship(remote_side="Document.id")


# Ausgangsrechnungen: Status, Art und Steuerbehandlung.
SALES_INVOICE_DRAFT = "draft"
SALES_INVOICE_ISSUED = "issued"
SALES_INVOICE_CANCELLED = "cancelled"
SALES_INVOICE_STATUSES = (SALES_INVOICE_DRAFT, SALES_INVOICE_ISSUED, SALES_INVOICE_CANCELLED)
SALES_INVOICE_TYPE_INVOICE = "invoice"
SALES_INVOICE_TYPE_CANCELLATION = "cancellation"
SALES_INVOICE_TYPES = (SALES_INVOICE_TYPE_INVOICE, SALES_INVOICE_TYPE_CANCELLATION)
TAX_TREATMENT_STANDARD = "standard"
TAX_TREATMENT_REVERSE_CHARGE = "reverse_charge"
TAX_TREATMENT_INTRA_COMMUNITY = "intra_community"
TAX_TREATMENT_EXPORT = "export"
TAX_TREATMENT_EXEMPT = "exempt"
TAX_TREATMENT_SMALL_BUSINESS = "small_business"
TAX_TREATMENTS = (
    TAX_TREATMENT_STANDARD,
    TAX_TREATMENT_REVERSE_CHARGE,
    TAX_TREATMENT_INTRA_COMMUNITY,
    TAX_TREATMENT_EXPORT,
    TAX_TREATMENT_EXEMPT,
    TAX_TREATMENT_SMALL_BUSINESS,
)


class SalesInvoiceSequence(Base):
    """Lückenloser Rechnungsnummernkreis je Gesellschaft und Jahr des Rechnungsdatums.

    Das Hochzählen sperrt die Zeile bis zum Commit; die Nummer wird in der Transaktion des
    Ausstellens gezogen und fällt bei einem Fehler mit ihr zurück.
    """

    __tablename__ = "sales_invoice_sequence"
    __table_args__ = (
        UniqueConstraint("company_id", "year", name="uq_sales_invoice_sequence_company_year"),
        CheckConstraint("last_number >= 0", name="ck_sales_invoice_sequence_non_negative"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    tenant_id: Mapped[int] = mapped_column(
        ForeignKey("tenant.id", ondelete="CASCADE"), nullable=False
    )
    company_id: Mapped[int] = mapped_column(
        ForeignKey("company.id", ondelete="CASCADE"), nullable=False
    )
    year: Mapped[int] = mapped_column(Integer, nullable=False)
    last_number: Mapped[int] = mapped_column(Integer, nullable=False, default=0)


class SalesInvoice(Base):
    """Ausgangsrechnung: Entwurf, ausgestellte Rechnung oder Stornorechnung.

    Ausgestellte Rechnungen sind unveränderlich (Service und DB-Trigger); nur der Wechsel
    ``issued`` → ``cancelled`` ist erlaubt. Stornorechnungen tragen negative Beträge und
    verweisen über ``cancels_invoice_id`` auf das Original.
    """

    __tablename__ = "sales_invoice"
    __table_args__ = (
        UniqueConstraint(
            "company_id", "invoice_number", name="uq_sales_invoice_company_number"
        ),
        # Eine Rechnung wird höchstens einmal storniert.
        UniqueConstraint("cancels_invoice_id", name="uq_sales_invoice_cancels"),
        CheckConstraint(
            "status IN ('draft', 'issued', 'cancelled')", name="ck_sales_invoice_status"
        ),
        CheckConstraint(
            "invoice_type IN ('invoice', 'cancellation')", name="ck_sales_invoice_type"
        ),
        CheckConstraint(
            "tax_treatment IN ('standard', 'reverse_charge', 'intra_community', 'export', "
            "'exempt', 'small_business')",
            name="ck_sales_invoice_tax_treatment",
        ),
        CheckConstraint("einvoice_syntax IN ('ubl', 'cii')", name="ck_sales_invoice_syntax"),
        CheckConstraint(
            "status = 'draft' OR invoice_number IS NOT NULL", name="ck_sales_invoice_number_set"
        ),
        Index("ix_sales_invoice_company_status", "company_id", "status"),
        Index("ix_sales_invoice_partner", "partner_id"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    tenant_id: Mapped[int] = mapped_column(
        ForeignKey("tenant.id", ondelete="CASCADE"), nullable=False
    )
    company_id: Mapped[int] = mapped_column(
        ForeignKey("company.id", ondelete="CASCADE"), nullable=False
    )
    partner_id: Mapped[int] = mapped_column(
        ForeignKey("business_partner.id", ondelete="RESTRICT"), nullable=False
    )
    invoice_number: Mapped[str | None] = mapped_column(String(50))
    status: Mapped[str] = mapped_column(String(20), nullable=False, default=SALES_INVOICE_DRAFT)
    invoice_type: Mapped[str] = mapped_column(
        String(20), nullable=False, default=SALES_INVOICE_TYPE_INVOICE
    )
    cancels_invoice_id: Mapped[int | None] = mapped_column(
        ForeignKey("sales_invoice.id", ondelete="RESTRICT")
    )
    issue_date: Mapped[date | None] = mapped_column(Date)
    # Leistungsdatum oder Leistungszeitraum (eines von beiden beim Ausstellen).
    service_date: Mapped[date | None] = mapped_column(Date)
    service_period_from: Mapped[date | None] = mapped_column(Date)
    service_period_to: Mapped[date | None] = mapped_column(Date)
    due_date: Mapped[date | None] = mapped_column(Date)
    currency_code: Mapped[str] = mapped_column(String(3), nullable=False, default="EUR")
    # Einheiten der Rechnungswährung je 1 Einheit Firmenwährung; leer bei Firmenwährung.
    exchange_rate: Mapped[Decimal | None] = mapped_column(Numeric(14, 6))
    # Empfänger zum Zeitpunkt des Ausstellens; der Entwurf zeigt den Partnerstamm.
    recipient_name: Mapped[str | None] = mapped_column(String(255))
    recipient_street: Mapped[str | None] = mapped_column(String(255))
    recipient_postal_code: Mapped[str | None] = mapped_column(String(20))
    recipient_city: Mapped[str | None] = mapped_column(String(120))
    recipient_country_code: Mapped[str | None] = mapped_column(String(2))
    recipient_vat_id: Mapped[str | None] = mapped_column(String(20))
    # Leitweg-ID bzw. Käuferreferenz (BT-10).
    buyer_reference: Mapped[str | None] = mapped_column(String(100))
    tax_treatment: Mapped[str] = mapped_column(
        String(20), nullable=False, default=TAX_TREATMENT_STANDARD
    )
    # XRechnung-Syntax des erzeugten XML (UBL ist der Standard).
    einvoice_syntax: Mapped[str] = mapped_column(String(3), nullable=False, default="ubl")
    header_text: Mapped[str | None] = mapped_column(Text)
    footer_text: Mapped[str | None] = mapped_column(Text)
    net_total: Mapped[Decimal] = mapped_column(
        Numeric(14, 2), nullable=False, default=Decimal("0.00")
    )
    tax_total: Mapped[Decimal] = mapped_column(
        Numeric(14, 2), nullable=False, default=Decimal("0.00")
    )
    gross_total: Mapped[Decimal] = mapped_column(
        Numeric(14, 2), nullable=False, default=Decimal("0.00")
    )
    receivable_account_id: Mapped[int | None] = mapped_column(
        ForeignKey("account.id", ondelete="RESTRICT")
    )
    journal_entry_id: Mapped[int | None] = mapped_column(
        ForeignKey("journal_entry.id", ondelete="RESTRICT")
    )
    open_item_id: Mapped[int | None] = mapped_column(
        ForeignKey("open_item.id", ondelete="RESTRICT")
    )
    pdf_document_id: Mapped[int | None] = mapped_column(
        ForeignKey("document.id", ondelete="RESTRICT")
    )
    xml_document_id: Mapped[int | None] = mapped_column(
        ForeignKey("document.id", ondelete="RESTRICT")
    )
    created_by: Mapped[str | None] = mapped_column(String(120))
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=lambda: datetime.now(timezone.utc)
    )
    issued_by: Mapped[str | None] = mapped_column(String(120))
    issued_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))

    company: Mapped[Company] = relationship()
    partner: Mapped[BusinessPartner] = relationship()
    receivable_account: Mapped[Account | None] = relationship()
    journal_entry: Mapped[JournalEntry | None] = relationship()
    open_item: Mapped[OpenItem | None] = relationship()
    pdf_document: Mapped[Document | None] = relationship(foreign_keys=[pdf_document_id])
    xml_document: Mapped[Document | None] = relationship(foreign_keys=[xml_document_id])
    cancels_invoice: Mapped[SalesInvoice | None] = relationship(
        remote_side="SalesInvoice.id", back_populates="cancellation"
    )
    cancellation: Mapped[SalesInvoice | None] = relationship(
        back_populates="cancels_invoice", uselist=False
    )
    lines: Mapped[list[SalesInvoiceLine]] = relationship(
        back_populates="sales_invoice",
        cascade="all, delete-orphan",
        order_by="SalesInvoiceLine.line_number",
    )


class SalesInvoiceLine(Base):
    """Rechnungsposition; der Steuersatz ist ein Snapshot aus dem Steuercode."""

    __tablename__ = "sales_invoice_line"
    __table_args__ = (
        UniqueConstraint(
            "sales_invoice_id", "line_number", name="uq_sales_invoice_line_number"
        ),
        CheckConstraint("tax_rate >= 0", name="ck_sales_invoice_line_tax_rate"),
        CheckConstraint("unit_price >= 0", name="ck_sales_invoice_line_unit_price"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    tenant_id: Mapped[int] = mapped_column(
        ForeignKey("tenant.id", ondelete="CASCADE"), nullable=False
    )
    sales_invoice_id: Mapped[int] = mapped_column(
        ForeignKey("sales_invoice.id", ondelete="CASCADE"), nullable=False
    )
    line_number: Mapped[int] = mapped_column(Integer, nullable=False)
    description: Mapped[str] = mapped_column(Text, nullable=False)
    quantity: Mapped[Decimal] = mapped_column(Numeric(14, 4), nullable=False)
    # Mengeneinheit nach UN/ECE Rec 20 (C62 = Stück/Einheit).
    unit_code: Mapped[str] = mapped_column(String(3), nullable=False, default="C62")
    unit_price: Mapped[Decimal] = mapped_column(Numeric(14, 4), nullable=False)
    tax_code_id: Mapped[int | None] = mapped_column(
        ForeignKey("tax_code.id", ondelete="RESTRICT")
    )
    revenue_account_id: Mapped[int | None] = mapped_column(
        ForeignKey("account.id", ondelete="RESTRICT")
    )
    tax_rate: Mapped[Decimal] = mapped_column(
        Numeric(5, 2), nullable=False, default=Decimal("0.00")
    )
    net_amount: Mapped[Decimal] = mapped_column(Numeric(14, 2), nullable=False)

    sales_invoice: Mapped[SalesInvoice] = relationship(back_populates="lines")
    tax_code: Mapped[TaxCode | None] = relationship()
    revenue_account: Mapped[Account | None] = relationship()


class ReceiptMatchSuggestion(Base):
    """Abgleichsvorschlag zwischen einem Beleg-Upload und den Buchungen.

    ``suggestion_type`` = ``"match"``: der Beleg passt zu einer vorhandenen
    Buchung (``journal_entry_id``). ``suggestion_type`` = ``"new_booking"``:
    keine passende Buchung gefunden – aus den Belegdaten wird eine neue
    Buchung vorgeschlagen. Nach der Freigabe verweist ``journal_entry_id``
    auf die verknüpfte bzw. neu erzeugte Buchung.
    """

    __tablename__ = "receipt_match_suggestion"
    __table_args__ = (
        CheckConstraint(
            "suggestion_type IN ('match', 'new_booking')",
            name="ck_receipt_match_suggestion_type",
        ),
        CheckConstraint(
            "status IN ('offen', 'freigegeben', 'abgelehnt')",
            name="ck_receipt_match_suggestion_status",
        ),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    tenant_id: Mapped[int] = mapped_column(
        ForeignKey("tenant.id", ondelete="CASCADE"), nullable=False
    )
    company_id: Mapped[int] = mapped_column(
        ForeignKey("company.id", ondelete="CASCADE"), nullable=False
    )
    document_id: Mapped[int] = mapped_column(
        ForeignKey("document.id", ondelete="CASCADE"), nullable=False
    )
    suggestion_type: Mapped[str] = mapped_column(String(20), nullable=False)
    journal_entry_id: Mapped[int | None] = mapped_column(
        ForeignKey("journal_entry.id", ondelete="SET NULL")
    )
    confidence: Mapped[str] = mapped_column(String(20), nullable=False, default="niedrig")
    reason: Mapped[str | None] = mapped_column(Text)
    llm_used: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    status: Mapped[str] = mapped_column(String(20), nullable=False, default="offen")
    # Aus dem Beleg extrahierte Felder (Grundlage des Buchungsvorschlags).
    supplier: Mapped[str | None] = mapped_column(String(120))
    invoice_number: Mapped[str | None] = mapped_column(String(50))
    invoice_date: Mapped[date | None] = mapped_column(Date)
    net_amount: Mapped[Decimal | None] = mapped_column(Numeric(14, 2))
    tax_amount: Mapped[Decimal | None] = mapped_column(Numeric(14, 2))
    gross_amount: Mapped[Decimal | None] = mapped_column(Numeric(14, 2))
    tax_rate: Mapped[Decimal | None] = mapped_column(Numeric(5, 2))
    currency_code: Mapped[str] = mapped_column(String(3), nullable=False, default="EUR")
    supplier_vat_id: Mapped[str | None] = mapped_column(String(20))
    description: Mapped[str | None] = mapped_column(String(120))
    tip_amount: Mapped[Decimal | None] = mapped_column(Numeric(14, 2))
    reverse_charge: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    # Kontierungsvorschlag (app.services.receipt_proposals) für neue Buchungen.
    expense_account_id: Mapped[int | None] = mapped_column(
        ForeignKey("account.id", ondelete="SET NULL")
    )
    tax_code_id: Mapped[int | None] = mapped_column(
        ForeignKey("tax_code.id", ondelete="SET NULL")
    )
    # Nur bei eindeutiger Erkennung gesetzt; ein Vorschlag steht allein in ``partner_match``.
    partner_id: Mapped[int | None] = mapped_column(
        ForeignKey("business_partner.id", ondelete="SET NULL")
    )
    # Ergebnis der Partnererkennung (``PartnerMatch.as_dict``) samt Kandidaten.
    partner_match: Mapped[dict | None] = mapped_column(JSON)
    supplier_iban: Mapped[str | None] = mapped_column(String(34))
    due_date: Mapped[date | None] = mapped_column(Date)
    proposal_source: Mapped[str | None] = mapped_column(String(20))
    proposal_reason: Mapped[str | None] = mapped_column(Text)
    # Aufteilung je Steuersatz bei mehreren Sätzen: Liste von
    # {"rate", "net_amount", "tax_amount", "tax_code_id"} (Beträge als Strings).
    tax_lines: Mapped[list | None] = mapped_column(JSON)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=lambda: datetime.now(timezone.utc)
    )
    decided_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    decided_by: Mapped[str | None] = mapped_column(String(120))

    document: Mapped[Document] = relationship()
    journal_entry: Mapped[JournalEntry | None] = relationship()


class ReceiptMatchJob(Base):
    """Belegabgleich im Hintergrund: ein Auftrag je gestartetem Abgleich.

    OCR und KI-Abgleich dauern mit lokalen Modellen mehrere Minuten – länger, als
    ein Proxy auf die Antwort wartet. Der Auftrag läuft daher in einem Thread des
    Workers, der ihn angenommen hat; der Stand liegt hier, damit jeder Worker ihn
    abfragen kann. ``status``: ``running``, dann ``done`` (mit ``suggestion_id``)
    oder ``failed`` (mit ``error``).
    """

    __tablename__ = "receipt_match_job"
    __table_args__ = (
        CheckConstraint(
            "status IN ('running', 'done', 'failed')", name="ck_receipt_match_job_status"
        ),
        Index("ix_receipt_match_job_document", "document_id", "id"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    tenant_id: Mapped[int] = mapped_column(
        ForeignKey("tenant.id", ondelete="CASCADE"), nullable=False
    )
    company_id: Mapped[int] = mapped_column(
        ForeignKey("company.id", ondelete="CASCADE"), nullable=False
    )
    document_id: Mapped[int] = mapped_column(
        ForeignKey("document.id", ondelete="CASCADE"), nullable=False
    )
    status: Mapped[str] = mapped_column(String(20), nullable=False, default="running")
    suggestion_id: Mapped[int | None] = mapped_column(
        ForeignKey("receipt_match_suggestion.id", ondelete="SET NULL")
    )
    error: Mapped[str | None] = mapped_column(Text)
    created_by: Mapped[str] = mapped_column(String(120), nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=lambda: datetime.now(timezone.utc)
    )
    finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))

    document: Mapped[Document] = relationship()
    suggestion: Mapped[ReceiptMatchSuggestion | None] = relationship()


class BankTransaction(Base):
    __tablename__ = "bank_transaction"
    __table_args__ = (
        UniqueConstraint("company_id", "dedup_hash", name="uq_bank_tx_company_hash"),
        CheckConstraint("amount != 0", name="ck_bank_tx_amount_non_zero"),
        CheckConstraint(
            "status IN ('open', 'matched', 'booked')", name="ck_bank_tx_status_known"
        ),
        Index("ix_bank_tx_journal_entry", "journal_entry_id"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    tenant_id: Mapped[int] = mapped_column(
        ForeignKey("tenant.id", ondelete="CASCADE"), nullable=False
    )
    company_id: Mapped[int] = mapped_column(
        ForeignKey("company.id", ondelete="CASCADE"), nullable=False
    )
    bank_account_id: Mapped[int] = mapped_column(
        ForeignKey("account.id", ondelete="RESTRICT"), nullable=False
    )
    booking_date: Mapped[date] = mapped_column(Date, nullable=False)
    # Signiert: positiv = Zahlungseingang, negativ = Zahlungsausgang
    amount: Mapped[Decimal] = mapped_column(Numeric(14, 2), nullable=False)
    currency_code: Mapped[str] = mapped_column(String(3), nullable=False, default="EUR")
    purpose: Mapped[str] = mapped_column(String(255), nullable=False)
    counterparty: Mapped[str | None] = mapped_column(String(255))
    # Gegen-IBAN aus dem Auszug für die Partnererkennung; nicht Teil des Dedup-Hashs.
    counterparty_iban: Mapped[str | None] = mapped_column(String(34))
    # Bankseitige Referenz (CAMT AcctSvcrRef/EndToEndId, MT940-Bankreferenz);
    # fließt in den Dedup-Hash ein, damit echte Doppelumsätze unterscheidbar bleiben.
    bank_reference: Mapped[str | None] = mapped_column(String(64))
    dedup_hash: Mapped[str] = mapped_column(String(64), nullable=False)
    status: Mapped[str] = mapped_column(String(20), nullable=False, default="open")
    journal_entry_id: Mapped[int | None] = mapped_column(
        ForeignKey("journal_entry.id", ondelete="SET NULL")
    )
    imported_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=lambda: datetime.now(timezone.utc)
    )

    bank_account: Mapped[Account] = relationship(foreign_keys=[bank_account_id])
    journal_entry: Mapped[JournalEntry | None] = relationship()


class JournalTemplate(Base):
    """Buchungsvorlage für wiederkehrende Buchungen (Miete, Abos, Versicherungen).

    ``lines`` hält die Buchungszeilen als JSON-Liste (account_id, debit,
    credit, optional tax_code_id/cost_center_id/profit_center_id/description);
    ``interval`` steuert die Wiedervorlage (monthly/quarterly/yearly oder
    ``on_demand`` ohne Fälligkeit), ``next_run`` das nächste Buchungsdatum.
    """

    __tablename__ = "journal_template"
    __table_args__ = (
        UniqueConstraint("company_id", "name", name="uq_journal_template_company_name"),
        CheckConstraint(
            "interval IN ('on_demand', 'monthly', 'quarterly', 'yearly')",
            name="ck_journal_template_interval",
        ),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    tenant_id: Mapped[int] = mapped_column(
        ForeignKey("tenant.id", ondelete="CASCADE"), nullable=False
    )
    company_id: Mapped[int] = mapped_column(
        ForeignKey("company.id", ondelete="CASCADE"), nullable=False
    )
    name: Mapped[str] = mapped_column(String(120), nullable=False)
    description: Mapped[str] = mapped_column(String(255), nullable=False)
    interval: Mapped[str] = mapped_column(String(20), nullable=False, default="on_demand")
    next_run: Mapped[date | None] = mapped_column(Date)
    lines: Mapped[list] = mapped_column(JSON, nullable=False)
    is_active: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=lambda: datetime.now(timezone.utc)
    )


class BankBookingRule(Base):
    """Auto-Kontierungsregel für Bankumsätze.

    Trifft ``pattern`` (Teilstring, ohne Groß-/Kleinschreibung) auf
    Verwendungszweck oder Gegenseite eines offenen Umsatzes zu, wird das
    hinterlegte Gegenkonto (plus optional Steuercode und Controlling-
    Dimensionen) vorgeschlagen bzw. beim Regel-Lauf direkt verbucht.
    Bei mehreren Treffern gewinnt das längste (spezifischste) Muster.
    """

    __tablename__ = "bank_booking_rule"
    __table_args__ = (
        UniqueConstraint("company_id", "pattern", name="uq_bank_rule_company_pattern"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    tenant_id: Mapped[int] = mapped_column(
        ForeignKey("tenant.id", ondelete="CASCADE"), nullable=False
    )
    company_id: Mapped[int] = mapped_column(
        ForeignKey("company.id", ondelete="CASCADE"), nullable=False
    )
    pattern: Mapped[str] = mapped_column(String(120), nullable=False)
    contra_account_id: Mapped[int] = mapped_column(
        ForeignKey("account.id", ondelete="RESTRICT"), nullable=False
    )
    tax_code_id: Mapped[int | None] = mapped_column(
        ForeignKey("tax_code.id", ondelete="RESTRICT")
    )
    cost_center_id: Mapped[int | None] = mapped_column(
        ForeignKey("controlling_unit.id", ondelete="RESTRICT")
    )
    profit_center_id: Mapped[int | None] = mapped_column(
        ForeignKey("controlling_unit.id", ondelete="RESTRICT")
    )
    # Optional: Die Regel setzt auch den Geschäftspartner der Buchung.
    partner_id: Mapped[int | None] = mapped_column(
        ForeignKey("business_partner.id", ondelete="RESTRICT")
    )
    is_active: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=lambda: datetime.now(timezone.utc)
    )

    contra_account: Mapped[Account] = relationship(foreign_keys=[contra_account_id])
    tax_code: Mapped[TaxCode | None] = relationship(foreign_keys=[tax_code_id])
    partner: Mapped[BusinessPartner | None] = relationship(foreign_keys=[partner_id])


class OpenItem(Base):
    __tablename__ = "open_item"
    __table_args__ = (
        CheckConstraint("original_amount > 0", name="ck_open_item_original_amount_positive"),
        CheckConstraint("open_amount >= 0", name="ck_open_item_open_amount_non_negative"),
        CheckConstraint(
            "item_type IN ('receivable', 'payable')", name="ck_open_item_type_known"
        ),
        CheckConstraint("status IN ('open', 'settled')", name="ck_open_item_status_known"),
        CheckConstraint(
            "dunning_level BETWEEN 0 AND 3", name="ck_open_item_dunning_level"
        ),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    tenant_id: Mapped[int] = mapped_column(
        ForeignKey("tenant.id", ondelete="CASCADE"), nullable=False
    )
    company_id: Mapped[int] = mapped_column(
        ForeignKey("company.id", ondelete="CASCADE"), nullable=False
    )
    account_id: Mapped[int] = mapped_column(
        ForeignKey("account.id", ondelete="RESTRICT"), nullable=False
    )
    journal_entry_id: Mapped[int | None] = mapped_column(
        ForeignKey("journal_entry.id", ondelete="SET NULL")
    )
    bank_transaction_id: Mapped[int | None] = mapped_column(
        ForeignKey("bank_transaction.id", ondelete="SET NULL")
    )
    # Geschäftspartner des Postens; ``counterparty`` und die Bankdaten bleiben als Snapshot
    # (Altbestand, Einmalpartner) daneben stehen.
    partner_id: Mapped[int | None] = mapped_column(
        ForeignKey("business_partner.id", ondelete="RESTRICT"), index=True
    )
    # Letzte Ausgleichsbuchung samt Betrag: wird diese Buchung storniert, lebt
    # der Posten mit dem Betrag wieder auf (Storno-Hook).
    settlement_journal_entry_id: Mapped[int | None] = mapped_column(
        ForeignKey("journal_entry.id", ondelete="SET NULL")
    )
    settlement_amount: Mapped[Decimal | None] = mapped_column(Numeric(14, 2))
    item_type: Mapped[str] = mapped_column(String(20), nullable=False)
    reference: Mapped[str] = mapped_column(String(120), nullable=False)
    counterparty: Mapped[str | None] = mapped_column(String(255))
    # Bankverbindung der Gegenpartei für SEPA-Zahlläufe (nur Kreditoren nötig).
    counterparty_iban: Mapped[str | None] = mapped_column(String(34))
    counterparty_bic: Mapped[str | None] = mapped_column(String(11))
    entry_date: Mapped[date] = mapped_column(Date, nullable=False)
    due_date: Mapped[date | None] = mapped_column(Date)
    original_amount: Mapped[Decimal] = mapped_column(Numeric(14, 2), nullable=False)
    open_amount: Mapped[Decimal] = mapped_column(Numeric(14, 2), nullable=False)
    currency_code: Mapped[str] = mapped_column(String(3), nullable=False, default="EUR")
    # Fremdwährung (ADR-010): original_amount und open_amount bleiben der Buchwert in Firmenwährung.
    foreign_currency_code: Mapped[str | None] = mapped_column(String(3))
    foreign_original_amount: Mapped[Decimal | None] = mapped_column(Numeric(14, 2))
    foreign_open_amount: Mapped[Decimal | None] = mapped_column(Numeric(14, 2))
    exchange_rate: Mapped[Decimal | None] = mapped_column(Numeric(14, 6))
    status: Mapped[str] = mapped_column(String(20), nullable=False, default="open")
    # Mahnwesen (nur Forderungen): 0 = ungemahnt, 1-3 = Mahnstufe.
    dunning_level: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    last_dunning_date: Mapped[date | None] = mapped_column(Date)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=lambda: datetime.now(timezone.utc)
    )
    settled_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    settled_by: Mapped[str | None] = mapped_column(String(120))

    account: Mapped[Account] = relationship()
    partner: Mapped[BusinessPartner | None] = relationship()
    journal_entry: Mapped[JournalEntry | None] = relationship(foreign_keys=[journal_entry_id])
    settlement_journal_entry: Mapped[JournalEntry | None] = relationship(
        foreign_keys=[settlement_journal_entry_id]
    )
    bank_transaction: Mapped[BankTransaction | None] = relationship()
    settlements: Mapped[list[OpenItemSettlement]] = relationship(
        back_populates="open_item", cascade="all, delete-orphan"
    )


class OpenItemSettlement(Base):
    """Ein Ausgleich eines offenen Postens mit Datum und Betrag.

    Grundlage der Istversteuerung: Die Umsatzsteuer entsteht anteilig mit der Zahlung. Wird die
    Ausgleichsbuchung storniert, bleibt die Zeile stehen und trägt das Stornodatum, damit bereits
    gemeldete Zeiträume unverändert bleiben und die Korrektur im Zeitraum des Stornos erscheint.
    """

    __tablename__ = "open_item_settlement"
    __table_args__ = (
        CheckConstraint("amount > 0", name="ck_open_item_settlement_amount_positive"),
        Index("ix_open_item_settlement_item", "open_item_id", "settlement_date"),
        Index("ix_open_item_settlement_entry", "journal_entry_id"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    tenant_id: Mapped[int] = mapped_column(
        ForeignKey("tenant.id", ondelete="CASCADE"), nullable=False
    )
    company_id: Mapped[int] = mapped_column(
        ForeignKey("company.id", ondelete="CASCADE"), nullable=False
    )
    open_item_id: Mapped[int] = mapped_column(
        ForeignKey("open_item.id", ondelete="CASCADE"), nullable=False
    )
    amount: Mapped[Decimal] = mapped_column(Numeric(14, 2), nullable=False)
    settlement_date: Mapped[date] = mapped_column(Date, nullable=False)
    journal_entry_id: Mapped[int | None] = mapped_column(
        ForeignKey("journal_entry.id", ondelete="SET NULL")
    )
    bank_transaction_id: Mapped[int | None] = mapped_column(
        ForeignKey("bank_transaction.id", ondelete="SET NULL")
    )
    created_by: Mapped[str] = mapped_column(String(120), nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=lambda: datetime.now(timezone.utc)
    )
    reversed_on: Mapped[date | None] = mapped_column(Date)
    reversal_journal_entry_id: Mapped[int | None] = mapped_column(
        ForeignKey("journal_entry.id", ondelete="SET NULL")
    )
    # Fremdwährung (ADR-010): ``amount`` ist der ausgebuchte Buchwert, ``paid_amount`` der gezahlte
    # Betrag in Firmenwährung, die Differenz der realisierte Kursgewinn oder -verlust.
    foreign_amount: Mapped[Decimal | None] = mapped_column(Numeric(14, 2))
    paid_amount: Mapped[Decimal | None] = mapped_column(Numeric(14, 2))
    fx_difference: Mapped[Decimal | None] = mapped_column(Numeric(14, 2))
    fx_journal_entry_id: Mapped[int | None] = mapped_column(
        ForeignKey("journal_entry.id", ondelete="SET NULL")
    )
    # Umsatzsteuer bei Istversteuerung (ADR-010): Tag, an dem das Geld einging. ``settlement_date``
    # kann nach einem Storno später liegen, der Monatskurs folgt aber dem Geldeingang.
    received_on: Mapped[date | None] = mapped_column(Date)
    # Monatskurs, zu dem die Zahlung gemeldet wurde; danach ändert ihn kein neuer Kurs mehr.
    vat_rate: Mapped[Decimal | None] = mapped_column(Numeric(14, 6))
    # Tag für die UStVA, wenn der echte Tag in einem schon gemeldeten Zeitraum läge; sonst leer.
    # ``settlement_date`` und ``reversed_on`` bleiben die echten Tage, etwa für die Bewertung.
    vat_settled_on: Mapped[date | None] = mapped_column(Date)
    vat_reversed_on: Mapped[date | None] = mapped_column(Date)
    # Buchung der Steuerdifferenz zum Rechnungskurs, je für die Zahlung und für ihr Storno.
    vat_fx_entry_id: Mapped[int | None] = mapped_column(
        ForeignKey("journal_entry.id", ondelete="SET NULL")
    )
    vat_fx_reversal_entry_id: Mapped[int | None] = mapped_column(
        ForeignKey("journal_entry.id", ondelete="SET NULL")
    )

    open_item: Mapped[OpenItem] = relationship(back_populates="settlements")

    @property
    def vat_payment_date(self) -> date:
        return self.vat_settled_on or self.settlement_date

    @property
    def vat_reversal_date(self) -> date | None:
        return self.vat_reversed_on or self.reversed_on


class ExchangeRate(Base):
    """Wechselkurs je Mandant: Einheiten der Fremdwährung je 1 Euro (Notierung der EZB)."""

    __tablename__ = "exchange_rate"
    __table_args__ = (
        UniqueConstraint(
            "tenant_id", "currency_code", "rate_date", name="uq_exchange_rate_tenant_currency_date"
        ),
        CheckConstraint("rate > 0", name="ck_exchange_rate_positive"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    tenant_id: Mapped[int] = mapped_column(
        ForeignKey("tenant.id", ondelete="CASCADE"), nullable=False
    )
    currency_code: Mapped[str] = mapped_column(String(3), nullable=False)
    rate_date: Mapped[date] = mapped_column(Date, nullable=False)
    rate: Mapped[Decimal] = mapped_column(Numeric(14, 6), nullable=False)
    # ``ecb`` oder ``manual``; ein manueller Kurs bleibt beim Abruf der EZB-Kurse erhalten.
    source: Mapped[str] = mapped_column(String(20), nullable=False)
    created_by: Mapped[str] = mapped_column(String(120), nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=lambda: datetime.now(timezone.utc)
    )


class VatExchangeRate(Base):
    """Umsatzsteuer-Umrechnungskurs je Mandant und Monat (§ 16 Abs. 6 UStG), Notierung wie die EZB.

    Eigene Tabelle, weil der Monatskurs nur für die Umsatzsteuer gilt: In ``exchange_rate`` träfe er
    am Monatsersten auf den Tageskurs, und Rechnungen und Bewertung läsen ihn als Tageskurs.
    """

    __tablename__ = "vat_exchange_rate"
    __table_args__ = (
        UniqueConstraint(
            "tenant_id",
            "currency_code",
            "rate_month",
            name="uq_vat_exchange_rate_tenant_currency_month",
        ),
        CheckConstraint("rate > 0", name="ck_vat_exchange_rate_positive"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    tenant_id: Mapped[int] = mapped_column(
        ForeignKey("tenant.id", ondelete="CASCADE"), nullable=False
    )
    currency_code: Mapped[str] = mapped_column(String(3), nullable=False)
    # Immer der Monatserste.
    rate_month: Mapped[date] = mapped_column(Date, nullable=False)
    rate: Mapped[Decimal] = mapped_column(Numeric(14, 6), nullable=False)
    # ``bmf`` oder ``manual``; ein manueller Kurs bleibt beim Abruf der BMF-Kurse erhalten.
    source: Mapped[str] = mapped_column(String(20), nullable=False)
    created_by: Mapped[str] = mapped_column(String(120), nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=lambda: datetime.now(timezone.utc)
    )


class FixedAsset(Base):
    """Anlagegut der Anlagenbuchhaltung (Sachanlage) inkl. AfA-Parametern."""

    __tablename__ = "fixed_asset"
    __table_args__ = (
        UniqueConstraint("company_id", "asset_number", name="uq_fixed_asset_company_number"),
        CheckConstraint("acquisition_cost > 0", name="ck_fixed_asset_cost_positive"),
        CheckConstraint("residual_value >= 0", name="ck_fixed_asset_residual_non_negative"),
        CheckConstraint(
            "method IN ('linear', 'degressive', 'leistung', 'gwg', 'sammelposten', "
            "'manuell', 'digital')",
            name="ck_fixed_asset_method_known",
        ),
        CheckConstraint(
            "status IN ('active', 'disposed', 'fully_depreciated', 'cancelled')",
            name="ck_fixed_asset_status_known",
        ),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    tenant_id: Mapped[int] = mapped_column(
        ForeignKey("tenant.id", ondelete="CASCADE"), nullable=False
    )
    company_id: Mapped[int] = mapped_column(
        ForeignKey("company.id", ondelete="CASCADE"), nullable=False
    )
    asset_number: Mapped[str] = mapped_column(String(30), nullable=False)
    name: Mapped[str] = mapped_column(String(255), nullable=False)
    acquisition_date: Mapped[date] = mapped_column(Date, nullable=False)
    # Datum der Inbetriebnahme = Beginn der AfA (§ 7 Abs. 1 Satz 4 EStG).
    in_service_date: Mapped[date] = mapped_column(Date, nullable=False)
    acquisition_cost: Mapped[Decimal] = mapped_column(Numeric(14, 2), nullable=False)
    method: Mapped[str] = mapped_column(String(20), nullable=False)
    useful_life_months: Mapped[int | None] = mapped_column(Integer)
    # 4 Nachkommastellen: praxisübliche Sätze wie 23,0769 % (3/13 × 100) dürfen
    # nicht auf 2 Stellen gerundet werden, sonst weicht der AfA-Plan ab.
    degressive_rate: Mapped[Decimal | None] = mapped_column(Numeric(7, 4))
    total_units: Mapped[Decimal | None] = mapped_column(Numeric(14, 2))
    residual_value: Mapped[Decimal] = mapped_column(
        Numeric(14, 2), nullable=False, default=Decimal("0.00")
    )
    keep_memo_value: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    # Bilanzkonto (Sachanlage) und Aufwandskonto (Abschreibungen).
    asset_account_id: Mapped[int] = mapped_column(
        ForeignKey("account.id", ondelete="RESTRICT"), nullable=False
    )
    depreciation_account_id: Mapped[int] = mapped_column(
        ForeignKey("account.id", ondelete="RESTRICT"), nullable=False
    )
    cost_center_id: Mapped[int | None] = mapped_column(
        ForeignKey("controlling_unit.id", ondelete="RESTRICT")
    )
    profit_center_id: Mapped[int | None] = mapped_column(
        ForeignKey("controlling_unit.id", ondelete="RESTRICT")
    )
    status: Mapped[str] = mapped_column(String(20), nullable=False, default="active")
    disposal_date: Mapped[date | None] = mapped_column(Date)
    disposal_proceeds: Mapped[Decimal | None] = mapped_column(Numeric(14, 2))
    notes: Mapped[str | None] = mapped_column(String(255))
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=lambda: datetime.now(timezone.utc)
    )

    company: Mapped[Company] = relationship()
    asset_account: Mapped[Account] = relationship(foreign_keys=[asset_account_id])
    depreciation_account: Mapped[Account] = relationship(foreign_keys=[depreciation_account_id])
    cost_center: Mapped[ControllingUnit | None] = relationship(
        foreign_keys=[cost_center_id]
    )
    profit_center: Mapped[ControllingUnit | None] = relationship(
        foreign_keys=[profit_center_id]
    )
    depreciation_reversals: Mapped[list[DepreciationReversal]] = relationship(
        cascade="all, delete-orphan", order_by="DepreciationReversal.id"
    )
    depreciation_entries: Mapped[list[DepreciationEntry]] = relationship(
        back_populates="fixed_asset", cascade="all, delete-orphan"
    )


class DepreciationEntry(Base):
    """Verbuchte Abschreibungszeile eines Anlageguts für ein Wirtschaftsjahr."""

    __tablename__ = "depreciation_entry"
    __table_args__ = (
        UniqueConstraint(
            "fixed_asset_id", "fiscal_year", "kind", name="uq_depreciation_asset_year_kind"
        ),
        CheckConstraint("amount > 0", name="ck_depreciation_amount_positive"),
        CheckConstraint(
            "kind IN ('planmaessig', 'ausserplanmaessig', 'abgang')",
            name="ck_depreciation_kind_known",
        ),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    tenant_id: Mapped[int] = mapped_column(
        ForeignKey("tenant.id", ondelete="CASCADE"), nullable=False
    )
    company_id: Mapped[int] = mapped_column(
        ForeignKey("company.id", ondelete="CASCADE"), nullable=False
    )
    fixed_asset_id: Mapped[int] = mapped_column(
        ForeignKey("fixed_asset.id", ondelete="CASCADE"), nullable=False
    )
    journal_entry_id: Mapped[int | None] = mapped_column(
        ForeignKey("journal_entry.id", ondelete="SET NULL")
    )
    fiscal_year: Mapped[int] = mapped_column(Integer, nullable=False)
    depreciation_date: Mapped[date] = mapped_column(Date, nullable=False)
    # planmaessig (laut Plan), ausserplanmaessig (AfaA/§ 253 Abs. 3 HGB), abgang (Restbuchwert).
    kind: Mapped[str] = mapped_column(String(20), nullable=False, default="planmaessig")
    amount: Mapped[Decimal] = mapped_column(Numeric(14, 2), nullable=False)
    book_value_before: Mapped[Decimal] = mapped_column(Numeric(14, 2), nullable=False)
    book_value_after: Mapped[Decimal] = mapped_column(Numeric(14, 2), nullable=False)
    note: Mapped[str | None] = mapped_column(String(255))
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=lambda: datetime.now(timezone.utc)
    )

    fixed_asset: Mapped[FixedAsset] = relationship(back_populates="depreciation_entries")
    journal_entry: Mapped[JournalEntry | None] = relationship()


class DepreciationReversal(Base):
    """Zurückgenommene Abschreibungs- oder Abgangsbuchung eines Anlageguts.

    Der Storno löscht die Zeile in ``depreciation_entry``, damit das Jahr neu gebucht werden kann.
    Im Hauptbuch bleiben beide Buchungen stehen, jede in ihrem Jahr. Diese Zeile hält das fest;
    das Steuerbuch braucht es, wenn der Storno in einem späteren Jahr wirkt (ADR-016).
    """

    __tablename__ = "depreciation_reversal"
    __table_args__ = (
        CheckConstraint("amount >= 0", name="ck_depreciation_reversal_amount"),
        CheckConstraint(
            "kind IN ('planmaessig', 'ausserplanmaessig', 'abgang')",
            name="ck_depreciation_reversal_kind",
        ),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    tenant_id: Mapped[int] = mapped_column(
        ForeignKey("tenant.id", ondelete="CASCADE"), nullable=False
    )
    company_id: Mapped[int] = mapped_column(
        ForeignKey("company.id", ondelete="CASCADE"), nullable=False, index=True
    )
    fixed_asset_id: Mapped[int] = mapped_column(
        ForeignKey("fixed_asset.id", ondelete="CASCADE"), nullable=False, index=True
    )
    # Ohne Buchungen, wenn ein voll abgeschriebenes Gut abgegangen war (Betrag 0).
    journal_entry_id: Mapped[int | None] = mapped_column(
        ForeignKey("journal_entry.id", ondelete="SET NULL")
    )
    reversal_journal_entry_id: Mapped[int | None] = mapped_column(
        ForeignKey("journal_entry.id", ondelete="SET NULL")
    )
    kind: Mapped[str] = mapped_column(String(20), nullable=False)
    amount: Mapped[Decimal] = mapped_column(Numeric(14, 2), nullable=False)
    booked_on: Mapped[date] = mapped_column(Date, nullable=False)
    reversed_on: Mapped[date] = mapped_column(Date, nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=lambda: datetime.now(timezone.utc)
    )
    created_by: Mapped[str] = mapped_column(String(120), nullable=False)


class VatReturn(Base):
    """Festgehaltene Umsatzsteuer-Voranmeldung (Kennziffern-Snapshot je Zeitraum)."""

    __tablename__ = "vat_return"
    __table_args__ = (
        UniqueConstraint("company_id", "period_label", name="uq_vat_return_company_period"),
        CheckConstraint("date_from <= date_to", name="ck_vat_return_date_range"),
        CheckConstraint(
            "status IN ('erstellt', 'uebermittelt')", name="ck_vat_return_status_known"
        ),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    tenant_id: Mapped[int] = mapped_column(
        ForeignKey("tenant.id", ondelete="CASCADE"), nullable=False
    )
    company_id: Mapped[int] = mapped_column(
        ForeignKey("company.id", ondelete="CASCADE"), nullable=False
    )
    # Voranmeldungszeitraum, z. B. "2026-05" (Monat) oder "2026-Q2" (Quartal).
    period_label: Mapped[str] = mapped_column(String(10), nullable=False)
    date_from: Mapped[date] = mapped_column(Date, nullable=False)
    date_to: Mapped[date] = mapped_column(Date, nullable=False)
    # Kennziffern-Snapshot: Liste von {kennziffer, label, amount} zum Zeitpunkt des Festhaltens.
    kennzahlen: Mapped[list[Any]] = mapped_column(JSON, nullable=False)
    status: Mapped[str] = mapped_column(String(20), nullable=False, default="erstellt")
    # Buchung der Steuerdifferenz zum Rechnungskurs, die beim Festhalten entstand (ADR-010).
    fx_journal_entry_id: Mapped[int | None] = mapped_column(
        ForeignKey("journal_entry.id", ondelete="SET NULL")
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=lambda: datetime.now(timezone.utc)
    )
    created_by: Mapped[str] = mapped_column(String(120), nullable=False)

    company: Mapped[Company] = relationship()
    elster_submissions: Mapped[list[ElsterSubmission]] = relationship(
        back_populates="vat_return", cascade="all, delete-orphan"
    )


class ZmReturn(Base):
    """Festgehaltene Zusammenfassende Meldung (Zeilen-Snapshot je Zeitraum).

    Ein Snapshot ändert sich nie. Solange der Zeitraum nicht abgegeben ist, kann eine neue
    Fassung (``version``) ihn ersetzen, etwa nach einer korrigierten USt-IdNr.
    """

    __tablename__ = "zm_return"
    __table_args__ = (
        UniqueConstraint(
            "company_id", "period_label", "version", name="uq_zm_return_company_period_version"
        ),
        CheckConstraint("date_from <= date_to", name="ck_zm_return_date_range"),
        CheckConstraint("version >= 1", name="ck_zm_return_version_positive"),
        CheckConstraint(
            "status IN ('erstellt', 'uebermittelt')", name="ck_zm_return_status_known"
        ),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    tenant_id: Mapped[int] = mapped_column(
        ForeignKey("tenant.id", ondelete="CASCADE"), nullable=False
    )
    company_id: Mapped[int] = mapped_column(
        ForeignKey("company.id", ondelete="CASCADE"), nullable=False
    )
    # Meldezeitraum: "2026-05" (Monat), "2026-Q2" (Quartal) oder "2026" (Jahr).
    period_label: Mapped[str] = mapped_column(String(10), nullable=False)
    version: Mapped[int] = mapped_column(Integer, nullable=False, default=1)
    date_from: Mapped[date] = mapped_column(Date, nullable=False)
    date_to: Mapped[date] = mapped_column(Date, nullable=False)
    # Zeilen wie in ``app.services.zm``: USt-IdNr., Art (L/S/D), Betrag, volle Euro, Kunde.
    rows: Mapped[list[Any]] = mapped_column(JSON, nullable=False)
    status: Mapped[str] = mapped_column(String(20), nullable=False, default="erstellt")
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=lambda: datetime.now(timezone.utc)
    )
    created_by: Mapped[str] = mapped_column(String(120), nullable=False)

    company: Mapped[Company] = relationship()
    elster_submissions: Mapped[list[ElsterSubmission]] = relationship(
        back_populates="zm_return", cascade="all, delete-orphan"
    )


class CompanyElsterCertificate(Base):
    """ELSTER-Zertifikat (Soft-PSE, .pfx) einer Gesellschaft mit PIN (ADR-011).

    Datei und PIN liegen nur Fernet-verschlüsselt vor (Schlüssel aus ``SECRET_KEY``) und werden
    nie ausgegeben; lesbar sind nur Anzeigename, Inhaber, Gültigkeit und Fingerabdruck. Je
    Gesellschaft höchstens ein Zertifikat; ohne eines gilt das Instanz-Zertifikat aus der
    Umgebung (``ELSTER_CERTIFICATE_PATH``/``ELSTER_CERTIFICATE_PIN``).
    """

    __tablename__ = "company_elster_certificate"
    __table_args__ = (
        UniqueConstraint("company_id", name="uq_company_elster_certificate_company"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    tenant_id: Mapped[int] = mapped_column(
        ForeignKey("tenant.id", ondelete="CASCADE"), nullable=False
    )
    company_id: Mapped[int] = mapped_column(
        ForeignKey("company.id", ondelete="CASCADE"), nullable=False
    )
    certificate_encrypted: Mapped[str] = mapped_column(Text, nullable=False)
    pin_encrypted: Mapped[str] = mapped_column(Text, nullable=False)
    alias: Mapped[str | None] = mapped_column(String(120))
    file_name: Mapped[str | None] = mapped_column(String(255))
    subject: Mapped[str] = mapped_column(String(255), nullable=False)
    issuer: Mapped[str | None] = mapped_column(String(255))
    valid_from: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    valid_until: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    fingerprint_sha256: Mapped[str] = mapped_column(String(64), nullable=False)
    uploaded_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=lambda: datetime.now(timezone.utc)
    )
    uploaded_by: Mapped[str] = mapped_column(String(120), nullable=False)


class ElsterNoticeAcknowledgement(Base):
    """Bestätigung der ELSTER-Hinweise (Datenschutz, Protokolldateien) durch einen Benutzer.

    Pflicht aus dem ERiC-Lizenzvertrag (ADR-011): Ohne Bestätigung der aktuellen Fassung wird ERiC
    für den Benutzer nicht aufgerufen. ``notice_sha256`` belegt, welcher Wortlaut angezeigt wurde.
    """

    __tablename__ = "elster_notice_acknowledgement"
    __table_args__ = (
        UniqueConstraint(
            "user_id", "notice_version", name="uq_elster_notice_acknowledgement_user_version"
        ),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    user_id: Mapped[int] = mapped_column(
        ForeignKey("user.id", ondelete="CASCADE"), nullable=False
    )
    notice_version: Mapped[str] = mapped_column(String(20), nullable=False)
    notice_sha256: Mapped[str] = mapped_column(String(64), nullable=False)
    acknowledged_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=lambda: datetime.now(timezone.utc)
    )


class ElsterPostboxItem(Base):
    """Dokument aus dem ELSTER-Postfach einer Gesellschaft (ADR-011).

    ``stored``: als Beleg abgelegt; ELSTER erwartet die Bestätigung binnen 24 Stunden, offen ist
    sie, solange ``confirmed_at`` leer ist. ``review``: Steuernummer fehlt oder ist nicht
    vergleichbar, ein Mensch entscheidet über die Übernahme. ``message``: Nachricht ohne Datei.
    """

    __tablename__ = "elster_postbox_item"
    __table_args__ = (
        UniqueConstraint(
            "company_id", "external_id", name="uq_elster_postbox_item_company_external"
        ),
        CheckConstraint(
            "status IN ('stored', 'review', 'message')",
            name="ck_elster_postbox_item_status_known",
        ),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    tenant_id: Mapped[int] = mapped_column(
        ForeignKey("tenant.id", ondelete="CASCADE"), nullable=False
    )
    company_id: Mapped[int] = mapped_column(
        ForeignKey("company.id", ondelete="CASCADE"), nullable=False
    )
    external_id: Mapped[str] = mapped_column(String(64), nullable=False)
    environment: Mapped[str] = mapped_column(String(20), nullable=False)
    document_type: Mapped[str] = mapped_column(String(60), nullable=False)
    title: Mapped[str] = mapped_column(String(200), nullable=False)
    tax_number: Mapped[str | None] = mapped_column(String(20))
    document_date: Mapped[date | None] = mapped_column(Date)
    available_until: Mapped[date | None] = mapped_column(Date)
    message: Mapped[str | None] = mapped_column(Text)
    status: Mapped[str] = mapped_column(String(20), nullable=False)
    document_ids: Mapped[list[int]] = mapped_column(JSON, nullable=False, default=list)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=lambda: datetime.now(timezone.utc)
    )
    fetched_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    fetched_by: Mapped[str | None] = mapped_column(String(120))
    confirmed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    confirm_error: Mapped[str | None] = mapped_column(String(300))
    # Leer: noch von niemandem als gelesen markiert (Hinweis im Dashboard).
    seen_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    seen_by: Mapped[str | None] = mapped_column(String(120))


class ElsterPostboxAutoFetch(Base):
    """Schalter für den täglichen automatischen Abruf des ELSTER-Postfachs (ADR-011).

    Höchstens eine Zeile je Gesellschaft. ``user_id`` ist, wer den Abruf eingeschaltet hat: Der
    Lauf ohne Benutzer stützt sich auf dessen Bestätigung der ELSTER-Hinweise. Die Läufe selbst
    stehen in ``elster_postbox_run``.
    """

    __tablename__ = "elster_postbox_auto_fetch"
    __table_args__ = (
        UniqueConstraint("company_id", name="uq_elster_postbox_auto_fetch_company"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    tenant_id: Mapped[int] = mapped_column(
        ForeignKey("tenant.id", ondelete="CASCADE"), nullable=False
    )
    company_id: Mapped[int] = mapped_column(
        ForeignKey("company.id", ondelete="CASCADE"), nullable=False
    )
    user_id: Mapped[int | None] = mapped_column(ForeignKey("user.id", ondelete="SET NULL"))
    is_active: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)
    changed_by: Mapped[str] = mapped_column(String(120), nullable=False)
    changed_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=lambda: datetime.now(timezone.utc)
    )

    user: Mapped[User | None] = relationship()


class ElsterPostboxRun(Base):
    """Ein automatischer Abruf des ELSTER-Postfachs mit seinem Ergebnis (ADR-011).

    ``error``: Der Lauf ist gescheitert oder unvollständig (Dokument nicht abgelegt, Empfang
    nicht bestätigt); ``message`` nennt den Grund. Ältere Läufe werden gelöscht.
    """

    __tablename__ = "elster_postbox_run"
    __table_args__ = (
        CheckConstraint("status IN ('ok', 'error')", name="ck_elster_postbox_run_status_known"),
        Index("ix_elster_postbox_run_company", "company_id", "started_at"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    tenant_id: Mapped[int] = mapped_column(
        ForeignKey("tenant.id", ondelete="CASCADE"), nullable=False
    )
    company_id: Mapped[int] = mapped_column(
        ForeignKey("company.id", ondelete="CASCADE"), nullable=False
    )
    started_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    finished_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    status: Mapped[str] = mapped_column(String(20), nullable=False)
    message: Mapped[str] = mapped_column(Text, nullable=False)
    # Neu abgelegte Belege bzw. neu vorgemerkte Einträge (Zuordnung offen, Nachricht ohne Datei).
    stored: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    noted: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    unconfirmed: Mapped[int] = mapped_column(Integer, nullable=False, default=0)


class DocumentMailbox(Base):
    """IMAP-Ordner, aus dem eine Gesellschaft Belege übernimmt (ADR-018).

    Höchstens einer je Gesellschaft. Das Passwort steht nur verschlüsselt hier und wird nie
    ausgegeben. ``paused_reason``: Der Mailserver hat die Anmeldung abgelehnt; der automatische
    Abruf ruht, bis der Zugang geprüft ist, damit Fehlversuche das Konto nicht sperren.
    """

    __tablename__ = "document_mailbox"
    __table_args__ = (
        UniqueConstraint("company_id", name="uq_document_mailbox_company"),
        CheckConstraint("security IN ('ssl', 'starttls')", name="ck_document_mailbox_security"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    tenant_id: Mapped[int] = mapped_column(
        ForeignKey("tenant.id", ondelete="CASCADE"), nullable=False
    )
    company_id: Mapped[int] = mapped_column(
        ForeignKey("company.id", ondelete="CASCADE"), nullable=False
    )
    host: Mapped[str] = mapped_column(String(255), nullable=False)
    port: Mapped[int] = mapped_column(Integer, nullable=False)
    security: Mapped[str] = mapped_column(String(10), nullable=False)
    username: Mapped[str] = mapped_column(String(255), nullable=False)
    password_encrypted: Mapped[str] = mapped_column(Text, nullable=False)
    folder: Mapped[str] = mapped_column(String(255), nullable=False)
    # Nur Mails, die ab diesem Tag beim Mailserver eingingen; leer = alle.
    fetch_since: Mapped[date | None] = mapped_column(Date)
    auto_fetch: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    paused_reason: Mapped[str | None] = mapped_column(String(30))
    last_run_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    last_status: Mapped[str | None] = mapped_column(String(20))
    last_message: Mapped[str | None] = mapped_column(Text)
    changed_by: Mapped[str] = mapped_column(String(120), nullable=False)
    changed_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=lambda: datetime.now(timezone.utc)
    )


class DocumentMailboxMessage(Base):
    """Verarbeitete E-Mail aus dem Belegpostfach mit ihrer Herkunft (ADR-018).

    Im Postfach ändert der Abruf nichts; was verarbeitet ist, steht nur hier. ``source_key``
    steht für Server, Benutzer und Ordner: Nur darin ist eine UID eindeutig. ``message_key``
    erkennt dieselbe Mail unter neuer UID wieder, etwa nach dem Verschieben. Absender und Betreff
    sind Angaben Fremder. Die Einträge bleiben, wenn der Zugang entfernt wird.
    """

    __tablename__ = "document_mailbox_message"
    __table_args__ = (
        UniqueConstraint(
            "company_id",
            "source_key",
            "uid_validity",
            "uid",
            name="uq_document_mailbox_message_uid",
        ),
        CheckConstraint(
            "status IN ('stored', 'duplicate', 'rejected', 'empty')",
            name="ck_document_mailbox_message_status",
        ),
        Index("ix_document_mailbox_message_key", "company_id", "message_key"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    tenant_id: Mapped[int] = mapped_column(
        ForeignKey("tenant.id", ondelete="CASCADE"), nullable=False
    )
    company_id: Mapped[int] = mapped_column(
        ForeignKey("company.id", ondelete="CASCADE"), nullable=False
    )
    source_key: Mapped[str] = mapped_column(String(64), nullable=False)
    folder: Mapped[str] = mapped_column(String(255), nullable=False)
    # UIDs sind vorzeichenlose 32-Bit-Zahlen (RFC 9051).
    uid_validity: Mapped[int] = mapped_column(BigInteger, nullable=False)
    uid: Mapped[int] = mapped_column(BigInteger, nullable=False)
    message_key: Mapped[str] = mapped_column(String(64), nullable=False)
    message_id: Mapped[str | None] = mapped_column(String(500))
    sender: Mapped[str | None] = mapped_column(String(320))
    subject: Mapped[str | None] = mapped_column(String(500))
    sent_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    received_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    size_bytes: Mapped[int] = mapped_column(BigInteger, nullable=False, default=0)
    status: Mapped[str] = mapped_column(String(20), nullable=False)
    reason: Mapped[str | None] = mapped_column(String(300))
    fetched_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=lambda: datetime.now(timezone.utc)
    )
    fetched_by: Mapped[str] = mapped_column(String(120), nullable=False)

    attachments: Mapped[list[DocumentMailboxAttachment]] = relationship(
        back_populates="message",
        cascade="all, delete-orphan",
        order_by="DocumentMailboxAttachment.id",
    )


class DocumentMailboxAttachment(Base):
    """Anhang einer verarbeiteten E-Mail: neuer Beleg, schon vorhanden oder abgewiesen."""

    __tablename__ = "document_mailbox_attachment"
    __table_args__ = (
        CheckConstraint(
            "status IN ('stored', 'duplicate', 'rejected')",
            name="ck_document_mailbox_attachment_status",
        ),
        Index("ix_document_mailbox_attachment_message", "message_id"),
        Index("ix_document_mailbox_attachment_document", "document_id"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    message_id: Mapped[int] = mapped_column(
        ForeignKey("document_mailbox_message.id", ondelete="CASCADE"), nullable=False
    )
    document_id: Mapped[int | None] = mapped_column(
        ForeignKey("document.id", ondelete="SET NULL")
    )
    file_name: Mapped[str] = mapped_column(String(255), nullable=False)
    file_sha256: Mapped[str | None] = mapped_column(String(64))
    size_bytes: Mapped[int] = mapped_column(BigInteger, nullable=False, default=0)
    status: Mapped[str] = mapped_column(String(20), nullable=False)
    reason: Mapped[str | None] = mapped_column(String(300))

    message: Mapped[DocumentMailboxMessage] = relationship(back_populates="attachments")


class ElsterTaxAccountQuery(Base):
    """Abruf des Steuerkontos beim Finanzamt mit der ausgewerteten Antwort (ADR-011).

    Ein Abruf ändert sich nie. ``rejected``: ELSTER hat keine Daten geliefert, der Grund steht in
    ``error_code`` und ``error``. ``environment`` trennt Test- von Echtdaten.
    """

    __tablename__ = "elster_tax_account_query"
    __table_args__ = (
        CheckConstraint(
            "status IN ('answered', 'rejected')", name="ck_elster_tax_account_query_status_known"
        ),
        Index("ix_elster_tax_account_query_company", "company_id", "environment"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    tenant_id: Mapped[int] = mapped_column(
        ForeignKey("tenant.id", ondelete="CASCADE"), nullable=False
    )
    company_id: Mapped[int] = mapped_column(
        ForeignKey("company.id", ondelete="CASCADE"), nullable=False
    )
    environment: Mapped[str] = mapped_column(String(20), nullable=False)
    tax_number: Mapped[str] = mapped_column(String(20), nullable=False)
    # Beginn der abgefragten Zahlungen und Sollstellungen.
    date_from: Mapped[date] = mapped_column(Date, nullable=False)
    status: Mapped[str] = mapped_column(String(20), nullable=False)
    error_code: Mapped[str | None] = mapped_column(String(20))
    error: Mapped[str | None] = mapped_column(String(300))
    # Antwort je Teilabfrage wie ``TaxAccountAnswer.as_dict``; Beträge als Text mit Punkt.
    answers: Mapped[list[Any]] = mapped_column(JSON, nullable=False, default=list)
    transfer_ticket: Mapped[str | None] = mapped_column(String(64))
    queried_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    queried_by: Mapped[str] = mapped_column(String(120), nullable=False)


class ElsterSubmission(Base):
    """Protokollierte ELSTER-Übermittlung bzw. Testübermittlung."""

    __tablename__ = "elster_submission"
    __table_args__ = (
        CheckConstraint(
            "procedure IN ('ustva', 'ust_jahreserklaerung', 'zm', 'lsta', 'gewst', 'kst', "
            "'ebilanz', 'sonstige_nachricht', 'belegnachreichung', 'fristverlaengerung', "
            "'anpassung_vz', 'stundung', 'einspruch', 'einspruch_ruecknahme')",
            name="ck_elster_submission_procedure_known",
        ),
        # Genau eine Meldung je Übermittlung.
        CheckConstraint(
            "(CASE WHEN vat_return_id IS NULL THEN 0 ELSE 1 END)"
            " + (CASE WHEN zm_return_id IS NULL THEN 0 ELSE 1 END)"
            " + (CASE WHEN wage_tax_return_id IS NULL THEN 0 ELSE 1 END)"
            " + (CASE WHEN income_tax_return_id IS NULL THEN 0 ELSE 1 END)"
            " + (CASE WHEN e_balance_sheet_id IS NULL THEN 0 ELSE 1 END)"
            " + (CASE WHEN tax_office_message_id IS NULL THEN 0 ELSE 1 END) = 1",
            name="ck_elster_submission_one_declaration",
        ),
        CheckConstraint(
            "environment IN ('test', 'production')",
            name="ck_elster_submission_environment_known",
        ),
        CheckConstraint(
            "status IN ('created', 'transmitted', 'failed')",
            name="ck_elster_submission_status_known",
        ),
        CheckConstraint(
            "transport IN ('mock', 'eric')", name="ck_elster_submission_transport_known"
        ),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    tenant_id: Mapped[int] = mapped_column(
        ForeignKey("tenant.id", ondelete="CASCADE"), nullable=False
    )
    company_id: Mapped[int] = mapped_column(
        ForeignKey("company.id", ondelete="CASCADE"), nullable=False
    )
    vat_return_id: Mapped[int | None] = mapped_column(
        ForeignKey("vat_return.id", ondelete="CASCADE")
    )
    zm_return_id: Mapped[int | None] = mapped_column(
        ForeignKey("zm_return.id", ondelete="CASCADE"), index=True
    )
    wage_tax_return_id: Mapped[int | None] = mapped_column(
        ForeignKey("wage_tax_return.id", ondelete="CASCADE"), index=True
    )
    income_tax_return_id: Mapped[int | None] = mapped_column(
        ForeignKey("income_tax_return.id", ondelete="CASCADE"), index=True
    )
    e_balance_sheet_id: Mapped[int | None] = mapped_column(
        ForeignKey("e_balance_sheet.id", ondelete="CASCADE"), index=True
    )
    tax_office_message_id: Mapped[int | None] = mapped_column(
        ForeignKey("tax_office_message.id", ondelete="CASCADE"), index=True
    )
    procedure: Mapped[str] = mapped_column(String(20), nullable=False, default="ustva")
    environment: Mapped[str] = mapped_column(String(20), nullable=False, default="test")
    status: Mapped[str] = mapped_column(String(20), nullable=False, default="created")
    transport: Mapped[str] = mapped_column(String(20), nullable=False, default="mock")
    certificate_alias: Mapped[str | None] = mapped_column(String(120))
    payload_hash: Mapped[str] = mapped_column(String(64), nullable=False)
    payload_xml: Mapped[str] = mapped_column(Text, nullable=False)
    # Zusatzangaben zur USt-Jahreserklärung (Vorauszahlungssoll …), damit ein erneuter Versuch
    # dieselben Werte meldet.
    annual_inputs: Mapped[dict[str, Any] | None] = mapped_column(JSON)
    response_protocol: Mapped[str | None] = mapped_column(Text)
    transfer_ticket: Mapped[str | None] = mapped_column(String(120))
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=lambda: datetime.now(timezone.utc)
    )
    submitted_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    created_by: Mapped[str] = mapped_column(String(120), nullable=False)

    company: Mapped[Company] = relationship()
    vat_return: Mapped[VatReturn | None] = relationship(back_populates="elster_submissions")
    zm_return: Mapped[ZmReturn | None] = relationship(back_populates="elster_submissions")
    wage_tax_return: Mapped[WageTaxReturn | None] = relationship(
        back_populates="elster_submissions"
    )
    income_tax_return: Mapped[IncomeTaxReturn | None] = relationship(
        back_populates="elster_submissions"
    )
    e_balance_sheet: Mapped[EBalanceSheet | None] = relationship(
        back_populates="elster_submissions"
    )
    tax_office_message: Mapped[TaxOfficeMessage | None] = relationship(
        back_populates="elster_submissions"
    )

    @property
    def period_label(self) -> str:
        return (
            self.vat_return
            or self.zm_return
            or self.wage_tax_return
            or self.income_tax_return
            or self.e_balance_sheet
            or self.tax_office_message
        ).period_label


class TaxOfficeMessage(Base):
    """Nachricht ans Finanzamt über ELSTER: Entwurf, nach dem Versand unveränderlich (ADR-011).

    ``kind`` ist zugleich das Verfahren an ``ElsterSubmission``; ``content`` hängt von der Art ab
    (``app.services.tax_office_messages``).
    """

    __tablename__ = "tax_office_message"
    __table_args__ = (
        CheckConstraint(
            "kind IN ('sonstige_nachricht', 'belegnachreichung', 'fristverlaengerung', "
            "'anpassung_vz', 'stundung', 'einspruch', 'einspruch_ruecknahme')",
            name="ck_tax_office_message_kind_known",
        ),
        CheckConstraint(
            "status IN ('entwurf', 'uebermittelt')", name="ck_tax_office_message_status_known"
        ),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    tenant_id: Mapped[int] = mapped_column(
        ForeignKey("tenant.id", ondelete="CASCADE"), nullable=False
    )
    company_id: Mapped[int] = mapped_column(
        ForeignKey("company.id", ondelete="CASCADE"), nullable=False, index=True
    )
    kind: Mapped[str] = mapped_column(String(20), nullable=False)
    content: Mapped[dict[str, Any]] = mapped_column(JSON, nullable=False)
    status: Mapped[str] = mapped_column(String(20), nullable=False, default="entwurf")
    # Bescheid, um den es geht; er wird nicht mitgesendet.
    notice_document_id: Mapped[int | None] = mapped_column(
        ForeignKey("document.id", ondelete="SET NULL")
    )
    # Rücknahme: der hier abgegebene Einspruch.
    objection_id: Mapped[int | None] = mapped_column(
        ForeignKey("tax_office_message.id", ondelete="SET NULL")
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=lambda: datetime.now(timezone.utc)
    )
    created_by: Mapped[str] = mapped_column(String(120), nullable=False)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=lambda: datetime.now(timezone.utc)
    )
    updated_by: Mapped[str] = mapped_column(String(120), nullable=False)

    company: Mapped[Company] = relationship()
    notice_document: Mapped[Document | None] = relationship()
    objection: Mapped[TaxOfficeMessage | None] = relationship(remote_side="TaxOfficeMessage.id")
    attachments: Mapped[list[TaxOfficeMessageAttachment]] = relationship(
        back_populates="message",
        cascade="all, delete-orphan",
        order_by="TaxOfficeMessageAttachment.position",
    )
    elster_submissions: Mapped[list[ElsterSubmission]] = relationship(
        back_populates="tax_office_message",
        cascade="all, delete-orphan",
        order_by="ElsterSubmission.id",
    )

    @property
    def period_label(self) -> str:
        return f"Nr. {self.id}"


class TaxOfficeMessageAttachment(Base):
    """Beleg, der mit einer Nachricht ans Finanzamt geht, mit dem Stand beim Anhängen."""

    __tablename__ = "tax_office_message_attachment"
    __table_args__ = (
        UniqueConstraint("message_id", "document_id", name="uq_tax_office_message_attachment"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    message_id: Mapped[int] = mapped_column(
        ForeignKey("tax_office_message.id", ondelete="CASCADE"), nullable=False, index=True
    )
    document_id: Mapped[int] = mapped_column(ForeignKey("document.id"), nullable=False)
    position: Mapped[int] = mapped_column(Integer, nullable=False)
    # Bezeichnung, unter der das Finanzamt die Datei sieht.
    name: Mapped[str] = mapped_column(String(50), nullable=False)
    file_sha256: Mapped[str] = mapped_column(String(64), nullable=False)
    file_size_bytes: Mapped[int] = mapped_column(Integer, nullable=False)

    message: Mapped[TaxOfficeMessage] = relationship(back_populates="attachments")
    document: Mapped[Document] = relationship()


class EBalanceSheet(Base):
    """Festgehaltene Fassung einer E-Bilanz (§ 5b EStG) mit allen gemeldeten Werten."""

    __tablename__ = "e_balance_sheet"
    __table_args__ = (
        UniqueConstraint("fiscal_year_id", "version", name="uq_e_balance_sheet_version"),
        CheckConstraint(
            "status IN ('erstellt', 'uebermittelt')", name="ck_e_balance_sheet_status_known"
        ),
        CheckConstraint("version >= 1", name="ck_e_balance_sheet_version_positive"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    tenant_id: Mapped[int] = mapped_column(
        ForeignKey("tenant.id", ondelete="CASCADE"), nullable=False
    )
    company_id: Mapped[int] = mapped_column(
        ForeignKey("company.id", ondelete="CASCADE"), nullable=False, index=True
    )
    fiscal_year_id: Mapped[int] = mapped_column(
        ForeignKey("fiscal_year.id", ondelete="RESTRICT"), nullable=False
    )
    period_label: Mapped[str] = mapped_column(String(20), nullable=False)
    date_from: Mapped[date] = mapped_column(Date, nullable=False)
    date_to: Mapped[date] = mapped_column(Date, nullable=False)
    # Bis zur Abgabe ersetzt eine neue Fassung die alte.
    version: Mapped[int] = mapped_column(Integer, nullable=False, default=1)
    calculation: Mapped[dict[str, Any]] = mapped_column(JSON, nullable=False)
    status: Mapped[str] = mapped_column(String(20), nullable=False, default="erstellt")
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=lambda: datetime.now(timezone.utc)
    )
    created_by: Mapped[str] = mapped_column(String(120), nullable=False)

    company: Mapped[Company] = relationship()
    fiscal_year: Mapped[FiscalYear] = relationship()
    elster_submissions: Mapped[list[ElsterSubmission]] = relationship(
        back_populates="e_balance_sheet", cascade="all, delete-orphan"
    )


class TaxLedgerYear(Base):
    """Ab diesem Wirtschaftsjahr führt die Gesellschaft ein Steuerbuch oder keines mehr (ADR-016).

    Die Angabe gilt für alle Folgejahre bis zur nächsten Zeile der Gesellschaft.
    """

    __tablename__ = "tax_ledger_year"
    __table_args__ = (
        UniqueConstraint("fiscal_year_id", name="uq_tax_ledger_year_fiscal_year"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    tenant_id: Mapped[int] = mapped_column(
        ForeignKey("tenant.id", ondelete="CASCADE"), nullable=False
    )
    company_id: Mapped[int] = mapped_column(
        ForeignKey("company.id", ondelete="CASCADE"), nullable=False, index=True
    )
    fiscal_year_id: Mapped[int] = mapped_column(
        ForeignKey("fiscal_year.id", ondelete="RESTRICT"), nullable=False
    )
    is_enabled: Mapped[bool] = mapped_column(Boolean, nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=lambda: datetime.now(timezone.utc)
    )
    created_by: Mapped[str] = mapped_column(String(120), nullable=False)

    fiscal_year: Mapped[FiscalYear] = relationship()


class TaxAdjustment(Base):
    """Satz im Steuerbuch: Unterschied der Steuerbilanz zur Handelsbilanz in einem Jahr (ADR-016).

    Soll gleich Haben. Nur beim Eröffnungsunterschied fehlt die Gegenseite: Sie ist der
    steuerliche Ausgleichsposten, und den rechnet das Programm, statt ihn zu buchen.
    """

    __tablename__ = "tax_adjustment"
    __table_args__ = (
        Index("ix_tax_adjustment_company_year", "company_id", "fiscal_year_id"),
        # Ein festgeschriebener Satz lässt sich höchstens einmal stornieren.
        Index("uq_tax_adjustment_reversal_of", "reversal_of_id", unique=True),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    tenant_id: Mapped[int] = mapped_column(
        ForeignKey("tenant.id", ondelete="CASCADE"), nullable=False
    )
    company_id: Mapped[int] = mapped_column(
        ForeignKey("company.id", ondelete="CASCADE"), nullable=False
    )
    fiscal_year_id: Mapped[int] = mapped_column(
        ForeignKey("fiscal_year.id", ondelete="RESTRICT"), nullable=False
    )
    # Sachverhalt aus ``app.services.tax_ledger_rules.TOPICS``.
    kind: Mapped[str] = mapped_column(String(40), nullable=False)
    description: Mapped[str] = mapped_column(String(255), nullable=False)
    legal_basis: Mapped[str] = mapped_column(String(255), nullable=False)
    reason: Mapped[str] = mapped_column(Text, nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=lambda: datetime.now(timezone.utc)
    )
    created_by: Mapped[str] = mapped_column(String(120), nullable=False)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=lambda: datetime.now(timezone.utc)
    )
    updated_by: Mapped[str] = mapped_column(String(120), nullable=False)
    # Siegel nach dem Festschreiben; danach sind Satz und Zeilen unveränderlich.
    sealed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    sealed_by: Mapped[str | None] = mapped_column(String(120))
    content_hash_version: Mapped[int | None] = mapped_column(Integer)
    content_hash: Mapped[str | None] = mapped_column(String(64))
    # Gesetzt auf dem Storno: der festgeschriebene Satz, den er aufhebt.
    reversal_of_id: Mapped[int | None] = mapped_column(
        ForeignKey("tax_adjustment.id", ondelete="RESTRICT")
    )

    fiscal_year: Mapped[FiscalYear] = relationship()
    reversal_of: Mapped[TaxAdjustment | None] = relationship(
        remote_side="TaxAdjustment.id", back_populates="reversed_by"
    )
    reversed_by: Mapped[TaxAdjustment | None] = relationship(
        back_populates="reversal_of", uselist=False
    )
    lines: Mapped[list[TaxAdjustmentLine]] = relationship(
        back_populates="adjustment",
        cascade="all, delete-orphan",
        order_by="TaxAdjustmentLine.line_number",
    )
    asset_link: Mapped[TaxAdjustmentAsset | None] = relationship(
        back_populates="adjustment", cascade="all, delete-orphan", uselist=False
    )
    # Nur bei Sätzen, die das Programm aus den steuerlichen Werten eines Anlageguts bildet.
    asset_movements: Mapped[list[AssetTaxMovement]] = relationship(
        back_populates="adjustment", order_by="AssetTaxMovement.id"
    )


class TaxLedgerClosing(Base):
    """Festschreiben des Steuerbuchs für ein Wirtschaftsjahr (ADR-016).

    ``content`` hält Ergebnis, Sätze mit ihren Siegeln, Bewegungen der Anlagegüter und die
    abgelegten Berichte fest, ``content_hash`` versiegelt es. Wiederöffnen ergänzt nur die Angaben
    dazu; ein neues Festschreiben ist eine neue Zeile.
    """

    __tablename__ = "tax_ledger_closing"
    __table_args__ = (
        UniqueConstraint("fiscal_year_id", "version", name="uq_tax_ledger_closing_version"),
        # Je Jahr gilt höchstens ein Festschreiben.
        Index(
            "uq_tax_ledger_closing_active",
            "fiscal_year_id",
            unique=True,
            sqlite_where=text("reopened_at IS NULL"),
            postgresql_where=text("reopened_at IS NULL"),
        ),
        CheckConstraint(
            "(reopened_at IS NULL AND reopened_by IS NULL AND reopen_reason IS NULL) OR "
            "(reopened_at IS NOT NULL AND reopened_by IS NOT NULL AND reopen_reason IS NOT NULL)",
            name="ck_tax_ledger_closing_reopened",
        ),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    tenant_id: Mapped[int] = mapped_column(
        ForeignKey("tenant.id", ondelete="CASCADE"), nullable=False
    )
    company_id: Mapped[int] = mapped_column(
        ForeignKey("company.id", ondelete="CASCADE"), nullable=False, index=True
    )
    fiscal_year_id: Mapped[int] = mapped_column(
        ForeignKey("fiscal_year.id", ondelete="RESTRICT"), nullable=False
    )
    version: Mapped[int] = mapped_column(Integer, nullable=False)
    content: Mapped[dict[str, Any]] = mapped_column(JSON, nullable=False)
    content_hash_version: Mapped[int] = mapped_column(Integer, nullable=False)
    content_hash: Mapped[str] = mapped_column(String(64), nullable=False)
    closed_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    closed_by: Mapped[str] = mapped_column(String(120), nullable=False)
    reopened_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    reopened_by: Mapped[str | None] = mapped_column(String(120))
    reopen_reason: Mapped[str | None] = mapped_column(Text)

    fiscal_year: Mapped[FiscalYear] = relationship()


class TaxAdjustmentAsset(Base):
    """Welches Anlagegut ein Satz betrifft.

    Bei von Hand erfassten Sätzen gibt es der Benutzer an; ohne ``fixed_asset_id`` hat er
    bestätigt, dass der Satz kein Gut der Anlagenbuchhaltung betrifft, und fehlt die Zeile, ist die
    Frage offen. Aus steuerlichen Werten gebildete Sätze bekommen die Angabe beim Festschreiben.
    """

    __tablename__ = "tax_adjustment_asset"

    adjustment_id: Mapped[int] = mapped_column(
        ForeignKey("tax_adjustment.id", ondelete="CASCADE"), primary_key=True
    )
    fixed_asset_id: Mapped[int | None] = mapped_column(
        ForeignKey("fixed_asset.id", ondelete="RESTRICT"), index=True
    )

    adjustment: Mapped[TaxAdjustment] = relationship(back_populates="asset_link")
    fixed_asset: Mapped[FixedAsset | None] = relationship()


class AssetTaxValuation(Base):
    """Steuerliche Bewertung eines Anlageguts neben der handelsrechtlichen (ADR-016).

    Anschaffungskosten und handelsrechtliche Werte stehen allein am Anlagegut. Ohne steuerliche
    Bewertung gilt der handelsrechtliche Wert auch steuerlich.
    """

    __tablename__ = "asset_tax_valuation"
    __table_args__ = (
        UniqueConstraint("fixed_asset_id", name="uq_asset_tax_valuation_asset"),
        CheckConstraint(
            "method IN ('linear', 'degressive', 'leistung', 'gwg', 'sammelposten', 'digital')",
            name="ck_asset_tax_valuation_method",
        ),
        CheckConstraint(
            "cost_reduction >= 0 AND residual_value >= 0",
            name="ck_asset_tax_valuation_amounts",
        ),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    tenant_id: Mapped[int] = mapped_column(
        ForeignKey("tenant.id", ondelete="CASCADE"), nullable=False
    )
    company_id: Mapped[int] = mapped_column(
        ForeignKey("company.id", ondelete="CASCADE"), nullable=False, index=True
    )
    fixed_asset_id: Mapped[int] = mapped_column(
        ForeignKey("fixed_asset.id", ondelete="CASCADE"), nullable=False
    )
    # Tag der Anschaffung nach § 9a EStDV; Beginn der steuerlichen AfA.
    acquisition_date: Mapped[date] = mapped_column(Date, nullable=False)
    method: Mapped[str] = mapped_column(String(20), nullable=False)
    useful_life_months: Mapped[int | None] = mapped_column(Integer)
    degressive_rate: Mapped[Decimal | None] = mapped_column(Numeric(7, 4))
    total_units: Mapped[Decimal | None] = mapped_column(Numeric(14, 2))
    # {"2026": "2400.00"}: Leistung bzw. Sonderabschreibung nach § 7g Abs. 5 EStG je Jahr.
    units_per_year: Mapped[dict[str, str]] = mapped_column(JSON, nullable=False, default=dict)
    special_per_year: Mapped[dict[str, str]] = mapped_column(JSON, nullable=False, default=dict)
    # Kürzung nach § 7g Abs. 2 Satz 3 EStG und die Hinzurechnung, die sie voraussetzt.
    cost_reduction: Mapped[Decimal] = mapped_column(
        Numeric(14, 2), nullable=False, default=Decimal("0.00")
    )
    income_addition: Mapped[Decimal | None] = mapped_column(Numeric(14, 2))
    residual_value: Mapped[Decimal] = mapped_column(
        Numeric(14, 2), nullable=False, default=Decimal("0.00")
    )
    keep_memo_value: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    # Beweglich und selbständig nutzbar: Voraussetzung für GWG und Sammelposten.
    independently_usable: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)
    # Bestätigungen des Benutzers nach § 7g Abs. 6 EStG.
    profit_limit_confirmed: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    business_use_confirmed: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    special_account_id: Mapped[int | None] = mapped_column(
        ForeignKey("account.id", ondelete="RESTRICT")
    )
    reduction_account_id: Mapped[int | None] = mapped_column(
        ForeignKey("account.id", ondelete="RESTRICT")
    )
    reason: Mapped[str] = mapped_column(Text, nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=lambda: datetime.now(timezone.utc)
    )
    created_by: Mapped[str] = mapped_column(String(120), nullable=False)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=lambda: datetime.now(timezone.utc)
    )
    updated_by: Mapped[str] = mapped_column(String(120), nullable=False)

    fixed_asset: Mapped[FixedAsset] = relationship()
    special_account: Mapped[Account | None] = relationship(foreign_keys=[special_account_id])
    reduction_account: Mapped[Account | None] = relationship(foreign_keys=[reduction_account_id])
    movements: Mapped[list[AssetTaxMovement]] = relationship(
        back_populates="valuation", cascade="all, delete-orphan", order_by="AssetTaxMovement.id"
    )
    value_changes: Mapped[list[AssetTaxValueChange]] = relationship(
        back_populates="valuation", cascade="all, delete-orphan", order_by="AssetTaxValueChange.id"
    )


class AssetTaxValueChange(Base):
    """Vom Benutzer erfasste steuerliche Abwertung oder Zuschreibung eines Anlageguts.

    Der Rechenkern übernimmt sie in den Plan; gebucht wird sie als ``AssetTaxMovement``.
    """

    __tablename__ = "asset_tax_value_change"
    __table_args__ = (
        UniqueConstraint(
            "valuation_id", "fiscal_year_id", "kind", name="uq_asset_tax_value_change_year_kind"
        ),
        CheckConstraint("amount > 0", name="ck_asset_tax_value_change_amount"),
        CheckConstraint(
            "kind IN ('extraordinary', 'lower_value', 'write_up')",
            name="ck_asset_tax_value_change_kind",
        ),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    tenant_id: Mapped[int] = mapped_column(
        ForeignKey("tenant.id", ondelete="CASCADE"), nullable=False
    )
    company_id: Mapped[int] = mapped_column(
        ForeignKey("company.id", ondelete="CASCADE"), nullable=False, index=True
    )
    valuation_id: Mapped[int] = mapped_column(
        ForeignKey("asset_tax_valuation.id", ondelete="CASCADE"), nullable=False
    )
    fiscal_year_id: Mapped[int] = mapped_column(
        ForeignKey("fiscal_year.id", ondelete="RESTRICT"), nullable=False
    )
    kind: Mapped[str] = mapped_column(String(20), nullable=False)
    amount: Mapped[Decimal] = mapped_column(Numeric(14, 2), nullable=False)
    reason: Mapped[str] = mapped_column(Text, nullable=False)
    # Ertragskonto der Zuschreibung; Abwertungen stehen auf dem Abschreibungskonto des Guts.
    account_id: Mapped[int | None] = mapped_column(ForeignKey("account.id", ondelete="RESTRICT"))
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=lambda: datetime.now(timezone.utc)
    )
    created_by: Mapped[str] = mapped_column(String(120), nullable=False)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=lambda: datetime.now(timezone.utc)
    )
    updated_by: Mapped[str] = mapped_column(String(120), nullable=False)

    valuation: Mapped[AssetTaxValuation] = relationship(back_populates="value_changes")
    fiscal_year: Mapped[FiscalYear] = relationship()
    account: Mapped[Account | None] = relationship()


class AssetTaxMovement(Base):
    """Steuerliche Bewegung eines Anlageguts in einem Wirtschaftsjahr (ADR-016).

    Jedes gebuchte Jahr hat genau eine Zeile ``planned``, auch mit Betrag null: Sie zeigt, dass
    das Jahr steuerlich gebucht ist. ``tax_adjustment_id`` nennt den Satz im Steuerbuch mit dem
    Unterschied zur Handelsbilanz; er fehlt, wenn beide Bilanzen übereinstimmen.
    """

    __tablename__ = "asset_tax_movement"
    __table_args__ = (
        UniqueConstraint(
            "valuation_id", "fiscal_year_id", "kind", name="uq_asset_tax_movement_year_kind"
        ),
        CheckConstraint("amount >= 0", name="ck_asset_tax_movement_amount"),
        # write_up und disposal_reversal erhöhen den Wert, alle anderen mindern ihn.
        CheckConstraint(
            "kind IN ('planned', 'special', 'cost_reduction', 'extraordinary', "
            "'lower_value', 'write_up', 'disposal', 'disposal_reversal')",
            name="ck_asset_tax_movement_kind",
        ),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    tenant_id: Mapped[int] = mapped_column(
        ForeignKey("tenant.id", ondelete="CASCADE"), nullable=False
    )
    company_id: Mapped[int] = mapped_column(
        ForeignKey("company.id", ondelete="CASCADE"), nullable=False, index=True
    )
    valuation_id: Mapped[int] = mapped_column(
        ForeignKey("asset_tax_valuation.id", ondelete="CASCADE"), nullable=False
    )
    fiscal_year_id: Mapped[int] = mapped_column(
        ForeignKey("fiscal_year.id", ondelete="RESTRICT"), nullable=False
    )
    tax_adjustment_id: Mapped[int | None] = mapped_column(
        ForeignKey("tax_adjustment.id", ondelete="RESTRICT"), index=True
    )
    kind: Mapped[str] = mapped_column(String(20), nullable=False)
    amount: Mapped[Decimal] = mapped_column(Numeric(14, 2), nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=lambda: datetime.now(timezone.utc)
    )
    created_by: Mapped[str] = mapped_column(String(120), nullable=False)

    valuation: Mapped[AssetTaxValuation] = relationship(back_populates="movements")
    fiscal_year: Mapped[FiscalYear] = relationship()
    adjustment: Mapped[TaxAdjustment | None] = relationship(back_populates="asset_movements")


class TaxAdjustmentLine(Base):
    __tablename__ = "tax_adjustment_line"
    __table_args__ = (
        UniqueConstraint("adjustment_id", "line_number", name="uq_tax_adjustment_line_number"),
        CheckConstraint(
            "(debit_amount > 0 AND credit_amount = 0) OR (credit_amount > 0 AND debit_amount = 0)",
            name="ck_tax_adjustment_line_one_sided",
        ),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    adjustment_id: Mapped[int] = mapped_column(
        ForeignKey("tax_adjustment.id", ondelete="CASCADE"), nullable=False
    )
    line_number: Mapped[int] = mapped_column(Integer, nullable=False)
    account_id: Mapped[int] = mapped_column(
        ForeignKey("account.id", ondelete="RESTRICT"), nullable=False, index=True
    )
    debit_amount: Mapped[Decimal] = mapped_column(
        Numeric(14, 2), nullable=False, default=Decimal("0.00")
    )
    credit_amount: Mapped[Decimal] = mapped_column(
        Numeric(14, 2), nullable=False, default=Decimal("0.00")
    )

    adjustment: Mapped[TaxAdjustment] = relationship(back_populates="lines")
    account: Mapped[Account] = relationship()


class EBalanceAccountPosition(Base):
    """Eigene Zuordnung eines Kontos zu einer Position der E-Bilanz, je Saldoseite."""

    __tablename__ = "e_balance_account_position"
    __table_args__ = (
        CheckConstraint(
            "debit_position IS NOT NULL OR credit_position IS NOT NULL",
            name="ck_e_balance_account_position_any",
        ),
    )

    account_id: Mapped[int] = mapped_column(
        ForeignKey("account.id", ondelete="CASCADE"), primary_key=True
    )
    tenant_id: Mapped[int] = mapped_column(
        ForeignKey("tenant.id", ondelete="CASCADE"), nullable=False
    )
    company_id: Mapped[int] = mapped_column(
        ForeignKey("company.id", ondelete="CASCADE"), nullable=False, index=True
    )
    debit_position: Mapped[str | None] = mapped_column(String(200))
    credit_position: Mapped[str | None] = mapped_column(String(200))

    account: Mapped[Account] = relationship()


class IncomeTaxReturn(Base):
    """Festgehaltener KSt-/GewSt-Snapshot fuer Erklaerung oder Vorauszahlung."""

    __tablename__ = "income_tax_return"
    __table_args__ = (
        UniqueConstraint(
            "company_id",
            "tax_type",
            "declaration_type",
            "period_label",
            "version",
            name="uq_income_tax_return_scope",
        ),
        CheckConstraint(
            "tax_type IN ('corporate_income', 'trade_tax')",
            name="ck_income_tax_return_tax_type_known",
        ),
        CheckConstraint(
            "declaration_type IN ('declaration', 'prepayment_adjustment')",
            name="ck_income_tax_return_declaration_type_known",
        ),
        CheckConstraint(
            "status IN ('erstellt', 'uebermittelt')",
            name="ck_income_tax_return_status_known",
        ),
        CheckConstraint("version >= 1", name="ck_income_tax_return_version_positive"),
        CheckConstraint("date_from <= date_to", name="ck_income_tax_return_date_range"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    tenant_id: Mapped[int] = mapped_column(
        ForeignKey("tenant.id", ondelete="CASCADE"), nullable=False
    )
    company_id: Mapped[int] = mapped_column(
        ForeignKey("company.id", ondelete="CASCADE"), nullable=False
    )
    fiscal_year_id: Mapped[int | None] = mapped_column(
        ForeignKey("fiscal_year.id", ondelete="RESTRICT")
    )
    tax_type: Mapped[str] = mapped_column(String(30), nullable=False)
    declaration_type: Mapped[str] = mapped_column(String(30), nullable=False)
    period_label: Mapped[str] = mapped_column(String(20), nullable=False)
    date_from: Mapped[date] = mapped_column(Date, nullable=False)
    date_to: Mapped[date] = mapped_column(Date, nullable=False)
    # Bis zur Abgabe ersetzt eine neue Fassung der Erklärung die alte.
    version: Mapped[int] = mapped_column(Integer, nullable=False, default=1, server_default="1")
    calculation: Mapped[dict[str, Any]] = mapped_column(JSON, nullable=False)
    status: Mapped[str] = mapped_column(String(20), nullable=False, default="erstellt")
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=lambda: datetime.now(timezone.utc)
    )
    created_by: Mapped[str] = mapped_column(String(120), nullable=False)

    company: Mapped[Company] = relationship(back_populates="income_tax_returns")
    fiscal_year: Mapped[FiscalYear | None] = relationship(
        back_populates="income_tax_returns"
    )
    elster_submissions: Mapped[list[ElsterSubmission]] = relationship(
        back_populates="income_tax_return", cascade="all, delete-orphan"
    )


class PayrollEmployee(Base):
    """Mitarbeiter-Stammdaten fuer das Lohnbuchhaltungs-MVP."""

    __tablename__ = "payroll_employee"
    __table_args__ = (
        UniqueConstraint("company_id", "employee_number", name="uq_payroll_employee_number"),
        CheckConstraint(
            "status IN ('active', 'inactive')", name="ck_payroll_employee_status_known"
        ),
        CheckConstraint("gross_monthly_salary >= 0", name="ck_payroll_employee_salary_nonneg"),
        CheckConstraint("wage_tax_rate >= 0", name="ck_payroll_employee_wage_tax_nonneg"),
        CheckConstraint("tax_class BETWEEN 1 AND 6", name="ck_payroll_employee_tax_class"),
        CheckConstraint(
            "employee_social_security_rate >= 0",
            name="ck_payroll_employee_employee_sv_nonneg",
        ),
        CheckConstraint(
            "employer_social_security_rate >= 0",
            name="ck_payroll_employee_employer_sv_nonneg",
        ),
        CheckConstraint(
            "tax_calculation IN ('manual', 'pap')",
            name="ck_payroll_employee_tax_calculation_known",
        ),
        CheckConstraint(
            "care_insurance_children >= 0", name="ck_payroll_employee_care_children_nonneg"
        ),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    tenant_id: Mapped[int] = mapped_column(
        ForeignKey("tenant.id", ondelete="CASCADE"), nullable=False
    )
    company_id: Mapped[int] = mapped_column(
        ForeignKey("company.id", ondelete="CASCADE"), nullable=False
    )
    employee_number: Mapped[str] = mapped_column(String(40), nullable=False)
    first_name: Mapped[str] = mapped_column(String(120), nullable=False)
    last_name: Mapped[str] = mapped_column(String(120), nullable=False)
    employment_start: Mapped[date] = mapped_column(Date, nullable=False)
    employment_end: Mapped[date | None] = mapped_column(Date)
    status: Mapped[str] = mapped_column(String(20), nullable=False, default="active")
    birth_date: Mapped[date | None] = mapped_column(Date)
    tax_id: Mapped[str | None] = mapped_column(String(40))
    tax_class: Mapped[int] = mapped_column(Integer, nullable=False, default=1)
    child_allowances: Mapped[Decimal] = mapped_column(Numeric(4, 1), nullable=False, default=0)
    federal_state: Mapped[str | None] = mapped_column(String(2))
    main_employment: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)
    social_security_number: Mapped[str | None] = mapped_column(String(40))
    gross_monthly_salary: Mapped[Decimal] = mapped_column(Numeric(14, 2), nullable=False)
    wage_tax_rate: Mapped[Decimal] = mapped_column(Numeric(7, 4), nullable=False, default=0)
    church_tax_rate: Mapped[Decimal] = mapped_column(Numeric(7, 4), nullable=False, default=0)
    solidarity_surcharge_rate: Mapped[Decimal] = mapped_column(
        Numeric(7, 4), nullable=False, default=0
    )
    employee_social_security_rate: Mapped[Decimal] = mapped_column(
        Numeric(7, 4), nullable=False, default=0
    )
    employer_social_security_rate: Mapped[Decimal] = mapped_column(
        Numeric(7, 4), nullable=False, default=0
    )
    # Lohnsteuer nach amtlichem PAP ("pap") oder nach den Raten oben ("manual").
    tax_calculation: Mapped[str] = mapped_column(
        String(20), nullable=False, default="manual", server_default="manual"
    )
    # Kirchensteuermerkmal laut ELStAM (z. B. "ev", "rk"); leer = keine Kirchensteuer.
    church_denomination: Mapped[str | None] = mapped_column(String(2))
    # PAP-Merkmale für die Vorsorgepauschale und Freibeträge (Monatswerte in Euro).
    health_insurance_additional_rate: Mapped[Decimal] = mapped_column(
        Numeric(5, 2), nullable=False, default=Decimal("2.90"), server_default="2.90"
    )
    private_health_insurance: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=False, server_default=false()
    )
    private_health_premium: Mapped[Decimal] = mapped_column(
        Numeric(14, 2), nullable=False, default=0, server_default="0"
    )
    private_health_employer_subsidy: Mapped[Decimal] = mapped_column(
        Numeric(14, 2), nullable=False, default=0, server_default="0"
    )
    care_insurance_children: Mapped[int] = mapped_column(
        Integer, nullable=False, default=0, server_default="0"
    )
    pension_insurance_compulsory: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=True, server_default=true()
    )
    unemployment_insurance_compulsory: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=True, server_default=true()
    )
    monthly_tax_allowance: Mapped[Decimal] = mapped_column(
        Numeric(14, 2), nullable=False, default=0, server_default="0"
    )
    monthly_tax_addition: Mapped[Decimal] = mapped_column(
        Numeric(14, 2), nullable=False, default=0, server_default="0"
    )
    # Faktor beim Faktorverfahren (nur Steuerklasse IV), drei Nachkommastellen.
    tax_factor: Mapped[Decimal | None] = mapped_column(Numeric(4, 3))
    wage_expense_account_id: Mapped[int] = mapped_column(
        ForeignKey("account.id", ondelete="RESTRICT"), nullable=False
    )
    employer_social_security_expense_account_id: Mapped[int] = mapped_column(
        ForeignKey("account.id", ondelete="RESTRICT"), nullable=False
    )
    payroll_liability_account_id: Mapped[int] = mapped_column(
        ForeignKey("account.id", ondelete="RESTRICT"), nullable=False
    )
    wage_tax_liability_account_id: Mapped[int] = mapped_column(
        ForeignKey("account.id", ondelete="RESTRICT"), nullable=False
    )
    social_security_liability_account_id: Mapped[int] = mapped_column(
        ForeignKey("account.id", ondelete="RESTRICT"), nullable=False
    )
    cost_center_id: Mapped[int | None] = mapped_column(
        ForeignKey("controlling_unit.id", ondelete="RESTRICT")
    )
    profit_center_id: Mapped[int | None] = mapped_column(
        ForeignKey("controlling_unit.id", ondelete="RESTRICT")
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=lambda: datetime.now(timezone.utc)
    )

    company: Mapped[Company] = relationship(back_populates="payroll_employees")
    wage_expense_account: Mapped[Account] = relationship(foreign_keys=[wage_expense_account_id])
    employer_social_security_expense_account: Mapped[Account] = relationship(
        foreign_keys=[employer_social_security_expense_account_id]
    )
    payroll_liability_account: Mapped[Account] = relationship(
        foreign_keys=[payroll_liability_account_id]
    )
    wage_tax_liability_account: Mapped[Account] = relationship(
        foreign_keys=[wage_tax_liability_account_id]
    )
    social_security_liability_account: Mapped[Account] = relationship(
        foreign_keys=[social_security_liability_account_id]
    )
    cost_center: Mapped[ControllingUnit | None] = relationship(
        foreign_keys=[cost_center_id]
    )
    profit_center: Mapped[ControllingUnit | None] = relationship(
        foreign_keys=[profit_center_id]
    )
    payroll_lines: Mapped[list[PayrollRunLine]] = relationship(back_populates="employee")
    benefits: Mapped[list[PayrollBenefit]] = relationship(
        back_populates="employee",
        cascade="all, delete-orphan",
        order_by="PayrollBenefit.id",
    )


class PayrollBenefit(Base):
    """Laufender Sachbezug eines Mitarbeiters, z. B. ein Firmenwagen.

    Der Wert wird beim Erstellen eines Lohnlaufs berechnet und dort samt Konten festgehalten;
    spätere Änderungen wirken nur auf neue Lohnläufe.
    """

    __tablename__ = "payroll_benefit"
    __table_args__ = (
        CheckConstraint(
            "kind IN ('company_car', 'goods', 'other')", name="ck_payroll_benefit_kind_known"
        ),
        CheckConstraint(
            "drive_type IS NULL OR drive_type IN ('combustion', 'electric', 'hybrid')",
            name="ck_payroll_benefit_drive_type_known",
        ),
        CheckConstraint("monthly_value >= 0", name="ck_payroll_benefit_value_nonneg"),
        CheckConstraint("list_price >= 0", name="ck_payroll_benefit_list_price_nonneg"),
        CheckConstraint("commute_km >= 0", name="ck_payroll_benefit_commute_nonneg"),
        CheckConstraint(
            "valid_to IS NULL OR valid_to >= valid_from", name="ck_payroll_benefit_date_range"
        ),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    tenant_id: Mapped[int] = mapped_column(
        ForeignKey("tenant.id", ondelete="CASCADE"), nullable=False
    )
    company_id: Mapped[int] = mapped_column(
        ForeignKey("company.id", ondelete="CASCADE"), nullable=False
    )
    employee_id: Mapped[int] = mapped_column(
        ForeignKey("payroll_employee.id", ondelete="CASCADE"), nullable=False, index=True
    )
    kind: Mapped[str] = mapped_column(String(20), nullable=False)
    description: Mapped[str] = mapped_column(String(200), nullable=False)
    valid_from: Mapped[date] = mapped_column(Date, nullable=False)
    valid_to: Mapped[date | None] = mapped_column(Date)
    # Ortsüblicher Endpreis oder amtlicher Sachbezugswert; beim Firmenwagen leer.
    monthly_value: Mapped[Decimal | None] = mapped_column(Numeric(14, 2))
    # Firmenwagen: Bruttolistenpreis, erste Überlassung an einen Arbeitnehmer, Antrieb,
    # Entfernung zur ersten Tätigkeitsstätte.
    list_price: Mapped[Decimal | None] = mapped_column(Numeric(14, 2))
    first_provided_on: Mapped[date | None] = mapped_column(Date)
    drive_type: Mapped[str | None] = mapped_column(String(20))
    commute_km: Mapped[int] = mapped_column(
        Integer, nullable=False, default=0, server_default="0"
    )
    expense_account_id: Mapped[int] = mapped_column(
        ForeignKey("account.id", ondelete="RESTRICT"), nullable=False
    )
    # Gegenkonto für den Teil ohne Umsatzsteuer; mit Steuercode trägt er nur die Differenz.
    offset_account_id: Mapped[int] = mapped_column(
        ForeignKey("account.id", ondelete="RESTRICT"), nullable=False
    )
    taxed_offset_account_id: Mapped[int | None] = mapped_column(
        ForeignKey("account.id", ondelete="RESTRICT")
    )
    tax_code_id: Mapped[int | None] = mapped_column(
        ForeignKey("tax_code.id", ondelete="RESTRICT")
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=lambda: datetime.now(timezone.utc)
    )
    created_by: Mapped[str] = mapped_column(String(120), nullable=False)

    employee: Mapped[PayrollEmployee] = relationship(back_populates="benefits")
    expense_account: Mapped[Account] = relationship(foreign_keys=[expense_account_id])
    offset_account: Mapped[Account] = relationship(foreign_keys=[offset_account_id])
    taxed_offset_account: Mapped[Account | None] = relationship(
        foreign_keys=[taxed_offset_account_id]
    )
    tax_code: Mapped[TaxCode | None] = relationship()


class PayrollRun(Base):
    """Lohnlauf je Gesellschaft und Meldezeitraum."""

    __tablename__ = "payroll_run"
    __table_args__ = (
        UniqueConstraint("company_id", "period_label", name="uq_payroll_run_company_period"),
        CheckConstraint("status IN ('draft', 'posted')", name="ck_payroll_run_status_known"),
        CheckConstraint("gross_total >= 0", name="ck_payroll_run_gross_nonneg"),
        CheckConstraint("net_total >= 0", name="ck_payroll_run_net_nonneg"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    tenant_id: Mapped[int] = mapped_column(
        ForeignKey("tenant.id", ondelete="CASCADE"), nullable=False
    )
    company_id: Mapped[int] = mapped_column(
        ForeignKey("company.id", ondelete="CASCADE"), nullable=False
    )
    journal_entry_id: Mapped[int | None] = mapped_column(
        ForeignKey("journal_entry.id", ondelete="SET NULL")
    )
    period_label: Mapped[str] = mapped_column(String(10), nullable=False)
    payment_date: Mapped[date] = mapped_column(Date, nullable=False)
    status: Mapped[str] = mapped_column(String(20), nullable=False, default="draft")
    gross_total: Mapped[Decimal] = mapped_column(Numeric(14, 2), nullable=False, default=0)
    wage_tax_total: Mapped[Decimal] = mapped_column(Numeric(14, 2), nullable=False, default=0)
    church_tax_total: Mapped[Decimal] = mapped_column(Numeric(14, 2), nullable=False, default=0)
    solidarity_surcharge_total: Mapped[Decimal] = mapped_column(
        Numeric(14, 2), nullable=False, default=0
    )
    employee_social_security_total: Mapped[Decimal] = mapped_column(
        Numeric(14, 2), nullable=False, default=0
    )
    employer_social_security_total: Mapped[Decimal] = mapped_column(
        Numeric(14, 2), nullable=False, default=0
    )
    net_total: Mapped[Decimal] = mapped_column(Numeric(14, 2), nullable=False, default=0)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=lambda: datetime.now(timezone.utc)
    )
    created_by: Mapped[str] = mapped_column(String(120), nullable=False)
    posted_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))

    company: Mapped[Company] = relationship(back_populates="payroll_runs")
    journal_entry: Mapped[JournalEntry | None] = relationship()
    lines: Mapped[list[PayrollRunLine]] = relationship(
        back_populates="payroll_run", cascade="all, delete-orphan"
    )


class PayrollRunLine(Base):
    """Mitarbeiterzeile eines Lohnlaufs."""

    __tablename__ = "payroll_run_line"
    __table_args__ = (
        UniqueConstraint("payroll_run_id", "employee_id", name="uq_payroll_line_employee"),
        CheckConstraint("gross_pay >= 0", name="ck_payroll_line_gross_nonneg"),
        CheckConstraint("benefits_in_kind >= 0", name="ck_payroll_line_benefits_nonneg"),
        CheckConstraint("net_pay >= 0", name="ck_payroll_line_net_nonneg"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    tenant_id: Mapped[int] = mapped_column(
        ForeignKey("tenant.id", ondelete="CASCADE"), nullable=False
    )
    company_id: Mapped[int] = mapped_column(
        ForeignKey("company.id", ondelete="CASCADE"), nullable=False
    )
    payroll_run_id: Mapped[int] = mapped_column(
        ForeignKey("payroll_run.id", ondelete="CASCADE"), nullable=False
    )
    employee_id: Mapped[int] = mapped_column(
        ForeignKey("payroll_employee.id", ondelete="RESTRICT"), nullable=False
    )
    # Steuerpflichtiger Bruttolohn einschließlich der Sachbezüge.
    gross_pay: Mapped[Decimal] = mapped_column(Numeric(14, 2), nullable=False)
    # Darin enthaltene steuerpflichtige Sachbezüge; sie werden nicht ausgezahlt.
    benefits_in_kind: Mapped[Decimal] = mapped_column(
        Numeric(14, 2), nullable=False, default=0, server_default="0"
    )
    wage_tax: Mapped[Decimal] = mapped_column(Numeric(14, 2), nullable=False, default=0)
    church_tax: Mapped[Decimal] = mapped_column(Numeric(14, 2), nullable=False, default=0)
    solidarity_surcharge: Mapped[Decimal] = mapped_column(
        Numeric(14, 2), nullable=False, default=0
    )
    employee_social_security: Mapped[Decimal] = mapped_column(
        Numeric(14, 2), nullable=False, default=0
    )
    employer_social_security: Mapped[Decimal] = mapped_column(
        Numeric(14, 2), nullable=False, default=0
    )
    net_pay: Mapped[Decimal] = mapped_column(Numeric(14, 2), nullable=False)
    employer_total: Mapped[Decimal] = mapped_column(Numeric(14, 2), nullable=False)
    # Kirchensteuermerkmal zum Zeitpunkt des Lohnlaufs (für die LSt-Anmeldung).
    church_denomination: Mapped[str | None] = mapped_column(String(2))
    calculation: Mapped[dict[str, Any]] = mapped_column(JSON, nullable=False)

    payroll_run: Mapped[PayrollRun] = relationship(back_populates="lines")
    employee: Mapped[PayrollEmployee] = relationship(back_populates="payroll_lines")


class WageTaxReturn(Base):
    """Festgehaltene Lohnsteuer-Anmeldung (Kennzahlen-Snapshot je Anmeldungszeitraum).

    Ein Snapshot ändert sich nie; jeder weitere desselben Zeitraums bekommt die nächste
    ``correction_number``. ``is_correction`` (Kz 10) unterscheidet die Berichtigung einer
    abgegebenen Anmeldung von einer neuen Fassung vor der Abgabe.
    """

    __tablename__ = "wage_tax_return"
    __table_args__ = (
        UniqueConstraint(
            "company_id",
            "period_label",
            "correction_number",
            name="uq_wage_tax_return_company_period_correction",
        ),
        CheckConstraint("date_from <= date_to", name="ck_wage_tax_return_date_range"),
        CheckConstraint(
            "status IN ('erstellt', 'uebermittelt')", name="ck_wage_tax_return_status_known"
        ),
        CheckConstraint(
            "correction_number >= 0", name="ck_wage_tax_return_correction_nonneg"
        ),
        CheckConstraint("employee_count >= 0", name="ck_wage_tax_return_employees_nonneg"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    tenant_id: Mapped[int] = mapped_column(
        ForeignKey("tenant.id", ondelete="CASCADE"), nullable=False
    )
    company_id: Mapped[int] = mapped_column(
        ForeignKey("company.id", ondelete="CASCADE"), nullable=False
    )
    # Anmeldungszeitraum: "2026-05" (Monat), "2026-Q2" (Quartal) oder "2026" (Jahr).
    period_label: Mapped[str] = mapped_column(String(10), nullable=False)
    date_from: Mapped[date] = mapped_column(Date, nullable=False)
    date_to: Mapped[date] = mapped_column(Date, nullable=False)
    correction_number: Mapped[int] = mapped_column(
        Integer, nullable=False, default=0, server_default="0"
    )
    is_correction: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=False, server_default=false()
    )
    employee_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    # Liste von {kennzahl, label, amount} zum Zeitpunkt des Festhaltens.
    kennzahlen: Mapped[list[Any]] = mapped_column(JSON, nullable=False)
    # Lohnläufe, aus denen die Anmeldung entstand (IDs), für den Prüfpfad.
    payroll_run_ids: Mapped[list[Any]] = mapped_column(JSON, nullable=False)
    status: Mapped[str] = mapped_column(String(20), nullable=False, default="erstellt")
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=lambda: datetime.now(timezone.utc)
    )
    created_by: Mapped[str] = mapped_column(String(120), nullable=False)

    company: Mapped[Company] = relationship()
    elster_submissions: Mapped[list[ElsterSubmission]] = relationship(
        back_populates="wage_tax_return", cascade="all, delete-orphan"
    )


class User(Base):
    __tablename__ = "user"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    tenant_id: Mapped[int | None] = mapped_column(
        ForeignKey("tenant.id", ondelete="CASCADE"), nullable=True
    )
    username: Mapped[str] = mapped_column(String(120), nullable=False, unique=True)
    password_hash: Mapped[str] = mapped_column(String(255), nullable=False)
    api_token_hash: Mapped[str | None] = mapped_column(String(255), unique=True)
    api_token_last4: Mapped[str | None] = mapped_column(String(4))
    role: Mapped[str] = mapped_column(String(30), nullable=False, default="Buchhalter")
    is_active: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=lambda: datetime.now(timezone.utc)
    )
    # KI-Zugang (LLM) des Benutzers, vom Administrator gepflegt: ``openai``
    # (Standard-Endpoint) oder ``custom`` (eigener /responses-kompatibler Endpoint);
    # ohne Anbieter gelten die Instanz-Endpoints. Der API-Key liegt nur
    # verschlüsselt vor (siehe app.services.llm_settings).
    llm_provider: Mapped[str | None] = mapped_column(String(20))
    llm_endpoint_url: Mapped[str | None] = mapped_column(String(500))
    llm_model: Mapped[str | None] = mapped_column(String(120))
    llm_api_key_encrypted: Mapped[str | None] = mapped_column(Text)
    llm_api_key_last4: Mapped[str | None] = mapped_column(String(4))
    # Zwei-Faktor-Anmeldung (TOTP): Das Secret liegt nur verschlüsselt vor (siehe
    # app.services.two_factor). Secret ohne ``totp_enabled_at`` heißt: Einrichtung
    # begonnen, aber noch nicht mit einem gültigen Code bestätigt.
    totp_secret_encrypted: Mapped[str | None] = mapped_column(Text)
    totp_enabled_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    # Zuletzt verbrauchter Zeitschritt: Derselbe Code gilt nur einmal.
    totp_last_step: Mapped[int | None] = mapped_column(Integer)

    tenant: Mapped[Tenant | None] = relationship()


class TwoFactorRecoveryCode(Base):
    """Wiederherstellungscode der Zwei-Faktor-Anmeldung: nur gehasht, einmal verwendbar."""

    __tablename__ = "two_factor_recovery_code"
    __table_args__ = (
        UniqueConstraint("user_id", "code_hash", name="uq_two_factor_recovery_code_user_hash"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("user.id", ondelete="CASCADE"), nullable=False)
    code_hash: Mapped[str] = mapped_column(String(64), nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=lambda: datetime.now(timezone.utc)
    )
    used_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class LoginAttempt(Base):
    """Fehlgeschlagener UI-Login (Rate-Limit über alle Prozesse/Worker hinweg).

    Pro (Benutzername, Client-Adresse) zählt das Login die Fehlversuche im
    konfigurierten Zeitfenster; erfolgreiche Logins und die Admin-Entsperrung
    löschen die Einträge.
    """

    __tablename__ = "login_attempt"
    __table_args__ = (
        Index("ix_login_attempt_username_addr", "username", "remote_addr"),
        Index("ix_login_attempt_attempted_at", "attempted_at"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    username: Mapped[str] = mapped_column(String(120), nullable=False)
    remote_addr: Mapped[str] = mapped_column(String(64), nullable=False)
    attempted_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=lambda: datetime.now(timezone.utc)
    )


class OAuthClient(Base):
    """Per Dynamic Client Registration (RFC 7591) angemeldeter OAuth-Client (z. B. ChatGPT)."""

    __tablename__ = "oauth_client"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    client_id: Mapped[str] = mapped_column(String(64), nullable=False, unique=True)
    client_secret_hash: Mapped[str | None] = mapped_column(String(64))
    client_name: Mapped[str] = mapped_column(String(200), nullable=False)
    redirect_uris: Mapped[list[str]] = mapped_column(JSON, nullable=False)
    token_endpoint_auth_method: Mapped[str] = mapped_column(
        String(40), nullable=False, default="none"
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=lambda: datetime.now(timezone.utc)
    )


class OAuthAuthorizationCode(Base):
    """Einmal-Code des Authorization-Code-Flows (PKCE S256, kurzlebig)."""

    __tablename__ = "oauth_authorization_code"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    code_hash: Mapped[str] = mapped_column(String(64), nullable=False, unique=True)
    client_id: Mapped[int] = mapped_column(
        ForeignKey("oauth_client.id", ondelete="CASCADE"), nullable=False
    )
    user_id: Mapped[int] = mapped_column(ForeignKey("user.id", ondelete="CASCADE"), nullable=False)
    redirect_uri: Mapped[str] = mapped_column(Text, nullable=False)
    code_challenge: Mapped[str] = mapped_column(String(128), nullable=False)
    scope: Mapped[str | None] = mapped_column(String(200))
    resource: Mapped[str | None] = mapped_column(String(500))
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    used_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class OAuthGrant(Base):
    """Zugriff eines OAuth-Clients im Namen eines Benutzers (Access- und Refresh-Token).

    Tokens liegen nur als SHA-256 vor. Der Refresh rotiert beide Tokens; ein Widerruf
    setzt ``revoked_at`` und beendet den Zugriff sofort.
    """

    __tablename__ = "oauth_grant"
    __table_args__ = (Index("ix_oauth_grant_user", "user_id"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    client_id: Mapped[int] = mapped_column(
        ForeignKey("oauth_client.id", ondelete="CASCADE"), nullable=False
    )
    user_id: Mapped[int] = mapped_column(ForeignKey("user.id", ondelete="CASCADE"), nullable=False)
    access_token_hash: Mapped[str] = mapped_column(String(64), nullable=False, unique=True)
    access_token_expires_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False
    )
    refresh_token_hash: Mapped[str | None] = mapped_column(String(64), unique=True)
    refresh_token_expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    scope: Mapped[str | None] = mapped_column(String(200))
    resource: Mapped[str | None] = mapped_column(String(500))
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=lambda: datetime.now(timezone.utc)
    )
    last_used_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    revoked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))

    client: Mapped[OAuthClient] = relationship()
    user: Mapped[User] = relationship()


class PushDevice(Base):
    """Mobilgerät eines Benutzers für Push-Mitteilungen (z. B. die iOS-App).

    ``device_token`` ist das APNs-Gerätetoken; es identifiziert das Gerät gegenüber dem
    Push-Relay und wird nicht als Geheimnis behandelt. ``events`` listet die
    abonnierten Ereignisse, ``server_url`` die Adresse, unter der die App diese Instanz
    kennt (wird in jeder Mitteilung mitgeschickt). Ein Widerruf setzt ``revoked_at``.
    """

    __tablename__ = "push_device"
    __table_args__ = (Index("ix_push_device_user", "user_id"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("user.id", ondelete="CASCADE"), nullable=False)
    platform: Mapped[str] = mapped_column(String(16), nullable=False, default="ios")
    device_token: Mapped[str] = mapped_column(String(200), nullable=False, unique=True)
    environment: Mapped[str] = mapped_column(String(16), nullable=False, default="production")
    device_name: Mapped[str | None] = mapped_column(String(100))
    app_version: Mapped[str | None] = mapped_column(String(40))
    server_url: Mapped[str | None] = mapped_column(String(500))
    events: Mapped[list[str]] = mapped_column(JSON, nullable=False, default=list)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=lambda: datetime.now(timezone.utc)
    )
    last_seen_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    revoked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))

    user: Mapped[User] = relationship()


class PushNotification(Base):
    """Ausgangswarteschlange der Push-Mitteilungen (eine Zeile je Gerät und Ereignis).

    Ereignisse legen Zeilen in der Transaktion der auslösenden Änderung an; der
    Dispatcher (``flask push-dispatch``) übergibt sie an das Push-Relay. Texte sind
    bewusst neutral (Anzahl statt Beträge oder Namen).
    """

    __tablename__ = "push_notification"
    __table_args__ = (
        Index("ix_push_notification_status", "status", "id"),
        Index("ix_push_notification_company_event", "company_id", "event", "created_at"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    device_id: Mapped[int] = mapped_column(
        ForeignKey("push_device.id", ondelete="CASCADE"), nullable=False
    )
    company_id: Mapped[int | None] = mapped_column(ForeignKey("company.id", ondelete="CASCADE"))
    event: Mapped[str] = mapped_column(String(40), nullable=False)
    title: Mapped[str] = mapped_column(String(100), nullable=False)
    body: Mapped[str] = mapped_column(String(200), nullable=False)
    status: Mapped[str] = mapped_column(String(16), nullable=False, default="pending")
    attempts: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    last_error: Mapped[str | None] = mapped_column(String(500))
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=lambda: datetime.now(timezone.utc)
    )
    sent_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))

    device: Mapped[PushDevice] = relationship()


class AuditLog(Base):
    __tablename__ = "audit_log"
    __table_args__ = (
        UniqueConstraint(
            "tenant_id", "sequence_number", name="uq_audit_log_tenant_sequence"
        ),
        UniqueConstraint(
            "tenant_id", "previous_hash", name="uq_audit_log_tenant_previous_hash"
        ),
        CheckConstraint("sequence_number > 0", name="ck_audit_log_sequence_positive"),
        CheckConstraint("hash_version = 1", name="ck_audit_log_hash_version"),
        CheckConstraint(
            "length(previous_hash) = 64", name="ck_audit_log_previous_hash_length"
        ),
        CheckConstraint("length(entry_hash) = 64", name="ck_audit_log_entry_hash_length"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    tenant_id: Mapped[int] = mapped_column(
        ForeignKey("tenant.id", ondelete="CASCADE"), nullable=False
    )
    company_id: Mapped[int | None] = mapped_column(ForeignKey("company.id", ondelete="SET NULL"))
    entity_type: Mapped[str] = mapped_column(String(80), nullable=False)
    entity_id: Mapped[str] = mapped_column(String(80), nullable=False)
    action: Mapped[str] = mapped_column(String(40), nullable=False)
    payload: Mapped[dict[str, Any] | None] = mapped_column(JSON)
    sequence_number: Mapped[int] = mapped_column(Integer, nullable=False)
    hash_version: Mapped[int] = mapped_column(
        Integer, nullable=False, default=1, server_default="1"
    )
    previous_hash: Mapped[str] = mapped_column(String(64), nullable=False)
    entry_hash: Mapped[str] = mapped_column(String(64), nullable=False)
    changed_by: Mapped[str] = mapped_column(String(120), nullable=False)
    changed_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=lambda: datetime.now(timezone.utc)
    )


class FinTSConnection(Base):
    """FinTS/HBCI-Bankzugang einer Gesellschaft.

    Es werden nur Zugangs-Stammdaten gespeichert (BLZ, Login, Endpunkt) —
    niemals PIN oder TAN. Die PIN wird bei jedem Abruf neu eingegeben.
    """

    __tablename__ = "fints_connection"
    __table_args__ = (
        UniqueConstraint("company_id", "name", name="uq_fints_connection_company_name"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    tenant_id: Mapped[int] = mapped_column(
        ForeignKey("tenant.id", ondelete="CASCADE"), nullable=False
    )
    company_id: Mapped[int] = mapped_column(
        ForeignKey("company.id", ondelete="CASCADE"), nullable=False
    )
    bank_account_id: Mapped[int] = mapped_column(
        ForeignKey("account.id", ondelete="RESTRICT"), nullable=False
    )
    name: Mapped[str] = mapped_column(String(120), nullable=False)
    blz: Mapped[str] = mapped_column(String(8), nullable=False)
    login: Mapped[str] = mapped_column(String(120), nullable=False)
    fints_url: Mapped[str] = mapped_column(String(255), nullable=False)
    # Optional: IBAN, falls der Zugang mehrere SEPA-Konten umfasst.
    sepa_iban: Mapped[str | None] = mapped_column(String(34))
    is_active: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=lambda: datetime.now(timezone.utc)
    )

    bank_account: Mapped[Account] = relationship(foreign_keys=[bank_account_id])


class OpenBankingConnection(Base):
    """PSD2-Bankzugang über einen Open-Banking-Anbieter (derzeit Enable Banking).

    Für Banken ohne FinTS (z. B. Finom). Gespeichert werden die Bankauswahl,
    die vom Anbieter vergebene Sitzung (``session_id_encrypted``, Fernet mit
    aus ``SECRET_KEY`` abgeleitetem Schlüssel) und das ausgewählte Konto —
    keine Bank-Zugangsdaten. Die Zustimmung erteilt der Kontoinhaber direkt
    bei der Bank; sie läuft nach ``consent_valid_until`` ab und muss dann
    erneuert werden.
    """

    __tablename__ = "open_banking_connection"
    __table_args__ = (
        UniqueConstraint("company_id", "name", name="uq_open_banking_connection_company_name"),
        UniqueConstraint("auth_state", name="uq_open_banking_connection_auth_state"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    tenant_id: Mapped[int] = mapped_column(
        ForeignKey("tenant.id", ondelete="CASCADE"), nullable=False
    )
    company_id: Mapped[int] = mapped_column(
        ForeignKey("company.id", ondelete="CASCADE"), nullable=False
    )
    bank_account_id: Mapped[int] = mapped_column(
        ForeignKey("account.id", ondelete="RESTRICT"), nullable=False
    )
    name: Mapped[str] = mapped_column(String(120), nullable=False)
    provider: Mapped[str] = mapped_column(String(30), nullable=False, default="enable_banking")
    aspsp_name: Mapped[str] = mapped_column(String(120), nullable=False)
    aspsp_country: Mapped[str] = mapped_column(String(2), nullable=False)
    psu_type: Mapped[str] = mapped_column(String(10), nullable=False, default="business")
    # Optional: IBAN, falls die Zustimmung mehrere Konten umfasst.
    iban: Mapped[str | None] = mapped_column(String(34))
    session_id_encrypted: Mapped[str | None] = mapped_column(Text)
    account_uid: Mapped[str | None] = mapped_column(String(64))
    consent_valid_until: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    # Laufende Autorisierung: zufälliger state für den Rücksprung von der Bank.
    auth_state: Mapped[str | None] = mapped_column(String(64))
    auth_started_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    last_synced_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    last_synced_to: Mapped[date | None] = mapped_column(Date)
    is_active: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=lambda: datetime.now(timezone.utc)
    )

    bank_account: Mapped[Account] = relationship(foreign_keys=[bank_account_id])


class FinTSPendingDialog(Base):
    """Eingefrorener FinTS-Dialog, der auf eine TAN-Bestätigung wartet.

    Enthält den von python-fints serialisierten Client-/Dialogzustand
    (ohne PIN — die wird bei der TAN-Eingabe erneut abgefragt) und wird
    nach Abschluss oder Ablauf gelöscht.
    """

    __tablename__ = "fints_pending_dialog"

    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    tenant_id: Mapped[int] = mapped_column(
        ForeignKey("tenant.id", ondelete="CASCADE"), nullable=False
    )
    company_id: Mapped[int] = mapped_column(
        ForeignKey("company.id", ondelete="CASCADE"), nullable=False
    )
    connection_id: Mapped[int] = mapped_column(
        ForeignKey("fints_connection.id", ondelete="CASCADE"), nullable=False
    )
    # Schritt, an dem die TAN nötig wurde: "init" (Dialog-Initialisierung)
    # oder "transactions" (Umsatzabruf).
    step: Mapped[str] = mapped_column(String(20), nullable=False)
    client_data: Mapped[bytes] = mapped_column(LargeBinary, nullable=False)
    dialog_data: Mapped[bytes] = mapped_column(LargeBinary, nullable=False)
    tan_request_data: Mapped[bytes] = mapped_column(LargeBinary, nullable=False)
    from_date: Mapped[date | None] = mapped_column(Date)
    to_date: Mapped[date | None] = mapped_column(Date)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=lambda: datetime.now(timezone.utc)
    )

    connection: Mapped[FinTSConnection] = relationship()


class FinTSInstitute(Base):
    """Eintrag der FinTS-Bankenliste der Deutschen Kreditwirtschaft.

    Instanzweite Referenzdaten (kein Mandantenbezug): BLZ → PIN/TAN-URL und
    BIC. Die Liste wird nur an registrierte FinTS-Produkte verteilt und deshalb
    nicht mitgeliefert, sondern vom Betreiber importiert; ein Import ersetzt
    den gesamten Bestand.
    """

    __tablename__ = "fints_institute"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    blz: Mapped[str] = mapped_column(String(8), nullable=False, index=True)
    bic: Mapped[str | None] = mapped_column(String(11))
    name: Mapped[str] = mapped_column(String(255), nullable=False)
    city: Mapped[str | None] = mapped_column(String(120))
    data_center: Mapped[str | None] = mapped_column(String(120))
    organisation: Mapped[str | None] = mapped_column(String(60))
    fints_url: Mapped[str | None] = mapped_column(String(255))
    fints_version: Mapped[str | None] = mapped_column(String(40))
    last_changed: Mapped[date | None] = mapped_column(Date)
    imported_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=lambda: datetime.now(timezone.utc)
    )


class BankAutoSync(Base):
    """Täglicher automatischer Umsatzabruf eines eingerichteten Bankzugangs.

    Je Zeile eine Quelle: ein FinTS-Zugang, ein Open-Banking-Zugang oder eine Wallet eines
    Bank-MCP-Servers (dann mit Ziel-Bankkonto). Für FinTS liegt die PIN nur hier und nur
    Fernet-verschlüsselt vor (``secret_encrypted``, Schlüssel aus ``SECRET_KEY``); sie wird
    nie ausgegeben. ``user_id`` ist, wer den Abruf eingeschaltet hat — sein persönlicher
    MCP-Zugang wird verwendet. ``paused_reason`` hält den Abruf an, bis ein Mensch handelt
    (TAN verlangt, Fehler der Bank), siehe app.services.bank_auto_sync.
    """

    __tablename__ = "bank_auto_sync"
    __table_args__ = (
        CheckConstraint(
            "source IN ('fints', 'open_banking', 'mcp')", name="ck_bank_auto_sync_source"
        ),
        UniqueConstraint("fints_connection_id", name="uq_bank_auto_sync_fints_connection"),
        UniqueConstraint(
            "open_banking_connection_id", name="uq_bank_auto_sync_open_banking_connection"
        ),
        UniqueConstraint(
            "company_id", "mcp_server_id", "mcp_wallet_id", name="uq_bank_auto_sync_mcp_wallet"
        ),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    tenant_id: Mapped[int] = mapped_column(
        ForeignKey("tenant.id", ondelete="CASCADE"), nullable=False
    )
    company_id: Mapped[int] = mapped_column(
        ForeignKey("company.id", ondelete="CASCADE"), nullable=False
    )
    bank_account_id: Mapped[int] = mapped_column(
        ForeignKey("account.id", ondelete="CASCADE"), nullable=False
    )
    source: Mapped[str] = mapped_column(String(20), nullable=False)
    fints_connection_id: Mapped[int | None] = mapped_column(
        ForeignKey("fints_connection.id", ondelete="CASCADE")
    )
    open_banking_connection_id: Mapped[int | None] = mapped_column(
        ForeignKey("open_banking_connection.id", ondelete="CASCADE")
    )
    mcp_server_id: Mapped[int | None] = mapped_column(
        ForeignKey("mcp_server.id", ondelete="CASCADE")
    )
    mcp_wallet_id: Mapped[str | None] = mapped_column(String(64))
    mcp_wallet_name: Mapped[str | None] = mapped_column(String(120))
    secret_encrypted: Mapped[str | None] = mapped_column(Text)
    user_id: Mapped[int | None] = mapped_column(ForeignKey("user.id", ondelete="SET NULL"))
    is_active: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)
    paused_reason: Mapped[str | None] = mapped_column(String(30))
    last_run_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    last_status: Mapped[str | None] = mapped_column(String(20))
    last_message: Mapped[str | None] = mapped_column(Text)
    last_imported: Mapped[int | None] = mapped_column(Integer)
    # Bis-Datum des letzten erfolgreichen Abrufs (Startpunkt des nächsten FinTS-Abrufs).
    last_synced_to: Mapped[date | None] = mapped_column(Date)
    created_by: Mapped[str] = mapped_column(String(120), nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=lambda: datetime.now(timezone.utc)
    )

    bank_account: Mapped[Account] = relationship(foreign_keys=[bank_account_id])
    fints_connection: Mapped[FinTSConnection | None] = relationship()
    open_banking_connection: Mapped[OpenBankingConnection | None] = relationship()
    mcp_server: Mapped[McpServer | None] = relationship()
    user: Mapped[User | None] = relationship()


class McpServer(Base):
    """Externer MCP-Server, auf den Obi im KI-Chat zugreift (z. B. Belegablage, CRM).

    Der Administrator legt ihn an; ohne Mandant gilt er instanzweit. Die Werkzeuge
    erscheinen im Chat unter ``<tool_prefix>__<werkzeug>``. ``credential_scope``
    legt fest, ob ein zentraler Zugang des Administrators (``global``) oder der
    eigene Zugang jedes Benutzers (``user``) verwendet wird, siehe
    :class:`McpCredential`. Geheimnisse liegen nur Fernet-verschlüsselt vor
    (app.services.mcp_connections).
    """

    __tablename__ = "mcp_server"
    __table_args__ = (
        UniqueConstraint("tool_prefix", name="uq_mcp_server_tool_prefix"),
        CheckConstraint(
            "auth_type IN ('none', 'token', 'oauth')", name="ck_mcp_server_auth_type"
        ),
        CheckConstraint(
            "credential_scope IN ('global', 'user')", name="ck_mcp_server_credential_scope"
        ),
        CheckConstraint(
            "confirm_mode IN ('write', 'all', 'none')", name="ck_mcp_server_confirm_mode"
        ),
        CheckConstraint(
            "timeout_seconds BETWEEN 5 AND 300", name="ck_mcp_server_timeout_seconds"
        ),
        CheckConstraint("proxy_mode IN ('off', 'read', 'all')", name="ck_mcp_server_proxy_mode"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    tenant_id: Mapped[int | None] = mapped_column(ForeignKey("tenant.id", ondelete="CASCADE"))
    name: Mapped[str] = mapped_column(String(120), nullable=False)
    tool_prefix: Mapped[str] = mapped_column(String(16), nullable=False)
    url: Mapped[str] = mapped_column(String(500), nullable=False)
    # Hinweise des Administrators für Obi (Systemprompt), z. B. Ablagestruktur.
    description: Mapped[str | None] = mapped_column(Text)
    auth_type: Mapped[str] = mapped_column(String(10), nullable=False, default="none")
    credential_scope: Mapped[str] = mapped_column(String(10), nullable=False, default="global")
    # Header für Token-Zugänge (leer = Authorization mit Bearer-Schema).
    token_header: Mapped[str | None] = mapped_column(String(64))
    # OAuth: ohne Client-ID registriert sich die Instanz selbst (RFC 7591).
    oauth_client_id: Mapped[str | None] = mapped_column(String(255))
    oauth_client_secret_encrypted: Mapped[str | None] = mapped_column(Text)
    oauth_scope: Mapped[str | None] = mapped_column(String(500))
    oauth_authorization_url: Mapped[str | None] = mapped_column(String(500))
    oauth_token_url: Mapped[str | None] = mapped_column(String(500))
    # Selbst registrierte Clients je Redirect-URI (verschlüsseltes JSON).
    oauth_registration_encrypted: Mapped[str | None] = mapped_column(Text)
    # write = lesende Werkzeuge (readOnlyHint) sofort, andere nach Bestätigung;
    # all = jeder Aufruf nach Bestätigung; none = ohne Bestätigung.
    confirm_mode: Mapped[str] = mapped_column(String(10), nullable=False, default="write")
    # Freigegebene Werkzeuge (None = alle).
    allowed_tools: Mapped[list[str] | None] = mapped_column(JSON)
    timeout_seconds: Mapped[int] = mapped_column(Integer, nullable=False, default=60)
    # Über den MCP-Zugang von OpenBuchhaltung weiterreichen: off, read (nur lesende), all.
    proxy_mode: Mapped[str] = mapped_column(
        String(10), nullable=False, default="off", server_default="off"
    )
    tools_cache: Mapped[list[Any] | None] = mapped_column(JSON)
    server_info: Mapped[dict[str, Any] | None] = mapped_column(JSON)
    tools_refreshed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    tools_checked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    last_error: Mapped[str | None] = mapped_column(String(500))
    is_active: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)
    created_by: Mapped[str] = mapped_column(String(120), nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=lambda: datetime.now(timezone.utc)
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=lambda: datetime.now(timezone.utc)
    )

    tenant: Mapped[Tenant | None] = relationship()
    credentials: Mapped[list[McpCredential]] = relationship(
        back_populates="server", cascade="all, delete-orphan"
    )


class McpCredential(Base):
    """Zugang zu einem MCP-Server: zentral (``user_id`` leer) oder je Benutzer.

    ``secret_encrypted`` enthält das Token bzw. die OAuth-Tokens samt Client-Angaben
    für den Refresh (verschlüsseltes JSON). Eine laufende OAuth-Anmeldung hält
    ``auth_state`` (Rücksprung) und ``pending_encrypted`` (PKCE-Verifier) fest, ohne
    einen bestehenden Zugang vorher zu verwerfen.
    """

    __tablename__ = "mcp_credential"
    __table_args__ = (
        UniqueConstraint("server_id", "user_id", name="uq_mcp_credential_server_user"),
        UniqueConstraint("auth_state", name="uq_mcp_credential_auth_state"),
        # Höchstens ein zentraler Zugang je Server (NULL zählt im Unique-Constraint nicht).
        Index(
            "uq_mcp_credential_global",
            "server_id",
            unique=True,
            sqlite_where=text("user_id IS NULL"),
            postgresql_where=text("user_id IS NULL"),
        ),
        CheckConstraint("kind IN ('token', 'oauth')", name="ck_mcp_credential_kind"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    server_id: Mapped[int] = mapped_column(
        ForeignKey("mcp_server.id", ondelete="CASCADE"), nullable=False
    )
    user_id: Mapped[int | None] = mapped_column(ForeignKey("user.id", ondelete="CASCADE"))
    kind: Mapped[str] = mapped_column(String(10), nullable=False)
    secret_encrypted: Mapped[str | None] = mapped_column(Text)
    secret_last4: Mapped[str | None] = mapped_column(String(4))
    expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    last_error: Mapped[str | None] = mapped_column(String(500))
    auth_state: Mapped[str | None] = mapped_column(String(64))
    auth_started_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    auth_started_by_id: Mapped[int | None] = mapped_column(
        ForeignKey("user.id", ondelete="SET NULL")
    )
    pending_encrypted: Mapped[str | None] = mapped_column(Text)
    connected_by: Mapped[str | None] = mapped_column(String(120))
    connected_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    last_used_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=lambda: datetime.now(timezone.utc)
    )

    server: Mapped[McpServer] = relationship(back_populates="credentials")
    user: Mapped[User | None] = relationship(foreign_keys=[user_id])


class ChatConversation(Base):
    """Eine KI-Chat-Unterhaltung eines Benutzers im Kontext einer Gesellschaft."""

    __tablename__ = "chat_conversation"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    tenant_id: Mapped[int] = mapped_column(
        ForeignKey("tenant.id", ondelete="CASCADE"), nullable=False
    )
    company_id: Mapped[int] = mapped_column(
        ForeignKey("company.id", ondelete="CASCADE"), nullable=False
    )
    # Bei API-Aufrufen mit globalem Token gibt es keinen Benutzer.
    user_id: Mapped[int | None] = mapped_column(ForeignKey("user.id", ondelete="CASCADE"))
    title: Mapped[str] = mapped_column(String(200), nullable=False, default="Neue Unterhaltung")
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=lambda: datetime.now(timezone.utc)
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=lambda: datetime.now(timezone.utc)
    )

    messages: Mapped[list[ChatMessage]] = relationship(
        back_populates="conversation",
        cascade="all, delete-orphan",
        order_by="ChatMessage.id",
    )


class ChatMessage(Base):
    """Eine Nachricht innerhalb einer KI-Chat-Unterhaltung.

    ``tool_calls`` protokolliert die vom Assistenten ausgeführten MCP-Tool-Aufrufe
    (Name, Argumente, gekürztes Ergebnis); ``attachments`` die Metadaten und den
    extrahierten Text hochgeladener Dateien.
    """

    __tablename__ = "chat_message"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    conversation_id: Mapped[int] = mapped_column(
        ForeignKey("chat_conversation.id", ondelete="CASCADE"), nullable=False, index=True
    )
    role: Mapped[str] = mapped_column(String(20), nullable=False)  # "user" | "assistant"
    content: Mapped[str] = mapped_column(Text, nullable=False, default="")
    tool_calls: Mapped[list[Any] | None] = mapped_column(JSON)
    attachments: Mapped[list[Any] | None] = mapped_column(JSON)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=lambda: datetime.now(timezone.utc)
    )

    conversation: Mapped[ChatConversation] = relationship(back_populates="messages")


class CompanyKnowledgeSource(Base):
    """Quelle des Firmenwissens einer Gesellschaft (ADR-004).

    Eine Richtlinie, Arbeitsanweisung, Systemanleitung, Stammdatenliste oder Notiz.
    ``source_key`` ist der stabile Schlüssel aus dem Wissenspaket (oder manuell
    vergeben), ``package_key`` das Paket, aus dem die Quelle zuletzt kam. Quellen werden
    nicht gelöscht, sondern deaktiviert (``is_active``, Grund in ``inactive_reason``); das
    Original bleibt außerhalb von OpenBuchhaltung maßgeblich, ``content_sha256`` hält seine
    Prüfsumme fest.
    """

    __tablename__ = "company_knowledge_source"
    __table_args__ = (
        UniqueConstraint(
            "company_id", "source_key", name="uq_company_knowledge_source_key"
        ),
        CheckConstraint(
            "authority IN ('binding', 'reference', 'historical', 'unverified')",
            name="ck_company_knowledge_source_authority",
        ),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    tenant_id: Mapped[int] = mapped_column(
        ForeignKey("tenant.id", ondelete="CASCADE"), nullable=False
    )
    company_id: Mapped[int] = mapped_column(
        ForeignKey("company.id", ondelete="CASCADE"), nullable=False
    )
    source_key: Mapped[str] = mapped_column(String(120), nullable=False)
    title: Mapped[str] = mapped_column(String(255), nullable=False)
    origin: Mapped[str | None] = mapped_column(String(500))
    content_sha256: Mapped[str | None] = mapped_column(String(64))
    document_kind: Mapped[str | None] = mapped_column(String(80))
    source_version: Mapped[str | None] = mapped_column(String(80))
    source_date: Mapped[date | None] = mapped_column(Date)
    valid_from: Mapped[date | None] = mapped_column(Date)
    valid_to: Mapped[date | None] = mapped_column(Date)
    authority: Mapped[str] = mapped_column(String(20), nullable=False, default="unverified")
    note: Mapped[str | None] = mapped_column(Text)
    is_active: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)
    # Warum inaktiv: entfallen im Paket (Import darf reaktivieren) oder manuell.
    inactive_reason: Mapped[str | None] = mapped_column(String(80))
    package_key: Mapped[str | None] = mapped_column(String(120))
    package_revision: Mapped[str | None] = mapped_column(String(80))
    created_by: Mapped[str] = mapped_column(String(120), nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=lambda: datetime.now(timezone.utc)
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=lambda: datetime.now(timezone.utc)
    )

    excerpts: Mapped[list[CompanyKnowledgeExcerpt]] = relationship(
        back_populates="source", order_by="CompanyKnowledgeExcerpt.id"
    )


class CompanyKnowledgeExcerpt(Base):
    """Auszug aus einer Quelle mit Fundstelle (Seite, Abschnitt, Blatt/Zeilen)."""

    __tablename__ = "company_knowledge_excerpt"
    __table_args__ = (
        UniqueConstraint(
            "company_id", "excerpt_key", name="uq_company_knowledge_excerpt_key"
        ),
        Index("ix_company_knowledge_excerpt_source", "source_id"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    tenant_id: Mapped[int] = mapped_column(
        ForeignKey("tenant.id", ondelete="CASCADE"), nullable=False
    )
    company_id: Mapped[int] = mapped_column(
        ForeignKey("company.id", ondelete="CASCADE"), nullable=False
    )
    source_id: Mapped[int] = mapped_column(
        ForeignKey("company_knowledge_source.id", ondelete="CASCADE"), nullable=False
    )
    excerpt_key: Mapped[str] = mapped_column(String(160), nullable=False)
    locator: Mapped[str] = mapped_column(String(255), nullable=False, default="")
    content: Mapped[str] = mapped_column(Text, nullable=False)
    content_sha256: Mapped[str] = mapped_column(String(64), nullable=False)
    is_active: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)
    package_key: Mapped[str | None] = mapped_column(String(120))
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=lambda: datetime.now(timezone.utc)
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=lambda: datetime.now(timezone.utc)
    )

    source: Mapped[CompanyKnowledgeSource] = relationship(back_populates="excerpts")


class CompanyKnowledgeEntry(Base):
    """Wissenseintrag des Firmenwissens: zitierbare Regel oder offene Frage (ADR-004).

    ``status``: ``draft`` (Entwurf, nicht freigegeben) → ``approved`` (von einem Menschen
    freigegeben) → ``retired`` (ausgemustert). Importierte und von Obi vorgeschlagene
    Einträge sind immer Entwürfe. ``review_reason`` markiert einen Prüfbedarf (z. B.
    geänderte Quelle), ``review_due`` die Wiedervorlage. Einträge wirken nur über das
    Modell; durchsetzbare Regeln sind Richtlinien (Stufe 2).
    """

    __tablename__ = "company_knowledge_entry"
    __table_args__ = (
        UniqueConstraint("company_id", "entry_key", name="uq_company_knowledge_entry_key"),
        CheckConstraint(
            "status IN ('draft', 'approved', 'retired')",
            name="ck_company_knowledge_entry_status",
        ),
        CheckConstraint(
            "kind IN ('knowledge', 'open_question')",
            name="ck_company_knowledge_entry_kind",
        ),
        Index("ix_company_knowledge_entry_company_status", "company_id", "status"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    tenant_id: Mapped[int] = mapped_column(
        ForeignKey("tenant.id", ondelete="CASCADE"), nullable=False
    )
    company_id: Mapped[int] = mapped_column(
        ForeignKey("company.id", ondelete="CASCADE"), nullable=False
    )
    entry_key: Mapped[str] = mapped_column(String(120), nullable=False)
    kind: Mapped[str] = mapped_column(String(20), nullable=False, default="knowledge")
    topic: Mapped[str | None] = mapped_column(String(80))
    title: Mapped[str] = mapped_column(String(255), nullable=False)
    content: Mapped[str] = mapped_column(Text, nullable=False)
    source_id: Mapped[int | None] = mapped_column(
        ForeignKey("company_knowledge_source.id", ondelete="SET NULL")
    )
    locator: Mapped[str | None] = mapped_column(String(255))
    status: Mapped[str] = mapped_column(String(20), nullable=False, default="draft")
    review_due: Mapped[date | None] = mapped_column(Date)
    review_note: Mapped[str | None] = mapped_column(Text)
    review_reason: Mapped[str | None] = mapped_column(String(255))
    content_sha256: Mapped[str] = mapped_column(String(64), nullable=False)
    package_key: Mapped[str | None] = mapped_column(String(120))
    proposed_by: Mapped[str] = mapped_column(String(120), nullable=False)
    approved_by: Mapped[str | None] = mapped_column(String(120))
    approved_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=lambda: datetime.now(timezone.utc)
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=lambda: datetime.now(timezone.utc)
    )

    source: Mapped[CompanyKnowledgeSource | None] = relationship()


class CompanyKnowledgeUpload(Base):
    """Hochgeladene Unterlage fürs Firmenwissen samt Verarbeitungsauftrag (ADR-004).

    Textgewinnung und KI-Zusammenfassung dauern mit lokalen Modellen Minuten; sie laufen
    deshalb wie der Belegabgleich in einem Thread des Workers, der Stand liegt hier.
    ``status``: ``running``, dann ``done`` (mit Quelle, Auszügen und Eintrag als Entwurf)
    oder ``failed`` (mit ``error``; die Datei bleibt, der Auftrag lässt sich wiederholen).
    ``source_fields`` sind die beim Hochladen genannten Angaben zur Quelle, ``updated_at``
    ist das Lebenszeichen des Auftrags.
    """

    __tablename__ = "company_knowledge_upload"
    __table_args__ = (
        CheckConstraint(
            "status IN ('running', 'done', 'failed')",
            name="ck_company_knowledge_upload_status",
        ),
        Index("ix_company_knowledge_upload_file", "company_id", "file_sha256"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    tenant_id: Mapped[int] = mapped_column(
        ForeignKey("tenant.id", ondelete="CASCADE"), nullable=False
    )
    company_id: Mapped[int] = mapped_column(
        ForeignKey("company.id", ondelete="CASCADE"), nullable=False
    )
    file_name: Mapped[str] = mapped_column(String(255), nullable=False)
    mime_type: Mapped[str] = mapped_column(String(120), nullable=False)
    file_sha256: Mapped[str] = mapped_column(String(64), nullable=False)
    file_size_bytes: Mapped[int] = mapped_column(Integer, nullable=False)
    storage_key: Mapped[str] = mapped_column(String(500), nullable=False)
    source_fields: Mapped[dict[str, Any]] = mapped_column(JSON, nullable=False, default=dict)
    status: Mapped[str] = mapped_column(String(20), nullable=False, default="running")
    progress: Mapped[str | None] = mapped_column(String(120))
    error: Mapped[str | None] = mapped_column(Text)
    source_id: Mapped[int | None] = mapped_column(
        ForeignKey("company_knowledge_source.id", ondelete="SET NULL")
    )
    entry_id: Mapped[int | None] = mapped_column(
        ForeignKey("company_knowledge_entry.id", ondelete="SET NULL")
    )
    created_by: Mapped[str] = mapped_column(String(120), nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=lambda: datetime.now(timezone.utc)
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=lambda: datetime.now(timezone.utc)
    )
    finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))

    source: Mapped[CompanyKnowledgeSource | None] = relationship()
    entry: Mapped[CompanyKnowledgeEntry | None] = relationship()


CASH_ENTRY_RECEIPT = "receipt"
CASH_ENTRY_PAYMENT = "payment"
CASH_ENTRY_OPENING = "opening"
CASH_ENTRY_DIFFERENCE = "difference"
CASH_ENTRY_REVERSAL = "reversal"
CASH_ENTRY_TYPES = (
    CASH_ENTRY_RECEIPT,
    CASH_ENTRY_PAYMENT,
    CASH_ENTRY_OPENING,
    CASH_ENTRY_DIFFERENCE,
    CASH_ENTRY_REVERSAL,
)
CASH_DIRECTION_IN = "in"
CASH_DIRECTION_OUT = "out"


class CashBook(Base):
    """Eine Kasse der Gesellschaft, gebunden an genau ein Aktivkonto (ADR-007).

    ``last_entry_number`` ist der Nummernkreis der Kasse: Die Zeile wird beim Erfassen
    mit ``FOR UPDATE`` gesperrt, dadurch sind Nummer, Vorgänger-Hash und Bestand je Kasse
    serialisiert und die Nummern lückenlos (ein Rollback nimmt auch den Zähler zurück).
    """

    __tablename__ = "cash_book"
    __table_args__ = (
        UniqueConstraint("company_id", "account_id", name="uq_cash_book_company_account"),
        UniqueConstraint("company_id", "name", name="uq_cash_book_company_name"),
        CheckConstraint("last_entry_number >= 0", name="ck_cash_book_entry_number"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    tenant_id: Mapped[int] = mapped_column(
        ForeignKey("tenant.id", ondelete="CASCADE"), nullable=False
    )
    company_id: Mapped[int] = mapped_column(
        ForeignKey("company.id", ondelete="CASCADE"), nullable=False
    )
    account_id: Mapped[int] = mapped_column(
        ForeignKey("account.id", ondelete="RESTRICT"), nullable=False
    )
    name: Mapped[str] = mapped_column(String(120), nullable=False)
    is_active: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)
    last_entry_number: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    created_by: Mapped[str] = mapped_column(String(120), nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=lambda: datetime.now(timezone.utc)
    )

    account: Mapped[Account] = relationship()


class CashEntry(Base):
    """Eintrag im Kassenbuch: fortlaufend, verkettet und unveränderbar (DB-Trigger).

    ``amount`` ist immer positiv, ``direction`` sagt, ob der Bestand steigt (``in``) oder
    sinkt (``out``); ein Differenz- oder Storno-Eintrag kann beides sein. Nur ein
    Anfangsbestand, den das Konto schon trägt, hat keine Buchung und kein Gegenkonto.
    """

    __tablename__ = "cash_entry"
    __table_args__ = (
        UniqueConstraint("cash_book_id", "entry_number", name="uq_cash_entry_book_number"),
        # Ein Eintrag lässt sich höchstens einmal stornieren.
        UniqueConstraint("reversal_of_id", name="uq_cash_entry_reversal_of"),
        CheckConstraint("entry_number > 0", name="ck_cash_entry_number_positive"),
        CheckConstraint("amount > 0", name="ck_cash_entry_amount_positive"),
        CheckConstraint("balance_after >= 0", name="ck_cash_entry_balance_non_negative"),
        CheckConstraint(
            "entry_type IN ('receipt', 'payment', 'opening', 'difference', 'reversal')",
            name="ck_cash_entry_type",
        ),
        CheckConstraint("direction IN ('in', 'out')", name="ck_cash_entry_direction"),
        CheckConstraint(
            "(entry_type = 'reversal' AND reversal_of_id IS NOT NULL) OR "
            "(entry_type <> 'reversal' AND reversal_of_id IS NULL)",
            name="ck_cash_entry_reversal_link",
        ),
        CheckConstraint(
            "entry_type = 'opening' OR journal_entry_id IS NOT NULL",
            name="ck_cash_entry_journal_entry",
        ),
        Index("ix_cash_entry_book_date", "cash_book_id", "entry_date"),
        Index("ix_cash_entry_journal_entry", "journal_entry_id"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    tenant_id: Mapped[int] = mapped_column(
        ForeignKey("tenant.id", ondelete="CASCADE"), nullable=False
    )
    company_id: Mapped[int] = mapped_column(
        ForeignKey("company.id", ondelete="CASCADE"), nullable=False
    )
    cash_book_id: Mapped[int] = mapped_column(
        ForeignKey("cash_book.id", ondelete="RESTRICT"), nullable=False
    )
    entry_number: Mapped[int] = mapped_column(Integer, nullable=False)
    entry_date: Mapped[date] = mapped_column(Date, nullable=False)
    entry_type: Mapped[str] = mapped_column(String(20), nullable=False)
    direction: Mapped[str] = mapped_column(String(3), nullable=False)
    amount: Mapped[Decimal] = mapped_column(Numeric(14, 2), nullable=False)
    description: Mapped[str] = mapped_column(String(255), nullable=False)
    contra_account_id: Mapped[int | None] = mapped_column(
        ForeignKey("account.id", ondelete="RESTRICT")
    )
    tax_code_id: Mapped[int | None] = mapped_column(
        ForeignKey("tax_code.id", ondelete="RESTRICT")
    )
    partner_id: Mapped[int | None] = mapped_column(
        ForeignKey("business_partner.id", ondelete="RESTRICT")
    )
    document_id: Mapped[int | None] = mapped_column(
        ForeignKey("document.id", ondelete="RESTRICT")
    )
    journal_entry_id: Mapped[int | None] = mapped_column(
        ForeignKey("journal_entry.id", ondelete="RESTRICT")
    )
    balance_after: Mapped[Decimal] = mapped_column(Numeric(14, 2), nullable=False)
    reversal_of_id: Mapped[int | None] = mapped_column(
        ForeignKey("cash_entry.id", ondelete="RESTRICT")
    )
    created_by: Mapped[str] = mapped_column(String(120), nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    hash_version: Mapped[int] = mapped_column(Integer, nullable=False, default=1)
    previous_hash: Mapped[str] = mapped_column(String(64), nullable=False)
    content_hash: Mapped[str] = mapped_column(String(64), nullable=False)

    cash_book: Mapped[CashBook] = relationship()
    contra_account: Mapped[Account | None] = relationship()
    tax_code: Mapped[TaxCode | None] = relationship()
    partner: Mapped[BusinessPartner | None] = relationship()
    document: Mapped[Document | None] = relationship()
    journal_entry: Mapped[JournalEntry | None] = relationship()
    reversal_of: Mapped[CashEntry | None] = relationship(remote_side="CashEntry.id")


class CashClosing(Base):
    """Tagesabschluss (Kassensturz): unveränderbar, sperrt alle Tage bis ``closing_date``.

    ``difference`` ist gezählt minus Soll; ist sie nicht null, verweist
    ``difference_entry_id`` auf den Eintrag, der sie gebucht hat.
    """

    __tablename__ = "cash_closing"
    __table_args__ = (
        UniqueConstraint("cash_book_id", "closing_date", name="uq_cash_closing_book_date"),
        CheckConstraint("expected_balance >= 0", name="ck_cash_closing_expected"),
        CheckConstraint("counted_balance >= 0", name="ck_cash_closing_counted"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    tenant_id: Mapped[int] = mapped_column(
        ForeignKey("tenant.id", ondelete="CASCADE"), nullable=False
    )
    company_id: Mapped[int] = mapped_column(
        ForeignKey("company.id", ondelete="CASCADE"), nullable=False
    )
    cash_book_id: Mapped[int] = mapped_column(
        ForeignKey("cash_book.id", ondelete="RESTRICT"), nullable=False
    )
    closing_date: Mapped[date] = mapped_column(Date, nullable=False)
    expected_balance: Mapped[Decimal] = mapped_column(Numeric(14, 2), nullable=False)
    counted_balance: Mapped[Decimal] = mapped_column(Numeric(14, 2), nullable=False)
    difference: Mapped[Decimal] = mapped_column(Numeric(14, 2), nullable=False)
    difference_entry_id: Mapped[int | None] = mapped_column(
        ForeignKey("cash_entry.id", ondelete="RESTRICT")
    )
    created_by: Mapped[str] = mapped_column(String(120), nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=lambda: datetime.now(timezone.utc)
    )

    cash_book: Mapped[CashBook] = relationship()
    difference_entry: Mapped[CashEntry | None] = relationship()


# Art einer manuellen Konsolidierungsbuchung (ADR-008).
CONSOLIDATION_KIND_CAPITAL = "capital"
CONSOLIDATION_KIND_OTHER = "other"
CONSOLIDATION_ADJUSTMENT_KINDS = (CONSOLIDATION_KIND_CAPITAL, CONSOLIDATION_KIND_OTHER)


class ConsolidationGroup(Base):
    """Gruppe von Gesellschaften eines Mandanten für die konsolidierte Auswertung.

    Die Auswertung rechnet aus den Büchern der Mitglieder; Konsolidierungsbuchungen
    stehen nie in den Büchern der einzelnen Gesellschaften (ADR-008).
    """

    __tablename__ = "consolidation_group"
    __table_args__ = (
        UniqueConstraint("tenant_id", "name", name="uq_consolidation_group_tenant_name"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    tenant_id: Mapped[int] = mapped_column(
        ForeignKey("tenant.id", ondelete="CASCADE"), nullable=False
    )
    name: Mapped[str] = mapped_column(String(120), nullable=False)
    parent_company_id: Mapped[int] = mapped_column(
        ForeignKey("company.id", ondelete="CASCADE"), nullable=False
    )
    is_active: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)
    created_by: Mapped[str] = mapped_column(String(120), nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=lambda: datetime.now(timezone.utc)
    )

    parent_company: Mapped[Company] = relationship(foreign_keys=[parent_company_id])
    members: Mapped[list[ConsolidationMember]] = relationship(
        back_populates="group", cascade="all, delete-orphan", order_by="ConsolidationMember.id"
    )
    adjustments: Mapped[list[ConsolidationAdjustment]] = relationship(
        back_populates="group",
        cascade="all, delete-orphan",
        order_by="(ConsolidationAdjustment.adjustment_date, ConsolidationAdjustment.id)",
    )


class ConsolidationMember(Base):
    """Gesellschaft in einer Gruppe: Beteiligungsquote und Einbeziehungszeitraum."""

    __tablename__ = "consolidation_member"
    __table_args__ = (
        UniqueConstraint("group_id", "company_id", name="uq_consolidation_member_group_company"),
        CheckConstraint(
            "ownership_percent > 0 AND ownership_percent <= 100",
            name="ck_consolidation_member_ownership",
        ),
        CheckConstraint(
            "included_from IS NULL OR included_to IS NULL OR included_from <= included_to",
            name="ck_consolidation_member_included_range",
        ),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    group_id: Mapped[int] = mapped_column(
        ForeignKey("consolidation_group.id", ondelete="CASCADE"), nullable=False
    )
    company_id: Mapped[int] = mapped_column(
        ForeignKey("company.id", ondelete="CASCADE"), nullable=False
    )
    ownership_percent: Mapped[Decimal] = mapped_column(
        Numeric(5, 2), nullable=False, default=Decimal("100.00")
    )
    included_from: Mapped[date | None] = mapped_column(Date)
    included_to: Mapped[date | None] = mapped_column(Date)

    group: Mapped[ConsolidationGroup] = relationship(back_populates="members")
    company: Mapped[Company] = relationship(foreign_keys=[company_id])


class ConsolidationAdjustment(Base):
    """Manuelle Konsolidierungsbuchung; zählt nur in der Auswertung der Gruppe."""

    __tablename__ = "consolidation_adjustment"
    __table_args__ = (
        CheckConstraint(
            "kind IN ('capital', 'other')", name="ck_consolidation_adjustment_kind"
        ),
        Index("ix_consolidation_adjustment_group_date", "group_id", "adjustment_date"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    tenant_id: Mapped[int] = mapped_column(
        ForeignKey("tenant.id", ondelete="CASCADE"), nullable=False
    )
    group_id: Mapped[int] = mapped_column(
        ForeignKey("consolidation_group.id", ondelete="CASCADE"), nullable=False
    )
    adjustment_date: Mapped[date] = mapped_column(Date, nullable=False)
    kind: Mapped[str] = mapped_column(String(20), nullable=False)
    description: Mapped[str] = mapped_column(String(255), nullable=False)
    created_by: Mapped[str] = mapped_column(String(120), nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=lambda: datetime.now(timezone.utc)
    )

    group: Mapped[ConsolidationGroup] = relationship(back_populates="adjustments")
    lines: Mapped[list[ConsolidationAdjustmentLine]] = relationship(
        back_populates="adjustment",
        cascade="all, delete-orphan",
        order_by="ConsolidationAdjustmentLine.line_number",
    )


class ConsolidationAdjustmentLine(Base):
    """Zeile einer Konsolidierungsbuchung; bezieht sich auf die Kontonummer.

    Bezeichnung und Kontoart werden bei der Erfassung festgehalten, damit die Zeile
    auch einzuordnen bleibt, wenn die Gesellschaft mit dem Konto die Gruppe verlässt.
    """

    __tablename__ = "consolidation_adjustment_line"
    __table_args__ = (
        UniqueConstraint(
            "adjustment_id", "line_number", name="uq_consolidation_adjustment_line_number"
        ),
        CheckConstraint(
            "debit_amount >= 0 AND credit_amount >= 0",
            name="ck_consolidation_adjustment_line_non_negative",
        ),
        CheckConstraint(
            "(debit_amount > 0 AND credit_amount = 0) OR (credit_amount > 0 AND debit_amount = 0)",
            name="ck_consolidation_adjustment_line_one_sided",
        ),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    adjustment_id: Mapped[int] = mapped_column(
        ForeignKey("consolidation_adjustment.id", ondelete="CASCADE"), nullable=False
    )
    line_number: Mapped[int] = mapped_column(Integer, nullable=False)
    account_code: Mapped[str] = mapped_column(String(20), nullable=False)
    account_name: Mapped[str] = mapped_column(String(255), nullable=False)
    account_type: Mapped[str] = mapped_column(String(30), nullable=False)
    debit_amount: Mapped[Decimal] = mapped_column(
        Numeric(14, 2), nullable=False, default=Decimal("0.00")
    )
    credit_amount: Mapped[Decimal] = mapped_column(
        Numeric(14, 2), nullable=False, default=Decimal("0.00")
    )

    adjustment: Mapped[ConsolidationAdjustment] = relationship(back_populates="lines")


class PaymentAdvice(Base):
    """Zahlungsavis eines Kunden: Auslesen, Zuordnung zu offenen Posten, Ausgleich.

    Ein Kunde oder Zentralregulierer zahlt mehrere Rechnungen in einer Summe und schickt dazu
    ein Avis mit Positionen und Abzügen (Skonto, Delkredere, Bonus …). Die KI schreibt die
    Positionen je Seite wörtlich ab (``extraction``), das Programm prüft die Abschrift, ordnet
    sie den offenen Posten zu und erklärt die Differenzen (``result`` mit Ampel). Der Ausgleich
    bucht den Bankumsatz gegen die Posten und die Abzüge (``journal_entry_id``).

    ``status``: ``running`` (Auslesen im Hintergrund), ``ready`` (Vorschlag liegt vor),
    ``failed`` (``error`` nennt den Grund), ``applied`` (gebucht).
    """

    __tablename__ = "payment_advice"
    __table_args__ = (
        CheckConstraint(
            "status IN ('running', 'ready', 'failed', 'applied')",
            name="ck_payment_advice_status",
        ),
        CheckConstraint(
            "traffic_light IS NULL OR traffic_light IN ('green', 'yellow', 'red')",
            name="ck_payment_advice_traffic_light",
        ),
        Index("ix_payment_advice_company", "company_id", "id"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    tenant_id: Mapped[int] = mapped_column(
        ForeignKey("tenant.id", ondelete="CASCADE"), nullable=False
    )
    company_id: Mapped[int] = mapped_column(
        ForeignKey("company.id", ondelete="CASCADE"), nullable=False
    )
    document_id: Mapped[int] = mapped_column(
        ForeignKey("document.id", ondelete="RESTRICT"), nullable=False, index=True
    )
    status: Mapped[str] = mapped_column(String(20), nullable=False, default="running")
    error: Mapped[str | None] = mapped_column(Text)
    # Kopfdaten aus dem Avis (vom Programm geprüft).
    payer: Mapped[str | None] = mapped_column(String(255))
    advice_number: Mapped[str | None] = mapped_column(String(120))
    payment_date: Mapped[date | None] = mapped_column(Date)
    currency_code: Mapped[str | None] = mapped_column(String(3))
    total_amount: Mapped[Decimal | None] = mapped_column(Numeric(14, 2))
    traffic_light: Mapped[str | None] = mapped_column(String(10))
    partner_id: Mapped[int | None] = mapped_column(
        ForeignKey("business_partner.id", ondelete="SET NULL")
    )
    # Abschrift der KI je Seite und Ergebnis der Zuordnung (Positionen, Hinweise).
    extraction: Mapped[dict | None] = mapped_column(JSON)
    result: Mapped[dict | None] = mapped_column(JSON)
    bank_transaction_id: Mapped[int | None] = mapped_column(
        ForeignKey("bank_transaction.id", ondelete="SET NULL")
    )
    journal_entry_id: Mapped[int | None] = mapped_column(
        ForeignKey("journal_entry.id", ondelete="SET NULL")
    )
    created_by: Mapped[str] = mapped_column(String(120), nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=lambda: datetime.now(timezone.utc)
    )
    finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    applied_by: Mapped[str | None] = mapped_column(String(120))
    applied_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))

    document: Mapped[Document] = relationship()
    partner: Mapped[BusinessPartner | None] = relationship()
    bank_transaction: Mapped[BankTransaction | None] = relationship()
    journal_entry: Mapped[JournalEntry | None] = relationship()


class DocumentSignature(Base):
    """Unterschriftsanforderung zu einem Beleg über Documenso (ADR-014).

    ``document_id`` ist die versandte Fassung, ``signed_document_id`` das unterschriebene PDF,
    das nach Abschluss als neue Belegversion abgelegt wird. ``recipients`` hält je Unterzeichner
    Name, E-Mail, Reihenfolge und Stand; die persönlichen Signaturlinks werden nie gespeichert.

    ``status``: ``sending`` (wird übergeben), ``draft`` (Entwurf in Documenso, Felder werden dort
    platziert), ``pending`` (versandt), ``completed``, ``rejected``, ``cancelled``, ``failed``.
    """

    __tablename__ = "document_signature"
    __table_args__ = (
        CheckConstraint(
            "status IN ('sending', 'draft', 'pending', 'completed', 'rejected', "
            "'cancelled', 'failed')",
            name="ck_document_signature_status",
        ),
        CheckConstraint(
            "placement IN ('signature_page', 'draft')", name="ck_document_signature_placement"
        ),
        UniqueConstraint("external_id", name="uq_document_signature_external_id"),
        Index("ix_document_signature_company", "company_id", "id"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    tenant_id: Mapped[int] = mapped_column(
        ForeignKey("tenant.id", ondelete="CASCADE"), nullable=False
    )
    company_id: Mapped[int] = mapped_column(
        ForeignKey("company.id", ondelete="CASCADE"), nullable=False
    )
    document_id: Mapped[int] = mapped_column(
        ForeignKey("document.id", ondelete="RESTRICT"), nullable=False, index=True
    )
    signed_document_id: Mapped[int | None] = mapped_column(
        ForeignKey("document.id", ondelete="RESTRICT"), index=True
    )
    # Eigene Kennung beim Dienst; der Webhook findet darüber die Anforderung wieder.
    external_id: Mapped[str] = mapped_column(String(64), nullable=False)
    envelope_id: Mapped[str | None] = mapped_column(String(100))
    editor_url: Mapped[str | None] = mapped_column(String(500))
    status: Mapped[str] = mapped_column(String(20), nullable=False, default="sending")
    placement: Mapped[str] = mapped_column(String(20), nullable=False, default="signature_page")
    sequential: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    title: Mapped[str] = mapped_column(String(200), nullable=False)
    message: Mapped[str | None] = mapped_column(Text)
    recipients: Mapped[list] = mapped_column(JSON, nullable=False)
    error: Mapped[str | None] = mapped_column(Text)
    created_by: Mapped[str] = mapped_column(String(120), nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=lambda: datetime.now(timezone.utc)
    )
    checked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))

    document: Mapped[Document] = relationship(foreign_keys=[document_id])
    signed_document: Mapped[Document | None] = relationship(foreign_keys=[signed_document_id])


class DocumensoSettings(Base):
    """Anbindung an Documenso, vom Administrator in der Verwaltung gepflegt (ADR-014).

    Genau eine Zeile für die ganze Installation. Gesetzte ``DOCUMENSO_*``-Umgebungsvariablen
    gehen vor; die Rangfolge steht in :mod:`app.services.documenso_settings`. API-Token und
    Webhook-Geheimnis liegen nur Fernet-verschlüsselt vor.
    """

    __tablename__ = "documenso_settings"
    __table_args__ = (CheckConstraint("id = 1", name="ck_documenso_settings_single_row"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True, default=1)
    base_url: Mapped[str | None] = mapped_column(String(500))
    public_url: Mapped[str | None] = mapped_column(String(500))
    api_token_encrypted: Mapped[str | None] = mapped_column(Text)
    webhook_secret_encrypted: Mapped[str | None] = mapped_column(Text)
    updated_by: Mapped[str] = mapped_column(String(120), nullable=False)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=lambda: datetime.now(timezone.utc)
    )


class Agent(Base):
    """Agent einer Gesellschaft: ein Auftrag, den die KI eigenständig abarbeitet (ADR-017).

    Vordefinierte Agenten stehen im Code (:mod:`app.services.agent_catalog`); ihre Zeile
    (``template_key``) entsteht erst, wenn jemand sie startet, plant oder ergänzt, und
    ``instructions`` enthält dann nur die eigenen Ergänzungen. Eigene Agenten
    (``template_key`` leer) tragen den ganzen Auftrag selbst. ``schedule_user_id`` ist, wer
    den Zeitplan eingeschaltet hat: Mit dessen Rechten und KI-Zugang laufen geplante Läufe.
    Gelöschte Agenten bleiben wegen ihrer Läufe erhalten (``deleted_at``).
    """

    __tablename__ = "agent"
    __table_args__ = (
        CheckConstraint(
            "schedule IN ('none', 'daily', 'weekly', 'monthly')", name="ck_agent_schedule"
        ),
        UniqueConstraint("company_id", "template_key", name="uq_agent_company_template"),
        Index("ix_agent_next_run_at", "next_run_at"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    tenant_id: Mapped[int] = mapped_column(
        ForeignKey("tenant.id", ondelete="CASCADE"), nullable=False
    )
    company_id: Mapped[int] = mapped_column(
        ForeignKey("company.id", ondelete="CASCADE"), nullable=False
    )
    template_key: Mapped[str | None] = mapped_column(String(40))
    name: Mapped[str] = mapped_column(String(80), nullable=False)
    description: Mapped[str] = mapped_column(String(300), nullable=False, default="")
    instructions: Mapped[str] = mapped_column(Text, nullable=False, default="")
    # Werkzeuggruppen des KI-Chats (CHAT_TOOL_GROUPS), die der Agent von Anfang an sieht.
    tool_groups: Mapped[list[Any]] = mapped_column(JSON, nullable=False, default=list)
    # Aus: Der Agent berichtet nur und bekommt keine schreibenden Werkzeuge zu sehen.
    allow_proposals: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)
    schedule: Mapped[str] = mapped_column(String(10), nullable=False, default="none")
    schedule_weekday: Mapped[int | None] = mapped_column(Integer)  # 0 = Montag
    schedule_day: Mapped[int | None] = mapped_column(Integer)  # 1 bis 28
    schedule_time: Mapped[str | None] = mapped_column(String(5))  # HH:MM, Europe/Berlin
    schedule_user_id: Mapped[int | None] = mapped_column(
        ForeignKey("user.id", ondelete="SET NULL")
    )
    next_run_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    created_by: Mapped[str] = mapped_column(String(120), nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=lambda: datetime.now(timezone.utc)
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=lambda: datetime.now(timezone.utc)
    )
    deleted_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))

    schedule_user: Mapped[User | None] = relationship()


class AgentRun(Base):
    """Ein Lauf eines Agenten: Bericht, protokollierte Werkzeugaufrufe und Vorschläge.

    Der Lauf arbeitet in einem Hintergrund-Thread bzw. im Dienst ``agents``; jeder Worker
    liest den Stand hier. ``heartbeat_at`` ist das letzte Lebenszeichen, an dem ein mit
    seinem Prozess untergegangener Lauf erkannt wird.
    """

    __tablename__ = "agent_run"
    __table_args__ = (
        CheckConstraint(
            "status IN ('running', 'done', 'failed', 'cancelled')", name="ck_agent_run_status"
        ),
        CheckConstraint("trigger IN ('manual', 'schedule')", name="ck_agent_run_trigger"),
        Index("ix_agent_run_company", "company_id", "id"),
        # Je Agent höchstens ein Lauf gleichzeitig, auch über mehrere Worker hinweg.
        Index(
            "uq_agent_run_running",
            "agent_id",
            unique=True,
            postgresql_where=text("status = 'running'"),
            sqlite_where=text("status = 'running'"),
        ),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    tenant_id: Mapped[int] = mapped_column(
        ForeignKey("tenant.id", ondelete="CASCADE"), nullable=False
    )
    company_id: Mapped[int] = mapped_column(
        ForeignKey("company.id", ondelete="CASCADE"), nullable=False
    )
    agent_id: Mapped[int] = mapped_column(
        ForeignKey("agent.id", ondelete="CASCADE"), nullable=False
    )
    agent_name: Mapped[str] = mapped_column(String(80), nullable=False)
    trigger: Mapped[str] = mapped_column(String(10), nullable=False, default="manual")
    status: Mapped[str] = mapped_column(String(10), nullable=False, default="running")
    user_id: Mapped[int | None] = mapped_column(ForeignKey("user.id", ondelete="SET NULL"))
    started_by: Mapped[str] = mapped_column(String(120), nullable=False)
    progress: Mapped[str | None] = mapped_column(String(200))
    report: Mapped[str | None] = mapped_column(Text)
    error: Mapped[str | None] = mapped_column(Text)
    tool_calls: Mapped[list[Any] | None] = mapped_column(JSON)
    cancel_requested: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=lambda: datetime.now(timezone.utc)
    )
    heartbeat_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=lambda: datetime.now(timezone.utc)
    )
    finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))

    agent: Mapped[Agent] = relationship()
    proposals: Mapped[list[AgentProposal]] = relationship(
        back_populates="run", cascade="all, delete-orphan", order_by="AgentProposal.id"
    )


class AgentProposal(Base):
    """Eine vom Agenten vorgeschlagene Änderung; ausgeführt wird sie erst nach Freigabe.

    ``status``: ``open`` → ``executing`` → ``done`` oder ``failed`` (erneut freigebbar),
    ``rejected`` (abgelehnt) oder ``superseded`` (ein neuerer Lauf hat neu geprüft).
    ``executing`` ist die Sperre gegen doppeltes Ausführen.
    """

    __tablename__ = "agent_proposal"
    __table_args__ = (
        CheckConstraint(
            "status IN ('open', 'executing', 'done', 'failed', 'rejected', 'superseded')",
            name="ck_agent_proposal_status",
        ),
        Index("ix_agent_proposal_run", "run_id"),
        Index("ix_agent_proposal_company_status", "company_id", "status"),
        Index("ix_agent_proposal_agent_status", "agent_id", "status"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    tenant_id: Mapped[int] = mapped_column(
        ForeignKey("tenant.id", ondelete="CASCADE"), nullable=False
    )
    company_id: Mapped[int] = mapped_column(
        ForeignKey("company.id", ondelete="CASCADE"), nullable=False
    )
    agent_id: Mapped[int] = mapped_column(
        ForeignKey("agent.id", ondelete="CASCADE"), nullable=False
    )
    run_id: Mapped[int] = mapped_column(
        ForeignKey("agent_run.id", ondelete="CASCADE"), nullable=False
    )
    tool_name: Mapped[str] = mapped_column(String(80), nullable=False)
    arguments: Mapped[dict[str, Any]] = mapped_column(JSON, nullable=False, default=dict)
    reason: Mapped[str | None] = mapped_column(Text)
    status: Mapped[str] = mapped_column(String(12), nullable=False, default="open")
    result_text: Mapped[str | None] = mapped_column(Text)
    decided_by: Mapped[str | None] = mapped_column(String(120))
    decided_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=lambda: datetime.now(timezone.utc)
    )

    run: Mapped[AgentRun] = relationship(back_populates="proposals")
