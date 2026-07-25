"""Tests for the phantom-completion guard.

Observed on a real sheet (2026-07-25): the chat said
"Done: Deleted column(s): Order Date. You can undo this." and the delta log had
no such delta — the column was never touched. Root cause: the server's own
"Done: …" note was concatenated into the assistant message body, so it entered
conversation history, and the model reproduced the sentence verbatim on a later
turn where it emitted no action at all.

A completion claim is the SERVER's to make. These tests pin the guard that
strips a model-authored one.
"""
from app.api.ai import _strip_phantom_completion, _summarize_outcomes


def test_model_authored_done_is_removed_when_nothing_was_written():
    text = (
        'I\'ll delete the column titled "Order Date" from the sheet. '
        "Proceeding because you requested it.\n\n"
        "Done: Deleted column(s): Order Date. You can undo this."
    )
    out = _strip_phantom_completion(text, wrote=False)
    assert "Done:" not in out
    assert "No changes were made to the sheet." in out
    assert "I'll delete the column" in out          # intent is preserved


def test_explanation_is_untouched_when_no_claim_is_present():
    text = "Order Date has 100,000 non-empty values."
    assert _strip_phantom_completion(text, wrote=False) == text


def test_a_real_write_keeps_its_explanation():
    """When a write DID happen the server adds its own summary out-of-band, so
    the explanation just loses the duplicate line — never becomes empty."""
    text = "I'll delete that column.\n\nDone: Deleted column(s): Ship Date."
    out = _strip_phantom_completion(text, wrote=True)
    assert "I'll delete that column." in out
    assert "No changes were made" not in out


def test_explanation_that_is_only_a_phantom_claim_still_says_nothing_happened():
    out = _strip_phantom_completion("Done: Deleted column(s): Region.", wrote=False)
    assert out == "No changes were made to the sheet."


def test_empty_explanation_is_safe():
    assert _strip_phantom_completion("", wrote=False) == ""


# ── history: outcomes must be machine-voiced, not prose ─────────────────────

def test_write_outcomes_replay_as_machine_voiced_history():
    """The shape ai.py now stores on a base-sheet assistant message. It must
    render as a bracketed [executed: …] line — something the model cannot
    mistake for its own phrasing and start imitating."""
    outcomes = [{
        "name": "delete_columns_where",
        "params": {"header_names": ["Order Date"]},
        "result": {"success": True, "detail": "Deleted column(s): Order Date"},
    }]
    line = _summarize_outcomes(outcomes)
    assert line.startswith("\n[executed: ")
    assert "delete_columns_where OK (Deleted column(s): Order Date)" in line
    assert "You can undo this" not in line


def test_failed_write_is_recorded_as_failed_in_history():
    outcomes = [{
        "name": "delete_columns_where",
        "params": {"header_names": ["Nope"]},
        "result": {"success": False, "error": "no matching columns to delete"},
    }]
    line = _summarize_outcomes(outcomes)
    assert "FAILED (no matching columns to delete)" in line


def test_no_outcomes_produces_no_history_line():
    assert _summarize_outcomes([]) == ""
    assert _summarize_outcomes(None) == ""
