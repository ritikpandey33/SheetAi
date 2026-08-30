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


# ── XLSX: read the file itself, server-side ──────────────────────────────────
#
# XLSX used to be the only upload that still went through the browser: SheetJS
# parsed the workbook, built a Univer snapshot, and POSTed it as JSON. That was
# NOT laziness — it was the only reader that got these files right. Measured
# 2026-08-29 on `Capital_spares (14).xlsx`, which declares `<dimension
# ref="A1:Q48">` while its cells actually reach row 90 across 17 columns:
#
#   DuckDB read_xlsx           89 x 1    WRONG (takes width from row 1, which
#                                        holds only a lone `1.24` revision tag)
#   openpyxl read_only=True    48 x 17   WRONG (believes the dimension record)
#   openpyxl read_only=False   90 x 17   right, but 15.3 s on 1.2M cells
#   SheetJS + manual !ref      90 x 17   right, 14.0 s on 1.2M cells
#   calamine (Rust)            90 x 17   right, 1.1 s on 1.2M cells
#
# calamine walks the actual cells instead of trusting the header, in Rust, which
# is why it gets to be both. Its output was diffed cell-for-cell against SheetJS
# on that file: identical, 546 cells, same first and last values.
#
# So this is not "move the parse to the server to be tidy". It removes a 14 s
# browser freeze, a 5-8x upload inflation and a 10M-cell ceiling, and it stops
# the import depending on how good the user's laptop is.

def _xlsx_value(v: Any) -> str:
    """One calamine value -> the string the base file stores.

    Must reproduce what the OLD two-step pipeline produced, because both paths
    have to yield byte-identical Parquet: the browser normalised the value
    (`cellValue` in spreadsheetImport.ts) and the server stringified it
    (`_cell_value` in sheet_tools.py). Getting this wrong does not crash — it
    silently changes every value in the sheet.
    """
    import datetime as _dt

    if v is None:
        return ""
    if isinstance(v, bool):
        # JSON true -> Python True -> str() == "True". Matches the old path.
        return str(v)
    if isinstance(v, float):
        # Excel stores integers as doubles. `str(10.0)` is "10.0", which put a
        # spurious decimal on every whole number in a real file ("Pos.No." as
        # 0.0 / 4.0 / -24.0). Same guard as _cell_value.
        if v == int(v) and abs(v) < 2 ** 53:
            return str(int(v))
        return str(v)
    if isinstance(v, int):
        return str(v)
    if isinstance(v, _dt.datetime):
        # Excel serial dates carry float drift (23:59:59.998 of the previous
        # day). Round to the nearest minute BEFORE formatting or a date-only
        # cell comes out as the day before — mirrors the browser's rule.
        v = v + _dt.timedelta(seconds=30)
        v = v.replace(second=0, microsecond=0)
        if v.hour or v.minute:
            return v.strftime("%Y-%m-%d %H:%M")
        return v.strftime("%Y-%m-%d")
    if isinstance(v, _dt.date):
        return v.strftime("%Y-%m-%d")
    if isinstance(v, _dt.time):
        return v.strftime("%H:%M")
    # Strings: the browser coerced numeric-looking text to a number and the
    # server stringified it back, which round-trips to the same characters by
    # construction (`String(num) === s` guard). Net effect is a trim, and
    # leading-zero identifiers like "007" survive either way.
    return str(v).strip()


def _rows_as_cell_data(rows: list[list[str]], limit: int = 5) -> dict:
    """The first few rows in the Univer shape `detect_header_row` reads.

    A shim rather than a second header heuristic. There are already two copies
    of that rule (backend + univerAdapter.ts) that must agree; a third, keyed
    off a different data shape, is how they drift apart.
    """
    out: dict = {}
    for r, row in enumerate(rows[:limit]):
        cells = {str(c): {"v": v} for c, v in enumerate(row) if v != ""}
        if cells:
            out[str(r)] = cells
    return out


def _grid_to_table(grid: list[list[Any]]) -> tuple[list[str], list[list[str]]]:
    """One sheet's cells -> (headers, rows), same rules as `univer_to_rows`."""
    from app.ai.sheet_tools import detect_header_row

    rows_all = [[_xlsx_value(c) for c in row] for row in grid]
    width = max((len(r) for r in rows_all), default=0)
    if width == 0:
        return [], []
    rows_all = [r + [""] * (width - len(r)) for r in rows_all]

    header_row = detect_header_row(_rows_as_cell_data(rows_all))

    headers, seen = [], set()
    for c in range(width):
        name = (rows_all[header_row][c] if header_row < len(rows_all) else "") or f"Column {c + 1}"
        base, n = name, 2
        while name.lower() in seen:
            name = f"{base} {n}"
            n += 1
        seen.add(name.lower())
        headers.append(name)

    body = [r for r in rows_all[header_row + 1:] if any(v != "" for v in r)]
    return headers, body


def xlsx_sheets(src_path: str) -> list[tuple[str, list[str], list[list[str]]]]:
    """EVERY populated tab in a workbook, as (name, headers, rows).

    Workbooks routinely carry several related tables - a real one here has
    SPARES, COMPONENTS and JOBS. Importing only the first silently discarded
    two thirds of the upload, and the user found out by asking the AI where
    their other sheets had gone.

    Blank tabs are skipped rather than becoming empty sheets: a cover page or a
    leftover "Sheet3" is not a table anyone wants in their project.
    """
    from python_calamine import CalamineWorkbook

    wb = CalamineWorkbook.from_path(src_path)
    out: list[tuple[str, list[str], list[list[str]]]] = []
    for name in wb.sheet_names:
        grid = wb.get_sheet_by_name(name).to_python()
        if not any(
            any(c is not None and str(c).strip() != "" for c in row) for row in grid
        ):
            continue
        headers, rows = _grid_to_table(grid)
        if headers:
            out.append((name, headers, rows))
    return out


def xlsx_to_rows(src_path: str) -> tuple[list[str], list[list[str]]]:
    """The FIRST populated tab. For callers that want exactly one table."""
    sheets = xlsx_sheets(src_path)
    if not sheets:
        return [], []
    return sheets[0][1], sheets[0][2]


def ingest_xlsx_to_base(
    src_path: str,
    dest_path: str,
    *,
    con: duckdb.DuckDBPyConnection | None = None,
) -> dict[str, Any]:
    """Read an XLSX/XLS into a Parquet base file. Same contract as
    `ingest_csv_to_base` — one loader, a reader per file type."""
    headers, rows = xlsx_to_rows(src_path)
    if not headers:
        raise ValueError("That spreadsheet has no readable columns")
    return ingest_rows_to_base(headers, rows, dest_path, con=con)
