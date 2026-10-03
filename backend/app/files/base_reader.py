"""
Reading windows out of a base-file sheet — delta-aware, for the renderer.

Univer declares the full row count so the scrollbar is real, but only holds a
~2k-row band and asks this module for the slice it needs. Two things this MUST
get right, both learned the hard way:

  1. **Apply the deltas.** Truth = base + deltas. Reading the raw Parquet alone
     shows pre-edit data — the grid would ignore every delete/update. So we
     build a `base_raw` table from the base, replay the deltas onto it (reusing the
     projection's apply logic), and read from that.

  2. **Address by DISPLAY POSITION, not __rowid.** __rowid is stable identity
     and develops gaps after deletes, so a __rowid range no longer equals "the
     Nth through Mth visible rows." Windows are `ORDER BY __rowid LIMIT/OFFSET`
     — ordinal position — which stays correct through edits. __rowid still rides
     along in the response for identity.

Values are the RAW strings from the base (numbers as typed by the user, e.g. an
Order ID stays "535113847", not 535113847.0) — display fidelity the typed query
projection would lose.

**Caching is incremental, and that is a correctness-shaped performance choice.**
One connection is cached per base file, holding the `base_raw` table at some delta
version. Because the log is APPEND-ONLY, advancing that table from version N to
version M means replaying only deltas N+1..M onto it — measured at ~1 ms, versus
~750 ms to rebuild a 100k-row table from Parquet. Keying the cache by version
instead (the original design) threw the table away on every single edit, so the
repaint right after a write always paid a full rebuild.

Two cases still force a rebuild, both detected rather than assumed:
  * the version went BACKWARDS (an undo dropped the last batch — the log shrank,
    so replaying forward cannot reproduce it), and
  * the delta list doesn't contain the seqs we'd need to bridge the gap.
When in doubt this rebuilds. Serving pre-edit data would be the P0 failure.
"""
from __future__ import annotations

from collections import OrderedDict
from typing import Any

import duckdb

from app.ai.projection import ROWID, _apply_deltas, _attach_fingerprint, _attach_tables
from app.files.base_store import get_base_file_store

CACHE_SIZE = 4
MAX_WINDOW = 5_000

# base_file_url -> (connection, delta version it reflects, attachment fingerprint)
_cache: "OrderedDict[str, tuple[duckdb.DuckDBPyConnection, int, tuple]]" = OrderedDict()


def _lit(path: str) -> str:
    return "'" + str(path).replace("'", "''") + "'"


def _version(deltas: list[dict]) -> int:
    return deltas[-1]["seq"] if deltas else 0


def _connect(
    base_file_url: str, deltas: list[dict], attachments: list[dict] | None = None
) -> duckdb.DuckDBPyConnection:
    path = get_base_file_store().readable_path(base_file_url)
    con = duckdb.connect()
    # A real table (not a view): deltas mutate it. Raw values are preserved.
    con.execute(f"CREATE TABLE base_raw AS SELECT * FROM read_parquet({_lit(path)})")
    # Attached tables BEFORE replay: a stored write can read from one ("fill
    # Country from the vendor list"), and replaying it without the table
    # broke the grid for that sheet — problems/2026-10-01-02.
    _attach_tables(con, attachments or [])
    _apply_deltas(con, "base_raw", deltas)
    return con


def get_connection(
    base_file_url: str, deltas: list[dict], attachments: list[dict] | None = None
) -> duckdb.DuckDBPyConnection:
    want = _version(deltas)
    fingerprint = _attach_fingerprint(attachments)
    hit = _cache.get(base_file_url)

    if hit is not None:
        con, have, have_fp = hit
        if have_fp == fingerprint:
            if have == want:
                _cache.move_to_end(base_file_url)
                return con
            if have < want:
                pending = [d for d in deltas if int(d.get("seq", 0)) > have]
                # Only advance if the list actually bridges the gap; a short list
                # would silently skip changes, which is worse than a slow rebuild.
                oldest = min((int(d.get("seq", 0)) for d in pending), default=want + 1)
                if pending and oldest <= have + 1:
                    _apply_deltas(con, "base_raw", pending)
                    _cache[base_file_url] = (con, want, fingerprint)
                    _cache.move_to_end(base_file_url)
                    return con
        # have > want (undo), an unbridgeable gap, or a different set of
        # attached tables — the cached table cannot be walked to the requested
        # state. Rebuild.
        try:
            con.close()
        except duckdb.Error:
            pass
        _cache.pop(base_file_url, None)

    con = _connect(base_file_url, deltas, attachments)
    _cache[base_file_url] = (con, want, fingerprint)
    _cache.move_to_end(base_file_url)
    while len(_cache) > CACHE_SIZE:
        _, (old, _v, _f) = _cache.popitem(last=False)
        try:
            old.close()
        except duckdb.Error:
            pass
    return con


def read_window(
    base_file_url: str, deltas: list[dict], start: int, count: int,
    attachments: list[dict] | None = None,
) -> dict[str, Any]:
    """Display rows [start, start+count) after deltas, in __rowid order.

    Returns {columns, rows, rowids, start, count, total_rows} — `total_rows` is
    the CURRENT row count (post-edit), which the renderer uses to size the grid.
    """
    count = max(0, min(int(count), MAX_WINDOW))
    start = max(0, int(start))
    con = get_connection(base_file_url, deltas, attachments)

    total = int(con.execute("SELECT COUNT(*) FROM base_raw").fetchone()[0])
    cur = con.execute(
        f'SELECT * FROM base_raw ORDER BY "{ROWID}" LIMIT ? OFFSET ?', [count, start]
    )
    col_names = [d[0] for d in cur.description]
    raw = cur.fetchall()

    try:
        rid = col_names.index(ROWID)
    except ValueError:
        raise ValueError(f"base file is missing {ROWID}: {base_file_url}")

    columns = [c for i, c in enumerate(col_names) if i != rid]
    rows = [[v for i, v in enumerate(r) if i != rid] for r in raw]
    rowids = [r[rid] for r in raw]

    return {
        "columns": columns,
        "rows": rows,
        "rowids": rowids,
        "start": start,
        "count": len(rows),
        "total_rows": total,
    }


def evict(base_file_url: str) -> None:
    """Drop the cached connection for a base file, whatever version it holds."""
    hit = _cache.pop(base_file_url, None)
    if hit is not None:
        try:
            hit[0].close()
        except duckdb.Error:
            pass
