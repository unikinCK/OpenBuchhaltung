"""Gemeinsame Teile der Jahreserklärungen (Verfahren ``ElsterErklaerung``).

Alle Vordrucke haben denselben Rahmen: ein Wurzelelement je Jahr mit den Formularen, danach der
``Vorsatz`` mit Steuernummer, Zeitraum und Absender. Nur Unterfallart, Formular und Felder sind je
Steuerart verschieden.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from typing import Any
from xml.etree import ElementTree as ET

from app.services.elster_xml import (
    _PLZ_RE,
    ELSTER_TESTMERKER,
    ElsterXmlError,
    ElsterXmlOptions,
    _clip,
    _sub,
    _transfer_datenlieferant,
    build_elster_envelope,
)
from domain.models import Company


def require_company_address(company: Company, declaration: str) -> str:
    """Prüft die Anschrift aus den Firmendaten und liefert die Postleitzahl."""
    postal_code = (company.postal_code or "").strip()
    if not (company.street and company.city and _PLZ_RE.match(postal_code)):
        raise ElsterXmlError(
            f"Für die {declaration} braucht ELSTER Straße, Postleitzahl und Ort (Firmendaten)."
        )
    return postal_code


def add_form_fields(
    form: ET.Element,
    namespace: str,
    layout: Sequence[tuple],
    fields: Mapping[str, Any],
    format_field: Callable[[str, Any], str],
) -> None:
    """Hängt vorhandene Felder in der Reihenfolge und Schachtelung des Schemas ein.

    Eine Zeile von ``layout`` nennt den Pfad der Kontexte und zuletzt die Feldnamen.
    """
    n = f"{{{namespace}}}"
    for *path, codes in layout:
        present = [code for code in codes if code in fields]
        if not present:
            continue
        parent = form
        for tag in path:
            child = parent.find(f"{n}{tag}")
            parent = child if child is not None else ET.SubElement(parent, f"{n}{tag}")
        for code in present:
            _sub(parent, f"{n}{code}", format_field(code, fields[code]))


def build_declaration_envelope(
    *,
    root: ET.Element,
    namespace: str,
    datenart: str,
    unterfallart: str,
    year: int,
    tax_number: str,
    postal_code: str,
    ticket: str,
    company: Company,
    options: ElsterXmlOptions,
) -> str:
    """Ergänzt den ``Vorsatz`` und umhüllt die Erklärung mit dem ElsterXML-Umschlag."""
    n = f"{{{namespace}}}"
    header = ET.SubElement(root, f"{n}Vorsatz")
    for tag, value in (
        ("Unterfallart", unterfallart),
        ("Vorgang", "01"),
        ("StNr", tax_number),
        ("Zeitraum", str(year)),
        ("AbsName", _clip(company.name, 45)),
        ("AbsStr", _clip(company.street, 30)),
        ("AbsPlz", postal_code),
        ("AbsOrt", _clip(company.city, 29)),
        ("Copyright", _clip(options.product_name, 50)),
        ("OrdNrArt", "S"),
    ):
        _sub(header, f"{n}{tag}", value)
    # Bescheiddaten nicht anfordern; der Bescheid selbst kommt über das ELSTER-Postfach.
    _sub(ET.SubElement(header, f"{n}Rueckuebermittlung"), f"{n}Bescheid", "2")

    return build_elster_envelope(
        verfahren="ElsterErklaerung",
        datenart=datenart,
        testmerker=ELSTER_TESTMERKER if options.test else None,
        empfaenger=("F", tax_number[:4]),
        ticket=ticket,
        datenlieferant=_transfer_datenlieferant(company),
        options=options,
        payload=root,
        payload_namespace=namespace,
    )
