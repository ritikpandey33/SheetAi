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

import csv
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


def univer_to_rows(sheet_data: Any) -> tuple[list[str], list[list[str]]]:
    """Univer snapshot JSON -> (headers, rows) as plain strings.

    The bridge for every sheet that is NOT born from an uploaded file: templates,
    PDF extractions, and browser-parsed imports all arrive as a Univer snapshot.
    Rather than keep a second storage mode alive for them, they are converted
    once here and stored as a base file like everything else.

    The header row is located with `detect_header_row`, NOT assumed to be row 0.
    Real exports lead with a revision tag or title above the table — the very
    first file tested this way was `1.24` sitting alone above 12 real headers,
    which a row-0 rule turns into a column literally named "1.24" while the real
    headers become the first data row.

    (Row 0 was tried first, to avoid a narrow-table case where the heuristic
    could swallow a data row. That case is now handled inside
    `detect_header_row` itself; trading the common real shape for a synthetic
    edge was the wrong way round.)

    A column with no header text gets a positional name — an unnamed column
    still has to be addressable in SQL.
    """
    # Imported lazily: sheet_tools pulls in the profiler, and ingest is on the
    # upload hot path where that import is dead weight.
    from app.ai.sheet_tools import (
        _list_sheets, _cell_value, get_extent, detect_header_row,
    )

    sheets = _list_sheets(sheet_data)
    cell_data = {}
    for s in sheets:
        cd = s.get("cellData")
        if isinstance(cd, dict) and cd:
            cell_data = cd
            break

    max_row, max_col = get_extent(cell_data)
    if max_col < 0:
        return [], []

    header_row = detect_header_row(cell_data)
    headers, seen = [], set()
    for c in range(max_col + 1):
        name = _cell_value(cell_data, header_row, c) or f"Column {c + 1}"
        # Duplicate headers would collide as Parquet/DuckDB column names.
        base, n = name, 2
        while name.lower() in seen:
            name = f"{base} {n}"
            n += 1
        seen.add(name.lower())
        headers.append(name)

    rows = []
    for r in range(header_row + 1, max_row + 1):
        row = [_cell_value(cell_data, r, c) for c in range(max_col + 1)]
        if any(v != "" for v in row):
            rows.append(row)
    return headers, rows


def ingest_rows_to_base(
    headers: list[str],
    rows: list[list[str]],
    dest_path: str,
    *,
    con: duckdb.DuckDBPyConnection | None = None,
) -> dict[str, Any]:
    """Build a Parquet base file from in-memory headers + rows.

    Routes through a temporary CSV and `ingest_csv_to_base` on purpose: that is
    the only place `__rowid` assignment, `all_varchar`, and the column-metadata
    shape are defined, and a second implementation of them would drift. A
    header-only sheet (a template) is a legitimate result — zero rows, real
    columns.
    """
    tmp = os.path.join(
        os.path.dirname(os.path.abspath(dest_path)) or ".",
        f"_rows_{uuid.uuid4().hex}.csv",
    )
    os.makedirs(os.path.dirname(os.path.abspath(tmp)), exist_ok=True)
    try:
        with open(tmp, "w", encoding="utf-8", newline="") as fh:
            w = csv.writer(fh, lineterminator="\n")
            w.writerow(headers)
            for r in rows:
                # Pad/trim so every line matches the header width; a ragged CSV
                # makes DuckDB reject the whole file.
                vals = ["" if v is None else str(v) for v in r]
                w.writerow((vals + [""] * len(headers))[: len(headers)])
        return ingest_csv_to_base(tmp, dest_path, con=con)
    finally:
        if os.path.exists(tmp):
            os.remove(tmp)


def base_file_key(sheet_id: str | uuid.UUID) -> str:
    """Storage key for a sheet's base file. Includes a random suffix so a
    re-ingest publishes a NEW object instead of mutating the one in-flight
    readers may still have open."""
    return f"{sheet_id}/base-{uuid.uuid4().hex[:8]}.parquet"
