"""Deutsche Schreibweise für Zahlen in Oberfläche und Meldungstexten.

Nur für Text, den Menschen lesen – Formularwerte, CSV-Exporte und die API-Felder
behalten das maschinenlesbare Format (``1234.50``). ``plain_number`` geht den umgekehrten Weg
für Eingaben von Menschen.
"""

from __future__ import annotations

import re
from decimal import Decimal, InvalidOperation

# „300.000“ sind dreihunderttausend; „0.125“ bleibt eine Dezimalzahl.
_GROUPED_WHOLE_NUMBER = re.compile(r"[-−+]?[1-9]\d{0,2}(\.\d{3})+")


def plain_number(raw: object) -> str:
    """Eingabe eines Menschen als technische Zahl: ``1.234,56 €``, ``300.000``, ``1234.56``.

    Punkte vor Dreiergruppen sind Tausenderpunkte. Nicht für Sätze und Faktoren verwenden, die
    mit drei Nachkommastellen vorbelegt sein können (``14.600``). Prüft die Zahl nicht.
    """
    text = re.sub(r"[\s€]", "", str(raw if raw is not None else ""))
    if "," in text:
        text = text.replace(".", "").replace(",", ".")
    elif _GROUPED_WHOLE_NUMBER.fullmatch(text):
        text = text.replace(".", "")
    return text.replace("−", "-")


def _german_separators(text: str) -> str:
    return text.replace(",", "\x00").replace(".", ",").replace("\x00", ".")


def _as_decimal(value: object) -> Decimal | None:
    try:
        return Decimal(str(value))
    except InvalidOperation:
        return None


def format_amount(value: object, places: int = 2) -> str:
    """``1234.5`` → ``1.234,50``; leere Werte bleiben leer."""
    if value is None or value == "":
        return ""
    number = _as_decimal(value)
    if number is None:
        return str(value)
    return _german_separators(f"{number:,.{places}f}")


def format_rate(value: object) -> str:
    """Steuersatz ohne überflüssige Nachkommastellen: ``19.00`` → ``19``, ``10.70`` → ``10,7``."""
    if value is None or value == "":
        return ""
    number = _as_decimal(value)
    if number is None:
        return str(value)
    return format(number.normalize(), "f").replace(".", ",")


def format_number(value: object) -> str:
    """Menge mit Tausenderpunkt, ohne überflüssige Nachkommastellen.

    ``100000.00`` → ``100.000``, ``1234.50`` → ``1.234,5``.
    """
    if value is None or value == "":
        return ""
    number = _as_decimal(value)
    if number is None:
        return str(value)
    return _german_separators(format(number.normalize(), ",f"))
