"""Amtliche Lohnsteuerberechnung nach dem Programmablaufplan (PAP) des BMF.

Je Kalenderjahr gibt es ein aus dem amtlichen XML erzeugtes Modul
(``tools/pap_codegen.py``). Maßgebend ist das Jahr, in dem der
Lohnzahlungszeitraum endet (§ 38a Abs. 1 Satz 2 EStG). Rechnet ein Jahr nach einer
Übergangsregelung des BMF mit dem PAP eines anderen Jahres, steht das ausdrücklich in
``PAP_TRANSITIONS``; einen allgemeinen Rückfall auf ein früheres Jahr gibt es nicht.
"""

from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal
from types import ModuleType
from typing import Mapping

from app.services.pap import lohnsteuer2026

PAP_MODULES: dict[int, ModuleType] = {
    2026: lohnsteuer2026,
}



@dataclass(frozen=True, slots=True)
class PapTransition:
    """Übergangsregelung des BMF: Ein Jahr rechnet vorerst nach dem PAP eines anderen Jahres."""

    year: int
    pap_year: int
    source: str

    @property
    def notice(self) -> str:
        return (
            f"Übergangsregelung {self.year}: gerechnet nach dem PAP {self.pap_year}, weil der "
            f"PAP {self.year} noch nicht hinterlegt ist ({self.source}). Der Lohnsteuerabzug ist "
            "nach Ablauf der Übergangsregelung in der Regel zu korrigieren (§ 41c Abs. 1 EStG)."
        )

    def as_dict(self) -> dict[str, object]:
        return {
            "year": self.year,
            "pap_year": self.pap_year,
            "source": self.source,
            "correction_expected": True,
            "notice": self.notice,
        }


# Ein für das Jahr hinterlegter PAP (``PAP_MODULES``) geht der Übergangsregelung vor.
PAP_TRANSITIONS: dict[int, PapTransition] = {
    2027: PapTransition(
        year=2027,
        pap_year=2026,
        source="BMF-Schreiben vom 04.12.2026, IV C 5 - S 2361/00025/017/034",
    ),
}

# Lohnzahlungszeitraum (Eingabe LZZ des PAP).
LZZ_YEAR = 1
LZZ_MONTH = 2
LZZ_WEEK = 3
LZZ_DAY = 4

CENT = Decimal("0.01")


class PapNotAvailableError(ValueError):
    """Für das Jahr ist kein amtlicher PAP hinterlegt."""


@dataclass(frozen=True, slots=True)
class PapResult:
    # Jahr des Lohnzahlungszeitraums; ``pap_year`` weicht nur bei einer Übergangsregelung ab.
    year: int
    pap_year: int
    pap_name: str
    pap_version: str
    source_sha256: str
    # Euro-Beträge, aus den Cent-Ausgaben des PAP abgeleitet.
    wage_tax: Decimal
    solidarity_surcharge: Decimal
    church_tax_base: Decimal
    inputs: dict[str, object]
    outputs: dict[str, int]
    transition: PapTransition | None = None


def supported_years() -> list[int]:
    """Jahre mit eigenem amtlichem PAP (ohne Übergangsregelungen)."""
    return sorted(PAP_MODULES)


def transition_for(year: int) -> PapTransition | None:
    """Übergangsregelung des Jahres, solange dafür kein eigener PAP hinterlegt ist."""
    return None if year in PAP_MODULES else PAP_TRANSITIONS.get(year)


def active_transitions() -> list[PapTransition]:
    return [PAP_TRANSITIONS[year] for year in sorted(PAP_TRANSITIONS) if transition_for(year)]


def pap_module(year: int) -> ModuleType:
    transition = transition_for(year)
    module = PAP_MODULES.get(transition.pap_year if transition else year)
    if module is None:
        years = ", ".join(
            [str(item) for item in supported_years()]
            + [f"{item.year} übergangsweise" for item in active_transitions()]
        )
        raise PapNotAvailableError(
            f"Für {year} ist kein amtlicher Lohnsteuer-PAP hinterlegt (verfügbar: {years})."
        )
    return module


def calculate(year: int, inputs: Mapping[str, object]) -> PapResult:
    """Rechnet den PAP des Jahres mit den Eingaben (Beträge in Cent) durch."""
    module = pap_module(year)
    transition = transition_for(year)
    pap_class = getattr(module, module.PAP_NAME)
    outputs = pap_class(**dict(inputs)).calculate()
    return PapResult(
        year=year,
        pap_year=transition.pap_year if transition else year,
        pap_name=module.PAP_NAME,
        pap_version=module.PAP_VERSION,
        source_sha256=module.SOURCE_SHA256,
        wage_tax=_euro(outputs["LSTLZZ"]),
        solidarity_surcharge=_euro(outputs["SOLZLZZ"]),
        church_tax_base=_euro(outputs["BK"]),
        inputs={key: _jsonable(value) for key, value in inputs.items()},
        outputs=outputs,
        transition=transition,
    )


def _euro(cents: int) -> Decimal:
    return (Decimal(cents) / 100).quantize(CENT)


def _jsonable(value: object) -> object:
    if isinstance(value, Decimal):
        return str(value)
    return value
