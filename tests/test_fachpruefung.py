"""Prüfungsprogramm für Sprachmodelle (tools/fachpruefung.py)."""

from __future__ import annotations

import json

import pytest

from app.services.chat_llm import ChatLLMError
from app.services.knowledge import load_knowledge_base
from tools import fachpruefung
from tools.fachpruefung import Hilfsmittel, main, rechne


@pytest.fixture
def gesetze(tmp_path):
    ordner = tmp_path / "gesetze"
    ordner.mkdir()
    (ordner / "estg.md").write_text(
        "# EStG\nRechtsstand: 2022-12\n\n## § 6 EStG Bewertung\nEinlagen sind mit dem Teilwert "
        "anzusetzen.\n\n## § 7 EStG Absetzung für Abnutzung\nGleiche Jahresbeträge.\n",
        encoding="utf-8",
    )
    return ordner


@pytest.mark.parametrize(
    ("ausdruck", "ergebnis"),
    [("0.1 + 0.2", "0.3"), ("(250000 * 0.02) / 12", "416.666667"), ("-3 * 100", "-300")],
)
def test_rechne(ausdruck, ergebnis):
    assert rechne(ausdruck) == ergebnis


@pytest.mark.parametrize("ausdruck", ["__import__('os')", "2 ** 9", "1 / 0", "1.000 €", "True"])
def test_rechne_lehnt_anderes_ab(ausdruck):
    with pytest.raises(ValueError):
        rechne(ausdruck)


def test_stufen_geben_nur_ihre_hilfsmittel_frei(gesetze):
    wissen = load_knowledge_base()
    sammlung = load_knowledge_base([gesetze])

    def namen(stufe):
        return [tool["name"] for tool in Hilfsmittel(stufe, wissen, sammlung).tools]

    assert namen("ohne") == ["rechne"]
    assert namen("wissen") == ["rechne", "search_knowledge"]
    assert namen("gesetze") == ["rechne", "search_knowledge", "search_laws", "read_law_section"]
    ohne = Hilfsmittel("ohne", wissen, sammlung)
    assert "Fachwissen" not in ohne.system
    assert ohne.ausfuehren("search_laws", {"query": "Teilwert"})[1] is True


def test_gesetze_suchen_und_lesen(gesetze):
    hilfsmittel = Hilfsmittel("gesetze", load_knowledge_base(), load_knowledge_base([gesetze]))
    text, fehler = hilfsmittel.ausfuehren("search_laws", {"query": "Einlage Teilwert"})
    assert not fehler and "§ 6 EStG" in text
    abschnitt = text.split("]")[0].lstrip("[")
    assert "Teilwert" in hilfsmittel.ausfuehren("read_law_section", {"id": abschnitt})[0]


def test_main_schreibt_antworten_und_setzt_fort(tmp_path, monkeypatch):
    klausur = tmp_path / "klausur"
    klausur.mkdir()
    for nummer in (1, 2):
        (klausur / f"teil-{nummer}.md").write_text(f"Aufgabe {nummer}", encoding="utf-8")
    aufrufe = []

    def antworte(aufgabe, hilfsmittel, **_kwargs):
        aufrufe.append(aufgabe)
        if aufgabe == "Aufgabe 2" and len(aufrufe) == 2:
            raise ChatLLMError("Verbindung unterbrochen")
        return {"antwort": f"Lösung zu {aufgabe}", "sekunden": 1, "werkzeuge": []}

    monkeypatch.setattr(fachpruefung, "schreibe_teil", antworte)
    ausgabe = tmp_path / "laeufe"
    argumente = ["--klausur", str(klausur), "--ausgabe", str(ausgabe), "--endpoint", "http://x/v1"]
    argumente += ["--model", "a/b", "--hilfsmittel", "ohne"]

    assert main(argumente) == 1
    protokoll = json.loads((ausgabe / "a_b--ohne--lauf1--teil-2.json").read_text("utf-8"))
    assert protokoll["fehler"] == "Verbindung unterbrochen"
    assert main(argumente) == 0
    assert aufrufe == ["Aufgabe 1", "Aufgabe 2", "Aufgabe 2"]
    assert (ausgabe / "a_b--ohne--lauf1--teil-2.md").read_text("utf-8") == "Lösung zu Aufgabe 2"


def _nachricht(text):
    return {"output": [{"type": "message", "content": [{"type": "output_text", "text": text}]}]}


def _verlauf(*weitere):
    return [
        {"role": "system", "content": [{"type": "input_text", "text": "Auftrag"}]},
        {"role": "user", "content": [{"type": "input_text", "text": "Aufgabe"}]},
        *weitere,
    ]


def test_volles_fenster_wird_mitten_im_denken_komprimiert():
    anfragen = []

    def post(_url, payload, *, on_event, **_optionen):
        anfragen.append(json.loads(json.dumps(payload)))
        if len(anfragen) == 1:
            for nummer in range(2000):
                on_event({"type": "response.reasoning_text.delta", "delta": f"g{nummer} "})
            raise AssertionError("Das volle Fenster wurde nicht erkannt")
        if payload["input"][0]["content"][0]["text"] == fachpruefung.ZUSAMMENFASSEN:
            return _nachricht("Teilwert 330.000")
        return _nachricht("Lösung")

    aufruf = fachpruefung.Modellaufruf(1000, "high", post=post)
    verlauf = _verlauf()
    antwort = aufruf("http://x", {"model": "m", "input": verlauf}, timeout=1)

    assert antwort == _nachricht("Lösung")
    assert aufruf.komprimierungen == 1
    assert anfragen[0]["reasoning"] == {"effort": "high"}
    assert "g0 " in anfragen[1]["input"][1]["content"][0]["text"]
    assert anfragen[-1]["input"][:2] == _verlauf()
    assert "Teilwert 330.000" in anfragen[-1]["input"][2]["content"][0]["text"]
    assert len(verlauf) == 3


def test_lange_suchergebnisse_werden_vor_dem_aufruf_komprimiert():
    texte = []

    def post(_url, payload, **_optionen):
        texte.append(payload["input"][-1]["content"][0]["text"])
        return _nachricht("" if len(texte) == 1 else "fertig")

    treffer = {"type": "function_call_output", "call_id": "1", "output": "x" * 1900 + "ENDE"}
    verlauf = _verlauf({"type": "function_call", "name": "suche", "arguments": "{}"}, treffer)
    aufruf = fachpruefung.Modellaufruf(1000, post=post)
    aufruf("http://x", {"model": "m", "input": verlauf}, timeout=1)

    # Liefert das Modell keine Zusammenfassung, bleibt das Ende des Textes erhalten.
    assert aufruf.komprimierungen == 1
    assert len(verlauf) == 3
    assert "x" in texte[-1]


def test_endloses_denken_endet_mit_fehler():
    def post(_url, payload, *, on_event, **_optionen):
        if payload["input"][0]["content"][0]["text"] == fachpruefung.ZUSAMMENFASSEN:
            return _nachricht("Stand")
        while True:
            on_event({"type": "response.reasoning_text.delta", "delta": "hm "})

    aufruf = fachpruefung.Modellaufruf(1000, max_komprimierungen=2, post=post)
    with pytest.raises(ChatLLMError, match="2 Komprimierungen"):
        aufruf("http://x", {"model": "m", "input": _verlauf()}, timeout=1)


def test_ohne_kontext_keine_grenze():
    def post(_url, _payload, *, on_event, **_optionen):
        for _ in range(5000):
            on_event({"type": "response.reasoning_text.delta", "delta": "hm "})
        return _nachricht("Lösung")

    aufruf = fachpruefung.Modellaufruf(post=post)
    aufruf("http://x", {"model": "m", "input": _verlauf()}, timeout=1)
    assert (aufruf.komprimierungen, aufruf.denk_token) == (0, 5000)


def _leer(*ereignisse, on_event):
    for text in ereignisse:
        on_event({"type": "response.reasoning_text.delta", "delta": text})
    return {"status": "completed", "output": [{"type": "reasoning"}]}


def test_zug_ohne_antwort_geht_mit_notizen_weiter():
    anfragen = []

    def post(_url, payload, *, on_event, **_optionen):
        anfragen.append(json.loads(json.dumps(payload)))
        if len(anfragen) == 1:
            return _leer("Teilwert 330.000 ", "<tool_call>", on_event=on_event)
        return _nachricht("Lösung")

    aufruf = fachpruefung.Modellaufruf(post=post)
    werkzeuge = Hilfsmittel("ohne").tools
    anfrage = {"model": "m", "input": _verlauf(), "tools": werkzeuge}

    assert aufruf("http://x", anfrage, timeout=1) == _nachricht("Lösung")
    mahnung = anfragen[1]["input"][-1]["content"][0]["text"]
    assert "Teilwert 330.000 <tool_call>" in mahnung and "rechne" in mahnung
    assert aufruf.protokoll()["leere_zuege"] == [
        {
            "status": "completed",
            "elemente": ["reasoning"],
            "zeichen": 28,
            "ende": "Teilwert 330.000 <tool_call>",
        }
    ]


def test_lange_notizen_werden_nach_leerem_zug_komprimiert():
    def post(_url, payload, *, on_event, **_optionen):
        if payload["input"][0]["content"][0]["text"] == fachpruefung.ZUSAMMENFASSEN:
            return _nachricht("Stand")
        if len(payload["input"]) == 2:
            return _leer("x" * 2000, on_event=on_event)
        return _nachricht("Lösung")

    aufruf = fachpruefung.Modellaufruf(1000, post=post)
    verlauf = _verlauf()
    aufruf("http://x", {"model": "m", "input": verlauf}, timeout=1)
    assert (aufruf.komprimierungen, len(verlauf)) == (1, 3)
    assert "Stand" in verlauf[2]["content"][0]["text"]


def test_immer_leere_zuege_enden_mit_fehler_und_protokoll(monkeypatch):
    aufrufe = []

    def post(_url, payload, *, on_event, **_optionen):
        aufrufe.append(1)
        return _leer("hm", on_event=on_event)

    echt = fachpruefung.Modellaufruf
    monkeypatch.setattr(
        fachpruefung, "Modellaufruf", lambda kontext, stufe: echt(kontext, stufe, post=post)
    )
    with pytest.raises(ChatLLMError, match="keine Antwort") as fehler:
        fachpruefung.schreibe_teil(
            "Aufgabe",
            Hilfsmittel("ohne"),
            endpoint="http://x",
            model="m",
            api_key=None,
            max_denken=0,
            max_aufrufe=5,
        )
    assert len(aufrufe) == 4
    assert len(fehler.value.protokoll["leere_zuege"]) == 4


def test_denktext_bleibt_ueber_suchrunden_erhalten(monkeypatch):
    anfragen = []

    def post(_url, payload, *, on_event, **_optionen):
        anfragen.append(json.loads(json.dumps(payload["input"])))
        if len(anfragen) == 1:
            denken = [{"type": "reasoning_text", "text": "Teilwert 330.000"}]
            aufruf = {"type": "function_call", "call_id": "1", "name": "rechne"}
            return {
                "output": [
                    {"type": "reasoning", "summary": [], "content": denken},
                    {**aufruf, "arguments": '{"ausdruck": "1+1"}'},
                ]
            }
        return _nachricht("Lösung")

    echt = fachpruefung.Modellaufruf
    monkeypatch.setattr(
        fachpruefung, "Modellaufruf", lambda kontext, stufe: echt(kontext, stufe, post=post)
    )
    ergebnis = fachpruefung.schreibe_teil(
        "Aufgabe",
        Hilfsmittel("ohne"),
        endpoint="http://x",
        model="m",
        api_key=None,
        max_denken=0,
        max_aufrufe=5,
    )

    assert ergebnis["antwort"] == "Lösung"
    denken, aufruf, treffer = anfragen[1][2:]
    assert denken["type"] == "reasoning"
    assert denken["content"][0]["text"] == "Teilwert 330.000"
    assert (aufruf["type"], treffer["output"]) == ("function_call", "2")
