"""The agentic layer's contract — the parts that hold without a model call.

The live loop is verified by running it (it needs OpenAI and a real sheet).
What is pinned here is everything that must be true regardless of what the
model says: the boundary that keeps the driver swappable, the validation the
tools do before anything executes, and the rule that a completion claim is
server-authored.
"""
import asyncio
import inspect
import uuid
from dataclasses import dataclass, field

import pytest

from app.ai import agent as A


# ── The boundary ────────────────────────────────────────────────────────────
# Nothing from pydantic_ai may travel past this module. That is the line that
# stops a library swap from reaching the API or the frontend — the lesson from
# the chat-UI library that had to be torn out.

def test_the_reply_type_leaks_no_library_types():
    for name, f in A.AgentTurn.model_fields.items():
        ann = str(f.annotation)
        assert "pydantic_ai" not in ann, f"AgentTurn.{name} exposes {ann}"


def test_the_conversation_is_plain_json():
    """It is handed to the client and posted back verbatim, so it has to be
    data, not objects."""
    ann = str(A.AgentTurn.model_fields["conversation"].annotation)
    assert "dict" in ann and "pydantic_ai" not in ann


# ── The honest envelope ─────────────────────────────────────────────────────

def test_the_model_cannot_state_a_row_count():
    """`AgentReply` is what the MODEL fills in. If it could carry a count, the
    product would be quoting a number nobody measured — the phantom-completion
    scar, one layer up."""
    assert set(A.AgentReply.model_fields) == {"explanation"}


def test_counts_and_commits_are_server_authored():
    """They live on types the model never fills in."""
    assert "rows_affected" in A.WriteRecord.model_fields
    assert "batch_id" in A.WriteRecord.model_fields
    assert "rows_affected" in A.PendingWrite.model_fields


# ── Tools ───────────────────────────────────────────────────────────────────

def test_exactly_two_sql_tools_are_registered():
    """Tool schemas cost prompt tokens on EVERY call in the loop, and selection
    accuracy falls as the list grows — the lesson that killed the 25-action
    write vocabulary. Adding a tool should be a deliberate act."""
    names = set(A.agent._function_toolset.tools)
    assert names == {"read_sql", "write_sql"}


def test_the_schema_is_an_instruction_not_a_tool():
    """Profiles are needed on every run and answer most questions outright, so
    making the model spend a round trip asking for its own schema would be pure
    latency (D7/D8)."""
    assert "sheet_schema" not in A.agent._function_toolset.tools
    assert inspect.iscoroutinefunction(A.sheet_schema)


@dataclass
class _Ctx:
    """Enough RunContext for the validation paths, which run before any I/O."""
    deps: object
    tool_call_id: str = "call_1"
    tool_call_approved: bool = False


@dataclass
class _Deps:
    sheet_id: uuid.UUID = uuid.uuid4()
    base_file_url: str = "local://x.parquet"
    headers: list = field(default_factory=list)
    sheet_name: str = "S"
    db: object = None
    committed: list = field(default_factory=list)
    executed_sql: list = field(default_factory=list)
    counted: dict = field(default_factory=dict)
    schema_change: dict = field(default_factory=dict)


def test_read_sql_refuses_a_write():
    """The read tool must not become a back door to the write path."""
    out = asyncio.run(A.read_sql(
        _Ctx(deps=_Deps()), "sneak", 'UPDATE base_raw SET "a" = 1'
    ))
    assert out.startswith("REJECTED")


def test_write_sql_refuses_a_select():
    """A SELECT through the write tool would demand approval for a question."""
    out = asyncio.run(A.write_sql(_Ctx(deps=_Deps()), "ask", "SELECT * FROM sheet"))
    assert out.startswith("REJECTED")


def test_write_sql_refuses_the_wrong_table():
    """`sheet` is a typed VIEW. A write aimed at it would target a different
    type world from the one replay runs in — the bug that made transforms
    crash on DOUBLE columns."""
    out = asyncio.run(A.write_sql(
        _Ctx(deps=_Deps()), "wrong table", 'UPDATE sheet SET "a" = 1'
    ))
    assert out.startswith("REJECTED") and "base_raw" in out


def test_an_approved_write_does_not_re_measure():
    """The tool body runs AGAIN on resume. Without the per-call cache, every
    approved write pays for a second execute-and-rollback over the column —
    verified against the real library, which called the body twice."""
    deps = _Deps(counted={"call_1": ('UPDATE base_raw SET "a" = 1', "fix a", 42)})
    ctx = _Ctx(deps=deps, tool_call_id="call_1", tool_call_approved=False)

    # Not approved yet: it must pause, and must NOT have re-counted.
    with pytest.raises(A.ApprovalRequired):
        asyncio.run(A.write_sql(ctx, "fix a", 'UPDATE base_raw SET "a" = 1'))
    assert deps.counted["call_1"][2] == 42


# ── Translation ─────────────────────────────────────────────────────────────

def test_a_pending_write_carries_the_measured_count():
    """What the user approves must show the number the TOOL measured, not one
    the model reported."""
    deps = _Deps(counted={"c1": ("UPDATE base_raw SET x = 1", "normalise x", 212)})

    class _Call:
        tool_call_id = "c1"
        tool_name = "write_sql"

    class _Req:
        approvals = [_Call()]

    pending = A._pending(_Req(), deps)
    assert len(pending) == 1
    assert pending[0].rows_affected == 212
    assert pending[0].purpose == "normalise x"


def test_a_run_cap_is_set():
    """An agent multiplies model calls against a reactive turn's two."""
    assert A.MAX_REQUESTS > 0


# ── Streaming ───────────────────────────────────────────────────────────────

def test_an_sse_event_ends_with_a_blank_line():
    """The blank line is what tells the browser an event is complete. Without
    it the stream delivers nothing and the UI looks hung — which is the exact
    failure streaming exists to prevent."""
    from app.api.sheets import _sse
    out = _sse({"type": "step", "label": "Looking at the data"})
    assert out.startswith("data: ")
    assert out.endswith("\n\n")
    assert "\n" not in out[6:-2], "a newline inside the payload would split the event"


def test_stream_events_carry_no_library_types():
    """Same boundary as AgentTurn: the browser must never see pydantic_ai
    shapes, or a library swap reaches the frontend."""
    import inspect
    src = inspect.getsource(A.stream)
    for shape in ('"type": "step"', '"type": "done"', '"turn"'):
        assert shape in src, f"stream should emit {shape}"
    assert "model_dump" in src, "the turn should cross as plain JSON"


# ── Formatting (P5) ─────────────────────────────────────────────────────────

def test_formatting_is_separate_from_data_writes():
    """Colour and frozen panes are not IN the data, so they cannot be SQL —
    and they are not data writes either. Mixing the two sets would either send
    formatting through the delta log or drop it on the floor, which is what
    used to happen."""
    from app.ai.validators import FORMAT_ACTIONS, ALLOWED_ACTIONS, SERVER_SIDE_TOOLS
    assert FORMAT_ACTIONS.isdisjoint(SERVER_SIDE_TOOLS)
    for name in FORMAT_ACTIONS:
        assert name in ALLOWED_ACTIONS, f"{name} must still be emittable by the model"


def test_a_sheet_stores_format_rules_not_cells():
    """Per-cell storage would mean a record for every cell of a 100k-row sheet,
    and the format would vanish the next time the band repainted. Rules are
    re-evaluated against whatever rows are on screen."""
    from app.db.models import Sheet
    assert "format_rules" in Sheet.__mapper__.attrs.keys()


def test_a_write_that_changes_nothing_is_not_proposed():
    """Observed live: the agent proposed a canonicalisation, the user approved
    it, and it affected 0 rows — leaving a delta for nothing, a "Done" for work
    not done, and an Undo button for a change that never happened.

    The deleted `transform_column` refused a no-op for exactly this reason. The
    guard was lost with the write vocabulary; it lives here now."""
    deps = _Deps(counted={"call_1": ('UPDATE base_raw SET "a" = "a"', "tidy a", 0)})
    ctx = _Ctx(deps=deps, tool_call_id="call_1", tool_call_approved=False)

    out = asyncio.run(A.write_sql(ctx, "tidy a", 'UPDATE base_raw SET "a" = "a"'))
    assert out.startswith("NO-OP")
    assert not deps.committed, "a no-op must not commit a delta"


def test_the_instructions_forbid_repairing_a_value_it_cannot_read():
    """Observed with gpt-5.6-luna on a real sheet: asked to clean Qty, it turned
    the three `1 1` values into `11` and called them "unambiguous". They are not
    — 1 1 could be eleven, a typo for one, or two quantities in one cell.

    The deleted transform whitelist made this structurally impossible: no
    function could produce 11 from "1 1". With open SQL the only guard is the
    instruction, so the instruction has to name the case."""
    i = A.agent._instructions
    i = i if isinstance(i, str) else str(i)
    assert '"1 1"' in i, "the observed failure case must be named explicitly"
    assert "is a guess" in i.lower() or "IS A GUESS" in i


def test_format_application_is_muted_and_uses_the_painted_rows():
    """Two bugs found by reading the code back, both from the same scar.

    1. Controller writes MUST be muted. Styling emits its own mutation, and an
       unmuted one is captured by attachEditCapture as a user edit — the
       controller would try to persist a highlight as cell DATA. This is the
       same rule that stops the eviction pass wiping the dataset on scroll.
    2. The rules are evaluated against the rows just painted, not read back
       with getValue(): a 400-row background fill would otherwise make 400
       round-trips into Univer to learn values we had just written.
    """
    import pathlib, re
    src = (pathlib.Path(__file__).resolve().parents[2]
           / "frontend" / "src" / "services" / "windowedSheet.ts").read_text(encoding="utf-8")

    body = src[src.index("private applyFormats("):]
    body = body[:body.index("\n  }")]
    assert "this.mute(" in body, "applyFormats must run muted"
    assert "getValue()" not in body, "must use the painted rows, not read back"
    assert re.search(r"private applyFormats\(startRow: number, rows: SheetRow\[\]\)", src)


def test_a_restyle_replaces_its_rule_rather_than_stacking():
    """Observed live: "highlight Qty > 10 yellow" then "make it green" stored
    TWO rules. Both then ran on every painted band — the dead yellow one first,
    the green one over it. Five colour changes would mean five repaints per
    band, and the stored rules would no longer describe the sheet."""
    import pathlib
    src = (pathlib.Path(__file__).resolve().parents[1]
           / "app" / "api" / "ai.py").read_text(encoding="utf-8")
    block = src[src.index("if formats:"):]
    block = block[:block.index("sheet.format_rules = rules")]
    assert "def target(" in block, "a rule must be identified by what it targets"
    assert "!= target(new)" in block, "the superseded rule must be dropped"


def test_styling_reapplies_the_type_tag():
    """setBackgroundColor replaces the cell style and takes `t` with it, so a
    highlighted row right-aligns while its neighbours do not — and per the
    type-tag scar an untagged cell also breaks the sort comparator. Verified
    visually: every highlighted row was right-aligned, every other row was not.
    """
    import pathlib
    src = (pathlib.Path(__file__).resolve().parents[2]
           / "frontend" / "src" / "services" / "windowedSheet.ts").read_text(encoding="utf-8")
    assert "private retag(" in src
    assert "this.retag(" in src, "the highlight path must put the tag back"
