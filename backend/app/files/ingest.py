"""
Ingest: raw uploaded file -> columnar BASE FILE (Parquet) + stable `__rowid`.

This replaces the path that kills the app today: the browser parsing a CSV into
a Univer snapshot, inflating it 3.2x ({v,t} wrappers), and POSTing ~39 MB as a
single JSONB value. Here the raw bytes go straight into DuckDB and out as
Parquet; nothing ever holds the whole sheet as JSON.

Two decisions worth not re-litigating later:

* `all_varchar=true` — values are stored EXACTLY as they arrived. Typing happens
  at the read layer (profile + TRY_CAST, same as projection.py). We do not
  hard-type at ingest because the cleaning agent must be able to see the
  original dirty value ("5,747 Qty cells stored as text"); typing here would
  destroy the very thing it needs to fix. Type inference is also what breaks
  SUM() when three bad cells poison a column.

* `__rowid` is assigned ONCE, here, and persisted in the Parquet. It is the
  spine every later layer keys on (deltas, cell edits, the render window), so it
  must survive sorting, filtering and re-reads. Never renumbered: deletes leave
  gaps, inserts take max+1.

The DuckDB connection here deliberately does NOT apply projection.py's
filesystem lockdown — ingest must read a local upload and write a local Parquet.
That sandbox exists to contain MODEL-written SQL; this SQL is ours.
"""
from __future__ import annotations

import os
import time
import uuid
from typing import Any

import duckdb

ROWID = "__rowid"

# read_csv reads the whole file to detect the dialect when sample_size=-1. That
# is the point: a sampled sniff mis-detects delimiters/quoting on real exports,
# and a wrong dialect corrupts every row silently.
_SAMPLE_SIZE = -1


def _lit(path: str) -> str:
    """A SQL string literal for a path. Paths come from us, never from a user or
    a model, but escaping quotes keeps a stray apostrophe in a filename from
    producing a syntax error."""
    return "'" + str(path).replace("'", "''") + "'"


def ingest_csv_to_base(
    src_path: str,
    dest_path: str,
    *,
    con: duckdb.DuckDBPyConnection | None = None,
) -> dict[str, Any]:
    """Read a CSV into a Parquet base file with a `__rowid` column.

    Returns {row_count, columns: [{name, source_index}], build_ms, bytes}.
    `columns` excludes `__rowid` — it is infrastructure, not a user column.
    """
    started = time.perf_counter()
    owns_con = con is None
    con = con or duckdb.connect()
    try:
        # row_number() over the file order fixes __rowid to ingest order.
        con.execute(
            f"""
            CREATE OR REPLACE TABLE base AS
            SELECT CAST(row_number() OVER () AS BIGINT) AS {ROWID}, *
            FROM read_csv(
                {_lit(src_path)},
                all_varchar = true,
                header = true,
                sample_size = {_SAMPLE_SIZE}
            )
            """
        )

        cols = [
            {"name": name, "source_index": i}
            for i, name in enumerate(
                r[0] for r in con.execute("DESCRIBE base").fetchall()
            )
            if name != ROWID
        ]
        row_count = con.execute("SELECT COUNT(*) FROM base").fetchone()[0]

        os.makedirs(os.path.dirname(os.path.abspath(dest_path)), exist_ok=True)
        # zstd: base files are read far more often than written, and a smaller
        # file is cheaper to ship to object storage and pull back.
        con.execute(
            f"COPY base TO {_lit(dest_path)} (FORMAT PARQUET, COMPRESSION zstd)"
        )
    finally:
        if owns_con:
            con.close()

    return {
        "row_count": int(row_count),
        "columns": cols,
        "build_ms": round((time.perf_counter() - started) * 1000, 1),
        "bytes": os.path.getsize(dest_path) if os.path.exists(dest_path) else 0,
    }


def base_file_key(sheet_id: str | uuid.UUID) -> str:
    """Storage key for a sheet's base file. Includes a random suffix so a
    re-ingest publishes a NEW object instead of mutating the one in-flight
    readers may still have open."""
    return f"{sheet_id}/base-{uuid.uuid4().hex[:8]}.parquet"
