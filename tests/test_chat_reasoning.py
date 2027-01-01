"""Der Denkprozess des Modells darf nicht in der Chat-Antwort landen."""

import io
import json
import logging
from pathlib import Path
from urllib.error import HTTPError

import pytest

from app.services import chat_llm
from app.services.chat_llm import ChatLLMError, ChatLLMRejected, run_chat_turn

FIXTURES = Path(__file__).parent / "fixtures"

ANSWER = "Die Demo GmbH hat ein Bankkonto mit 26.061,01 € Buchsaldo."
REASONING_DE = (
    "Der Benutzer fragt nach dem aktuellen Saldo der Bankkonten. Das Dashboard "
    "liefert eine Übersicht mit den Bankkonten. Ich sollte den Saldo nennen."
)


def _reply(body: dict) -> str:
    return run_chat_turn(
        endpoint_url="http://studio.test/v1/responses",
        model="loaded",
        input_items=[],
        tools=[],
        execute_tool=lambda name, arguments: ("", False),
        post_json=lambda url, payload, **kwargs: body,
    ).reply_text


def _message(text: str, **extra) -> dict:
    return {
        "type": "message",
        "role": "assistant",
        "content": [{"type": "output_text", "text": text, "annotations": []}],
        **extra,
    }


def test_lmstudio_raw_response_after_tool_call_keeps_only_answer():
    # Echte Antwort von LM Studio (nvidia/nemotron-3.5-super-vl) auf die Runde
    # nach get_dashboard; nur die 111 Tool-Definitionen sind entfernt.
    body = json.loads((FIXTURES / "lmstudio_responses_after_tool_call.json").read_text())
    reasoning = body["output"][0]["content"][0]["text"]

    reply = _reply(body)

    assert reply.startswith("Die Demo GmbH hat ein Bankkonto:")
    assert reasoning[:40] not in reply
    assert "Der Benutzer fragt" not in reply


def test_reasoning_as_separate_message_before_answer_is_dropped(caplog):
    body = {"output": [_message(REASONING_DE), _message(ANSWER)]}

    with caplog.at_level(logging.INFO, logger="app.services.chat_llm"):
        reply = _reply(body)

    assert reply == ANSWER
    # Diagnose ohne Inhalt: nur Typen und Längen.
    assert "message/-[output_text:" in caplog.text
    assert "Der Benutzer" not in caplog.text


def test_commentary_phase_message_is_dropped():
    body = {
        "output": [
            _message("Ich schaue im Dashboard nach.", phase="commentary"),
            _message(ANSWER, phase="final_answer"),
        ]
    }

    assert _reply(body) == ANSWER


def test_think_tags_in_answer_text_are_removed():
    assert _reply({"output": [_message(f"<think>{REASONING_DE}</think>\n\n{ANSWER}")]}) == ANSWER
    # Öffnendes Tag stand bereits im Prompt-Template, nur </think> im Text.
    assert _reply({"output": [_message(f"{REASONING_DE}\n</think>\n{ANSWER}")]}) == ANSWER
    assert _reply({"output_text": f"<think>{REASONING_DE}</think>{ANSWER}"}) == ANSWER


def test_multiple_text_blocks_of_one_message_stay_together():
    body = {
        "output": [
            {
                "type": "message",
                "role": "assistant",
                "content": [
                    {"type": "output_text", "text": "Teil 1."},
                    {"type": "output_text", "text": "Teil 2."},
                ],
            }
        ]
    }

    assert _reply(body) == "Teil 1.\nTeil 2."


def _tool_round(number: int, thought: str | None) -> dict:
    """Modellrunde mit Tool-Aufruf, davor optional Denkprozess im Klartext (LM Studio)."""
    call = {"type": "function_call", "call_id": f"c{number}", "name": "lookup", "arguments": "{}"}
    if thought is None:
        return {"output": [call]}
    block = {"type": "reasoning_text", "text": thought}
    return {"output": [{"type": "reasoning", "summary": [], "content": [block]}, call]}


def _run(*replies, **options):
    """Zug mit festen Antworten; liefert Ergebnis und die gesendeten ``input``-Listen."""
    pending = list(replies)
    sent: list[list[dict]] = []

    def post(_url, payload, **_kwargs):
        sent.append(json.loads(json.dumps(payload["input"])))
        reply = pending.pop(0)
        if isinstance(reply, Exception):
            raise reply
        return reply

    result = run_chat_turn(
        endpoint_url="http://studio.test/v1/responses",
        model="loaded",
        input_items=[{"role": "user", "content": [{"type": "input_text", "text": "Frage"}]}],
        tools=[{"type": "function", "name": "lookup"}],
        execute_tool=lambda name, arguments: ("Treffer", False),
        post_json=post,
        **options,
    )
    return result, sent


def _thoughts(items: list[dict]) -> list[str]:
    return [i["content"][0]["text"] for i in items if i.get("type") == "reasoning"]


def test_reasoning_is_returned_between_tool_rounds():
    result, sent = _run(
        _tool_round(1, "Erst Konto 1200."), _tool_round(2, "Dann 1230."), {"output_text": ANSWER}
    )

    assert result.reply_text == ANSWER
    assert sent[2][1:] == [
        {
            "type": "reasoning",
            "summary": [],
            "content": [{"type": "reasoning_text", "text": "Erst Konto 1200."}],
        },
        {"type": "function_call", "call_id": "c1", "name": "lookup", "arguments": "{}"},
        {"type": "function_call_output", "call_id": "c1", "output": "Treffer"},
        {
            "type": "reasoning",
            "summary": [],
            "content": [{"type": "reasoning_text", "text": "Dann 1230."}],
        },
        {"type": "function_call", "call_id": "c2", "name": "lookup", "arguments": "{}"},
        {"type": "function_call_output", "call_id": "c2", "output": "Treffer"},
    ]


def test_reasoning_summary_is_not_returned():
    # OpenAI gibt den Denkprozess nicht heraus, nur eine Zusammenfassung.
    body = _tool_round(1, None)
    summary = [{"type": "summary_text", "text": "Kurzfassung"}]
    body["output"].insert(0, {"type": "reasoning", "id": "rs_1", "summary": summary})

    _result, sent = _run(body, {"output_text": ANSWER})

    assert [item.get("type") for item in sent[1][1:]] == ["function_call", "function_call_output"]


def test_rejected_reasoning_is_dropped_for_the_rest_of_the_turn():
    result, sent = _run(
        _tool_round(1, "Gedanke eins"),
        ChatLLMRejected("HTTP 400"),
        _tool_round(2, "Gedanke zwei"),
        {"output_text": ANSWER},
    )

    assert result.reply_text == ANSWER
    assert [_thoughts(items) for items in sent] == [[], ["Gedanke eins"], [], []]
    assert len(result.tool_calls) == 2


def test_rejection_without_reasoning_or_twice_fails():
    with pytest.raises(ChatLLMRejected):
        _run(ChatLLMRejected("HTTP 400"))
    with pytest.raises(ChatLLMRejected, match="zweite"):
        _run(_tool_round(1, "x"), ChatLLMRejected("erste"), ChatLLMRejected("zweite"))


def test_returned_reasoning_stays_within_one_budget():
    # Budget 100 Token = 300 Zeichen: Zwei Runden passen, die älteste fällt weg.
    rounds = [_tool_round(n, str(n) * 140) for n in (1, 2, 3)]
    _result, sent = _run(*rounds, {"output_text": ANSWER}, max_reasoning_tokens=100)
    assert _thoughts(sent[3]) == ["2" * 140, "3" * 140]
    assert sum(item.get("type") == "function_call" for item in sent[3]) == 3

    # Die jüngste Runde bleibt auch dann, wenn sie allein größer ist.
    _result, sent = _run(
        _tool_round(1, "a"), _tool_round(2, "b" * 400), {"output_text": ANSWER},
        max_reasoning_tokens=100,
    )
    assert _thoughts(sent[2]) == ["b" * 400]

    # Ohne Budget gilt auch hier keine Grenze.
    _result, sent = _run(*rounds, {"output_text": ANSWER}, max_reasoning_tokens=0)
    assert len(_thoughts(sent[3])) == 3


@pytest.mark.parametrize(
    ("status", "rejected"), [(400, True), (422, True), (401, False), (500, False)]
)
def test_only_content_errors_count_as_rejection(monkeypatch, status, rejected):
    def fail(*_args, **_kwargs):
        raise HTTPError("http://studio.test", status, "", {}, io.BytesIO(b"intern"))

    monkeypatch.setattr(chat_llm, "urlopen", fail)
    with pytest.raises(ChatLLMError, match=f"HTTP {status}") as error:
        chat_llm._post_json("http://studio.test/v1/responses", {})
    assert isinstance(error.value, ChatLLMRejected) is rejected
