"""Tests for the planner's plain-text fallback being REPORTED, not hidden.

Observed 2026-07-25/26: with SHEET_AI_PROVIDER=deepseek, a column-delete request
produced a confident "Done: Deleted column(s): Order Date" and no delta. The
model had returned prose instead of JSON; the planner's last-resort path wrapped
that prose as `{explanation: <prose>, actions: []}` and the turn was presented as
an ordinary reply. Switching to openai on the identical request worked.

Wrapping prose is the right recovery for a QUESTION ("what's the total revenue?")
and a silent failure for a COMMAND ("delete the column"). The fallback must
therefore carry a marker so the turn can be reported as degraded.
"""
import asyncio
import json

import pytest

from app.ai import planner
from app.ai.planner import _parse_json_lenient


class _Msg:
    def __init__(self, content):
        self.content = content


class _Choice:
    def __init__(self, content):
        self.message = _Msg(content)


class _Resp:
    def __init__(self, content):
        self.choices = [_Choice(content)]


class _FakeClient:
    """Stands in for AsyncOpenAI, returning canned content per attempt."""

    def __init__(self, contents):
        self._contents = list(contents)
        self.calls = 0
        self.chat = self

    @property
    def completions(self):
        return self

    async def create(self, **kwargs):
        content = self._contents[min(self.calls, len(self._contents) - 1)]
        self.calls += 1
        return _Resp(content)


@pytest.fixture
def as_openai(monkeypatch):
    monkeypatch.setenv("SHEET_AI_PROVIDER", "openai")
    monkeypatch.setenv("OPENAI_API_KEY", "test-key")


def _install(monkeypatch, contents):
    client = _FakeClient(contents)
    monkeypatch.setattr(planner, "AsyncOpenAI", lambda **kw: client)
    return client


def test_prose_only_response_is_marked_as_a_protocol_failure(monkeypatch, as_openai):
    """The exact observed shape: confident prose, no JSON, twice."""
    prose = (
        'I\'ll delete the column titled "Order Date" from the sheet. '
        "Done: Deleted column(s): Order Date. You can undo this."
    )
    client = _install(monkeypatch, [prose, prose])
    out = asyncio.run(planner.call_gpt([{"role": "user", "content": "delete order date"}]))

    assert client.calls == 2, "must retry once without json_object before giving up"
    assert out["actions"] == []
    assert out["explanation"] == prose
    assert "protocol_failed" in out, "a degraded turn must NOT look like a normal one"
    assert "did not return valid JSON" in out["protocol_failed"]


def test_valid_json_on_the_first_attempt_is_not_marked(monkeypatch, as_openai):
    good = json.dumps({
        "explanation": "Deleting it.",
        "actions": [{"name": "delete_columns_where",
                     "params": {"header_names": ["Order Date"]}}],
    })
    client = _install(monkeypatch, [good])
    out = asyncio.run(planner.call_gpt([{"role": "user", "content": "x"}]))

    assert client.calls == 1
    assert "protocol_failed" not in out
    assert out["actions"][0]["name"] == "delete_columns_where"


def test_recovery_on_the_second_attempt_is_not_marked(monkeypatch, as_openai):
    """json_object mode failing but the retry succeeding is a real recovery,
    not a degraded turn — the actions are trustworthy."""
    good = json.dumps({"explanation": "ok", "actions": []})
    client = _install(monkeypatch, ["   ", good])
    out = asyncio.run(planner.call_gpt([{"role": "user", "content": "x"}]))

    assert client.calls == 2
    assert "protocol_failed" not in out


def test_empty_responses_raise_rather_than_inventing_an_answer(monkeypatch, as_openai):
    _install(monkeypatch, ["", "   "])
    with pytest.raises(ValueError, match="unusable output"):
        asyncio.run(planner.call_gpt([{"role": "user", "content": "x"}]))


# ── the lenient parser, which decides whether the fallback is reached ────────

def test_json_wrapped_in_prose_is_salvaged():
    got = _parse_json_lenient(
        'Sure! {"explanation": "hi", "actions": []} hope that helps'
    )
    assert got == {"explanation": "hi", "actions": []}


def test_pure_prose_is_not_salvaged():
    assert _parse_json_lenient("I'll delete the Order Date column now.") is None


def test_truncated_json_is_not_half_parsed():
    assert _parse_json_lenient('{"explanation": "hi", "actions": [{"name"') is None
