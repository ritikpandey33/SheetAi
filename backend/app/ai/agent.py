"""
The agentic layer: plan -> approve -> execute over a base-file sheet.

This is the multi-step counterpart to `api/ai.py`'s reactive turn. A reactive
turn answers one question; this drives an open-ended goal ("clean this sheet")
across several steps, pausing for approval before anything is written.

WHAT IS RENTED AND WHAT IS OURS
-------------------------------
Pydantic AI supplies the loop, typed output, and the approval mechanism. It
supplies none of the guarantees: `validate_sql` still decides what SQL may run,
`count_write_sql` still measures by executing and rolling back, every write is
still one delta under one `batch_id`, and the reply is still a Pydantic model
the model cannot forge a completion into.

That split is deliberate. The loop is swappable; the guarantees are the product.
Nothing from `pydantic_ai` is allowed past this module — the API layer sees our
types only, so replacing the driver never reaches the frontend.

APPROVAL IS STATELESS
---------------------
A run that wants to write ends by returning `DeferredToolRequests` instead of a
reply. The caller stores `message_history` (plain data), shows the user what is
pending, and resumes with `DeferredToolResults`. There is no checkpointer and no
second persistence system — verified against the real library before this was
written, because it is the reason this library was chosen.
"""
from __future__ import annotations

import asyncio
import os
import uuid
from dataclasses import dataclass, field
from typing import Any, Optional

from pydantic import BaseModel, Field
from pydantic_ai import (
    Agent,
    ApprovalRequired,
    DeferredToolRequests,
    DeferredToolResults,
    RunContext,
    UsageLimits,
)
from pydantic_ai.messages import ModelMessagesTypeAdapter
from pydantic_ai_harness.planning import Planning
from sqlalchemy.ext.asyncio import AsyncSession

from app.ai.projection import (
    UnsafeSQLError,
    count_write_sql,
    get_base_projection,
    is_write_sql,
    run_queries_base,
    validate_sql,
)
from app.ai.sheet_tools import render_attachments, render_profiles
from app.db.delta_log import append_deltas, get_deltas

# An agent multiplies model calls against a reactive turn's two. This is the
# ceiling per run — set before the first real use, not after the first bill.
MAX_REQUESTS = int(os.environ.get("SHEET_AGENT_MAX_REQUESTS", "12"))

AGENT_MODEL = os.environ.get("SHEET_AGENT_MODEL", "openai:gpt-5-mini")

# Reasoning effort, for gpt-5-family models. Left unset, OpenAI picks its own
# default and the run pays for it: Artificial Analysis measures gpt-5-mini at
# HIGH effort with an **86 second** time-to-first-token. An agent makes several
# calls per goal, so that is minutes of silence.
#
# NOT "minimal" though, which is what the reactive planner pins. That path fills
# in a constrained JSON envelope, where thinking buys nothing. This one decides
# what to do to someone's data — some deliberation is the point. "low" is the
# compromise; raise it if plans come out shallow, and measure what it costs.
AGENT_REASONING = os.environ.get("SHEET_AGENT_REASONING", "low")


def _settings() -> Optional[dict]:
    """Per-run model settings. Only applied to models that understand them."""
    if AGENT_MODEL.startswith("openai:") and "gpt-5" in AGENT_MODEL:
        from pydantic_ai.models.openai import OpenAIChatModelSettings
        return OpenAIChatModelSettings(openai_reasoning_effort=AGENT_REASONING)
    return None


# ── What the caller gets back ────────────────────────────────────────────────

class WriteRecord(BaseModel):
    """One committed change. SERVER-AUTHORED — the model never fills this in."""
    purpose: str
    sql: str
    rows_affected: int
    batch_id: str
    # DDL changes the SHAPE, not rows. DuckDB reports no count for ALTER, so
    # quoting one ("1 row(s) affected" for a dropped column) is a number that
    # means nothing — worse than saying nothing, because it looks measured.
    is_schema_change: bool = False


class PendingWrite(BaseModel):
    """A write the agent wants to make, with a MEASURED count, awaiting a human."""
    approval_id: str
    purpose: str
    sql: str
    rows_affected: int
    is_schema_change: bool = False


class AgentReply(BaseModel):
    """The model's half of the answer. Deliberately small: everything the user
    is asked to trust (counts, what ran, what was committed) is attached by the
    server afterwards, never taken from here."""
    explanation: str = Field(
        description="Plain-English summary for the user. Never claim a change "
                    "was made — the server states that."
    )


class PlanStep(BaseModel):
    """One step of the model's own plan. Tracking, not intelligence — the model
    writes this; the capability only gives it somewhere structured to keep it."""
    content: str
    status: str   # pending | in_progress | completed | cancelled


class AgentTurn(BaseModel):
    """What the API layer returns. Contains no pydantic_ai types."""
    explanation: str
    plan: list[PlanStep] = []
    committed: list[WriteRecord] = []
    pending: list[PendingWrite] = []
    executed_sql: list[dict] = []
    data_changed: bool = False
    # Opaque to the client; handed back verbatim on resume.
    conversation: list[dict] = []
    awaiting_approval: bool = False


# ── Injected context ─────────────────────────────────────────────────────────

@dataclass
class SheetDeps:
    """Everything a tool needs, injected rather than prompted.

    `db` is here so a write can re-read the delta log: each write must build on
    the one before it, exactly as the reactive path does.
    """
    sheet_id: uuid.UUID
    base_file_url: str
    headers: list[str]
    sheet_name: str
    db: AsyncSession
    # Extra tables the user attached to this sheet, loaded alongside `sheet` in
    # the same connection so a lookup is an ordinary JOIN. Read once per run:
    # they change only through an explicit upload, unlike the delta log.
    attachments: list[dict] = field(default_factory=list)

    # Filled in by the tools; read by the API layer to build the honest envelope.
    committed: list[WriteRecord] = field(default_factory=list)
    executed_sql: list[dict] = field(default_factory=list)
    # tool_call_id -> (sql, purpose, count). The tool body runs AGAIN on resume,
    # so without this every approved write pays for its count twice — a real
    # execute-and-rollback over the whole column each time.
    counted: dict[str, tuple[str, str, int]] = field(default_factory=dict)
    schema_change: dict[str, bool] = field(default_factory=dict)


# The plan the model keeps as it works.
#
# NOT a planner: the Harness docs are explicit that this is "model-maintained,
# not algorithmic decomposition" — the model decides the steps, this just gives
# it somewhere structured to write them and surfaces them to the UI.
#
# The 9-tool default is narrowed to 3. Every tool schema costs prompt tokens on
# EVERY call in the loop, which is the tax that killed the 25-action write
# vocabulary; subtasks and dependency ordering are not worth that for the 1-4
# step runs we actually do. The plan itself rides an ephemeral tail behind a
# cache point, so it does not invalidate the cached prefix.
_planning = Planning(
    enable_subtasks=False,
    tools=["write_plan", "update_task_status", "read_plan"],
    guidance=(
        "Before proposing changes, write a short plan — one item per change you "
        "intend to make. Mark each in_progress as you work on it and completed "
        "once its write_sql call has been made. Keep it to the real steps; do "
        "not add an item for thinking or for asking the user."
    ),
)

agent = Agent(
    AGENT_MODEL,
    deps_type=SheetDeps,
    output_type=AgentReply,
    capabilities=[_planning],
    instructions=(
        "You are SheetAI's agent. You work on ONE spreadsheet, through SQL.\n\n"
        "HOW YOU WORK\n"
        "1. Look at the column profiles below before anything else — they already "
        "state how many values in each column are numeric, blank or dirty.\n"
        "2. MEASURE before you propose. If you do not know how many rows a change "
        "affects, run a SELECT and find out. Never estimate a count.\n"
        "3. Then CALL write_sql for each change, one step at a time.\n\n"
        "HOW APPROVAL WORKS — read this carefully\n"
        "Calling write_sql does NOT commit anything. It PROPOSES the change and "
        "pauses the run so the user can approve or skip it in the interface, "
        "with the row count you measured shown next to it.\n"
        "So: never ask permission in prose. Do not write \"say Go and I'll run "
        "it\" or \"shall I proceed?\" — the user cannot approve a sentence, and "
        "it wastes a turn. If you have decided a change should happen, CALL "
        "write_sql and let the approval step do its job.\n"
        "This is also why a BROAD goal (\"clean this sheet\") does not need a "
        "menu of options. Investigate, then PROPOSE THE WHOLE PLAN — one "
        "write_sql call per step. The user sees every step with its measured "
        "count and unticks anything they disagree with. Offering a numbered "
        "list of things you COULD do and waiting to be told is the failure "
        "mode here: it hands the work back to the person who asked you to do "
        "it. Propose; let them subtract.\n"
        "The only thing you must not do is act on a value you cannot read "
        "confidently — and the fix for that is a narrower WHERE clause, not an "
        "unanswered question.\n"
        "PROPOSE THE STEPS TOGETHER. Once you have measured everything, make "
        "all the write_sql calls in the SAME turn rather than one, waiting, "
        "then the next. The run pauses on the first one either way, so calling "
        "them together is what lets the user see the whole plan at once and "
        "tick off the parts they want — proposing one at a time makes them "
        "approve four separate times for one job.\n\n"
        "RULES THAT MATTER\n"
        "- Two tables, and CHOOSING THE WRONG ONE WILL MAKE YOU REPORT A DIRTY "
        "COLUMN AS CLEAN:\n"
        "    `sheet`    — typed. Ask it QUESTIONS ABOUT VALUES: totals, "
        "group-by, ranking, which rows match.\n"
        "    `base_raw` — the raw stored text, and what writes change. Ask it "
        "anything about HOW A VALUE IS WRITTEN: text that should be a number, "
        "stray characters, line breaks, leading zeros, spacing, duplicates of "
        "spelling.\n"
        "  Typing has already erased those problems from `sheet` — a value that "
        "would not parse is NULL there, so counting bad values in `sheet` "
        "returns zero no matter how many exist. When you are looking for "
        "something to CLEAN, query `base_raw`.\n"
        "  In `base_raw` everything is text: use TRY_CAST to compare numbers.\n"
        "- Column names are IDENTICAL in both tables. Use them double-quoted, "
        "exactly as the profile prints them.\n"
        "- CLEAN a value, never reformat one that is already clean. If a value "
        "is already in the target form, leave it byte-identical. Converting "
        "text to numbers must keep whole numbers whole: \"2\" must not become "
        "\"2.0\".\n"
        "- Never guess. If a value does not clearly match what you expect, write "
        "the WHERE clause so it is skipped, and say how many you skipped.\n"
        "- A VALUE YOU HAVE TO INTERPRET IS A GUESS, however obvious it feels. "
        "Deleting characters to make something parse is interpretation: \"1 1\" "
        "is not 11 — it could be 11, a typo for 1, or two quantities in one "
        "cell, and nothing in the sheet says which. \"1 234,5\" is not 12345. "
        "Do not call such a value unambiguous and do not repair it. Leave it "
        "byte-identical, exclude it in the WHERE clause, and TELL the user what "
        "you found and how many — they know what the data means and you do not. "
        "Reformatting a value you can already read (\"2.0\" -> \"2\") is "
        "cleaning; inventing the characters of one you cannot is not.\n"
        "- MATCHING CONTROL CHARACTERS: `LIKE '%\\r%'` does NOT match a carriage "
        "return — it looks for a literal backslash followed by 'r', and matches "
        "nothing. Use chr(13) / chr(10), e.g. "
        "`WHERE x LIKE '%' || chr(10) || '%'`, or `regexp_matches(x, '[\\r\\n]')`. "
        "A pattern that silently matches nothing makes you report a column as "
        "clean when it is not — worse than finding nothing at all.\n"
        "- If a query returns zero but the COLUMN PROFILE suggests otherwise, "
        "distrust the query, not the profile: the profile is a full scan of "
        "real values.\n"
        "- NEVER say a change has been made. The server reports what was written; "
        "if you claim it, you will be claiming something you cannot verify."
    ),
)


@agent.instructions
async def sheet_schema(ctx: RunContext[SheetDeps]) -> str:
    """The column profiles, as a dynamic instruction.

    Deliberately NOT a tool: this is needed on every run, and most questions are
    answered outright by it (D7/D8). Making the model spend a round trip to ask
    for its own schema would be pure latency.
    """
    deltas = await get_deltas(ctx.deps.db, ctx.deps.sheet_id)
    _con, columns, meta = await asyncio.to_thread(
        get_base_projection,
        ctx.deps.base_file_url, ctx.deps.headers, ctx.deps.sheet_name, deltas,
        ctx.deps.attachments,
    )
    return (
        "CURRENT SHEET\n"
        + render_profiles(columns, meta)
        + render_attachments(meta.get("attachments") or [])
    )


@agent.tool
async def read_sql(ctx: RunContext[SheetDeps], purpose: str, sql: str) -> str:
    """Answer a question about the sheet with a single SELECT against `sheet`.

    Use this to measure anything you are about to change. `purpose` is shown to
    the user next to the SQL, so write it readably ("count unparseable Qty").
    """
    try:
        validate_sql(sql)          # SELECT-only; the model does not get a vote
    except UnsafeSQLError as e:
        return f"REJECTED: {e}"

    deltas = await get_deltas(ctx.deps.db, ctx.deps.sheet_id)
    out, records = await asyncio.to_thread(
        run_queries_base,
        ctx.deps.base_file_url, ctx.deps.headers, ctx.deps.sheet_name,
        deltas, [{"purpose": purpose, "sql": sql}], ctx.deps.attachments,
    )
    ctx.deps.executed_sql.extend(records)
    return out


@agent.tool
async def write_sql(ctx: RunContext[SheetDeps], purpose: str, sql: str) -> str:
    """Change the sheet's data. ONE statement: UPDATE, DELETE, INSERT or ALTER
    TABLE, against `base_raw`.

    Requires the user's approval, and they are shown the affected-row count
    before deciding — so the count is measured BEFORE the gate, not after.
    """
    call_id = ctx.tool_call_id or ""

    # Count once per tool call. On resume the body runs again; re-measuring
    # would mean a second full execute-and-rollback over the column.
    cached = ctx.deps.counted.get(call_id)
    if cached is not None:
        _sql, _purpose, count = cached
    else:
        try:
            statement = validate_sql(sql, allow_write=True)
        except UnsafeSQLError as e:
            return f"REJECTED: {e}"
        if not is_write_sql(statement):
            return "REJECTED: that is not a write. Use read_sql for questions."

        deltas = await get_deltas(ctx.deps.db, ctx.deps.sheet_id)
        try:
            # Runs the REAL statement in a transaction and rolls it back, so the
            # number quoted to the user is produced by the statement that will
            # later commit — not by a second query that resembles it.
            count = await asyncio.to_thread(
                count_write_sql,
                ctx.deps.base_file_url, ctx.deps.headers, ctx.deps.sheet_name,
                deltas, statement, ctx.deps.attachments,
            )
        except Exception as e:                      # a bad statement must not kill the run
            return f"FAILED: {e}"
        ctx.deps.counted[call_id] = (statement, purpose, count)
        ctx.deps.schema_change[call_id] = statement.lstrip()[:5].upper() == "ALTER"

    # A statement that changes nothing must never reach the user. Asking them to
    # approve a no-op, then reporting "Done — 0 row(s). You can undo this.",
    # spends their attention and writes a delta for nothing. The deleted
    # `transform_column` refused a no-op for exactly this reason; the guard was
    # lost with the vocabulary and has to live here now.
    #
    # Told plainly, the model moves on to the next step instead of retrying.
    if count == 0:
        return (
            f"NO-OP: {purpose} would change 0 rows — the values are already in "
            f"that form. Not proposed. Move on to the next step."
        )

    if not ctx.tool_call_approved:
        raise ApprovalRequired()

    statement, purpose, count = ctx.deps.counted[call_id]
    batch_id = await append_deltas(ctx.deps.db, ctx.deps.sheet_id, [{
        "op": "sql",
        "payload": {"sql": statement},
        # "matched", not "affected": SQL counts the rows the statement
        # TOUCHED, which is not the same as the rows whose value changed.
        # A normalisation over an already-clean column reports thousands of
        # rows and alters none — and every reader hears "changed".
        "summary": f"{purpose} — {count:,} row(s) matched",
    }])
    await ctx.deps.db.commit()

    ddl = ctx.deps.schema_change.get(call_id, False)
    ctx.deps.committed.append(WriteRecord(
        purpose=purpose, sql=statement, rows_affected=count, batch_id=str(batch_id),
        is_schema_change=ddl,
    ))
    ctx.deps.executed_sql.append({
        "purpose": purpose, "sql": statement,
        "row_count": None if ddl else count,
    })
    return ("Committed: " + purpose +
            (" — schema changed." if ddl else f" — {count:,} row(s) matched."))


# ── Running it ───────────────────────────────────────────────────────────────

def _plan(messages: list) -> list[PlanStep]:
    """The model's current plan, read back out of its own tool calls.

    Deliberately reconstructed from the message history rather than from the
    plan store: the store is per-run and in-memory by default, while the
    history is what we already hand the client and take back on resume. One
    source of truth, and it survives the approval boundary for free.

    `write_plan` replaces the whole list, so the LAST one wins; status changes
    after it are then applied on top.
    """
    items: list[dict] = []
    for m in messages:
        for part in getattr(m, "parts", []):
            if getattr(part, "part_kind", None) != "tool-call":
                continue
            args = part.args
            if isinstance(args, str):
                try:
                    import json
                    args = json.loads(args)
                except ValueError:
                    continue
            if not isinstance(args, dict):
                continue
            if part.tool_name == "write_plan":
                raw = args.get("items") or args.get("plan") or []
                items = [dict(i) for i in raw if isinstance(i, dict)]
            elif part.tool_name == "update_task_status" and items:
                tid, status = args.get("task_id"), args.get("status")
                for i, it in enumerate(items):
                    if str(it.get("id", i + 1)) == str(tid):
                        it["status"] = status or it.get("status")

    return [
        PlanStep(
            content=str(i.get("content") or i.get("task") or ""),
            status=str(i.get("status") or "pending"),
        )
        for i in items
        if (i.get("content") or i.get("task"))
    ]


def _pending(requests: DeferredToolRequests, deps: SheetDeps) -> list[PendingWrite]:
    """Approval requests + the counts the tool already measured for them."""
    out: list[PendingWrite] = []
    for call in requests.approvals:
        sql, purpose, count = deps.counted.get(
            call.tool_call_id, ("", call.tool_name, 0)
        )
        out.append(PendingWrite(
            approval_id=call.tool_call_id, purpose=purpose, sql=sql, rows_affected=count,
            is_schema_change=deps.schema_change.get(call.tool_call_id, False),
        ))
    return out


def _turn(result: Any, deps: SheetDeps) -> AgentTurn:
    """Translate a pydantic_ai result into OUR type. The boundary: nothing from
    the library travels past here."""
    output = result.output
    waiting = isinstance(output, DeferredToolRequests)
    messages = result.all_messages()
    return AgentTurn(
        explanation=("" if waiting else output.explanation),
        plan=_plan(messages),
        committed=list(deps.committed),
        pending=_pending(output, deps) if waiting else [],
        executed_sql=list(deps.executed_sql),
        data_changed=bool(deps.committed),
        # Messages are a tagged union, not plain models — they round-trip only
        # through the library's own adapter. This is the ONE pydantic_ai detail
        # that leaks into our type, and it leaks as plain JSON, not as a class.
        conversation=ModelMessagesTypeAdapter.dump_python(messages, mode="json"),
        awaiting_approval=waiting,
    )


async def stream(
    goal: str,
    *,
    sheet_id: uuid.UUID,
    base_file_url: str,
    headers: list[str],
    sheet_name: str,
    db: AsyncSession,
    attachments: Optional[list[dict]] = None,
):
    """Run a goal, yielding progress as OUR OWN events, then the final turn.

    A goal takes several model calls. Without this the user waits in silence and
    reasonably concludes it has hung.

    Every event is translated into a plain dict here. Nothing from `pydantic_ai`
    reaches the API layer or the browser — that is the line that keeps the
    driver swappable, and skipping it is exactly how a UI ends up welded to a
    library's internal shapes.
    """
    from pydantic_ai.messages import FunctionToolCallEvent, FunctionToolResultEvent

    deps = SheetDeps(
        sheet_id=sheet_id, base_file_url=base_file_url, headers=headers,
        sheet_name=sheet_name, db=db, attachments=list(attachments or []),
    )

    # Readable labels: the user sees what it is DOING, not a tool name.
    doing = {
        "read_sql": "Looking at the data",
        "write_sql": "Preparing a change",
        "write_plan": "Working out a plan",
        "update_task_status": "Updating the plan",
        "read_plan": "Checking the plan",
    }

    async with agent.run_stream_events(
        goal,
        deps=deps,
        output_type=[AgentReply, DeferredToolRequests],
        usage_limits=UsageLimits(request_limit=MAX_REQUESTS),
        model_settings=_settings(),
    ) as handle:
        async for event in handle:
            if isinstance(event, FunctionToolCallEvent):
                name = event.part.tool_name
                args = event.part.args if isinstance(event.part.args, dict) else {}
                yield {
                    "type": "step",
                    "label": doing.get(name, name),
                    # `purpose` is the model's own readable description of the
                    # query — far better progress text than a tool name.
                    "detail": str(args.get("purpose") or "")[:160],
                }
            elif isinstance(event, FunctionToolResultEvent):
                content = getattr(event, "content", "")
                if isinstance(content, str) and content.startswith(("REJECTED", "FAILED")):
                    yield {"type": "step_failed", "detail": content[:200]}

        result = handle.result

    turn = _turn(result, deps)
    yield {"type": "done", "turn": turn.model_dump(mode="json")}


async def start(
    goal: str,
    *,
    sheet_id: uuid.UUID,
    base_file_url: str,
    headers: list[str],
    sheet_name: str,
    db: AsyncSession,
    attachments: Optional[list[dict]] = None,
) -> AgentTurn:
    """Begin a goal. Returns either a reply or a set of writes awaiting approval."""
    deps = SheetDeps(
        sheet_id=sheet_id, base_file_url=base_file_url, headers=headers,
        sheet_name=sheet_name, db=db, attachments=list(attachments or []),
    )
    result = await agent.run(
        goal,
        deps=deps,
        output_type=[AgentReply, DeferredToolRequests],
        usage_limits=UsageLimits(request_limit=MAX_REQUESTS),
        model_settings=_settings(),
    )
    return _turn(result, deps)


async def resume(
    approvals: dict[str, bool],
    conversation: list[dict],
    *,
    sheet_id: uuid.UUID,
    base_file_url: str,
    headers: list[str],
    sheet_name: str,
    db: AsyncSession,
    counted: Optional[dict[str, tuple[str, str, int]]] = None,
    attachments: Optional[list[dict]] = None,
) -> AgentTurn:
    """Continue after the user decided. `approvals` maps approval_id -> keep/skip.

    The conversation is handed back verbatim; nothing was held server-side
    between the two calls.
    """
    deps = SheetDeps(
        sheet_id=sheet_id, base_file_url=base_file_url, headers=headers,
        sheet_name=sheet_name, db=db, counted=dict(counted or {}),
        attachments=list(attachments or []),
    )
    results = DeferredToolResults()
    for call_id, approved in approvals.items():
        results.approvals[call_id] = bool(approved)

    result = await agent.run(
        message_history=ModelMessagesTypeAdapter.validate_python(conversation),
        deferred_tool_results=results,
        deps=deps,
        output_type=[AgentReply, DeferredToolRequests],
        usage_limits=UsageLimits(request_limit=MAX_REQUESTS),
        model_settings=_settings(),
    )
    return _turn(result, deps)
