"""The streamed answer text must decode to exactly what json.loads would give,
however the reply is cut into chunks."""
import json

import pytest

from app.ai.stream_text import ExplanationStream


def _stream(raw: str, size: int) -> str:
    s = ExplanationStream()
    return "".join(s.feed(raw[i:i + size]) for i in range(0, len(raw), size))


@pytest.mark.parametrize("size", [1, 2, 3, 5, 7, 64, 10_000])
def test_decodes_the_explanation_whatever_the_chunking(size):
    text = 'Line one\nTotals: "₹1,200" \\ path/to — done 😀 tab\there'
    raw = json.dumps({"explanation": text, "actions": [{"name": "x", "params": {}}]})
    assert _stream(raw, size) == text


def test_explanation_after_actions_is_still_found():
    raw = json.dumps({"actions": [], "explanation": "hello"})
    assert _stream(raw, 4) == "hello"


def test_nothing_is_shown_from_the_actions():
    raw = '{"explanation": "", "actions": [{"name": "run_sql", "params": {"queries": []}}]}'
    assert _stream(raw, 3) == ""


def test_a_quoted_key_inside_a_string_is_not_mistaken_for_the_answer():
    inner = json.dumps({"explanation": "fake"})
    raw = json.dumps({"actions": [{"name": "n", "params": {"sql": inner}}], "explanation": "real"})
    assert _stream(raw, 5) == "real"


def test_plain_prose_passes_through():
    assert _stream("  Here is the answer.", 3) == "Here is the answer."


def test_fenced_json_is_treated_as_json():
    raw = '```json\n{"explanation": "ok", "actions": []}\n```'
    assert _stream(raw, 2) == "ok"
