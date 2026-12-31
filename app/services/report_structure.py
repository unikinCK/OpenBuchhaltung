"""Gegliederte Bilanz und GuV: die Konten der Berichte unter den Positionen der Gliederung.

Die Zahlen kommen unverändert aus ``reports`` (Handelsbilanz) oder aus der Überleitung des
Steuerbuchs (Steuerbilanz). Hier entsteht nur die Ordnung: Die Zuordnung der Kontenrahmen zur
E-Bilanz liefert je Konto die Position, deren Oberpositionen die Gruppen. Ein Konto bleibt auf
der Seite seiner Kontoart, auch mit umgekehrtem Saldo – so stimmen die Summen mit den
ungegliederten Berichten überein. Ohne erkennbaren Kontenrahmen wird nach Kontoart gegliedert.

Die Steuerbilanz gibt es nur für ganze Wirtschaftsjahre samt Abschlussbuchungen: Maßgeblich ist
das Wirtschaftsjahr des Stichtags.
"""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Iterable
from datetime import date
from decimal import Decimal
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.services.account_chart_check import detect_company_chart
from app.services.ebilanz_books import AccountBalance, AccountMapper, custom_positions
from app.services.ebilanz_taxonomy import (
    ASSETS,
    BALANCING_ITEM,
    EQUITY,
    LIABILITIES,
    NET_INCOME,
    TAXONOMIES,
    Position,
    account_range,
    ancestors,
    positions,
    taxonomy_for,
)
from app.services.reports import (
    balance_sheet_for_company,
    income_statement_for_company,
)
from app.services.tax_ledger import TaxLedgerError, tax_reconciliation
from domain.models import FiscalYear

ZERO = Decimal("0.00")
COMMERCIAL = "commercial"
TAX = "tax"
BASES = (COMMERCIAL, TAX)

UNASSIGNED = "unassigned"
UNASSIGNED_LABEL = "Nicht zugeordnet"
BALANCING_LABEL = "Steuerlicher Ausgleichsposten"
NET_INCOME_POSITION = f"{EQUITY}.netIncome"
LATENT = "latent"
_EXTRA_GROUPS = {LATENT: "Latente Steuern", UNASSIGNED: UNASSIGNED_LABEL}
# Posten, die es nur in der Handelsbilanz gibt: Die Zuordnung zur E-Bilanz kennt sie nicht.
_COMMERCIAL_ONLY = {
    "intan": "bs.ass.fixAss.intan",
    "drohverlust": "bs.eqLiab.accruals.other",
}
# Nur für Zeilen ohne Konto: Rechtsformabhängige Positionen spielen dort keine Rolle.
_LEGAL_FORM = "gmbh"

# Zwischensummen der Staffelform; alles direkt darunter ist eine Zeile.
_OPERATING = "is.netIncome.regular.operatingTC"
_SUBTOTALS = frozenset(
    {
        NET_INCOME,
        "is.netIncome.eat",
        _OPERATING,
        f"{_OPERATING}.grossTradingProfit",
        "is.netIncome.regular.fin",
    }
)
_FALLBACK_GROUPS = {
    "asset": "Vermögen",
    "equity": "Eigenkapital",
    "liability": "Rückstellungen und Verbindlichkeiten",
}


class ReportStructureError(ValueError):
    """Die gewünschte Sicht lässt sich für diesen Stichtag nicht bilden."""


def parse_basis(raw: object) -> str:
    """``commercial`` (Vorgabe) oder ``tax``; auch die deutschen Kürzel der Oberfläche."""
    value = str(raw or "").strip().lower()
    if value in {"", COMMERCIAL, "hb", "handelsbilanz"}:
        return COMMERCIAL
    if value in {TAX, "stb", "steuerbilanz"}:
        return TAX
    raise ReportStructureError("basis: Möglich sind commercial (Handelsbilanz) und tax.")


# --- Zeilen: Handels- oder Steuerbilanz ---------------------------------------------------------


def _row(source: dict[str, Any], amount: Decimal, commercial: Decimal, account_type: str) -> dict:
    return {
        "account_id": source.get("account_id"),
        "code": source.get("code") or "",
        "name": source["name"],
        "account_type": account_type,
        "amount": amount,
        "commercial": commercial,
        "difference": amount - commercial,
    }


def _plain(rows: Iterable[dict[str, Any]], account_type: str | None = None) -> list[dict]:
    return [
        _row(row, row["amount"], row["amount"], account_type or row["account_type"])
        for row in rows
    ]


def _from_tax(rows: Iterable[dict[str, Any]]) -> list[dict]:
    return [_row(row, row["tax"], row["commercial"], row["account_type"]) for row in rows]


def _fiscal_year_for(session: Session, company_id: int, as_of: date) -> FiscalYear | None:
    return session.scalar(
        select(FiscalYear).where(
            FiscalYear.company_id == company_id,
            FiscalYear.start_date <= as_of,
            FiscalYear.end_date >= as_of,
        )
    )


def _mapper(session: Session, company_id: int, as_of: date) -> AccountMapper | None:
    chart = detect_company_chart(session=session, company_id=company_id)
    if chart is None:
        return None
    fiscal_year = _fiscal_year_for(session, company_id, as_of)
    taxonomy = (fiscal_year and taxonomy_for(fiscal_year.start_date)) or TAXONOMIES[-1]
    return AccountMapper(
        chart=chart,
        version=taxonomy.version,
        legal_form=_LEGAL_FORM,
        custom=custom_positions(session, company_id),
    )


def _tax_report(session: Session, company_id: int, as_of: date) -> dict[str, Any]:
    fiscal_year = _fiscal_year_for(session, company_id, as_of)
    if fiscal_year is None:
        raise ReportStructureError(
            f"Für den {as_of.strftime('%d.%m.%Y')} gibt es kein Wirtschaftsjahr; die "
            "Steuerbilanz gibt es nur für ganze Wirtschaftsjahre."
        )
    try:
        return tax_reconciliation(session, company_id, fiscal_year.id)
    except TaxLedgerError as exc:
        raise ReportStructureError(str(exc)) from exc


# --- Gliederung ---------------------------------------------------------------------------------


def _sum(rows: Iterable[dict], key: str) -> Decimal:
    return sum((row[key] for row in rows), ZERO)


def _amounts(rows: list[dict]) -> dict[str, Decimal]:
    return {key: _sum(rows, key) for key in ("amount", "commercial", "difference")}


def _label(tree: dict[str, Position], path: list[str]) -> str:
    """Bezeichnung der Position, sonst die der nächsten Oberposition mit Bezeichnung."""
    for name in reversed(path):
        if tree[name].label:
            return tree[name].label
    return UNASSIGNED_LABEL


def _position(mapper: AccountMapper, row: dict, root_prefix: str) -> str | None:
    """Position auf der Seite der Kontoart; zuerst für den üblichen Saldo, dann den anderen."""
    if row["account_id"] is None:
        return None
    usual = "debit" if row["account_type"] in {"asset", "expense"} else "credit"
    account = AccountBalance(
        row["account_id"], row["code"], row["name"], row["account_type"], ZERO
    )
    for side in (usual, "credit" if usual == "debit" else "debit"):
        name, _ = mapper.position(account, side)
        if name and name.startswith(root_prefix):
            return name
    return None


def _balance_home(mapper: AccountMapper, row: dict, root: str) -> str:
    """Position, Oberposition oder eigene Gruppe eines Bilanzkontos."""
    name = _position(mapper, row, root)
    if name:
        return name
    found = account_range(mapper.chart, row["code"]) if row["account_id"] else None
    hint = found.hint if found else None
    if hint == LATENT:
        return LATENT
    if _COMMERCIAL_ONLY.get(hint, "").startswith(root):
        return _COMMERCIAL_ONLY[hint]
    # Privatkonten und anderes Eigenkapital ohne Position bleiben beim Eigenkapital.
    if row["account_type"] == "equity" and root == LIABILITIES:
        return EQUITY
    return UNASSIGNED


def _account(row: dict) -> dict:
    return {key: row[key] for key in ("account_id", "code", "name", "amount", "commercial",
                                      "difference")}


def _node(key: str, label: str, rows: list[dict], **extra: Any) -> dict[str, Any]:
    return {"key": key, "label": label, **_amounts(rows), **extra}


def _side(
    rows: list[dict], mapper: AccountMapper | None, root: str, fixed: dict[int, str]
) -> dict[str, Any]:
    """Eine Bilanzseite: Gruppen (z. B. Anlagevermögen), darunter Positionen, darunter Konten.

    ``fixed`` nennt Positionen für Zeilen ohne Konto (Zeilennummer -> Position).
    """
    if mapper is None:
        by_type: dict[str, list[dict]] = defaultdict(list)
        for row in rows:
            by_type[row["account_type"]].append(row)
        groups = [
            _node(kind, label, by_type[kind], positions=[],
                  accounts=[_account(row) for row in by_type[kind]])
            for kind, label in _FALLBACK_GROUPS.items()
            if by_type[kind]
        ]
        return {**_amounts(rows), "groups": groups}

    tree = positions(mapper.version)
    order = {name: index for index, name in enumerate(tree)}
    # Gruppe -> Position (``None``: direkt unter der Gruppe) -> Zeilen.
    grouped: dict[str, dict[str | None, list[dict]]] = defaultdict(lambda: defaultdict(list))
    paths: dict[str, list[str]] = {}
    for index, row in enumerate(rows):
        name = fixed.get(index) or _balance_home(mapper, row, root)
        if name not in tree:
            grouped[name if name in _EXTRA_GROUPS else UNASSIGNED][None].append(row)
            continue
        path = list(reversed(list(ancestors(mapper.version, name))))
        if path[0] != root or len(path) < 2:
            grouped[UNASSIGNED][None].append(row)
            continue
        group = path[1]
        # Der Ausgleichsposten steht für sich, nicht unter dem Jahresergebnis.
        position = name if name == BALANCING_ITEM else (path[2] if len(path) > 2 else None)
        paths[group] = path[:2]
        if position:
            paths[position] = path[:3]
        grouped[group][position].append(row)

    groups = []
    for group in sorted(grouped, key=lambda name: order.get(name, len(order))):
        members = grouped[group]
        every = [row for rows_ in members.values() for row in rows_]
        label = _EXTRA_GROUPS.get(group) or _label(tree, paths[group])
        groups.append(
            _node(
                group,
                label,
                every,
                positions=[
                    _node(
                        name,
                        BALANCING_LABEL if name == BALANCING_ITEM else _label(tree, paths[name]),
                        members[name],
                        accounts=[_account(row) for row in members[name]],
                    )
                    for name in sorted(
                        (name for name in members if name), key=lambda name: order[name]
                    )
                ],
                accounts=[_account(row) for row in members.get(None, [])],
            )
        )
    return {**_amounts(rows), "groups": groups}


def structured_balance_sheet(
    *,
    session: Session,
    company_id: int,
    date_to: date | None = None,
    include_closing_entries: bool = False,
    basis: str = COMMERCIAL,
) -> dict[str, Any]:
    """Bilanz als Aktiva und Passiva mit Gruppen, Positionen und Konten.

    ``basis="tax"`` zeigt die Steuerbilanz zum Ende des Wirtschaftsjahres, in dem der Stichtag
    liegt, immer samt Abschlussbuchungen. ``commercial`` und ``difference`` je Zeile nennen den
    Wert der Handelsbilanz und die Abweichung dazu.
    """
    as_of = date_to or date.today()
    tax_ledger = None
    if basis == TAX:
        report = _tax_report(session, company_id, as_of)
        sheet = report["balance_sheet"]
        assets = _from_tax(sheet["assets"])
        passive = _from_tax(sheet["equity"])
        fixed: dict[int, str] = {}
        accumulated = sheet["not_carried_forward"] + report["result"]["commercial_net_income"]
        if accumulated != ZERO:
            fixed[len(passive)] = NET_INCOME_POSITION
            passive.append(_row({"name": "Jahresergebnis", "code": "P&L"}, accumulated,
                                accumulated, "equity"))
        balancing = report["balancing_item"]["closing"]
        if balancing != ZERO:
            fixed[len(passive)] = BALANCING_ITEM
            passive.append(
                _row({"name": "Unterschiede laut Steuerbuch"}, balancing, ZERO, "equity")
            )
        passive += _from_tax(sheet["liabilities"])
        as_of = report["date_to"]
        period = {
            "as_of": as_of.isoformat(),
            "fiscal_year": report["period_label"],
            "include_closing_entries": True,
        }
        tax_ledger = {
            "enabled": report["enabled"],
            "fiscal_year_id": report["fiscal_year_id"],
            "date_from": report["date_from"].isoformat(),
            "date_to": report["date_to"].isoformat(),
            "closed": report["closing"] is not None,
            "problems": list(report["problems"]),
        }
    else:
        flat = balance_sheet_for_company(
            session=session,
            company_id=company_id,
            date_to=date_to,
            include_closing_entries=include_closing_entries,
        )
        assets = _plain(flat["assets"], "asset")
        passive = _plain(flat["liabilities_and_equity"])
        fixed = {
            index: NET_INCOME_POSITION
            for index, row in enumerate(passive)
            if row["account_id"] is None
        }
        period = flat["period"]

    mapper = _mapper(session, company_id, as_of)
    left = _side(assets, mapper, ASSETS, {})
    right = _side(passive, mapper, LIABILITIES, fixed)
    return {
        "basis": basis,
        "period": period,
        "chart": mapper.chart if mapper else None,
        "tax_ledger": tax_ledger,
        "assets": left,
        "liabilities_and_equity": right,
        "totals": {
            "total_assets": left["amount"],
            "total_liabilities_and_equity": right["amount"],
            "difference": left["amount"] - right["amount"],
            "is_balanced": left["amount"] == right["amount"],
        },
    }


# --- GuV in Staffelform -------------------------------------------------------------------------


def _signed(rows: Iterable[dict], sign: int) -> list[dict]:
    """Zeilen als Beitrag zum Ergebnis: Erträge positiv, Aufwendungen negativ."""
    return [
        {**row, **{key: sign * row[key] for key in ("amount", "commercial", "difference")}}
        for row in rows
    ]


def _line(key: str, label: str, rows: list[dict]) -> dict[str, Any]:
    return _node(key, label, rows, kind="position", accounts=[_account(row) for row in rows])


def _staffel(rows: list[dict], mapper: AccountMapper) -> list[dict[str, Any]]:
    tree = positions(mapper.version)
    children: dict[str, list[str]] = defaultdict(list)
    for name, position in tree.items():
        if position.parent:
            children[position.parent].append(name)

    by_line: dict[str, list[dict]] = defaultdict(list)
    for row in rows:
        name = _position(mapper, row, "is.")
        line = None
        while name is not None and name in tree:
            if tree[name].parent in _SUBTOTALS and name not in _SUBTOTALS:
                line = name
                break
            name = tree[name].parent
        by_line[line or UNASSIGNED].append(row)

    def walk(node: str) -> tuple[list[dict[str, Any]], list[dict]]:
        lines: list[dict[str, Any]] = []
        covered: list[dict] = []
        parts = 0
        for child in children[node]:
            if child in _SUBTOTALS:
                below, below_rows = walk(child)
                if below:
                    lines += below
                    covered += below_rows
                    parts += 1
            elif child in by_line:
                lines.append(_line(child, _label(tree, [child]), by_line[child]))
                covered += by_line[child]
                parts += 1
        if node != NET_INCOME and parts >= 2:
            lines.append(_node(node, _label(tree, [node]), covered, kind="subtotal"))
        return lines, covered

    lines, _ = walk(NET_INCOME)
    if by_line[UNASSIGNED]:
        lines.append(_line(UNASSIGNED, UNASSIGNED_LABEL, by_line[UNASSIGNED]))
    return lines


def structured_income_statement(
    *,
    session: Session,
    company_id: int,
    date_from: date | None = None,
    date_to: date | None = None,
    include_closing_entries: bool = False,
    basis: str = COMMERCIAL,
) -> dict[str, Any]:
    """GuV in Staffelform: Zeilen mit ihren Konten, Zwischensummen und das Jahresergebnis.

    Beträge sind Beiträge zum Ergebnis (Aufwendungen negativ). ``basis="tax"`` zeigt das
    steuerliche Ergebnis des Wirtschaftsjahres, in dem ``date_to`` liegt.
    """
    tax_ledger = None
    if basis == TAX:
        report = _tax_report(session, company_id, date_to or date_from or date.today())
        statement = report["income_statement"]
        revenues, expenses = _from_tax(statement["revenues"]), _from_tax(statement["expenses"])
        date_from, date_to = report["date_from"], report["date_to"]
        period = {
            "date_from": date_from.isoformat(),
            "date_to": date_to.isoformat(),
            "include_closing_entries": True,
            "fiscal_year": report["period_label"],
        }
        tax_ledger = {"enabled": report["enabled"], "fiscal_year_id": report["fiscal_year_id"]}
    else:
        flat = income_statement_for_company(
            session=session,
            company_id=company_id,
            date_from=date_from,
            date_to=date_to,
            include_closing_entries=include_closing_entries,
        )
        revenues = _plain(flat["revenues"], "revenue")
        expenses = _plain(flat["expenses"], "expense")
        period = flat["period"]

    rows = _signed(revenues, 1) + _signed(expenses, -1)
    mapper = _mapper(session, company_id, date_to or date_from or date.today())
    if mapper is None:
        lines = [
            _line(key, label, part)
            for key, label, part in (
                ("revenues", "Erträge", rows[: len(revenues)]),
                ("expenses", "Aufwendungen", rows[len(revenues):]),
            )
            if part
        ]
    else:
        lines = _staffel(rows, mapper)
    lines.append(_node(NET_INCOME, "Jahresergebnis", rows, kind="total"))
    return {
        "basis": basis,
        "period": period,
        "chart": mapper.chart if mapper else None,
        "tax_ledger": tax_ledger,
        "lines": lines,
        "totals": {
            "total_revenue": _sum(revenues, "amount"),
            "total_expense": _sum(expenses, "amount"),
            "net_income": _sum(rows, "amount"),
        },
    }
