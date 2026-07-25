"""
Slice 3 — turn a write request into a set-based DELTA, computed via SQL.

No facade, no per-cell loops: a write's affected rows (and, for updates, their
new values) are resolved with ONE SQL query against the projection's `_rows`
table (typed columns + __rowid), then recorded as an append-only delta. That is
what makes "delete 40,000 rows" or "set Priority on 4,000 rows" a single delta
instead of tens of thousands of engine commands — and what makes the affected
count knowable BEFORE committing (the guardrail against silent-wrong writes).

The predicate translation mirrors the frontend's matchesCondition so the same
{column, operator, value} the model already emits behaves identically here.

Delta columns reference the RAW base column name (payload["column"]), because
deltas replay onto the all-VARCHAR base table; the typed view is rebuilt after.
"""
from __future__ import annotations

import re
from typing import Any

from app.ai.projection import ROWID

# Actions that mutate DATA (routed here for base-file sheets). Formatting and
# structure (format_cells, freeze_row, merge_cells, sort_range, …) are NOT here:
# they are presentation, handled separately, and unsupported on base sheets for
# now rather than silently no-op'd.
WRITE_ACTIONS = {
    # row data
    "delete_rows_where",
    "set_cells_where",
    "clear_rows_where",
    "delete_row",
    "set_cell",
    "set_range",
    "clear_range",
    # Client-originated only (manual keystroke edits). Deliberately absent from
    # validators.ALLOWED_ACTIONS, so the model can never emit it — it addresses
    # rows by __rowid, which the model has no way to know.
    "set_cells_by_rowid",
    "remove_duplicates",
    "append_rows",
    # column schema
    "delete_column",
    "delete_columns_where",
    "delete_empty_columns",
    "rename_header",
}


class WriteError(ValueError):
    """A write request that cannot be translated (unknown column, bad ref, …)."""


def _find_col(columns: list[dict], display: str) -> dict:
    dl = str(display).strip().lower()
    for c in columns:
        if c["header"].strip().lower() == dl or c["sql_name"].lower() == dl:
            return c
    raise WriteError(f"column not found: {display!r}")


def _predicate(col: dict, operator: str, value: Any) -> tuple[str, list]:
    """(sql_fragment, params) for a condition on `col`. Case-insensitive text
    match; numeric compare via TRY_CAST — mirrors matchesCondition."""
    q = f'"{col["sql_name"]}"'
    s = f"LOWER(TRIM(CAST({q} AS VARCHAR)))"
    v = "" if value is None else str(value)
    if operator == "equals":
        return f"{s} = LOWER(TRIM(CAST(? AS VARCHAR)))", [v]
    if operator == "not_equals":
        return f"{s} <> LOWER(TRIM(CAST(? AS VARCHAR)))", [v]
    if operator == "contains":
        return f"{s} LIKE '%' || LOWER(TRIM(CAST(? AS VARCHAR))) || '%'", [v]
    if operator == "greater_than":
        return f"TRY_CAST({q} AS DOUBLE) > TRY_CAST(? AS DOUBLE)", [v]
    if operator == "less_than":
        return f"TRY_CAST({q} AS DOUBLE) < TRY_CAST(? AS DOUBLE)", [v]
    if operator == "is_empty":
        return f"{s} = ''", []
    if operator == "is_not_empty":
        return f"{s} <> ''", []
    # Unknown operator falls back to exact match, same as the frontend default.
    return f"{s} = LOWER(TRIM(CAST(? AS VARCHAR)))", [v]


def _matched_rowids(con, frag: str, params: list) -> list[int]:
    rows = con.execute(
        f'SELECT "{ROWID}" FROM _rows WHERE {frag} ORDER BY "{ROWID}"', params
    ).fetchall()
    return [int(r[0]) for r in rows]


def _col_letter_to_index(col: str) -> int:
    n = 0
    for ch in col:
        n = n * 26 + (ord(ch.upper()) - 64)
    return n - 1


def _parse_cell(ref: str) -> tuple[int, int]:
    """'A2' -> (col_index=0, univer_row_index=1)."""
    m = re.match(r"^([A-Za-z]+)(\d+)$", str(ref).strip())
    if not m:
        raise WriteError(f"invalid cell reference: {ref!r}")
    return _col_letter_to_index(m.group(1)), int(m.group(2)) - 1


def _rowid_at_position(con, univer_row: int) -> int | None:
    """Univer data row (1-based; 0 is the header) -> its __rowid in current
    order. Handles gaps from prior deletes by using ordinal position."""
    row = con.execute(
        f'SELECT "{ROWID}" FROM _rows ORDER BY "{ROWID}" LIMIT 1 OFFSET ?',
        [univer_row - 1],
    ).fetchone()
    return int(row[0]) if row else None


def _parse_range(rng: str) -> tuple[int, int, int, int]:
    """'A2:C100' -> (start_col, start_row, end_col, end_row), 0-based Univer."""
    parts = str(rng).split(":")
    c0, r0 = _parse_cell(parts[0])
    if len(parts) > 1:
        c1, r1 = _parse_cell(parts[1])
    else:
        c1, r1 = c0, r0
    return min(c0, c1), min(r0, r1), max(c0, c1), max(r0, r1)


def _rowids_in_span(con, start_univer_row: int, end_univer_row: int) -> list[int]:
    """__rowids for Univer data rows [start, end] (0 = header, never touched)."""
    start = max(start_univer_row, 1)  # never the header row
    if end_univer_row < start:
        return []
    rows = con.execute(
        f'SELECT "{ROWID}" FROM _rows ORDER BY "{ROWID}" LIMIT ? OFFSET ?',
        [end_univer_row - start + 1, start - 1],
    ).fetchall()
    return [int(r[0]) for r in rows]


def compute_write(
    con, columns: list[dict], name: str, params: dict
) -> tuple[list[dict], int]:
    """Translate one write action into delta entries + affected-row count.

    Returns (entries, count). Most actions yield one entry; clear yields one per
    column. Raises WriteError on anything it can't translate — a wrong write is
    worse than an honest failure.
    """
    if name == "delete_rows_where":
        col = _find_col(columns, params["column"])
        frag, p = _predicate(col, params.get("operator", "equals"), params.get("value"))
        rowids = _matched_rowids(con, frag, p)
        summary = (
            f"Deleted {len(rowids):,} row(s) where {col['header']} "
            f"{params.get('operator','equals')} {params.get('value','')}"
        )
        return [{"op": "delete", "payload": {"rowids": rowids}, "summary": summary}], len(rowids)

    if name == "set_cells_where":
        cond = _find_col(columns, params["column"])
        target = _find_col(columns, params["target_column"])
        frag, p = _predicate(cond, params.get("operator", "equals"), params.get("value"))
        rowids = _matched_rowids(con, frag, p)
        new_value = "" if params.get("new_value") is None else str(params["new_value"])
        summary = (
            f"Set {target['header']} = '{new_value}' on {len(rowids):,} row(s) "
            f"where {cond['header']} {params.get('operator','equals')} {params.get('value','')}"
        )
        return [{
            "op": "update",
            "payload": {"column": target["header"], "rowids": rowids, "value": new_value},
            "summary": summary,
        }], len(rowids)

    if name == "clear_rows_where":
        col = _find_col(columns, params["column"])
        frag, p = _predicate(col, params.get("operator", "equals"), params.get("value"))
        rowids = _matched_rowids(con, frag, p)
        entries = [
            {
                "op": "update",
                "payload": {"column": c["header"], "rowids": rowids, "value": ""},
                "summary": None,
            }
            for c in columns
        ]
        if entries:
            entries[0]["summary"] = f"Cleared {len(rowids):,} row(s) where {col['header']} {params.get('operator','equals')} {params.get('value','')}"
        return entries, len(rowids)

    if name == "delete_row":
        index = int(params.get("index", 0))
        count = int(params.get("count", 1))
        if index < 1:
            raise WriteError("refusing to delete the header row")
        rows = con.execute(
            f'SELECT "{ROWID}" FROM _rows ORDER BY "{ROWID}" LIMIT ? OFFSET ?',
            [count, index - 1],
        ).fetchall()
        rowids = [int(r[0]) for r in rows]
        return [{"op": "delete", "payload": {"rowids": rowids},
                 "summary": f"Deleted {len(rowids):,} row(s)"}], len(rowids)

    if name == "set_cells_by_rowid":
        # Manual keystroke edits from the windowed grid. Unlike set_cell, the
        # client already knows each row's __rowid, so no position lookup is
        # needed — which also makes it race-free: a concurrent delete shifts
        # display positions but never a __rowid.
        edits = params.get("edits") or []
        if not edits:
            return [], 0
        live = {
            int(r[0]) for r in con.execute(f'SELECT "{ROWID}" FROM _rows').fetchall()
        }
        # Collapse to the LAST value per (rowid, column) and group by column, so
        # N edits become one delta per column instead of N deltas.
        by_col: dict[str, dict[int, str]] = {}
        stale = 0
        for e in edits:
            try:
                rowid = int(e["rowid"])
            except (KeyError, TypeError, ValueError):
                raise WriteError(f"edit missing a valid rowid: {e!r}")
            if rowid not in live:
                # The row was deleted underneath the client's window. Dropping
                # it is correct; inventing a row would be worse.
                stale += 1
                continue
            col = _find_col(columns, e["column"])
            v = e.get("value")
            by_col.setdefault(col["header"], {})[rowid] = "" if v is None else str(v)
        if not by_col:
            raise WriteError(
                f"all {stale} edited row(s) no longer exist — the sheet changed underneath"
            )
        entries: list[dict] = []
        touched = 0
        for header, cells in by_col.items():
            rowids = list(cells.keys())
            entries.append({
                "op": "update",
                "payload": {
                    "column": header,
                    "rowids": rowids,
                    "values": [cells[r] for r in rowids],
                },
                "summary": None,
            })
            touched += len(rowids)
        note = f" ({stale} skipped — row no longer exists)" if stale else ""
        entries[0]["summary"] = f"Edited {touched:,} cell(s){note}"
        return entries, touched

    if name == "set_cell":
        col_idx, urow = _parse_cell(params["cell"])
        if urow < 1:
            raise WriteError("cannot set the header row via set_cell")
        col = next((c for c in columns if c["index"] == col_idx), None)
        if col is None:
            raise WriteError(f"no column at position {col_idx}")
        rowid = _rowid_at_position(con, urow)
        if rowid is None:
            raise WriteError(f"row {urow + 1} is beyond the data")
        value = "" if params.get("value") is None else str(params["value"])
        return [{"op": "update",
                 "payload": {"column": col["header"], "rowids": [rowid], "value": value},
                 "summary": f"Set {col['header']} on 1 row"}], 1

    if name == "set_range":
        sc, sr, ec, er = _parse_range(params["range"])
        rowids = _rowids_in_span(con, sr, er)
        values = params.get("values") or []
        span_cols = [c for c in columns if sc <= c["index"] <= ec]
        entries: list[dict] = []
        for cj, col in enumerate(span_cols):
            colvals = []
            for ri in range(len(rowids)):
                v = ""
                if ri < len(values) and isinstance(values[ri], list) and cj < len(values[ri]):
                    v = "" if values[ri][cj] is None else str(values[ri][cj])
                colvals.append(v)
            entries.append({"op": "update",
                            "payload": {"column": col["header"], "rowids": rowids, "values": colvals},
                            "summary": None})
        if not entries:
            raise WriteError(f"no columns in range {params.get('range')}")
        entries[0]["summary"] = f"Set values in {params['range']} ({len(rowids):,} row(s))"
        return entries, len(rowids)

    if name == "clear_range":
        sc, sr, ec, er = _parse_range(params["range"])
        rowids = _rowids_in_span(con, sr, er)
        span_cols = [c for c in columns if sc <= c["index"] <= ec]
        entries = [
            {"op": "update", "payload": {"column": c["header"], "rowids": rowids, "value": ""},
             "summary": None}
            for c in span_cols
        ]
        if not entries:
            raise WriteError(f"no columns in range {params.get('range')}")
        entries[0]["summary"] = f"Cleared {len(rowids):,} row(s) in {params['range']}"
        return entries, len(rowids)

    if name == "remove_duplicates":
        key_names = params.get("columns")
        keys = (
            [_find_col(columns, k) for k in key_names] if key_names else list(columns)
        )
        key_expr = ", ".join(
            f'LOWER(TRIM(CAST("{c["sql_name"]}" AS VARCHAR)))' for c in keys
        )
        dup = con.execute(
            f'SELECT "{ROWID}" FROM (SELECT "{ROWID}", '
            f'ROW_NUMBER() OVER (PARTITION BY {key_expr} ORDER BY "{ROWID}") AS rn '
            f"FROM _rows) WHERE rn > 1"
        ).fetchall()
        rowids = [int(r[0]) for r in dup]
        return [{"op": "delete", "payload": {"rowids": rowids},
                 "summary": f"Removed {len(rowids):,} duplicate row(s)"}], len(rowids)

    if name == "append_rows":
        new_rows = params.get("rows") or []
        if not new_rows:
            return [], 0
        max_id = int(con.execute(f'SELECT COALESCE(MAX("{ROWID}"), 0) FROM _rows').fetchone()[0])
        headers = [c["header"] for c in columns]
        payload_rows = []
        for i, row in enumerate(new_rows):
            vals = ["" if v is None else str(v) for v in (row or [])]
            vals = (vals + [""] * len(headers))[: len(headers)]
            payload_rows.append([max_id + 1 + i] + vals)
        return [{"op": "insert",
                 "payload": {"columns": [ROWID] + headers, "rows": payload_rows},
                 "summary": f"Added {len(new_rows):,} row(s)"}], len(new_rows)

    if name in ("delete_column", "delete_columns_where", "delete_empty_columns"):
        if name == "delete_column":
            idx = int(params.get("index", 0))
            cnt = int(params.get("count", 1))
            targets = [c for c in columns if idx <= c["index"] < idx + cnt]
        elif name == "delete_columns_where":
            wanted = {str(n).strip().lower() for n in (params.get("header_names") or [])}
            targets = [c for c in columns if c["header"].strip().lower() in wanted]
        else:  # delete_empty_columns — headerless columns don't exist in a base
            targets = [c for c in columns if not c["header"].strip()]
        if not targets:
            raise WriteError("no matching columns to delete")
        entries = [
            {"op": "drop_column", "payload": {"column": c["header"]}, "summary": None}
            for c in targets
        ]
        entries[0]["summary"] = "Deleted column(s): " + ", ".join(c["header"] for c in targets)
        return entries, len(targets)

    if name == "rename_header":
        idx = int(params.get("index", 0))
        col = next((c for c in columns if c["index"] == idx), None)
        if col is None:
            raise WriteError(f"no column at position {idx}")
        new_name = str(params.get("value", "")).strip()
        if not new_name:
            raise WriteError("new column name is empty")
        return [{"op": "rename_column",
                 "payload": {"from": col["header"], "to": new_name},
                 "summary": f"Renamed '{col['header']}' to '{new_name}'"}], 1

    raise WriteError(f"unsupported write action: {name}")
