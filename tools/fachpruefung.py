#!/usr/bin/env python3
"""Lässt ein Sprachmodell eine Fachprüfung (z. B. Bilanzklausur) schreiben.

Das Skript misst, wie weit ein Modell mit Obis Wissen kommt. Klausuren, Lösungen und
Gesetzessammlungen liegen außerhalb des Repos (Urheberrecht); übergeben werden nur Pfade.

Hilfsmittel (``--hilfsmittel``):

* ``ohne``     nur die Aufgabe
* ``wissen``   Obis Kompaktwissen im Systemprompt und ``search_knowledge``
* ``gesetze``  wie ``wissen``, dazu eine durchsuchbare Gesetzessammlung (``--gesetze``)

Beispiel::

    python tools/fachpruefung.py --klausur ~/klausuren/bilanz --ausgabe ~/laeufe \\
        --endpoint http://localhost:1234/v1/responses --hilfsmittel ohne wissen gesetze

Das Modell denkt ohne Grenze (``--max-denken`` setzt eine). Mit ``--kontext`` kennt das Skript
die Größe des geladenen Kontextfensters: Läuft es voll, fasst das Modell seinen Zwischenstand
zusammen und arbeitet damit weiter (:class:`Modellaufruf`).

Je Aufgabenteil (``teil-*.md``), Hilfsmittel und Lauf entsteht eine Antwortdatei plus
Protokoll. Vorhandene Antworten werden übersprungen, ein abgebrochener Lauf geht also
weiter. Korrigiert wird getrennt: Das Skript kennt die Lösung nicht.
"""

from __future__ import annotations

import argparse
import ast
import json
import operator
import sys
import time
from datetime import datetime, timezone
from decimal import Decimal, DivisionByZero, InvalidOperation
from pathlib import Path
from typing import Any, Callable

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.services.chat_llm import (  # noqa: E402
    ChatLLMError,
    _collect_message_text,
    _function_calls,
    _post_json,
    _token_count,
    run_chat_turn,
)
from app.services.knowledge import KnowledgeBase, load_knowledge_base  # noqa: E402
from app.services.llm_settings import find_loaded_model  # noqa: E402

HILFSMITTEL = ("ohne", "wissen", "gesetze")
MAX_TREFFER = 5

AUFTRAG = (
    "Du schreibst eine Aufsichtsarbeit der deutschen Steuerberaterprüfung. Bearbeite den "
    "folgenden Aufgabenteil vollständig und selbstständig; Rückfragen sind nicht möglich.\n"
    "- Löse jeden Einzelsachverhalt und jede Aufgabe. Punkte gibt es für einzelne "
    "Lösungsschritte, auch wenn das Endergebnis falsch ist.\n"
    "- Nenne zu jedem Schritt die Vorschrift (Paragraf, Absatz, Satz, Nummer), Richtlinie oder "
    "Verwaltungsanweisung und wende sie auf den Sachverhalt an.\n"
    "- Zeige Rechenwege, Bilanzansätze, Buchungssätze und Gewinnauswirkungen mit Beträgen.\n"
    "- Maßgeblich ist der Rechtsstand des Sachverhalts (Wirtschaftsjahr 2022), nicht der heutige.\n"
    "- Antworte auf Deutsch in Markdown und gib am Ende nur die fertige Lösung aus."
)
ZUSAMMENFASSEN = (
    "Du erhältst Notizen aus der laufenden Bearbeitung einer Steuerklausur: Überlegungen, "
    "Nachschlageergebnisse und Entwürfe. Verdichte sie zu einem Zwischenstand, mit dem die "
    "Bearbeitung ohne die Notizen weitergehen kann. Behalte je Sachverhalt alle Entscheidungen, "
    "Vorschriften, Rechenwege, Beträge, Buchungssätze und offenen Fragen. Lass Wiederholungen und "
    "verworfene Wege weg. Löse nichts neu und ergänze nichts, was nicht in den Notizen steht."
)
ZWISCHENSTAND = (
    "Das Kontextfenster war voll. Das ist der komprimierte Zwischenstand deiner bisherigen "
    "Bearbeitung. Arbeite damit weiter, ohne fertige Schritte zu wiederholen, und gib am Ende die "
    "vollständige Lösung des gesamten Aufgabenteils aus.\n\n"
)
OHNE_ANTWORT = (
    "Dein letzter Zug enthielt weder einen gültigen Werkzeugaufruf noch eine Lösung. Werkzeuge "
    "kannst du nur nach dem Denken aufrufen, nicht darin, und nur mit diesen Namen: {werkzeuge}. "
    "Arbeite mit deinen Notizen weiter und gib am Ende die vollständige Lösung des gesamten "
    "Aufgabenteils aus.\n\nDeine Notizen:\n{notizen}"
)
HINWEIS_WISSEN = (
    "\n\nWeitere Abschnitte des Fachwissens findest du mit search_knowledge. Das Fachwissen gibt "
    "den heutigen Rechtsstand wieder; prüfe, was davon 2022 schon galt."
)
HINWEIS_GESETZE = (
    "\n\nMit search_laws durchsuchst du EStG, EStDV, EStR, EStH und KStG im Stand 2022 samt "
    "BMF-Schreiben sowie HGB, UStG, AO und UmwStG (heutige Fassung). Mit read_law_section holst du "
    "einen Abschnitt über seine id."
)

_OPERATOREN: dict[type, Callable[..., Decimal]] = {
    ast.Add: operator.add,
    ast.Sub: operator.sub,
    ast.Mult: operator.mul,
    ast.Div: operator.truediv,
    ast.USub: operator.neg,
    ast.UAdd: operator.pos,
}


def rechne(ausdruck: str) -> str:
    """Rechnet einen Ausdruck aus Zahlen, Klammern und + - * / exakt aus."""

    def wert(knoten: ast.AST) -> Decimal:
        if isinstance(knoten, ast.Expression):
            return wert(knoten.body)
        if isinstance(knoten, ast.Constant) and type(knoten.value) in (int, float):
            return Decimal(str(knoten.value))
        if isinstance(knoten, ast.BinOp) and type(knoten.op) in _OPERATOREN:
            return _OPERATOREN[type(knoten.op)](wert(knoten.left), wert(knoten.right))
        if isinstance(knoten, ast.UnaryOp) and type(knoten.op) in _OPERATOREN:
            return _OPERATOREN[type(knoten.op)](wert(knoten.operand))
        raise ValueError("Erlaubt sind nur Zahlen, Klammern und + - * /.")

    if len(ausdruck) > 500:
        raise ValueError("Der Ausdruck ist zu lang.")
    try:
        ergebnis = wert(ast.parse(ausdruck.strip(), mode="eval"))
    except (SyntaxError, RecursionError) as exc:
        raise ValueError("Der Ausdruck ist nicht lesbar (Dezimalpunkt, keine Einheiten).") from exc
    except (DivisionByZero, InvalidOperation) as exc:
        raise ValueError("Division durch null.") from exc
    text = f"{ergebnis:.6f}"
    return text.rstrip("0").rstrip(".")


def _funktion(name: str, beschreibung: str, **felder: str) -> dict[str, Any]:
    return {
        "type": "function",
        "name": name,
        "description": beschreibung,
        "parameters": {
            "type": "object",
            "properties": {
                feld: {"type": "string", "description": text} for feld, text in felder.items()
            },
            "required": list(felder),
        },
    }


class Hilfsmittel:
    """Systemprompt und Werkzeuge einer Hilfsmittelstufe."""

    def __init__(
        self, stufe: str, wissen: KnowledgeBase | None = None, gesetze: KnowledgeBase | None = None
    ) -> None:
        if stufe not in HILFSMITTEL:
            raise ValueError(f"Unbekannte Hilfsmittelstufe: {stufe}")
        if stufe == "gesetze" and gesetze is None:
            raise ValueError("Für die Stufe 'gesetze' fehlt die Gesetzessammlung.")
        self.wissen = wissen if stufe != "ohne" else None
        self.gesetze = gesetze if stufe == "gesetze" else None
        # Taschenrechner ist in der Prüfung erlaubt, also in jeder Stufe dabei.
        self.tools = [
            _funktion(
                "rechne",
                "Taschenrechner für + - * / und Klammern.",
                ausdruck="z. B. (250000 * 0.02) / 12",
            )
        ]
        self.system = AUFTRAG
        if self.wissen is not None:
            self.system += (
                f"\n\n=== Fachwissen (Rechtsstand {self.wissen.rechtsstand()}) ===\n"
                f"{self.wissen.compact_text(None)}\n=== Ende Fachwissen ===" + HINWEIS_WISSEN
            )
            self.tools.append(
                _funktion(
                    "search_knowledge", "Durchsucht Obis Fachwissen.", query="Suchbegriffe"
                )
            )
        if self.gesetze is not None:
            self.system += HINWEIS_GESETZE
            self.tools += [
                _funktion(
                    "search_laws",
                    "Durchsucht Gesetze, Richtlinien und BMF-Schreiben.",
                    query="Paragraf oder Fachbegriffe, z. B. '§ 6 EStG Einlage Teilwert'",
                ),
                _funktion("read_law_section", "Liest einen Abschnitt.", id="id aus search_laws"),
            ]

    def ausfuehren(self, name: str, argumente: dict[str, Any]) -> tuple[str, bool]:
        """Führt einen Werkzeugaufruf aus: ``(Ergebnis, ist_fehler)``."""
        if name == "rechne":
            try:
                return rechne(str(argumente.get("ausdruck", ""))), False
            except ValueError as exc:
                return str(exc), True
        if name == "search_knowledge" and self.wissen is not None:
            return self._suche(self.wissen, argumente)
        if name == "search_laws" and self.gesetze is not None:
            return self._suche(self.gesetze, argumente)
        if name == "read_law_section" and self.gesetze is not None:
            abschnitt = self.gesetze.get(str(argumente.get("id", "")))
            if abschnitt is None:
                return "Abschnitt nicht gefunden; nutze eine id aus search_laws.", True
            return f"{abschnitt.title}\n{abschnitt.text}", False
        return f"Unbekanntes Werkzeug: {name}", True

    @staticmethod
    def _suche(basis: KnowledgeBase, argumente: dict[str, Any]) -> tuple[str, bool]:
        treffer = basis.search(str(argumente.get("query", "")), limit=MAX_TREFFER)
        if not treffer:
            return "Keine Treffer.", False
        return "\n\n".join(f"[{a.id}] {a.title}\n{a.text}" for a, _ in treffer), False


class _FensterVoll(Exception):
    """Das Kontextfenster ist während eines Modellaufrufs vollgelaufen."""


class Modellaufruf:
    """``post_json`` für :func:`run_chat_turn` mit Denkstufe und automatischer Komprimierung.

    Komprimiert wird an zwei Stellen: vor einem Aufruf, wenn Suchergebnisse mehr als die Hälfte
    des Fensters belegen, und mitten im Aufruf, wenn Denkprozess und Antwort es füllen. Das
    Modell fasst den Text abschnittsweise zusammen; der Verlauf besteht danach aus Auftrag,
    Aufgabe und Zwischenstand. ``max_komprimierungen`` fängt ein Modell, das nie fertig wird.

    Endet ein Zug ohne Text und ohne Werkzeugaufruf, bekommt das Modell seine Notizen zurück und
    macht weiter, höchstens ``MAX_LEER`` Mal je Aufgabenteil. ``leere_zuege`` hält fest, womit
    ein solcher Zug aufhörte.
    """

    VERLAUF_ANTEIL = 0.5
    VOLL_ANTEIL = 0.9
    STUECK_ANTEIL = 0.35
    MAX_LEER = 3
    # Deutsche Fachtexte mit vielen Zahlen; lieber zu früh komprimieren als überlaufen.
    ZEICHEN_JE_TOKEN = 2.8

    def __init__(
        self,
        kontext: int = 0,
        denkstufe: str | None = None,
        *,
        max_komprimierungen: int = 8,
        post: Callable[..., dict[str, Any]] = _post_json,
    ) -> None:
        self.kontext = kontext
        self.denkstufe = denkstufe
        self.max_komprimierungen = max_komprimierungen
        self.post = post
        self.komprimierungen = 0
        self.denk_token = 0
        self.antwort_token = 0
        self.leere_zuege: list[dict[str, Any]] = []

    def __call__(
        self,
        endpoint_url: str,
        payload: dict[str, Any],
        *,
        on_event: Callable[[dict[str, Any]], None] | None = None,
        **optionen: Any,
    ) -> dict[str, Any]:
        # Dieselbe Liste wie in run_chat_turn: Eine Komprimierung gilt auch für spätere Runden.
        verlauf = payload["input"]
        if self.denkstufe:
            payload = {**payload, "reasoning": {"effort": self.denkstufe}}
        if (
            self.kontext
            and len(verlauf) > 2
            and self._belegt(payload) > self.kontext * self.VERLAUF_ANTEIL
        ):
            self._komprimiere(endpoint_url, payload, "", optionen)
        while True:
            mitschrift: list[str] = []
            belegt = self._belegt(payload)

            def beobachte(
                ereignis: dict[str, Any],
                mitschrift: list[str] = mitschrift,
                belegt: int = belegt,
            ) -> None:
                if on_event is not None:
                    on_event(ereignis)
                text = ereignis.get("delta")
                art = str(ereignis.get("type"))
                if not isinstance(text, str) or not text:
                    return
                if "reasoning" in art:
                    self.denk_token += _token_count(text)
                else:
                    self.antwort_token += _token_count(text)
                mitschrift.append(text)
                if self.kontext and belegt + len(mitschrift) > self.kontext * self.VOLL_ANTEIL:
                    raise _FensterVoll

            try:
                antwort = self.post(endpoint_url, payload, on_event=beobachte, **optionen)
            except _FensterVoll:
                self._komprimiere(endpoint_url, payload, "".join(mitschrift), optionen)
                continue
            if _function_calls(antwort) or _collect_message_text(antwort).strip():
                return antwort
            notizen = "".join(mitschrift)
            self.leere_zuege.append(
                {
                    "status": antwort.get("status"),
                    "elemente": [e.get("type") for e in antwort.get("output") or []],
                    "zeichen": len(notizen),
                    "ende": notizen[-1000:],
                }
            )
            if len(self.leere_zuege) > self.MAX_LEER:
                raise ChatLLMError("Das Modell lieferte wiederholt keine Antwort.")
            self._mahne(endpoint_url, payload, notizen, optionen)

    def protokoll(self) -> dict[str, Any]:
        return {
            "denkstufe": self.denkstufe,
            "kontext": self.kontext,
            "denk_token": self.denk_token,
            "antwort_token": self.antwort_token,
            "komprimierungen": self.komprimierungen,
            "leere_zuege": self.leere_zuege,
        }

    def _mahne(
        self, endpoint_url: str, payload: dict[str, Any], notizen: str, optionen: dict[str, Any]
    ) -> None:
        namen = ", ".join(werkzeug["name"] for werkzeug in payload.get("tools") or []) or "keine"
        text = OHNE_ANTWORT.format(werkzeuge=namen, notizen=notizen or "(leer)")
        payload["input"].append(
            {"role": "user", "content": [{"type": "input_text", "text": text}]}
        )
        if self.kontext and self._belegt(payload) > self.kontext * self.VERLAUF_ANTEIL:
            self._komprimiere(endpoint_url, payload, "", optionen)

    def _belegt(self, payload: dict[str, Any]) -> int:
        text = json.dumps([payload["input"], payload.get("tools")], ensure_ascii=False)
        return int(len(text) / self.ZEICHEN_JE_TOKEN)

    def _komprimiere(
        self, endpoint_url: str, payload: dict[str, Any], mitschrift: str, optionen: dict[str, Any]
    ) -> None:
        if self.komprimierungen >= self.max_komprimierungen:
            raise ChatLLMError(
                f"Kontextfenster nach {self.komprimierungen} Komprimierungen wieder voll."
            )
        self.komprimierungen += 1
        verlauf = payload["input"]
        bisher = "\n\n".join(_als_text(eintrag) for eintrag in verlauf[2:])
        text = f"{bisher}\n\n{mitschrift}".strip()
        laenge = max(1000, int(self.kontext * self.STUECK_ANTEIL * self.ZEICHEN_JE_TOKEN))
        stuecke = [text[i : i + laenge] for i in range(0, len(text), laenge)]
        # Alle Zusammenfassungen zusammen belegen höchstens ein Viertel des Fensters.
        platz = int(self.kontext * 0.25 * self.ZEICHEN_JE_TOKEN / len(stuecke))
        stand = "\n\n".join(
            self._fasse_zusammen(endpoint_url, payload["model"], stueck, optionen)[:platz]
            for stueck in stuecke
        )
        verlauf[2:] = [
            {"role": "user", "content": [{"type": "input_text", "text": ZWISCHENSTAND + stand}]}
        ]

    def _fasse_zusammen(
        self, endpoint_url: str, model: str, text: str, optionen: dict[str, Any]
    ) -> str:
        anfrage = {
            "model": model,
            "input": [
                {"role": "system", "content": [{"type": "input_text", "text": ZUSAMMENFASSEN}]},
                {"role": "user", "content": [{"type": "input_text", "text": text}]},
            ],
            "max_output_tokens": int(self.kontext * 0.5),
        }
        if self.denkstufe:
            anfrage["reasoning"] = {"effort": "low"}
        antwort = _collect_message_text(
            self.post(endpoint_url, anfrage, on_event=lambda _ereignis: None, **optionen)
        )
        # Ohne Zusammenfassung bleibt das Ende des Textes: Dort stehen die letzten Ergebnisse.
        return antwort.strip() or text[-len(text) // 4 :]


def _als_text(eintrag: dict[str, Any]) -> str:
    if eintrag.get("type") == "function_call":
        return f"Aufruf {eintrag.get('name')}: {eintrag.get('arguments')}"
    if eintrag.get("type") == "function_call_output":
        return f"Ergebnis: {eintrag.get('output')}"
    return "\n".join(str(teil.get("text", "")) for teil in eintrag.get("content") or [])


def schreibe_teil(
    aufgabe: str,
    hilfsmittel: Hilfsmittel,
    *,
    endpoint: str,
    model: str,
    api_key: str | None,
    max_denken: int,
    max_aufrufe: int,
    kontext: int = 0,
    denkstufe: str | None = None,
) -> dict[str, Any]:
    """Lässt das Modell einen Aufgabenteil lösen und liefert Antwort und Protokoll."""
    beginn = time.monotonic()
    aufruf_modell = Modellaufruf(kontext, denkstufe)
    try:
        ergebnis = run_chat_turn(
            endpoint_url=endpoint,
            model=model,
            api_key=api_key,
            input_items=[
                {
                    "role": "system",
                    "content": [{"type": "input_text", "text": hilfsmittel.system}],
                },
                {"role": "user", "content": [{"type": "input_text", "text": aufgabe}]},
            ],
            tools=hilfsmittel.tools,
            execute_tool=hilfsmittel.ausfuehren,
            max_tool_calls=max_aufrufe,
            max_reasoning_tokens=max_denken,
            idle_timeout=3600,
            post_json=aufruf_modell,
        )
    except ChatLLMError as exc:
        exc.protokoll = {  # type: ignore[attr-defined]
            "sekunden": round(time.monotonic() - beginn),
            **aufruf_modell.protokoll(),
        }
        raise
    return {
        "antwort": ergebnis.reply_text,
        "sekunden": round(time.monotonic() - beginn),
        **aufruf_modell.protokoll(),
        "werkzeuge": [
            {"name": aufruf.name, "argumente": aufruf.arguments} for aufruf in ergebnis.tool_calls
        ],
    }


def _argumente(argv: list[str] | None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--klausur", type=Path, required=True, help="Ordner mit teil-*.md")
    parser.add_argument("--ausgabe", type=Path, required=True)
    parser.add_argument("--endpoint", required=True, help="OpenAI-kompatibler /responses-Endpoint")
    parser.add_argument("--model", help="Standard: das gerade geladene Modell")
    parser.add_argument("--api-key-datei", type=Path)
    parser.add_argument("--hilfsmittel", nargs="+", choices=HILFSMITTEL, default=["wissen"])
    parser.add_argument("--gesetze", type=Path, help="Ordner mit Gesetzen als Markdown")
    parser.add_argument("--laeufe", type=int, default=1)
    parser.add_argument("--teile", nargs="+", help="z. B. teil-1 teil-3 (Standard: alle)")
    parser.add_argument("--max-denken", type=int, default=0, help="Token je Aufruf (0 = ohne)")
    parser.add_argument("--denkstufe", help="reasoning.effort, z. B. high (Standard: Modell)")
    parser.add_argument(
        "--kontext", type=int, default=0, help="Kontextfenster in Token, schaltet Komprimierung ein"
    )
    parser.add_argument("--max-aufrufe", type=int, default=30, help="Werkzeugaufrufe je Teil")
    args = parser.parse_args(argv)
    if "gesetze" in args.hilfsmittel and args.gesetze is None:
        parser.error("--hilfsmittel gesetze braucht --gesetze")
    return args


def main(argv: list[str] | None = None) -> int:
    args = _argumente(argv)
    api_key = args.api_key_datei.read_text().strip() if args.api_key_datei else None
    teile = sorted(args.klausur.glob("teil-*.md"))
    if args.teile:
        teile = [teil for teil in teile if teil.stem in args.teile]
    if not teile:
        print("Keine Aufgabenteile gefunden.", file=sys.stderr)
        return 2
    model = args.model or find_loaded_model(args.endpoint, api_key=api_key)
    if not model:
        print("Kein geladenes Modell gefunden.", file=sys.stderr)
        return 2
    wissen = load_knowledge_base()
    gesetze = load_knowledge_base([args.gesetze]) if args.gesetze else None
    args.ausgabe.mkdir(parents=True, exist_ok=True)

    fehler = 0
    # Erst jede Stufe einmal, dann Wiederholungen: Zwischenstände sind so früh vergleichbar.
    for lauf in range(1, args.laeufe + 1):
        for stufe in args.hilfsmittel:
            hilfsmittel = Hilfsmittel(stufe, wissen, gesetze)
            for teil in teile:
                name = f"{model.replace('/', '_')}--{stufe}--lauf{lauf}--{teil.stem}"
                ziel = args.ausgabe / f"{name}.md"
                if ziel.exists():
                    continue
                protokoll = {
                    "modell": model,
                    "hilfsmittel": stufe,
                    "lauf": lauf,
                    "teil": teil.stem,
                    "start": datetime.now(timezone.utc).isoformat(timespec="seconds"),
                }
                try:
                    antwort = schreibe_teil(
                        teil.read_text(encoding="utf-8"),
                        hilfsmittel,
                        endpoint=args.endpoint,
                        model=model,
                        api_key=api_key,
                        max_denken=args.max_denken,
                        max_aufrufe=args.max_aufrufe,
                        kontext=args.kontext,
                        denkstufe=args.denkstufe,
                    )
                except ChatLLMError as exc:
                    fehler += 1
                    protokoll["fehler"] = str(exc)
                    protokoll.update(getattr(exc, "protokoll", {}))
                    print(f"FEHLER {name}: {exc}", flush=True)
                else:
                    ziel.write_text(antwort.pop("antwort"), encoding="utf-8")
                    protokoll.update(antwort)
                    print(
                        f"{name}: {antwort['sekunden']} s, "
                        f"{len(antwort['werkzeuge'])} Werkzeugaufrufe, "
                        f"{antwort.get('denk_token', 0)} Denk-Token, "
                        f"{antwort.get('komprimierungen', 0)} Komprimierungen",
                        flush=True,
                    )
                (args.ausgabe / f"{name}.json").write_text(
                    json.dumps(protokoll, ensure_ascii=False, indent=2), encoding="utf-8"
                )
    return 1 if fehler else 0


if __name__ == "__main__":
    raise SystemExit(main())
