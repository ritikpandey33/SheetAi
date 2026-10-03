"""
Attaching a SECOND table to a sheet.

"Add this vendor list to my sheet" is two different jobs wearing one sentence.
Sometimes it means *append these rows*, which the write path already does.
Sometimes it means *bring another table alongside so you can match against it*
— and that had no answer at all: the file would be re-uploaded as its own
sheet, in its own DuckDB connection, unreachable from the first.

An attachment is loaded into the SAME connection as `sheet`, so the second
meaning becomes an ordinary JOIN. No new tool, no new write vocabulary, no
cross-database anything.

Attachments are READ-ONLY and carry no delta log. The sheet is the thing being
edited; an attachment is reference data. Someone who wants to edit one uploads
it as its own sheet, which already works.
"""
from __future__ import annotations

import re
import uuid

# DuckDB will happily quote any identifier, so this is not about SQL safety —
# it's about the MODEL. A table it has to spell as "vendor list (final).csv" is
# one it will misquote, so names are normalised to something writable.
_CLEAN = re.compile(r"[^0-9a-zA-Z_]+")


def table_name_from_filename(filename: str, taken: set[str]) -> str:
    """A short SQL identifier for an attached file, unique within the sheet.

    Uniqueness is enforced in the database too (uq_sheet_attachment_name); this
    is what stops a user hitting that constraint by uploading `vendors.csv`
    twice, rather than a second line of defence.
    """
    stem = (filename or "table").rsplit("/", 1)[-1].rsplit("\\", 1)[-1]
    stem = stem.rsplit(".", 1)[0] if "." in stem else stem
    name = _CLEAN.sub("_", stem).strip("_").lower() or "table"
    if name[0].isdigit():
        # A leading digit makes it an identifier the model must quote, which is
        # exactly the friction this function exists to remove.
        name = f"t_{name}"
    name = name[:40]

    if name not in taken:
        return name
    for n in range(2, 100):
        candidate = f"{name}_{n}"
        if candidate not in taken:
            return candidate
    return f"{name}_{uuid.uuid4().hex[:6]}"


def attachment_file_key(attachment_id: str | uuid.UUID) -> str:
    """Storage key for an attachment's Parquet. Namespaced away from sheet base
    files so a listing can tell at a glance which is which."""
    return f"attach/{attachment_id}/data.parquet"


async def get_sheet_attachments(db, sheet_id) -> list[dict]:
    """Every attachment on a sheet, as projection dicts, oldest first.

    Lives here rather than in the sheets router because BOTH AI paths need it
    and neither should import the other's router to get at it.
    """
    from sqlalchemy import select
    from app.db.models import SheetAttachment

    rows = (
        await db.execute(
            select(SheetAttachment)
            .where(SheetAttachment.sheet_id == sheet_id)
            .order_by(SheetAttachment.created_at)
        )
    ).scalars().all()
    return to_projection_dicts(rows)


def to_projection_dicts(rows) -> list[dict]:
    """ORM rows -> the plain dicts the projection layer expects.

    The projection must not import models: it is pure, runs in a thread, and is
    tested without a database.
    """
    return [
        {
            "table_name": r.table_name,
            "base_file_url": r.base_file_url,
            "original_filename": r.original_filename,
            "row_count": r.row_count,
        }
        for r in rows
    ]


def deltas_reading_table(deltas: list[dict], table_name: str) -> int:
    """How many stored changes mention `table_name`.

    A `sql` delta is replayed verbatim on every rebuild, so one that reads an
    attached table needs that table for as long as the delta exists. Deleting
    the attachment first would leave the sheet unable to load at all.

    A word match on the statement, not a parse: it can over-count (the name
    appearing inside a string literal), which only ever refuses a delete that
    would have been safe — never allows one that breaks the sheet.
    """
    pattern = re.compile(
        r'(?<![A-Za-z0-9_])"?' + re.escape(table_name) + r'"?(?![A-Za-z0-9_])',
        re.IGNORECASE,
    )
    return sum(
        1 for d in deltas or []
        if d.get("op") == "sql" and pattern.search((d.get("payload") or {}).get("sql") or "")
    )
