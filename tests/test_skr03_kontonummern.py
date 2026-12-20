"""SKR03-Nummern der Vorlage und der Wissensdateien gegen den DATEV-Kontenrahmen 2026.

Die Referenz ``tests/fixtures/skr03_kontonummern.txt`` enthält nur Nummern (erzeugt mit
``tools/datev_kontonummern.py``); der DATEV-Text ist urheberrechtlich geschützt und steht
nicht im Repository. Sie deckt reservierte und nicht vergebene Nummern auf. Dass eine
Nummer auch das Richtige bezeichnet, sichern die Stichworte in ``EXPECTED_KEYWORDS`` für
Konten, die hier früher falsch standen.
"""

from __future__ import annotations

import csv
import re
import sys
from pathlib import Path

import pytest
from sqlalchemy import create_engine, select
from sqlalchemy.orm import Session

from app import create_app
from app.auth import hash_password
from app.services.account_chart_check import NONSTANDARD_SKR03_ACCOUNTS, check_account_chart
from app.services.account_chart_import import (
    BUNDLED_ACCOUNT_CHART_FILES,
    import_bundled_account_chart,
)
from app.services.knowledge import KNOWLEDGE_DIR
from domain.models import Account, Base, Company, Tenant, User

ROOT = Path(__file__).resolve().parents[1]
REFERENCE_FILE = ROOT / "tests" / "fixtures" / "skr03_kontonummern.txt"

# Dateien, deren vierstellige Zahlen durchweg SKR03-Konten sind.
SKR03_FILES = ("kompakt-skr03.md", "kontenrahmen-skr03.md")
# Dateien nur mit SKR04-Nummern.
SKR04_FILES = ("kompakt-skr04.md", "kontenrahmen-skr04.md")

# Nennt die Nummern der alten Vorlage ausdrücklich als Ausnahme.
OLD_TEMPLATE_SENTENCE = re.compile(r"Kontenpläne aus der alten mitgelieferten SKR03-Vorlage[^\n]*")
YEAR = re.compile(r"\b(?:Rechtsstand: \d{4}-\d{2}|SKR03 20\d{2} \(Art\.)")

# Nummer → Stichwort der Bezeichnung in kontenrahmen-skr03.md (eigene Kurzfassung).
EXPECTED_KEYWORDS = {
    "0300": "Andere Anlagen",
    "0871": "Kapital",
    "0956": "Gewerbesteuerrückstellung",
    "1545": "Umsatzsteuer",
    "1748": "Einbehaltungen",
    "1792": "Verrechnungskonten",
    "2020": "Periodenfremde Aufwendungen",
    "2203": "Körperschaftsteuer",
    "2281": "Gewerbesteuer",
    "2520": "Periodenfremde Erträge",
    "2710": "Zuschreibungen",
    "2732": "abgeschriebenen Forderungen",
    "3100": "Fremdleistungen",
    "3400": "Wareneingang",
    "4120": "Gehälter",
    "4130": "soziale Aufwendungen",
    "4195": "Minijobs",
    "4240": "Strom",
    "4632": "Geschenke abzugsfähig",
    "4637": "Geschenke nicht abzugsfähig",
    "4673": "Fahrtkosten",
    "4674": "Verpflegungsmehraufwand",
    "4676": "Übernachtungsaufwand",
    "8603": "Sonstige betriebliche Erträge",
    "8960": "unfertige Erzeugnisse",
    "8980": "fertige Erzeugnisse",
}

# Kontenstand nach einem Import der bis Dezember 2026 ausgelieferten skr03.csv.
OLD_SKR03_TEMPLATE = (
    ("1000", "Kasse", "asset"),
    ("1200", "Bank", "asset"),
    ("1360", "Geldtransit", "asset"),
    ("1400", "Forderungen aus Lieferungen und Leistungen", "asset"),
    ("1576", "Abziehbare Vorsteuer 19 %", "asset"),
    ("1571", "Abziehbare Vorsteuer 7 %", "asset"),
    ("1600", "Verbindlichkeiten aus Lieferungen und Leistungen", "liability"),
    ("1776", "Umsatzsteuer 19 %", "liability"),
    ("1771", "Umsatzsteuer 7 %", "liability"),
    ("1800", "Privatentnahmen", "equity"),
    ("1890", "Privateinlagen", "equity"),
    ("2000", "Anlagevermögen", "asset"),
    ("2150", "Aufwendungen aus Kursdifferenzen", "expense"),
    ("2400", "Forderungsverluste", "expense"),
    ("2600", "Sonstige betriebliche Erträge", "income"),
    ("2660", "Erträge aus Kursdifferenzen", "income"),
    ("3000", "Rohstoffe und Hilfsstoffe", "expense"),
    ("3200", "Wareneingang", "expense"),
    ("3400", "Fremdleistungen", "expense"),
    ("4100", "Löhne und Gehälter", "expense"),
    ("4120", "Soziale Abgaben", "expense"),
    ("4200", "Miete und Nebenkosten", "expense"),
    ("4300", "Strom", "expense"),
    ("4400", "Versicherungen", "expense"),
    ("4600", "Werbekosten", "expense"),
    ("4800", "Reparaturen und Instandhaltung", "expense"),
    ("4900", "Sonstige betriebliche Aufwendungen", "expense"),
    ("4970", "Nebenkosten des Geldverkehrs", "expense"),
    ("6000", "Aufwendungen für bezogene Leistungen", "expense"),
    ("6200", "Abschreibungen auf Sachanlagen", "expense"),
    ("8400", "Erlöse 19 % USt", "income"),
    ("8300", "Erlöse 7 % USt", "income"),
    ("0860", "Gewinnvortrag vor Verwendung", "equity"),
)
OLD_TEMPLATE_HINTS = {
    "2000": "0300",
    "2600": "8603",
    "3400": "3100",
    "4120": "4130",
    "4300": "4240",
    "4400": "4360",
    "6000": "3100",
    "6200": "4830",
}


def _reference() -> set[str]:
    numbers: set[str] = set()
    for line in REFERENCE_FILE.read_text(encoding="utf-8").splitlines():
        if not line or line.startswith("#"):
            continue
        assert re.fullmatch(r"\d{4}(-\d{4})?", line), line
        start, _, end = line.partition("-")
        numbers.update(f"{number:04d}" for number in range(int(start), int(end or start) + 1))
    return numbers


def _all_numbers(text: str) -> set[str]:
    """Alle vierstelligen Zahlen einer reinen SKR03-Datei, ohne Jahresangaben."""
    text = YEAR.sub(" ", OLD_TEMPLATE_SENTENCE.sub(" ", text))
    return set(re.findall(r"(?<![\d.,])\d{4}(?![\d]|er\b)", text))


def _skr03_numbers_of_pairs(text: str) -> set[str]:
    """SKR03-Nummern aus gemischten Texten: „SKR03 4650“ und die erste Zahl in „4650/6640“."""
    numbers: set[str] = set()
    for group in re.findall(r"SKR03 (\d{4}(?:[/–]\d{4})*)(?!\d)", text):
        numbers.update(re.findall(r"\d{4}", group))
    rest = re.sub(r"SKR0[34] \d{4}(?:[/–]\d{4})*", " ", text)
    for first, second in re.findall(r"(?<!\d)(\d{4})/(\d{4})(?!\d)", rest):
        if not (first.startswith("20") and second.startswith("20")):  # 2028/2029: Jahre
            numbers.add(first)
    return numbers


def _knowledge(name: str) -> str:
    return (KNOWLEDGE_DIR / name).read_text(encoding="utf-8")


@pytest.fixture()
def session() -> Session:
    engine = create_engine("sqlite+pysqlite:///:memory:")
    Base.metadata.create_all(engine)
    with Session(engine) as test_session:
        yield test_session


def _company(session: Session, rows=()) -> Company:
    tenant = Tenant(name="SKR03 Mandant")
    company = Company(tenant=tenant, name="SKR03 GmbH", currency_code="EUR")
    session.add_all([tenant, company])
    session.flush()
    session.add_all(
        Account(
            tenant_id=tenant.id,
            company_id=company.id,
            code=code,
            name=name,
            account_type=account_type,
        )
        for code, name, account_type in rows
    )
    session.commit()
    return company


def _chart_rows(session: Session, company: Company) -> dict[str, tuple[str, str]]:
    return {
        account.code: (account.name, account.account_type)
        for account in session.execute(
            select(Account).where(Account.company_id == company.id)
        ).scalars()
    }


# --- Referenzliste -------------------------------------------------------------


def test_reference_lists_assigned_numbers_only() -> None:
    numbers = _reference()
    assert len(numbers) > 1500
    assert {"0300", "1200", "1792", "3400", "4120", "8400", "8603", "8955", "9000"} <= numbers
    # Reserviert, nicht vergeben oder nur als Bereich ausgewiesen.
    assert not {"1300", "1370", "2000", "2500", "4400", "6000", "6200", "8000", "8600"} & numbers


def test_tool_reads_numbers_ranges_and_functions(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.syspath_prepend(str(ROOT / "tools"))
    sys.modules.pop("datev_kontonummern", None)
    import datev_kontonummern

    text = "\n".join(
        [
            "F 1000 Testkonto A",
            "R 1001 ",
            "AM 1300 Testkonto B",
            "-09 ",
            "c 1400 Testkonto C",
            "5000 ",
            "-5999 ",
            "1500 (zur freien Verfügung)",
        ]
    )
    monkeypatch.setattr(datev_kontonummern, "_text", lambda pdf: text)

    numbers = datev_kontonummern.account_numbers(Path("unbenutzt.pdf"))

    assert datev_kontonummern.as_ranges(numbers) == ["1000", "1300-1309", "1400"]


# --- Vorlage und Wissensdateien ------------------------------------------------


def test_bundled_skr03_has_datev_numbers(session: Session) -> None:
    company = _company(session)
    report = import_bundled_account_chart(session=session, company_id=company.id, chart="skr03")

    assert report.error_rows == 0
    assert report.imported_rows == report.total_rows == 32
    rows = _chart_rows(session, company)
    assert set(rows) <= _reference()
    expected = {
        "0300": ("Andere Anlagen, Betriebs- und Geschäftsausstattung", "asset"),
        "1000": ("Kasse", "asset"),
        "1200": ("Bank", "asset"),
        "3100": ("Fremdleistungen", "expense"),
        "4130": ("Gesetzliche soziale Aufwendungen", "expense"),
        "4240": ("Gas, Strom, Wasser", "expense"),
        "4360": ("Versicherungen", "expense"),
        "8400": ("Erlöse 19 % USt", "income"),
        "8603": ("Sonstige betriebliche Erträge", "income"),
    }
    assert {code: rows[code] for code in expected} == expected
    assert not {"2000", "2600", "3400", "4120", "4300", "4400", "6000", "6200"} & set(rows)


@pytest.mark.parametrize("name", SKR03_FILES)
def test_skr03_knowledge_uses_assigned_numbers(name: str) -> None:
    numbers = _all_numbers(_knowledge(name))
    assert len(numbers) > 100
    assert sorted(numbers - _reference()) == []


def test_mixed_knowledge_uses_assigned_skr03_numbers() -> None:
    reference = _reference()
    found: dict[str, set[str]] = {
        path.name: _skr03_numbers_of_pairs(path.read_text(encoding="utf-8"))
        for path in sorted(KNOWLEDGE_DIR.glob("*.md"))
        if path.name not in (*SKR03_FILES, *SKR04_FILES)
    }
    assert len(set().union(*found.values())) > 100
    wrong = {name: sorted(numbers - reference) for name, numbers in found.items()}
    assert {name: numbers for name, numbers in wrong.items() if numbers} == {}


def test_number_extraction_finds_wrong_numbers() -> None:
    text = "Rechtsstand: 2026-10\nKonto 1370, 1210–1290; die 8900er-Konten (SKR03 2026 (Art.)"
    assert _all_numbers(text) == {"1370", "1210", "1290"}
    mixed = "Reise (SKR03 4660–4668 / SKR04 6650–6668), 4673/6673, SKR04 7600/7608, WJ 2028/2029"
    assert _skr03_numbers_of_pairs(mixed) == {"4660", "4668", "4673"}


@pytest.mark.parametrize(("code", "keyword"), sorted(EXPECTED_KEYWORDS.items()))
def test_skr03_knowledge_names_account(code: str, keyword: str) -> None:
    assert re.search(
        rf"(?<!\d){code}\b[^\d;]*{re.escape(keyword)}", _knowledge("kontenrahmen-skr03.md")
    )


# --- Gesellschaften mit der alten Vorlage --------------------------------------


def test_check_hints_at_old_skr03_template(session: Session) -> None:
    company = _company(session, OLD_SKR03_TEMPLATE)
    before = _chart_rows(session, company)

    result = check_account_chart(session=session, company_id=company.id)

    # Nur Hinweise, kein Befund; die Prüfung ändert nichts.
    assert result["ok"] is True
    assert result["skr04_markers"] == []
    assert result["dominant_chart"] == "skr03"
    hints = {row["code"]: row for row in result["nonstandard_skr03_accounts"]}
    assert {code: row["skr03_code"] for code, row in hints.items()} == OLD_TEMPLATE_HINTS
    assert {row["skr03_status"] for row in hints.values()} == {"missing"}
    assert hints["4120"]["skr03_meaning"] == "Gehälter"
    assert len(result["warnings"]) == 1
    assert _chart_rows(session, company) == before


def test_reimport_keeps_old_accounts_and_adds_datev_numbers(session: Session) -> None:
    company = _company(session, OLD_SKR03_TEMPLATE)
    before = _chart_rows(session, company)

    import_bundled_account_chart(session=session, company_id=company.id, chart="skr03")

    rows = _chart_rows(session, company)
    assert {code: rows[code] for code in before} == before
    assert set(rows) - set(before) == {"0300", "3100", "4130", "4240", "4360", "4830", "8603"}
    result = check_account_chart(session=session, company_id=company.id)
    assert {row["skr03_status"] for row in result["nonstandard_skr03_accounts"]} == {"present"}


def test_check_stays_silent_for_skr04_numbers(session: Session) -> None:
    # „Strom“ auf 4300 in einem sonst nach SKR04 gegliederten eigenen Kontenplan.
    company = _company(
        session,
        (
            ("4300", "Erlöse Strom", "income"),
            ("4400", "Erlöse 19 % USt", "income"),
            ("6000", "Löhne und Gehälter", "expense"),
            ("6300", "Sonstige betriebliche Aufwendungen", "expense"),
        ),
    )
    result = check_account_chart(session=session, company_id=company.id)
    assert result["nonstandard_skr03_accounts"] == []
    assert result["dominant_chart"] is None
    assert result["warnings"] == []


def test_check_targets_are_assigned_numbers() -> None:
    reference = _reference()
    assert {entry.skr03_code for entry in NONSTANDARD_SKR03_ACCOUNTS} <= reference
    with BUNDLED_ACCOUNT_CHART_FILES["skr03"].open(encoding="utf-8", newline="") as stream:
        names = {row["code"]: row["name"] for row in csv.DictReader(stream)}
    for code, target in OLD_TEMPLATE_HINTS.items():
        entry = next(entry for entry in NONSTANDARD_SKR03_ACCOUNTS if entry.code == code)
        assert (entry.skr03_code, names[target]) == (target, entry.skr03_name)


def test_accounts_page_shows_hints_for_old_template(tmp_path: Path) -> None:
    app = create_app(
        {"TESTING": True, "DATABASE_URL": f"sqlite+pysqlite:///{tmp_path / 'skr03.db'}"}
    )
    with app.extensions["db_session_factory"]() as db_session:
        db_session.add(
            User(username="admin", password_hash=hash_password("admin123"), role="Admin")
        )
        company_id = _company(db_session, OLD_SKR03_TEMPLATE).id
    client = app.test_client()
    client.post("/auth/login", data={"username": "admin", "password": "admin123"})

    page = client.get("/konten", query_string={"company_id": company_id}).data.decode()
    assert "Vorherrschender Kontenrahmen: <strong>SKR03</strong>" in page
    assert "Konten nach Nummernbereich und Kontoart" in page
    assert "8 Hinweise" in page
    assert "4130 – Gesetzliche soziale Aufwendungen" in page
