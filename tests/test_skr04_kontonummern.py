"""SKR04-Nummern der Vorlage und der Wissensdateien gegen den DATEV-Kontenrahmen 2026.

Gegenstück zu ``test_skr03_kontonummern.py``. Die Referenz
``tests/fixtures/skr04_kontonummern.txt`` enthält nur Nummern (erzeugt mit
``tools/datev_kontonummern.py``). Sie deckt reservierte und nicht vergebene Nummern auf.
Dass eine Nummer auch das Richtige bezeichnet, sichern ``EXPECTED_KEYWORDS`` und
``EXPECTED_PAIRS`` für Konten, die hier früher falsch standen.
"""

from __future__ import annotations

import csv
import re
import sys
from pathlib import Path

import pytest

from app.services.account_chart_import import BUNDLED_ACCOUNT_CHART_FILES
from app.services.knowledge import KNOWLEDGE_DIR

ROOT = Path(__file__).resolve().parents[1]
FIXTURES = ROOT / "tests" / "fixtures"

# Dateien, deren vierstellige Zahlen durchweg SKR04-Konten sind.
SKR04_FILES = ("kompakt-skr04.md", "kontenrahmen-skr04.md")
# Dateien nur mit SKR03-Nummern.
SKR03_FILES = ("kompakt-skr03.md", "kontenrahmen-skr03.md")

YEAR = re.compile(r"\b(?:Rechtsstand: \d{4}-\d{2}|SKR04 20\d{2} \(Art\.)")
# Umrechnungszeile „Kasse 1000 → 1600“: links SKR03, rechts SKR04.
CONVERSION = re.compile(r"(?<!\d)(\d{4}) → (\d{4})(?!\d)")

# Nummer → Stichwort der Bezeichnung in kontenrahmen-skr04.md (eigene Kurzfassung).
EXPECTED_KEYWORDS = {
    "0250": "Fabrikbauten",
    "0260": "Andere Bauten",
    "0280": "Außenanlagen",
    "0300": "Wohnbauten",
    "0460": "Maschinengebundene Werkzeuge",
    "0635": "Geschäftsausstattung",
    "0640": "Ladeneinrichtung",
    "1260": "verbundene Unternehmen",
    "1370": "Durchlaufende Posten",
    "1420": "Umsatzsteuer-Vorauszahlungen",
    "1436": "letzter Abnehmer",
    "1486": "Verrechnungskonto Gewinnermittlung",
    "1510": "Wertpapiere",
    "1700": "Bank",
    "2000": "Festkapital",
    "2001": "fester Anteil",
    "2011": "variabler Anteil",
    "2050": "Kommanditkapital",
    "2070": "Gesellschafter-Darlehen",
    "2130": "Unentgeltliche Wertabgaben",
    "2150": "Privatsteuern",
    "2200": "Sonderausgaben beschränkt",
    "2230": "Sonderausgaben unbeschränkt",
    "2250": "Spenden",
    "2280": "Außergewöhnliche Belastungen",
    "2300": "Grundstücksaufwand",
    "2350": "Grundstücksertrag",
    "2981": "Steuerfreie Rücklagen",
    "2998": "Zuschüsse",
    "3035": "Gewerbesteuerrückstellung",
    "3065": "Passive latente Steuern",
    "3074": "Personalkosten",
    "3079": "Urlaubsrückstellungen",
    "3090": "Gewährleistungen",
    "3151": "Restlaufzeit bis 1 Jahr",
    "3160": "Restlaufzeit 1–5 Jahre",
    "3170": "Restlaufzeit über 5 Jahre",
    "3400": "verbundenen Unternehmen",
    "3510": "Gesellschaftern",
    "3560": "Darlehen",
    "3725": "Einbehaltungen",
    "3790": "Gehaltsverrechnungskonto",
    "4560": "Provisionsumsätze",
    "4800": "Bestandsveränderungen fertige",
    "4810": "Bestandsveränderungen unfertige",
    "4925": "abgeschriebenen Forderungen",
    "4930": "Auflösung von Rückstellungen",
    "4960": "Periodenfremde Erträge",
    "4975": "Investitionszuschüsse",
    "5769": "Erhaltene Boni",
    "5885": "Roh-, Hilfs- und Betriebsstoffe",
    "6040": "Pauschale Steuer für Aushilfen",
    "6060": "soziale Aufwendungen lohnsteuerpflichtig",
    "6069": "Pauschale Steuer auf sonstige Bezüge",
    "6090": "Fahrtkostenerstattung",
    "6100": "Soziale Abgaben",
    "6140": "Altersversorgung",
    "6160": "Unterstützung",
    "6170": "Sonstige soziale Abgaben",
    "6205": "Firmenwert",
    "6210": "Außerplanmäßige Abschreibungen auf immaterielle",
    "6241": "Sonderabschreibungen",
    "6278": "Waren",
    "6312": "doppelte Haushaltsführung",
    "6318": "Pachtnebenkosten",
    "6625": "Geschenke",
    "6672": "nicht abziehbarer Anteil",
    "6673": "Fahrtkosten",
    "6674": "Verpflegungsmehraufwand",
    "6680": "Übernachtungsaufwand",
    "6968": "nicht abziehbare Aufwendungen",
    "7010": "Finanzanlagevermögens",
    "7020": "Dividendenerträge",
    "7105": "§ 233a AO",
    "7603": "Körperschaftsteuer für Vorjahre",
    "7604": "Körperschaftsteuererstattungen",
    "7641": "Gewerbesteuernachzahlungen",
}

# SKR03-Nummer → SKR04-Nummer für Paare, deren SKR04-Hälfte vergeben, aber falsch war.
EXPECTED_PAIRS = {"1810": "2150", "2735": "4930", "4145": "6060", "4149": "6069"}


def _reference(chart: str) -> set[str]:
    numbers: set[str] = set()
    path = FIXTURES / f"{chart}_kontonummern.txt"
    for line in path.read_text(encoding="utf-8").splitlines():
        if not line or line.startswith("#"):
            continue
        assert re.fullmatch(r"\d{4}(-\d{4})?", line), line
        start, _, end = line.partition("-")
        numbers.update(f"{number:04d}" for number in range(int(start), int(end or start) + 1))
    return numbers


def _all_numbers(text: str) -> set[str]:
    """Alle SKR04-Nummern einer reinen SKR04-Datei, ohne Jahre und SKR03-Hälften."""
    text = CONVERSION.sub(r"→ \2", YEAR.sub(" ", text))
    return set(re.findall(r"(?<![\d.,])\d{4}(?![\d]|er\b)", text))


def _pairs(text: str) -> set[tuple[str, str]]:
    """Paare SKR03/SKR04: „4650/6640“ und „SKR03 4653/4140 / SKR04 6643/6130“."""
    pairs: set[tuple[str, str]] = set()
    group = r"(\d{4}(?:/\d{4})*)(?![\d–])"
    for skr03, skr04 in re.findall(rf"SKR03 {group} / SKR04 {group}", text):
        left, right = skr03.split("/"), skr04.split("/")
        if len(left) == len(right):
            pairs.update(zip(left, right, strict=True))
    rest = re.sub(r"SKR0[34] \d{4}(?:[/–]\d{4})*", " ", text)
    for first, second in re.findall(r"(?<!\d)(\d{4})/(\d{4})(?!\d)", rest):
        if not (first.startswith("20") and second.startswith("20")):  # 2028/2029: Jahre
            pairs.add((first, second))
    return pairs


def _skr04_numbers_of_mixed(text: str) -> set[str]:
    """SKR04-Nummern aus gemischten Texten: zweite Hälften und „SKR04 6650–6668“."""
    numbers = {second for _, second in _pairs(text)}
    for group in re.findall(r"SKR04 (\d{4}(?:(?:[/–]| und )\d{4})*)(?!\d)", text):
        numbers.update(re.findall(r"\d{4}", group))
    return numbers


def _knowledge(name: str) -> str:
    return (KNOWLEDGE_DIR / name).read_text(encoding="utf-8")


def _mixed_files() -> dict[str, str]:
    return {
        path.name: path.read_text(encoding="utf-8")
        for path in sorted(KNOWLEDGE_DIR.glob("*.md"))
        if path.name not in (*SKR03_FILES, *SKR04_FILES)
    }


# --- Referenzliste -------------------------------------------------------------


def test_reference_lists_assigned_numbers_only() -> None:
    numbers = _reference("skr04")
    assert len(numbers) > 1500
    assert {"0500", "1200", "1800", "2909", "3334", "4309", "4400", "6020", "9000"} <= numbers
    # Reserviert, nicht vergeben, nur als Bereich ausgewiesen oder Teil einer Aufzählung.
    assert not {"2030", "3030", "3350", "3449", "3960", "4000", "4900", "6900", "8000"} & numbers


def test_tool_handles_column_rests_and_enumerations(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.syspath_prepend(str(ROOT / "tools"))
    sys.modules.pop("datev_kontonummern", None)
    import datev_kontonummern

    text = "\n".join(
        [
            "Testposten   K 2000 Testkonto A",
            "korrent   F 2010 Testkonto B",
            "2020 Testkonto C",
            "2031, 2040-2049 bei Aufteilung",
            " KU 2100-2199  M 2200 ",
        ]
    )
    monkeypatch.setattr(datev_kontonummern, "_text", lambda pdf: text)

    numbers = datev_kontonummern.account_numbers(Path("unbenutzt.pdf"))

    assert datev_kontonummern.as_ranges(numbers) == ["2000", "2010", "2020"]


# --- Vorlage und Wissensdateien ------------------------------------------------


def test_bundled_skr04_has_datev_numbers() -> None:
    with BUNDLED_ACCOUNT_CHART_FILES["skr04"].open(encoding="utf-8", newline="") as stream:
        codes = {row["code"] for row in csv.DictReader(stream)}
    assert len(codes) > 20
    assert sorted(codes - _reference("skr04")) == []


@pytest.mark.parametrize("name", SKR04_FILES)
def test_skr04_knowledge_uses_assigned_numbers(name: str) -> None:
    numbers = _all_numbers(_knowledge(name))
    assert len(numbers) > 100
    assert sorted(numbers - _reference("skr04")) == []


def test_conversion_uses_assigned_numbers() -> None:
    pairs = CONVERSION.findall(_knowledge("kontenrahmen-skr04.md"))
    assert len(pairs) > 30
    assert sorted({skr03 for skr03, _ in pairs} - _reference("skr03")) == []
    assert sorted({skr04 for _, skr04 in pairs} - _reference("skr04")) == []


def test_mixed_knowledge_uses_assigned_skr04_numbers() -> None:
    reference = _reference("skr04")
    found = {name: _skr04_numbers_of_mixed(text) for name, text in _mixed_files().items()}
    assert len(set().union(*found.values())) > 100
    wrong = {name: sorted(numbers - reference) for name, numbers in found.items()}
    assert {name: numbers for name, numbers in wrong.items() if numbers} == {}


def test_number_extraction_finds_wrong_numbers() -> None:
    text = "Rechtsstand: 2026-10\nKonto 3030, 1810–1890; Kasse 1000 → 1600 (SKR04 2026 (Art.)"
    assert _all_numbers(text) == {"3030", "1810", "1890", "1600"}
    mixed = (
        "Reise (SKR03 4660–4668 / SKR04 6650–6668), 4673/6673, SKR03 4140/4145 / SKR04 6130/6060, "
        "SKR03 8921 (19 %) und 8924 / SKR04 4645 und 4639, WJ 2028/2029"
    )
    assert _pairs(mixed) == {("4673", "6673"), ("4140", "6130"), ("4145", "6060")}
    assert _skr04_numbers_of_mixed(mixed) == {
        *("6650", "6668", "6673", "6130", "6060", "4645", "4639")
    }


@pytest.mark.parametrize(("code", "keyword"), sorted(EXPECTED_KEYWORDS.items()))
def test_skr04_knowledge_names_account(code: str, keyword: str) -> None:
    # Bezeichnung hinter der Nummer, höchstens bis zum nächsten Konto.
    text = _knowledge("kontenrahmen-skr04.md")
    assert re.search(rf"(?<!\d){code} (?:(?!\d{{4}})[^;\n])*{re.escape(keyword)}", text)


def test_pairs_name_the_same_account() -> None:
    found = {
        (skr03, skr04)
        for text in _mixed_files().values()
        for skr03, skr04 in _pairs(text)
        if skr03 in EXPECTED_PAIRS
    }
    assert found == set(EXPECTED_PAIRS.items())
