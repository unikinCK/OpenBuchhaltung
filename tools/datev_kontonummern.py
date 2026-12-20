"""Schreibt die vergebenen Kontonummern eines DATEV-Kontenrahmens in eine Textdatei.

Die Liste enthält nur Nummern, keine Bezeichnungen: Der Text des DATEV-Kontenrahmens
ist urheberrechtlich geschützt. ``tests/test_skr03_kontonummern.py`` und
``tests/test_skr04_kontonummern.py`` prüfen damit, dass die Vorlagen unter
``data/kontenrahmen`` und die Wissensdateien unter ``data/wissen`` keine reservierten
oder nicht vergebenen Nummern nennen.

Nicht enthalten sind reservierte Konten (Funktion R) und Bereiche ohne Einzelkonten
(SKR03 5000–6999, SKR04 8000–8999 sowie „zur freien Verfügung“).

Aufruf mit den PDFs „Gültig für …“ (SKR03 Art.-Nr. 11174, SKR04 Art.-Nr. 11175, frei auf
datev.de):

    python tools/datev_kontonummern.py "11174 SKR03 BilrUg.pdf" \\
        tests/fixtures/skr03_kontonummern.txt --titel "SKR03 2026 (Art.-Nr. 11174)"
    python tools/datev_kontonummern.py "11175 SKR04 BilrUg.pdf" \\
        tests/fixtures/skr04_kontonummern.txt --titel "SKR04 2026 (Art.-Nr. 11175)"
"""

from __future__ import annotations

import argparse
import re
import sys
from itertools import takewhile
from pathlib import Path

from datev_kontenfunktionen import RANGE_LINE, RESTRICTION_LINE, _text

# Spaltenreste („c 4229“) und Funktionszeichen vor der Nummer. Eine Zahl mit Komma
# dahinter gehört zu einer Aufzählung in der Bezeichnung („3449, 3470-3499“).
ACCOUNT_LINE = re.compile(
    r"^\s*(?:[UGKFc]\s+)*(?:(?P<function>S/AM|S/AV|AM|AV|S|F|R)\s+)?(?P<code>\d{4})\b(?!,)\s*(?P<rest>.*)$"
)
# Überschrift der Bilanzspalte und Konto in einer Zeile: „Eigene Anteile   K 2909 …“.
COLUMN_GAP = re.compile(
    r"(?<=\S) {2,}(?=(?:[UGKF] )*(?:(?:S/AM|S/AV|AM|AV|S|F|R) )?\d{4} [^\W\d_])"
)
AREA_LINE = re.compile(r"^\s*-\s*\d{4}\b")
FREE_AREA = re.compile(r"zur freien Verfügung", re.IGNORECASE)
# Stellen, an denen der PDF-Text eine Kontonummer zerreißt.
TEXT_FIXES = {"89 Umsatz55 steuer": "8955 Umsatzsteuer", "89 95": "8995"}


def account_numbers(pdf: Path) -> set[int]:
    """Alle vergebenen, nicht reservierten Kontonummern des Kontenrahmens."""
    text = _text(pdf)
    for wrong, right in TEXT_FIXES.items():
        text = text.replace(wrong, right)
    lines = COLUMN_GAP.sub("\n", text).splitlines()
    numbers: set[int] = set()
    for index, line in enumerate(lines):
        match = ACCOUNT_LINE.match(line)
        if not match or RESTRICTION_LINE.fullmatch(line):
            continue
        # Folgezeilen dieses Kontos, höchstens bis zur nächsten Kontonummer.
        following = list(
            takewhile(lambda part: not ACCOUNT_LINE.match(part), lines[index + 1 : index + 4])
        )
        if following and AREA_LINE.match(following[0]):
            continue
        if any(FREE_AREA.search(part) for part in (line, *following)):
            continue
        if match["function"] == "R":
            continue
        start = end = int(match["code"])
        if following and (range_match := RANGE_LINE.match(following[0])):
            end = start // 100 * 100 + int(range_match.group(1))
        numbers.update(range(start, end + 1))
    return numbers


def as_ranges(numbers: set[int]) -> list[str]:
    """Aufsteigend sortiert, Lückenloses zusammengefasst: ``3300-3309``."""
    ranges: list[list[int]] = []
    for number in sorted(numbers):
        if ranges and number == ranges[-1][1] + 1:
            ranges[-1][1] = number
        else:
            ranges.append([number, number])
    return [
        f"{start:04d}" if start == end else f"{start:04d}-{end:04d}" for start, end in ranges
    ]


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("pdf", type=Path, help="DATEV-Kontenrahmen als PDF")
    parser.add_argument("output", type=Path, help="Zieldatei")
    parser.add_argument("--titel", required=True, help="Bezeichnung des Kontenrahmens")
    args = parser.parse_args(argv)

    numbers = account_numbers(args.pdf)
    lines = [
        f"# Vergebene Kontonummern DATEV-Kontenrahmen {args.titel}, ohne reservierte Konten.",
        "# Erzeugt mit tools/datev_kontonummern.py; nur Nummern, keine Bezeichnungen.",
        *as_ranges(numbers),
    ]
    args.output.write_text("\n".join(lines) + "\n", encoding="utf-8")
    print(f"{len(numbers)} Kontonummern")
    return 0


if __name__ == "__main__":
    sys.exit(main())
