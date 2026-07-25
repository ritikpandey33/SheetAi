"""The planner's response contract, as a schema instead of scattered dict checks.

The model's JSON is not optional — every write the product performs is driven by
it. This module defines the envelope (`{explanation, actions[], plan[]}`) once,
so a malformed response is *detected and named* rather than quietly degrading
into a turn that does nothing.

**What this does and does not do.** It cannot make a model emit JSON — nothing
client-side can. It gives two things the previous hand-rolled checks did not:

  1. A precise, quotable error ("actions[0] has no 'name'") to feed back into the
     retry the planner already performs, instead of a generic "that wasn't JSON".
  2. Coverage of the *valid JSON, wrong shape* case. `_normalize_actions`
     returns `[]` for a non-list `actions`, which produced a silent zero-action
     turn — the same failure class as the phantom "Done" (decisions.md D18/D19).

Deliberately permissive about CONTENT: action names and their params are checked
downstream by `validators.ALLOWED_ACTIONS`, which drops bad ones into visible
chips. This layer only asserts the envelope is structurally usable, so the
salvage paths in `_normalize_actions` (models emitting `actions` as a dict, or
params hoisted to the action level) keep working — a structurally sloppy but
semantically correct plan must still run.
"""
from __future__ import annotations

from typing import Any

from pydantic import BaseModel, ConfigDict, Field, ValidationError


class PlannerAction(BaseModel):
    """One action. `params` content is validated downstream, not here."""

    model_config = ConfigDict(extra="allow")

    name: str = Field(min_length=1)
    params: dict[str, Any] = Field(default_factory=dict)


class PlannerResponse(BaseModel):
    """The envelope the planner must return."""

    model_config = ConfigDict(extra="allow")

    explanation: str = ""
    actions: list[PlannerAction]
    plan: list[str] = Field(default_factory=list)


def _describe(err: dict) -> str:
    """A pydantic error as something worth showing a model on retry."""
    loc = ".".join(str(p) for p in err.get("loc", ())) or "response"
    msg = err.get("msg", "is invalid")
    return f"{loc}: {msg}"


def envelope_errors(parsed: Any) -> list[str]:
    """Human-readable reasons `parsed` is not a usable planner response.

    Empty list == usable. Expects `actions` to have already been canonicalized
    by `prepare()`, so the salvageable shapes are not reported as errors the
    model would then try to "fix".
    """
    if not isinstance(parsed, dict):
        return [f"response must be a JSON object, got {type(parsed).__name__}"]
    if "actions" not in parsed:
        return ["missing required field 'actions' (use [] when no action is needed)"]
    try:
        PlannerResponse.model_validate(parsed)
    except ValidationError as e:
        return [_describe(err) for err in e.errors()[:5]]
    return []


def prepare(parsed: Any, normalize) -> tuple[Any, list[str]]:
    """Canonicalize `parsed["actions"]`, then check the envelope.

    Returns `(parsed, errors)`; `errors` empty means usable.

    The subtle part is **reporting what normalization threw away.** `normalize`
    (validators._normalize_actions) is deliberately lossy — it skips entries it
    cannot make sense of, and returns `[]` outright for a non-list, non-dict.
    That silently converted "the model tried to act and got the shape wrong"
    into "the model chose not to act": a turn that did nothing and said nothing.
    So a drop is counted and named, and becomes a retry reason.

    Normalization is only attempted for list/dict — a string `actions` is left
    alone so the schema names the real problem.
    """
    if not isinstance(parsed, dict) or "actions" not in parsed:
        return parsed, envelope_errors(parsed)

    raw = parsed["actions"]
    if isinstance(raw, (list, dict)):
        normalized = normalize(raw)
        dropped = len(raw) - len(normalized)
        parsed["actions"] = normalized
        if raw and dropped > 0:
            return parsed, [
                f"actions: {dropped} of {len(raw)} entries were unusable — each "
                "must be an object with a non-empty 'name' and a 'params' object"
            ]

    return parsed, envelope_errors(parsed)
