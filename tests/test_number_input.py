"""Beträge aus Formularen: deutsche Schreibweise, Tausenderpunkte, technische Zahlen."""

from __future__ import annotations

import re
import shutil
import subprocess
from decimal import Decimal
from pathlib import Path

import pytest

from app import create_app
from app.web.helpers import (
    optional_form_amount,
    optional_form_quantity,
    optional_form_rate,
    parse_form_amount,
)
from app.web.payroll import _form_amount, _form_decimal
from app.web.sales_invoices import _shown_number
from domain.formatting import plain_number

APP_JS = Path(__file__).resolve().parents[1] / "app" / "static" / "app.js"
AMOUNTS = {
    "300.000": "300000",
    "1.250": "1250",
    "-1.250": "-1250",
    "1.234.567": "1234567",
    "300.000,00": "300000",
    "1.234,56 €": "1234.56",
    "1234.56": "1234.56",
    "1234,5": "1234.5",
    "300": "300",
    "12.50": "12.5",
}


@pytest.mark.parametrize(("raw", "expected"), AMOUNTS.items())
def test_form_amounts(raw: str, expected: str) -> None:
    assert parse_form_amount(raw) == Decimal(expected)


@pytest.mark.parametrize("raw", ["", "viel", "0.125", "1,2345", "1234.567"])
def test_unreadable_form_amounts_are_refused(raw: str) -> None:
    with pytest.raises(ValueError):
        parse_form_amount(raw)


def test_empty_amount_and_small_decimals() -> None:
    assert optional_form_amount(" ") is None
    assert optional_form_amount(None) is None
    assert plain_number("0.125") == "0.125"


@pytest.mark.parametrize(
    ("raw", "expected"),
    {"23,0769": "23.0769", " 23.0769 ": "23.0769", "14.600": "14.6", "20": "20"}.items(),
)
def test_form_rates_accept_comma_and_point(raw: str, expected: str) -> None:
    """Ein Punkt ist bei Sätzen nie ein Tausenderpunkt."""
    assert optional_form_rate(raw) == Decimal(expected)


@pytest.mark.parametrize(
    ("raw", "expected"),
    {"100.000": "100000", "100000.00": "100000", "1.234,5": "1234.5", "0,125": "0.125"}.items(),
)
def test_form_quantities_read_like_amounts(raw: str, expected: str) -> None:
    assert optional_form_quantity(raw) == Decimal(expected)


@pytest.mark.parametrize("parse", [optional_form_rate, optional_form_quantity])
def test_unreadable_rates_and_quantities_are_refused(parse) -> None:
    assert parse("") is None
    assert parse(None) is None
    for raw in ("viel", "1,2,3", "NaN"):
        with pytest.raises(ValueError):
            parse(raw)


@pytest.mark.parametrize("value", ["1.125", "1250", "0.09", "33.3333", "1000.5"])
def test_prefilled_invoice_numbers_survive_saving(value: str) -> None:
    """Ein Einzelpreis von 1,125 € darf beim erneuten Speichern nicht zu 1.125 € werden."""
    assert Decimal(plain_number(_shown_number(Decimal(value)))) == Decimal(value)


def test_payroll_rates_keep_three_decimals(tmp_path: Path) -> None:
    app = create_app(
        {"TESTING": True, "DATABASE_URL": f"sqlite+pysqlite:///{tmp_path / 'lohn.db'}"}
    )
    with app.test_request_context(method="POST", data={"salary": "4.500", "rate": "14.600"}):
        assert _form_amount("salary") == Decimal("4500")
        assert _form_amount("missing") == Decimal("0")
        assert _form_decimal("rate") == Decimal("14.6")


@pytest.mark.skipif(shutil.which("node") is None, reason="Node.js nicht installiert")
def test_live_total_reads_amounts_like_the_server() -> None:
    function = re.search(r"  function parseAmount\(raw\) \{.*?\n  \}\n", APP_JS.read_text(), re.S)
    assert function
    script = f"{function.group()}\nprocess.argv.slice(1).forEach(r => console.log(parseAmount(r)))"
    result = subprocess.run(
        ["node", "-e", script, "--", *AMOUNTS], capture_output=True, text=True, check=True
    )
    assert [Decimal(line) for line in result.stdout.split()] == [
        Decimal(value) for value in AMOUNTS.values()
    ]
