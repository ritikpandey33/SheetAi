"""Tests for the planner envelope schema and the schema-driven retry.

The JSON contract is not optional — every write the product performs is driven
by it. Two things are pinned here:

  * the SALVAGE paths must keep working (a structurally sloppy but semantically
    correct plan must still run — that leniency exists because real models emit
    `actions` as a dict, and hoist params to the action level), and
  * anything normalization throws away must be REPORTED, not silently turned
    into "the model chose not to act". That silent conversion is the same
    failure class as the phantom "Done" (decisions.md D18/D19).
"""
import asyncio
import json

import pytest

from app.ai import planner
from app.ai.schemas import envelope_errors, prepare
from app.ai.validators import _normalize_actions

from tests.test_planner_protocol_failure import _FakeClient  # noqa: F401


def prep(parsed):
    return prepare(parsed, _normalize_actions)


# ── the envelope ────────────────────────────────────────────────────────────

def test_a_well_formed_response_has_no_errors():
    ok = {"explanation": "Deleting.", "actions": [
        {"name": "run_sql", "params": {"queries": [
            {"purpose": "drop the column",
             "sql": 'ALTER TABLE base_raw DROP COLUMN "Order Date"'},
        ]}}
    ]}
    parsed, errors = prep(ok)
    assert errors == []
    assert parsed["actions"][0]["name"] == "run_sql"


def test_no_actions_is_valid_not_an_error():
    """A question ("what's the total revenue?") legitimately has no actions.
    Retrying those would double latency on every read-only turn."""
    _parsed, errors = prep({"explanation": "Revenue is 1.2M.", "actions": []})
    assert errors == []


def test_missing_actions_field_is_named_precisely():
    _parsed, errors = prep({"explanation": "I'll delete it."})
    assert errors and "actions" in errors[0]


def test_non_object_response_is_rejected():
    _parsed, errors = prep("I'll delete the Order Date column.")
    assert errors and "JSON object" in errors[0]


def test_action_without_a_name_is_reported():
    _parsed, errors = prep({"explanation": "x", "actions": [{"params": {"index": 2}}]})
    assert errors, "an action with no name must not pass silently"


# ── salvage still works (leniency is deliberate) ─────────────────────────────

def test_actions_as_a_dict_is_salvaged_not_rejected():
    parsed, errors = prep({
        "explanation": "x",
        "actions": {"delete_empty_columns": {}},
    })
    assert errors == []
    assert parsed["actions"] == [{"name": "delete_empty_columns", "params": {}}]


def test_params_hoisted_to_action_level_are_salvaged():
    parsed, errors = prep({
        "explanation": "x",
        "actions": [{"name": "insert_row", "index": 2, "count": 1}],
    })
    assert errors == []
    assert parsed["actions"][0]["params"] == {"index": 2, "count": 1}


# ── the hole this closes: lossy normalization used to be silent ─────────────

def test_actions_as_a_bare_string_is_reported_not_emptied():
    """`_normalize_actions` returns [] for a non-list — which used to look
    exactly like a legitimate no-action turn."""
    _parsed, errors = prep({"explanation": "x", "actions": "delete the column"})
    assert errors, "a string 'actions' must not silently become []"


def test_a_list_of_plain_strings_is_reported():
    _parsed, errors = prep({"explanation": "x", "actions": ["delete_column"]})
    assert errors and "unusable" in errors[0]


def test_partial_loss_is_reported_with_counts():
    _parsed, errors = prep({"explanation": "x", "actions": [
        {"name": "delete_empty_columns", "params": {}},
        {"oops": "no name"},
    ]})
    assert errors and "1 of 2" in errors[0]


# ── the retry actually uses the schema error ────────────────────────────────

def _install(monkeypatch, contents):
    client = _FakeClient(contents)
    monkeypatch.setattr(planner, "AsyncOpenAI", lambda **kw: client)
    return client


@pytest.fixture
def as_openai(monkeypatch):
    monkeypatch.setenv("SHEET_AI_PROVIDER", "openai")
    monkeypatch.setenv("OPENAI_API_KEY", "test-key")


def test_wrong_shape_retries_and_the_nudge_quotes_the_real_problem(monkeypatch, as_openai):
    sent = {}

    class _Recording(_FakeClient):
        async def create(self, **kwargs):
            sent[self.calls] = kwargs["messages"]
            return await super().create(**kwargs)

    good = json.dumps({"explanation": "ok", "actions": []})
    client = _Recording(['{"explanation": "x", "actions": "delete it"}', good])
    monkeypatch.setattr(planner, "AsyncOpenAI", lambda **kw: client)

    out = asyncio.run(planner.call_gpt([{"role": "user", "content": "delete it"}]))

    assert client.calls == 2
    assert "protocol_failed" not in out, "a successful retry is a real recovery"
    nudge = sent[1][-1]["content"]
    assert "did not match the required format" in nudge
    assert "valid list" in nudge or "unusable" in nudge, \
        "the retry must quote the ACTUAL problem, not a generic message"


def test_persistent_wrong_shape_is_marked_degraded_and_runs_nothing(monkeypatch, as_openai):
    bad = '{"explanation": "I deleted the Order Date column.", "actions": "done"}'
    client = _install(monkeypatch, [bad, bad])

    out = asyncio.run(planner.call_gpt([{"role": "user", "content": "delete it"}]))

    assert client.calls == 2
    assert out["actions"] == []
    assert "protocol_failed" in out, "wrongly-shaped JSON must not pass for a normal turn"
    assert "did not match the required format" in out["protocol_failed"]
    # The model's own words are preserved, but nothing ran.
    assert out["explanation"] == "I deleted the Order Date column."


def test_envelope_errors_is_capped_so_a_nudge_stays_usable():
    many = {"explanation": "x", "actions": [{"params": {}} for _ in range(20)]}
    errors = envelope_errors(many)
    assert len(errors) <= 5
