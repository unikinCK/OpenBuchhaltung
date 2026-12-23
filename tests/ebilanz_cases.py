"""Erfundene Buchhaltungen für die Tests der E-Bilanz."""

from __future__ import annotations

from datetime import date
from decimal import Decimal

from app.services.ebilanz import propose_e_balance_sheet
from app.services.ebilanz_taxonomy import account_ranges
from app.services.fixed_assets import (
    FixedAssetInput,
    create_fixed_asset,
    dispose_fixed_asset,
    post_depreciation,
)
from app.services.journal_entries import (
    JournalEntryInput,
    JournalLineInput,
    create_journal_entry,
)
from domain.models import Account, Company, FiscalYear, Tenant

# Kontonummern je Rolle: (SKR03, SKR04, Bezeichnung, Kontoart).
ACCOUNTS = {
    "machines": ("0210", "0440", "Maschinen", "asset"),
    "office": ("0420", "0650", "Büroeinrichtung", "asset"),
    "shares": ("0510", "0820", "Beteiligungen", "asset"),
    "software_own": ("0044", "0144", "Selbst geschaffene Software", "asset"),
    "receivables": ("1400", "1200", "Forderungen aus Lieferungen und Leistungen", "asset"),
    "input_tax": ("1576", "1406", "Abziehbare Vorsteuer 19 %", "asset"),
    "cash": ("1000", "1600", "Kasse", "asset"),
    "bank": ("1200", "1800", "Bank", "asset"),
    "capital": ("0800", "2900", "Gezeichnetes Kapital", "equity"),
    "retained": ("0860", "2970", "Gewinnvortrag vor Verwendung", "equity"),
    "legal_reserve": ("0846", "2930", "Gesetzliche Rücklage", "equity"),
    "capital_reserve": ("0840", "2920", "Kapitalrücklage", "equity"),
    "tax_accrual": ("0963", "3040", "Körperschaftsteuerrückstellung", "liability"),
    "loss_accrual": ("0976", "3092", "Rückstellungen für drohende Verluste", "liability"),
    "payables": ("1600", "3300", "Verbindlichkeiten aus Lieferungen und Leistungen", "liability"),
    "output_tax": ("1776", "3806", "Umsatzsteuer 19 %", "liability"),
    "vat_payments": ("1780", "3820", "Umsatzsteuer-Vorauszahlungen", "liability"),
    "shareholder_loan": ("0730", "3640", "Verbindlichkeiten gegenüber Gesellschaftern",
                         "liability"),
    "revenue": ("8400", "4400", "Erlöse 19 % USt", "revenue"),
    "purchases": ("3400", "5400", "Wareneingang 19 % – „Vorsteuer“", "expense"),
    "salaries": ("4120", "6020", "Gehälter", "expense"),
    "depreciation": ("4830", "6220", "Abschreibungen auf Sachanlagen", "expense"),
    "rent": ("4210", "6310", "Miete & Pacht", "expense"),
    "interest": ("2110", "7310", "Zinsaufwendungen für kurzfristige Verbindlichkeiten",
                 "expense"),
    "corporate_tax": ("2200", "7600", "Körperschaftsteuer", "expense"),
    "reserve_transfer": ("2496", "7765", "Einstellungen in die gesetzliche Rücklage", "expense"),
}


class Books:
    """Eine Gesellschaft mit einem Wirtschaftsjahr und Kurzschreibweise für Buchungen."""

    def __init__(self, db, *, chart: str = "skr03", year: int = 2026, name="Muster GmbH") -> None:
        self.db = db
        self.chart = chart
        self.year = year
        tenant = Tenant(name=f"Mandant {name}")
        db.add(tenant)
        db.flush()
        self.company = Company(
            tenant_id=tenant.id,
            name=name,
            street="Musterstraße 12a",
            postal_code="12345",
            city="Musterstadt",
            tax_number="198/113/10010",
            tax_office_number="9198",
        )
        db.add(self.company)
        db.flush()
        self.accounts: dict[str, Account] = {}
        for key, (skr03, skr04, label, account_type) in ACCOUNTS.items():
            self.accounts[key] = self.account(
                skr03 if chart == "skr03" else skr04, label, account_type
            )
        self.fiscal_year = self.add_year(year)
        db.commit()

    def account(self, code: str, name: str, account_type: str) -> Account:
        account = Account(
            tenant_id=self.company.tenant_id,
            company_id=self.company.id,
            code=code,
            name=name,
            account_type=account_type,
        )
        self.db.add(account)
        self.db.flush()
        return account

    def add_year(self, year: int) -> FiscalYear:
        fiscal_year = FiscalYear(
            tenant_id=self.company.tenant_id,
            company_id=self.company.id,
            label=str(year),
            start_date=date(year, 1, 1),
            end_date=date(year, 12, 31),
        )
        self.db.add(fiscal_year)
        self.db.flush()
        return fiscal_year

    def book(self, day: date, *lines: tuple[str, str | int], text="Buchung") -> None:
        """Bucht ``(Rolle, Betrag)``; positive Beträge im Soll, negative im Haben."""
        create_journal_entry(
            session=self.db,
            payload=JournalEntryInput(
                company_id=self.company.id,
                entry_date=day,
                description=text,
                status="posted",
                changed_by="pytest",
                expand_tax_lines=False,
                lines=[
                    JournalLineInput(
                        account_id=self.accounts[key].id,
                        debit_amount=max(Decimal(amount), Decimal(0)),
                        credit_amount=max(-Decimal(amount), Decimal(0)),
                    )
                    for key, amount in lines
                ],
            ),
        )

    def on(self, month: int, day: int) -> date:
        return date(self.year, month, day)

    def open_with_capital(self) -> None:
        self.book(
            self.on(1, 1), ("bank", "40000"), ("capital", "-25000"), ("retained", "-15000"),
            text="Eröffnungsbilanz",
        )

    def trade(self, *, sales: str, purchases: str, salaries: str) -> None:
        sales_tax = (Decimal(sales) * Decimal("0.19")).quantize(Decimal("0.01"))
        input_tax = (Decimal(purchases) * Decimal("0.19")).quantize(Decimal("0.01"))
        self.book(
            self.on(3, 10), ("receivables", Decimal(sales) + sales_tax),
            ("revenue", -Decimal(sales)), ("output_tax", -sales_tax),
        )
        self.book(
            self.on(4, 10), ("purchases", purchases), ("input_tax", input_tax),
            ("payables", -Decimal(purchases) - input_tax),
        )
        self.book(self.on(5, 10), ("salaries", salaries), ("bank", -Decimal(salaries)))

    def asset(self, number: str, cost: str, day: date, account: str = "machines"):
        return create_fixed_asset(
            session=self.db,
            payload=FixedAssetInput(
                company_id=self.company.id,
                asset_number=number,
                name=f"Anlage {number}",
                acquisition_date=day,
                acquisition_cost=Decimal(cost),
                method="linear",
                useful_life_months=60,
                asset_account_id=self.accounts[account].id,
                depreciation_account_id=self.accounts["depreciation"].id,
                changed_by="pytest",
            ),
        )

    def values(self, **changes) -> dict[str, object]:
        return {
            "legal_form": "gmbh",
            "chart": self.chart,
            "special_cases": [],
            "previous_equity": "40000",
            "distributions": "0",
            "contributions": "0",
        } | changes


def profit(books: Books) -> dict[str, object]:
    """Gewinn, Steuerrückstellung, Forderungen und Umsatzsteuer-Verbindlichkeit."""
    books.open_with_capital()
    books.trade(sales="100000", purchases="30000", salaries="20000")
    books.book(books.on(12, 31), ("corporate_tax", "7500"), ("tax_accrual", "-7500"))
    return books.values()


def loss(books: Books) -> dict[str, object]:
    """Verlust und Bank im Minus."""
    books.open_with_capital()
    books.trade(sales="1000", purchases="5000", salaries="60000.55")
    books.book(books.on(12, 30), ("interest", "120.45"), ("bank", "-120.45"))
    return books.values()


def deficit(books: Books) -> dict[str, object]:
    """Verlust über das Eigenkapital hinaus, finanziert durch ein Gesellschafterdarlehen."""
    books.open_with_capital()
    books.book(books.on(2, 1), ("bank", "50000"), ("shareholder_loan", "-50000"))
    books.trade(sales="1000", purchases="5000", salaries="80000")
    return books.values()


def assets(books: Books) -> dict[str, object]:
    """Anlagevermögen mit Zugang, Abschreibung, Abgang und einer Beteiligung."""
    books.open_with_capital()
    books.book(books.on(2, 1), ("shares", "5000"), ("bank", "-5000"))
    books.book(books.on(1, 2), ("machines", "12000"), ("bank", "-12000"))
    books.book(books.on(1, 2), ("office", "6000"), ("bank", "-6000"))
    first = books.asset("M1", "12000", books.on(1, 2))
    second = books.asset("B1", "6000", books.on(1, 2), "office")
    for asset in (first, second):
        post_depreciation(
            session=books.db, fixed_asset_id=asset.id, fiscal_year=books.year, changed_by="pytest"
        )
    dispose_fixed_asset(
        session=books.db, fixed_asset_id=second.id, disposal_date=books.on(12, 31),
        changed_by="pytest",
    )
    books.trade(sales="50000", purchases="10000", salaries="5000")
    return books.values()


def appropriation(books: Books) -> dict[str, object]:
    """UG: Einstellung in die gesetzliche Rücklage, dazu eine Gewinnausschüttung."""
    values = profit(books)
    books.book(books.on(6, 30), ("retained", "2000"), ("bank", "-2000"), text="Ausschüttung")
    books.book(books.on(12, 31), ("reserve_transfer", "10000"), ("legal_reserve", "-10000"))
    return values | {"legal_form": "ug", "distributions": "2000"}


def founding(books: Books) -> dict[str, object]:
    """Gründungsjahr einer AG: kein Vorjahr, das Kapital ist eine Einlage."""
    books.book(books.on(1, 1), ("bank", "50000"), ("capital", "-50000"))
    books.trade(sales="20000", purchases="4000", salaries="6000")
    books.book(books.on(7, 1), ("bank", "3000"), ("shareholder_loan", "-3000"))
    return books.values(
        legal_form="ag", founded=True, previous_equity="0", contributions="50000"
    )


def every_range(books: Books, side: str) -> dict[str, object]:
    """Je Nummernbereich der Zuordnung ein Konto mit Saldo auf der angegebenen Seite.

    Anlagevermögen, Eigenkapital und Bank gleichen die Buchung aus.
    """
    existing = {account.code for account in books.accounts.values()}
    lines = []
    amount = Decimal("10.01")
    for item in account_ranges(books.chart):
        position = item.debit_position if side == "debit" else item.credit_position
        if item.hint or position is None or item.first in existing:
            continue
        kind = "asset" if position.startswith("bs.") else "expense"
        books.accounts[item.first] = books.account(item.first, f"Konto {item.first}", kind)
        amount += Decimal("0.01")
        lines.append((item.first, amount if side == "debit" else -amount))
    lines.append(("shareholder_loan", -sum(value for _, value in lines) - 100_000))
    books.book(books.on(3, 1), ("bank", "100000"), *lines)
    proposal = propose_e_balance_sheet(
        session=books.db,
        company_id=books.company.id,
        fiscal_year_id=books.fiscal_year.id,
        chart=books.chart,
        legal_form="gmbh",
        founded=True,
    )
    return {"special_cases": []} | proposal["inputs"]


CASES = {
    "profit": profit,
    "loss": loss,
    "deficit": deficit,
    "assets": assets,
    "appropriation": appropriation,
    "founding": founding,
}
