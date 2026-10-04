"""
Is this attachment meant for this workflow?

One cheap model call per attachment, after the free filters in `mail.py` and
before anything is staged. The email's own words are the strongest signal —
"please find the September invoice attached" — so the subject and body go in
alongside the start of the document.

Three answers, not two. `unsure` is held for the user rather than guessed
either way: running a brochure through an invoice workflow wastes a parse and
fills the run list with junk, and skipping a real invoice loses data quietly.
"""
from __future__ import annotations

import json
from typing import Awaitable, Callable

PREVIEW_CHARS = 2_500
# How much of the document a workflow reads when it checks for itself, after
# the router could not tell. The answer may be on page three.
DEEP_PREVIEW_CHARS = 12_000

_SYSTEM = """You decide whether an email attachment is a document a data workflow should read.

Return ONLY a JSON object: {"decision": "yes" | "no" | "unsure", "reason": "<one short sentence>"}
- "yes": the attachment clearly contains the kind of records the workflow fills its columns with.
- "no": it clearly does not (a brochure, terms and conditions, a signature, a different kind of document).
- "unsure": you cannot tell. Prefer "unsure" to guessing."""


def build_messages(
    *,
    workflow_name: str,
    columns: list[str],
    instructions: str,
    email_note: str,
    filename: str,
    preview: str,
    sample_rows: list[list] | None = None,
    rules: list[str] | None = None,
    preview_chars: int = PREVIEW_CHARS,
) -> list[dict]:
    parts = [
        f"WORKFLOW: {workflow_name}",
        "IT FILLS THESE COLUMNS: " + json.dumps(columns, ensure_ascii=False),
    ]
    if instructions.strip():
        parts.append("WHAT THE USER SAID ABOUT THESE DOCUMENTS: " + instructions.strip())
    if sample_rows:
        parts.append(
            "ROWS ALREADY IN ITS SHEET (what a record here looks like):\n"
            + "\n".join(json.dumps(r, ensure_ascii=False, default=str) for r in sample_rows[:3])
        )
    if rules:
        parts.append(
            "RULES EVERY ROW MUST MEET (they show which fields matter):\n"
            + "\n".join(f"- {r}" for r in rules[:12])
        )
    parts.append("THE EMAIL:\n" + email_note.strip())
    parts.append(f"ATTACHMENT FILENAME: {filename}")
    parts.append(
        ("THE ATTACHMENT:\n" if preview_chars > PREVIEW_CHARS else "START OF THE ATTACHMENT:\n")
        + (preview or "(no readable text)")[:preview_chars]
    )
    return [
        {"role": "system", "content": _SYSTEM},
        {"role": "user", "content": "\n\n".join(parts)},
    ]


async def decide(
    call: Callable[[list[dict]], Awaitable[dict]], **kwargs
) -> tuple[str, str]:
    """(decision, reason). Anything malformed becomes `unsure` — the safe
    answer, because it is shown to the user instead of acted on."""
    try:
        parsed = await call(build_messages(**kwargs))
    except Exception as e:                                # noqa: BLE001
        return "unsure", f"could not check this attachment ({str(e)[:120]})"
    decision = str((parsed or {}).get("decision", "")).strip().lower()
    reason = str((parsed or {}).get("reason", "")).strip()[:200]
    if decision not in ("yes", "no", "unsure"):
        return "unsure", reason or "the check gave no clear answer"
    return decision, reason
