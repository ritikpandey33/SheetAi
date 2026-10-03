"""
Client-originated data writes, computed as append-only DELTAS.

**This module is no longer the AI's write path.** The model writes SQL — one
`run_sql` tool for both reads and writes — and a generated `UPDATE`/`DELETE`/
`INSERT` is stored verbatim as an `op: "sql"` delta (see
`projection.validate_sql(allow_write=True)` and `projection.count_write_sql`).
The enumerated action vocabulary that used to live here was removed on
2026-08-26: reads had no ceiling and writes had one, and every new capability
was a code change.

What remains is the handful of writes the FRONTEND originates, where the client
already knows precisely which rows and columns it touched and SQL would be a
worse fit than the structured payload it already has:

  - `set_cells_by_rowid` — manual keystroke edits from the windowed grid
  - `rename_header`      — renaming a column from the grid UI
  - `append_rows`        — rows uploaded through chat

The predicate/range helpers the model-facing actions needed went with them.
Delta columns reference the RAW base column name (payload["column"]), because
deltas replay onto the all-VARCHAR base table; the typed view is rebuilt after.
"""
from __future__ import annotations

from app.ai.projection import ROWID

# Structured writes, translated here rather than written as SQL. Two are
# client-only and the model cannot emit them (`validators.ALLOWED_ACTIONS` does
# not list them): `set_cells_by_rowid` addresses rows by __rowid, which the model
# has no way to know, and `rename_header` comes from the grid UI. The third,
# `append_rows`, IS model-facing on purpose: rows parsed from an uploaded
# document arrive as a structured payload that can be checked against the file,
# where a model-written INSERT is exactly where invented values would hide.
WRITE_ACTIONS = {
    "set_cells_by_rowid",
    "rename_header",
    "append_rows",
}


class WriteError(ValueError):
    """A write request that cannot be translated (unknown column, bad ref, …)."""


def _find_col(columns: list[dict], display: str) -> dict:
    dl = str(display).strip().lower()
    for c in columns:
        if c["header"].strip().lower() == dl or c["sql_name"].lower() == dl:
            return c
    raise WriteError(f"column not found: {display!r}")


def compute_write(
    con, columns: list[dict], name: str, params: dict
) -> tuple[list[dict], int]:
    """Translate one client-originated write into delta entries + affected count.

    Returns (entries, count). Raises WriteError on anything it can't translate —
    a wrong write is worse than an honest failure.
    """
    if name == "set_cells_by_rowid":
        # Manual keystroke edits from the windowed grid. The client already
        # knows each row's __rowid, so no position lookup is needed — which
        # also makes it race-free: a concurrent delete shifts display positions
        # but never a __rowid.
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
