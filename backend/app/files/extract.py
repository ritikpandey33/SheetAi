"""
A document (PDF, image) -> rows in a GIVEN set of columns.

The existing PDF path (`parsers` + `sheet_builder`) hands back whatever tables
the document happens to contain, in the document's own columns. A workflow
needs the opposite: these columns, filled from this document. So the text comes
from the same parser, and a model call arranges it into the columns asked for.

THE MODEL COPIES, IT DOES NOT REFORMAT — AND IS CHECKED
--------------------------------------------------------
The prompt tells the model to copy every value exactly as printed. That is not
only about fidelity: it is what makes the output CHECKABLE. `unverified_columns`
looks for each extracted value in the document's text, and a value that is not
there marks its row. A workflow run holds such rows back.

A model that tidied "12/09/2015" into "2015-09-12" would fail that check on
every row, so tidying is left to the workflow's cleaning steps, which are
deterministic SQL the user has already seen.

This is a check for INVENTED values. It cannot tell that a real value was put
in the wrong column; rules on the workflow are what catch that.
"""
from __future__ import annotations

import json
import re
from typing import Any, Awaitable, Callable, Optional

SOURCE_FILE = "_source_file"
UNVERIFIED = "_unverified"

# Text handed to the model per call. Bounds the OUTPUT too: a page of line
# items in, a page of rows out.
CHUNK_CHARS = 12_000
MAX_CHUNKS = 12
# What every later chunk is told about the start of the document, so a line
# item on page 4 can still be given the invoice number printed on page 1.
HEADER_CHARS = 1_500


class ExtractionError(ValueError):
    """Nothing usable came out of the document. Written for the user."""


# ── Prompt ───────────────────────────────────────────────────────────────────

_SYSTEM = """You copy data out of a document into a table with FIXED columns.

Return ONLY a JSON object: {"rows": [[...], [...]]}
- Each inner array is one row, with exactly one entry per column, in the column order given.
- Use null for a column the document has no value for. Never guess, compute or infer a value.
- Copy every value EXACTLY as it is printed: same digits, same separators, same date format,
  same spelling. Do not reformat, translate, round or convert anything.
- One row per record the columns describe. If the columns describe line items, return one row
  per line item and repeat the document-level values (number, date, party) on every row.
- If the document contains nothing these columns describe, return {"rows": []}.
- Leave out totals, subtotals and repeated header lines unless a column asks for them."""


def build_messages(
    text: str, columns: list[str], instructions: str = "", header: str = "",
    email_note: str = "",
) -> list[dict]:
    parts = ["COLUMNS (in this order):\n" + json.dumps(columns, ensure_ascii=False)]
    if instructions.strip():
        parts.append("WHAT THE USER SAID ABOUT THESE DOCUMENTS:\n" + instructions.strip())
    if email_note.strip():
        parts.append(
            "THE MESSAGE THIS DOCUMENT ARRIVED WITH (context only; take values from "
            "the document):\n" + email_note.strip()
        )
    if header.strip():
        parts.append(
            "START OF THE DOCUMENT (for document-level values such as its number "
            "and date; do not create rows from this part):\n" + header.strip()
        )
    parts.append("DOCUMENT TEXT:\n" + text)
    return [
        {"role": "system", "content": _SYSTEM},
        {"role": "user", "content": "\n\n".join(parts)},
    ]


def chunks(text: str, size: int = CHUNK_CHARS) -> list[str]:
    """Split on line boundaries so a table row is never cut in half."""
    out: list[str] = []
    current: list[str] = []
    length = 0
    for line in text.splitlines(keepends=True):
        if length + len(line) > size and current:
            out.append("".join(current))
            current, length = [], 0
        current.append(line)
        length += len(line)
    if current:
        out.append("".join(current))
    return out


# ── Reading the response ─────────────────────────────────────────────────────

def rows_from_response(parsed: Any, columns: list[str]) -> list[list[Optional[str]]]:
    """Validate the model's object into rows. A row of the wrong width is
    DROPPED and counted by the caller comparing lengths — padding it would put
    values under the wrong headers, which is worse than losing the row."""
    raw = parsed.get("rows") if isinstance(parsed, dict) else None
    if not isinstance(raw, list):
        raise ExtractionError("The document could not be read into rows.")
    rows: list[list[Optional[str]]] = []
    for r in raw:
        if isinstance(r, dict):
            r = [r.get(c) for c in columns]
        if not isinstance(r, list) or len(r) != len(columns):
            continue
        cells = [None if v is None or str(v).strip() == "" else str(v).strip() for v in r]
        if any(c is not None for c in cells):
            rows.append(cells)
    return rows


# ── Verification ─────────────────────────────────────────────────────────────

_SQUASH = re.compile(r"[\s|*_`]+")
_NUMBER = re.compile(r"-?\d[\d,]*\.?\d*")


def _squash(s: str) -> str:
    # Whitespace and markdown table/emphasis characters carry no meaning and
    # differ between the parser's text and the model's copy of it.
    return _SQUASH.sub("", s).lower()


def _as_number(s: str) -> Optional[float]:
    t = s.strip().replace(",", "").replace(" ", "")
    t = re.sub(r"^[^\d\-.(]+|[^\d.)]+$", "", t)            # currency signs, units
    if t.startswith("(") and t.endswith(")"):
        t = "-" + t[1:-1]
    try:
        return float(t)
    except ValueError:
        return None


class SourceText:
    """The document's text, prepared once for many lookups."""

    def __init__(self, *texts: str):
        joined = "\n".join(t for t in texts if t)
        self._squashed = _squash(joined)
        self._numbers = set()
        for m in _NUMBER.finditer(joined):
            n = _as_number(m.group(0))
            if n is not None:
                self._numbers.add(round(n, 6))

    def contains(self, value: str) -> bool:
        if _squash(value) in self._squashed:
            return True
        # "1,234.50" printed, "1234.5" copied: the same number.
        n = _as_number(value)
        return n is not None and round(n, 6) in self._numbers


def unverified_columns(
    row: list[Optional[str]], columns: list[str], source: SourceText
) -> list[str]:
    """Names of the columns whose value does not occur in the document."""
    return [
        c for c, v in zip(columns, row)
        if v is not None and not source.contains(v)
    ]


# ── The whole thing ──────────────────────────────────────────────────────────

async def extract_rows(
    text: str,
    columns: list[str],
    call: Callable[[list[dict]], Awaitable[dict]],
    *,
    instructions: str = "",
    email_note: str = "",
    filename: str = "document",
) -> dict:
    """Document text -> staging table.

    Returns {headers, rows, extracted, unverified, dropped}. `headers` is the
    requested columns plus `_source_file` and `_unverified`; the latter lists,
    per row, the columns whose value was not found in the text (blank when all
    were). `call` is the model call, passed in so this is testable without one.
    """
    if not text or not text.strip():
        raise ExtractionError("No text could be read from this document.")
    if not columns:
        raise ExtractionError("The target sheet has no columns to fill.")

    parts = chunks(text)
    if len(parts) > MAX_CHUNKS:
        raise ExtractionError(
            f"This document is too long to read in one go "
            f"({len(text):,} characters). Split it and send the parts."
        )

    header = text[:HEADER_CHARS]
    source = SourceText(text)
    rows: list[list[Optional[str]]] = []
    dropped = 0
    for i, part in enumerate(parts):
        parsed = await call(build_messages(
            part, columns, instructions, header if i else "", email_note,
        ))
        raw = parsed.get("rows") if isinstance(parsed, dict) else None
        got = rows_from_response(parsed, columns)
        dropped += max(0, (len(raw) if isinstance(raw, list) else 0) - len(got))
        rows.extend(got)

    out_rows = []
    unverified = 0
    for r in rows:
        bad = unverified_columns(r, columns, source)
        unverified += bool(bad)
        out_rows.append(["" if v is None else v for v in r] + [filename, ", ".join(bad)])

    return {
        "headers": list(columns) + [SOURCE_FILE, UNVERIFIED],
        "rows": out_rows,
        "extracted": len(out_rows),
        "unverified": unverified,
        "dropped": dropped,
    }
