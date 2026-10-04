"""
Which workflow is this document for?

One sender can be listed on many workflows. Asking every one of them "is this
yours?" costs a model call per workflow per attachment, and none of them can
say "no - it is the catalogue workflow's". So one ROUTER decides, per account,
and its cost does not grow with the number of workflows:

  1. CARD     Each workflow carries a short description of the documents it
              takes, written by the model ONCE (when the workflow is first
              routed to, and again only when its name, columns or document
              notes change). The router reads cards, never whole workflows.
  2. SHORTLIST  When more than a handful of workflows are candidates, the
              closest few are picked by word overlap between the document and
              each card. No model call.
  3. ROUTE    One model call per attachment: the email, the start of the
              document, and the shortlisted cards. It answers yes / no /
              unsure for each, with a reason a person can read.

The router only decides who READS a document. Reading it, checking it against
the rules and adding rows stay with the pipeline, so a wrong route ends up as
held rows or an obviously empty run, not as bad data in a sheet.

Each account is routed separately: one account's cards are never shown in
another account's routing call.
"""
from __future__ import annotations

import hashlib
import json
import re
from typing import Awaitable, Callable, Optional

Call = Callable[[list[dict]], Awaitable[dict]]

# How many cards one routing call reads. Above this, shortlist first.
MAX_CARDS = 5
PREVIEW_CHARS = 2_500


# ── Cards ────────────────────────────────────────────────────────────────────

def card_hash(name: str, columns: list[str], instructions: str) -> str:
    """Changes exactly when the card would: name, target columns, document notes."""
    blob = json.dumps([name, columns, instructions.strip()], ensure_ascii=False)
    return hashlib.sha256(blob.encode("utf-8")).hexdigest()[:16]


def fallback_card(name: str, columns: list[str], instructions: str) -> str:
    """A card with no model behind it - used when the model call fails, so a
    workflow is never left unroutable."""
    text = f"{name}. Fills a sheet with the columns: {', '.join(columns[:30])}."
    if instructions.strip():
        text += " " + instructions.strip()[:300]
    return text


_CARD_SYSTEM = """You describe a data workflow so that incoming documents can be routed to it.

Return ONLY a JSON object: {"card": "<40 to 60 words>"}
The card must say, concretely: what kind of document this workflow takes (e.g. supplier
invoices, order confirmations, product catalogues, bank statements), what one row of it
records, and the fields that identify such a document. If the notes say what it must NOT
take, include that. No filler, no "this workflow"."""


async def write_card(call: Call, name: str, columns: list[str], instructions: str) -> str:
    user = "\n".join([
        f"WORKFLOW NAME: {name}",
        "COLUMNS OF THE SHEET IT FILLS: " + json.dumps(columns, ensure_ascii=False),
        "WHAT THE USER SAID ABOUT ITS DOCUMENTS: " + (instructions.strip() or "(nothing)"),
    ])
    try:
        parsed = await call([
            {"role": "system", "content": _CARD_SYSTEM},
            {"role": "user", "content": user},
        ])
        card = str((parsed or {}).get("card", "")).strip()
    except Exception:                                     # noqa: BLE001
        card = ""
    return card[:600] or fallback_card(name, columns, instructions)


# ── Shortlist (no model) ─────────────────────────────────────────────────────

_WORD = re.compile(r"[a-z0-9]{3,}")
_COMMON = frozenset(
    "the and for with from this that are was were has have not you your our its all any "
    "per each one two will can may must only also into sheet column columns row rows "
    "workflow document documents file files data".split()
)


def _words(text: str) -> set[str]:
    return {w for w in _WORD.findall((text or "").lower()) if w not in _COMMON}


def shortlist(document: str, candidates: list[dict], k: int = MAX_CARDS) -> list[dict]:
    """The `k` candidates whose card and columns share most words with the
    document, most similar first. Stable for ties (input order).

    Deliberately crude: it only has to keep the right workflow inside the top
    few out of many, not pick it - the routing call does that.
    """
    if len(candidates) <= k:
        return list(candidates)
    doc = _words(document)
    scored = []
    for i, c in enumerate(candidates):
        own = _words(c.get("card", "")) | _words(" ".join(c.get("columns") or []))
        score = len(doc & own) / (len(own) ** 0.5 or 1)
        scored.append((-score, i, c))
    scored.sort()
    return [c for _s, _i, c in scored[:k]]


# ── Route (one model call) ───────────────────────────────────────────────────

_ROUTE_SYSTEM = """You route an email attachment to the data workflows that should read it.

You are given the email, the start of the attachment, and a numbered list of workflows, each
with a description of the documents it takes.

Return ONLY a JSON object:
{"kind": "<what the attachment is, 2-6 words>",
 "workflows": [{"n": <number>, "decision": "yes" | "no" | "unsure", "reason": "<one short sentence>"}]}

Give one entry for EVERY numbered workflow.
- "yes": the attachment clearly contains the kind of records that workflow fills its sheet with.
- "no": it clearly does not - it is a different kind of document, or belongs to another workflow.
- "unsure": you cannot tell. Prefer "unsure" to guessing.
A document usually belongs to ONE workflow. Say "yes" to more than one only when it truly
contains records each of them takes. A brochure, terms and conditions, a logo or a signature
belongs to none."""


def route_messages(
    *, email_note: str, filename: str, preview: str, candidates: list[dict]
) -> list[dict]:
    listing = "\n".join(
        f"{i + 1}. {c['name']} - {c['card']}" for i, c in enumerate(candidates)
    )
    user = "\n\n".join([
        "THE EMAIL:\n" + (email_note or "").strip(),
        f"ATTACHMENT FILENAME: {filename}",
        "START OF THE ATTACHMENT:\n" + (preview or "(no readable text)")[:PREVIEW_CHARS],
        "WORKFLOWS:\n" + listing,
    ])
    return [
        {"role": "system", "content": _ROUTE_SYSTEM},
        {"role": "user", "content": user},
    ]


async def route(
    call: Call, *, email_note: str, filename: str, preview: str, candidates: list[dict]
) -> tuple[str, dict[str, tuple[str, str]]]:
    """(what the document is, {workflow id: (decision, reason)}).

    Every candidate gets an answer. Anything missing or malformed is `unsure`:
    that is shown to the user instead of acted on.
    """
    if not candidates:
        return "", {}
    try:
        parsed = await call(route_messages(
            email_note=email_note, filename=filename, preview=preview, candidates=candidates
        ))
    except Exception as e:                                # noqa: BLE001
        why = f"could not check this attachment ({str(e)[:120]})"
        return "", {c["id"]: ("unsure", why) for c in candidates}

    kind = str((parsed or {}).get("kind", "")).strip()[:80]
    answers: dict[str, tuple[str, str]] = {}
    for item in (parsed or {}).get("workflows") or []:
        if not isinstance(item, dict):
            continue
        try:
            n = int(item.get("n"))
        except (TypeError, ValueError):
            continue
        if not 1 <= n <= len(candidates):
            continue
        decision = str(item.get("decision", "")).strip().lower()
        if decision not in ("yes", "no", "unsure"):
            decision = "unsure"
        answers[candidates[n - 1]["id"]] = (decision, str(item.get("reason", "")).strip()[:200])
    for c in candidates:
        answers.setdefault(c["id"], ("unsure", "the check gave no clear answer for this workflow"))
    return kind, answers


def elsewhere_reason(kind: str, reason: str, taken_by: list[str]) -> str:
    """Why a workflow did NOT get a document - naming who did, when someone did."""
    what = kind or "this document"
    if taken_by:
        return f"{what[:1].upper() + what[1:]} - it went to {', '.join(taken_by)}. {reason}".strip()
    return reason or f"{what[:1].upper() + what[1:]} is not something this workflow takes."


def stored_card(source: Optional[dict], current_hash: str) -> Optional[str]:
    """The workflow's saved card, if it still describes the workflow as it is."""
    card = (source or {}).get("card") or {}
    if isinstance(card, dict) and card.get("hash") == current_hash and card.get("text"):
        return str(card["text"])
    return None
