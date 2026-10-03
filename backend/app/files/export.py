"""
Export a sheet back out — the other half of "clean my messy file".

A cleaning product that cannot hand the data back is a roach motel: files go in,
nothing comes out. This closes the loop.

WHAT GETS EXPORTED
------------------
`base_raw` after every delta is replayed: the CURRENT state, values exactly as
stored. Not the typed `sheet` view — typing is a read-time interpretation for
querying, and exporting it would hand back numbers where the user has
identifiers. "007" must leave as "007".

`__rowid` is dropped. It is our spine, not a column the user ever asked for.

The export is streamed from a temporary file rather than held in memory: at
100k rows an xlsx is large enough that buffering it per request is how a server
falls over under two concurrent users.
"""
from __future__ import annotations

import os
import tempfile
import uuid
from typing import Any

import duckdb

from app.ai.projection import ROWID, _apply_deltas, _attach_tables, _lit
from app.files.base_store import get_base_file_store

# What the client may ask for. Anything else is rejected rather than guessed at.
FORMATS = {
    "csv":  {"duckdb": "csv",  "ext": "csv",
             "media": "text/csv"},
    "xlsx": {"duckdb": "xlsx", "ext": "xlsx",
             "media": "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"},
}


class ExportError(ValueError):
    """The export could not be produced (bad format, missing base file)."""


def safe_filename(name: str, ext: str) -> str:
    """A download name that survives a Content-Disposition header.

    Sheet names come from uploaded files and contain commas, quotes and
    newlines — all of which break the header or, worse, let a crafted name
    inject one. Keep it boring.
    """
    cleaned = "".join(c if (c.isalnum() or c in " -_") else "_" for c in (name or "sheet"))
    cleaned = " ".join(cleaned.split()).strip() or "sheet"
    return f"{cleaned[:80]}.{ext}"


def export_sheet(
    base_file_url: str,
    deltas: list[dict],
    fmt: str,
    *,
    out_dir: str | None = None,
    attachments: list[dict] | None = None,
) -> str:
    """Write the sheet's current state to a temp file. Returns its path.

    The caller streams it and is responsible for deleting it afterwards.
    """
    spec = FORMATS.get((fmt or "").lower())
    if spec is None:
        raise ExportError(
            f"unsupported format {fmt!r} — expected one of {', '.join(sorted(FORMATS))}"
        )

    path = get_base_file_store().readable_path(base_file_url)
    out_dir = out_dir or tempfile.gettempdir()
    os.makedirs(out_dir, exist_ok=True)
    dest = os.path.join(out_dir, f"export_{uuid.uuid4().hex}.{spec['ext']}")

    con = duckdb.connect()
    try:
        if spec["duckdb"] == "xlsx":
            con.execute("INSTALL excel; LOAD excel;")
        # Rebuilt from scratch rather than borrowing the cached projection: that
        # connection is locked down against model SQL (no filesystem access), so
        # it cannot write a file — and an export must never be able to disturb
        # the cache a live grid is reading from.
        con.execute(f"CREATE TABLE base_raw AS SELECT * FROM read_parquet({_lit(path)})")
        # A stored write may read from an attached table; it must exist to
        # replay (problems/2026-10-01-02).
        _attach_tables(con, attachments or [])
        _apply_deltas(con, "base_raw", deltas or [])

        cols = [
            r[0] for r in con.execute("DESCRIBE base_raw").fetchall() if r[0] != ROWID
        ]
        if not cols:
            raise ExportError("this sheet has no columns to export")
        select = ", ".join(f'"{c.replace(chr(34), chr(34) * 2)}"' for c in cols)
        # HEADER true is not optional, and not just cosmetic. Without it DuckDB
        # writes no header row at all: the first DATA row becomes the column
        # names, so the user opens their export and finds row 1 missing and
        # their headings replaced by its values.
        #
        # It also rescues empty columns. The xlsx writer drops a column whose
        # every cell is blank — seven of them on a real sheet — but a header
        # gives each column one non-blank cell, so the shape survives the round
        # trip. Both verified against DuckDB before this was written.
        con.execute(
            f'COPY (SELECT {select} FROM base_raw ORDER BY "{ROWID}") '
            f"TO {_lit(dest)} (FORMAT {spec['duckdb']}, HEADER true)"
        )
    finally:
        con.close()

    return dest
