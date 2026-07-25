"""
The DuckDB projection: a typed, read-only, DISPOSABLE view of the sheet
document, plus the `run_sql` batch tool that queries it.

Truth model (decisions.md D11): the Univer/JSONB document is the single source
of truth. This projection is a cache — rebuilt whenever the document's content
checksum changes, memoized in between, never persisted. Because it owns nothing
durable it cannot drift, and the sync layer the first architecture draft called
"the hardest problem in v2" collapses into cache invalidation.

Two rules that must not be relaxed:
  * The projection is READ-ONLY. Data writes go through the document like every
    other edit, which is what keeps them versioned and undoable (architecture
    §9). Never "optimize" a write by applying it to DuckDB directly.
  * SELECT-only, enforced by DuckDB's own parser. The model writes this SQL;
    isolation is non-negotiable (D2).

Batching, not parallelism: queries cost 0.4-3.3 ms while a model call costs
3,000-4,500 ms. Running a batch concurrently would save single-digit
milliseconds against a 3.5 s round trip and cost a per-thread cursor dance —
so a batch runs in a plain loop. The win is fewer MODEL round-trips, which is
what `run_sql` taking a list of queries actually buys.
"""
import csv
import io
import re
import time
from collections import OrderedDict
from typing import Any, Optional

import duckdb

from app.ai.sheet_tools import (
    MAX_DISTINCT,
    NUMERIC_RATIO,
    NUMERIC_STRIP,
    _cell_value,
    get_active_sheet_cells,
    get_extent,
    profile_columns,
    sanitize_name,
)
from app.db.sheet_delta import compute_checksum
from app.files.base_store import get_base_file_store

TABLE = "sheet"

# How many built projections stay resident. Each holds an in-memory DuckDB
# database (~a few MB for a 96k-cell sheet), so this is a memory/latency trade,
# not a correctness one — a miss costs one 163 ms rebuild.
CACHE_SIZE = 8

# Base-file projections are cached per base file and kept ADVANCEABLE, which
# means each entry retains `base_raw` (all-VARCHAR) alongside the typed `_rows`
# — roughly double the memory of the old build. Deliberately small.
BASE_CACHE_SIZE = 2

# Caps on what a single query returns TO THE MODEL. The projection can hold
# millions of rows; the prompt cannot. Truncation is always announced — the
# visible marker is what makes the model say "I can't compute this" instead of
# inventing a number.
MAX_ROWS = 50
MAX_CHARS = 4000

# Per-connection guardrails for model-written SQL.
MEMORY_LIMIT = "512MB"
THREADS = 2

# Only SELECT survives the parser check, but PRAGMA and CALL are *typed* as
# SELECT by DuckDB, so the leading keyword is checked too.
_STARTS_OK = re.compile(r"^\s*(?:with|select|\()", re.IGNORECASE)

_cache: "OrderedDict[str, tuple]" = OrderedDict()


# ── Building ─────────────────────────────────────────────────────────────────

def _numeric_expr(name: str) -> str:
    """SQL that mirrors sheet_tools.parse_number exactly.

    Generated from the same NUMERIC_STRIP tuple the Python parser uses, so the
    profile's "this column is numeric" and TRY_CAST's "I can convert this" can
    never disagree. If they did, we would type a column DOUBLE and then NULL
    every value in it.
    """
    expr = f'"{name}"'
    for ch in NUMERIC_STRIP:
        expr = f"replace({expr}, '{ch}', '')"
    return f"TRY_CAST({expr} AS DOUBLE)"


def _try_settings(con: duckdb.DuckDBPyConnection, settings: tuple[str, ...]) -> None:
    for setting in settings:
        try:
            con.execute(setting)
        except duckdb.Error:
            # A DuckDB build that rejects one knob must not take the feature
            # down; the SELECT-only parser check still holds independently.
            pass


def _connect() -> duckdb.DuckDBPyConnection:
    """A connection that can still ingest our in-memory CSV, but cannot read
    the machine's filesystem.

    `SELECT * FROM read_csv_auto('C:/…')` is a *valid SELECT*, so the parser
    check alone does not stop exfiltration — this does. `disabled_filesystems`
    is the precise tool: it blocks LocalFileSystem while leaving DuckDB's
    internal object store (which read_csv uses for a Python buffer) reachable.
    Setting `enable_external_access=false` here instead would also block the
    buffer and make the build itself fail.
    """
    con = duckdb.connect()
    _try_settings(con, (
        "SET disabled_filesystems='LocalFileSystem'",
        f"SET memory_limit='{MEMORY_LIMIT}'",
        f"SET threads={THREADS}",
    ))
    return con


def _lock_down(con: duckdb.DuckDBPyConnection) -> None:
    """Second layer, applied once the table exists and before any model SQL
    runs: kills network access and extension loading (httpfs and friends).
    Verified settable after the connection has been used."""
    _try_settings(con, ("SET enable_external_access=false",))


def _build(
    sheet_data: Any, sheet_name: Optional[str], profile: Optional[tuple] = None
) -> tuple:
    """Document → typed DuckDB table. Returns (con, columns, meta, build_ms).

    `profile` is the (columns, meta) pair from sheet_tools.profile_columns. The
    caller has almost always computed it already to build the prompt, and it is
    a ~210 ms full scan — rescanning here would double it for nothing.
    """
    started = time.perf_counter()
    columns, meta = profile if profile is not None else profile_columns(
        sheet_data, sheet_name
    )
    con = _connect()

    if not columns:
        con.execute(f'CREATE TABLE "{TABLE}" (empty_sheet VARCHAR)')
        _lock_down(con)
        return con, columns, meta, (time.perf_counter() - started) * 1000

    cell_data, _ = get_active_sheet_cells(sheet_data, sheet_name)
    max_row, _ = get_extent(cell_data)
    header_row = meta["header_row"]
    indices = [c["index"] for c in columns]

    # Stage 1: everything lands as VARCHAR, exactly as the document holds it.
    #
    # Via an in-memory CSV, NOT executemany. DuckDB's row-at-a-time INSERT is
    # pathological on a columnar store — measured 37,000 ms for 2,000x23, and
    # superlinear, versus 273 ms for 6,096x23 through read_csv. This is the
    # same registerFileText -> read_csv path the analytics page already uses.
    #
    # all_varchar is essential: letting read_csv infer types is exactly the
    # bug in architecture.md §4, where 3 dirty cells typed a whole column
    # VARCHAR and made SUM() hard-error. Typing is stage 2's job, from the
    # profile, with TRY_CAST.
    buf = io.StringIO()
    writer = csv.writer(buf, lineterminator="\n")
    writer.writerow([c["sql_name"] for c in columns])
    for r in range(header_row + 1, max_row + 1):
        writer.writerow([_cell_value(cell_data, r, i) for i in indices])
    buf.seek(0)
    con.read_csv(buf, header=True, all_varchar=True).to_table("_raw")

    # Stage 2: TRY_CAST into the profiled types. Dirty values become NULL —
    # the correct semantic, and the reason 3 bad cells no longer break SUM().
    projected = ", ".join(
        (
            f'{_numeric_expr(c["sql_name"])} AS "{c["sql_name"]}"'
            if c["sql_type"] == "DOUBLE"
            else f'"{c["sql_name"]}"'
        )
        for c in columns
    )
    con.execute(f'CREATE TABLE "{TABLE}" AS SELECT {projected} FROM _raw')
    con.execute("DROP TABLE _raw")
    _lock_down(con)

    return con, columns, meta, (time.perf_counter() - started) * 1000


def get_projection(
    sheet_data: Any, sheet_name: Optional[str] = None, profile: Optional[tuple] = None
) -> tuple:
    """Cached (con, columns, meta). Rebuilt when the document changes.

    Invalidation is the content checksum — the same `compute_checksum` the
    versioning layer already uses. Hanging staleness off CONTENT rather than
    off an event means an edit path that forgets to notify us cannot serve a
    stale answer, which is the P0 failure this design fears most.

    The checksum costs ~280 ms on a 140k-cell document and is paid on every
    query. That is deliberate: a cheaper fingerprint derived from the profile
    would collide on row reorderings — identical column statistics, different
    row-level answers — and buy speed with exactly the wrong currency.
    """
    key = compute_checksum([sheet_data, sheet_name])
    hit = _cache.get(key)
    if hit is not None:
        _cache.move_to_end(key)
        return hit

    con, columns, meta, build_ms = _build(sheet_data, sheet_name, profile)
    meta = {**meta, "build_ms": round(build_ms, 1)}
    _cache[key] = (con, columns, meta)
    _cache.move_to_end(key)
    while len(_cache) > CACHE_SIZE:
        _, (old_con, _c, _m) = _cache.popitem(last=False)
        try:
            old_con.close()
        except duckdb.Error:
            pass
    return _cache[key]


# ── Validation ───────────────────────────────────────────────────────────────

class UnsafeSQLError(ValueError):
    """The model produced SQL that is not a single read-only SELECT."""


def validate_sql(sql: str) -> str:
    """Return the SQL if it is exactly one read-only SELECT, else raise.

    Uses DuckDB's real parser rather than keyword matching — a regex blocklist
    both misses (`/*c*/DELETE`) and false-positives (a literal `'set'` inside a
    WHERE clause).
    """
    text = (sql or "").strip().rstrip(";").strip()
    if not text:
        raise UnsafeSQLError("empty query")

    try:
        statements = duckdb.extract_statements(text)
    except duckdb.Error as e:
        raise UnsafeSQLError(f"could not parse SQL: {e}") from e

    if len(statements) != 1:
        raise UnsafeSQLError(
            f"expected exactly one statement, got {len(statements)} — "
            "send each query as a separate item instead"
        )
    if statements[0].type != duckdb.StatementType.SELECT:
        raise UnsafeSQLError(
            f"only SELECT is allowed here (got {statements[0].type.name}). "
            "To change the sheet, use a write action instead of SQL."
        )
    # PRAGMA and CALL parse as StatementType.SELECT; the leading keyword is
    # what separates a real query from them.
    if not _STARTS_OK.match(text):
        raise UnsafeSQLError("only SELECT / WITH queries are allowed")
    return text


# ── Execution ────────────────────────────────────────────────────────────────

def _format_rows(cursor_desc, rows: list) -> str:
    headers = [d[0] for d in cursor_desc]
    if not rows:
        return "(0 rows)"

    out = [" | ".join(headers)]
    shown = 0
    chars = len(out[0])
    for row in rows[:MAX_ROWS]:
        cells = []
        for v in row:
            if v is None:
                cells.append("NULL")
            elif isinstance(v, float) and v.is_integer():
                cells.append(f"{int(v)}")
            else:
                cells.append(str(v))
        line = " | ".join(cells)
        if chars + len(line) > MAX_CHARS:
            break
        out.append(line)
        chars += len(line)
        shown += 1

    if shown < len(rows):
        out.append(
            f"[TRUNCATED — showing {shown} of {len(rows)} rows. Narrow the "
            "query or aggregate instead of listing.]"
        )
    return "\n".join(out)


def run_queries(
    sheet_data: Any,
    sheet_name: Optional[str],
    queries: list[dict],
    profile: Optional[tuple] = None,
) -> tuple[str, list[dict]]:
    """Run a batch of model-written SELECTs against the projection.

    Each item is {"purpose": str, "sql": str}. Every query is validated and
    executed independently: one bad query returns its own error so the model
    can retry just that one, instead of voiding the whole batch.

    Returns (text_for_the_model, records_for_the_ui).
    """
    con, _columns, meta = get_projection(sheet_data, sheet_name, profile)
    return _execute_queries(con, meta, queries)


def _execute_queries(
    con: duckdb.DuckDBPyConnection, meta: dict, queries: list[dict]
) -> tuple[str, list[dict]]:
    """Validate + run a batch of model SELECTs against a built projection.

    Shared by the document path (run_queries) and the base-file path
    (run_queries_base) so both enforce the same SELECT-only guard, truncation,
    and result formatting.
    """
    blocks: list[str] = []
    records: list[dict] = []

    for item in queries[:6]:
        purpose = str(item.get("purpose") or "").strip() or "query"
        raw_sql = str(item.get("sql") or "")
        record = {"purpose": purpose, "sql": raw_sql.strip(), "error": None}

        try:
            sql = validate_sql(raw_sql)
        except UnsafeSQLError as e:
            record["error"] = str(e)
            records.append(record)
            blocks.append(f"── {purpose} ──\nSQL REJECTED: {e}")
            continue

        started = time.perf_counter()
        try:
            cur = con.execute(sql)
            rows = cur.fetchall()
            result = _format_rows(cur.description, rows)
            record["row_count"] = len(rows)
        except duckdb.Error as e:
            # Hand the model the real DuckDB message — it is specific enough to
            # fix from ("Referenced column X not found; candidates: ...").
            result = f"SQL ERROR: {e}"
            record["error"] = str(e)
        record["ms"] = round((time.perf_counter() - started) * 1000, 1)

        blocks.append(f"── {purpose} ──\n{sql}\n\n{result}")
        records.append(record)

    header = (
        f"Queried the '{meta.get('sheet_name', '')}' projection "
        f"({meta.get('data_rows', 0)} rows)."
    )
    return header + "\n\n" + "\n\n".join(blocks), records


# ── Base-file projection ─────────────────────────────────────────────────────
# Same model-facing contract as the document projection — a typed table named
# `sheet`, sanitized column names, `render_profiles`-ready stats — but the
# SOURCE is a columnar Parquet base file, not the JSONB document. This is the
# read path for storage_mode="base_file" sheets.

_base_cache: "OrderedDict[str, tuple]" = OrderedDict()


def _lit(path: str) -> str:
    return "'" + str(path).replace("'", "''") + "'"


def _connect_rw() -> duckdb.DuckDBPyConnection:
    """Like _connect() but WITHOUT the filesystem lockdown — the base file lives
    on local disk and must be readable while we build. The lockdown is applied
    afterward, before any model SQL runs (see _build_from_base)."""
    con = duckdb.connect()
    _try_settings(con, (f"SET memory_limit='{MEMORY_LIMIT}'", f"SET threads={THREADS}"))
    return con


def _profile_base(
    con: duckdb.DuckDBPyConnection, table: str, headers: list[str], sheet_name: str
) -> tuple[list[dict], dict]:
    """Profile the base file's columns via SQL, producing the SAME (columns,
    meta) structure profile_columns() returns from the document — so
    render_profiles() works unchanged and the model sees an identical schema.

    Columnar aggregates instead of a Python cell scan: cheaper on wide/large
    data and it reads the values exactly as stored.
    """
    total_rows = int(con.execute(f'SELECT COUNT(*) FROM "{table}"').fetchone()[0])
    meta = {"sheet_name": sheet_name or "", "header_row": 0, "data_rows": total_rows}

    columns: list[dict] = []
    taken: set[str] = set()

    for i, header in enumerate(headers):
        sql_name = sanitize_name(header, taken, i)
        taken.add(sql_name)
        columns.append(_profile_one(con, table, header, sql_name, i))

    return columns, meta


def _profile_one(
    con: duckdb.DuckDBPyConnection, table: str, header: str, sql_name: str, index: int
) -> dict:
    """Profile ONE column. Split out of `_profile_base` so an incremental
    rebuild can re-profile only the columns a write could have changed —
    profiling is 70-90% of a projection build (measured), and most writes touch
    one column or none. `sql_name` is passed in rather than derived here,
    because collision disambiguation depends on the whole ordered column set.
    """
    hq = header.replace('"', '""')
    num = _numeric_expr(header)  # mirrors parse_number's NUMERIC_STRIP + cast

    numeric, text, empty, mn, mx, sm, lz, distinct_ct = con.execute(
        f"""
        WITH v AS (
          SELECT COALESCE(TRIM(CAST("{hq}" AS VARCHAR)), '') AS t, {num} AS n
          FROM "{table}"
        )
        SELECT
          COUNT(*) FILTER (WHERE t <> '' AND n IS NOT NULL),
          COUNT(*) FILTER (WHERE t <> '' AND n IS NULL),
          COUNT(*) FILTER (WHERE t = ''),
          MIN(n), MAX(n), SUM(n),
          COUNT(*) FILTER (WHERE regexp_matches(t, '^0[0-9]')),
          COUNT(DISTINCT t) FILTER (WHERE t <> '')
        FROM v
        """
    ).fetchone()

    numeric, text, empty = int(numeric or 0), int(text or 0), int(empty or 0)
    distinct_ct = int(distinct_ct or 0)
    has_lz = int(lz or 0) > 0
    total = numeric + text

    # Leading zeros veto DOUBLE even at 100% parse — "007" is an identifier.
    is_numeric = total > 0 and not has_lz and (numeric / total) >= NUMERIC_RATIO

    top_rows = con.execute(
        f"""
        SELECT t, COUNT(*) AS c FROM (
          SELECT COALESCE(TRIM(CAST("{hq}" AS VARCHAR)), '') AS t FROM "{table}"
        ) WHERE t <> '' GROUP BY t ORDER BY c DESC, t LIMIT 12
        """
    ).fetchall()
    top = [(k, int(v)) for k, v in top_rows]

    col: dict[str, Any] = {
        "index": index,
        "header": header,
        "sql_name": sql_name,
        "sql_type": "DOUBLE" if is_numeric else "VARCHAR",
        "numeric": numeric,
        "text": text,
        "empty": empty,
        "total": total,
        "distinct": distinct_ct,
        "distinct_capped": distinct_ct >= MAX_DISTINCT,
        "top": top[: (distinct_ct if distinct_ct <= 12 else 5)],
        "all_values_shown": distinct_ct <= 12 and distinct_ct < MAX_DISTINCT,
        "dirty": [],
        "leading_zero": has_lz,
    }
    if numeric > 0 and mn is not None:
        col["min"], col["max"], col["sum"] = mn, mx, sm
    if is_numeric:
        # Name the minority values that will NULL out — the model warns on them.
        dirty = con.execute(
            f"""
            SELECT t, COUNT(*) AS c FROM (
              SELECT COALESCE(TRIM(CAST("{hq}" AS VARCHAR)), '') AS t, {num} AS n
              FROM "{table}"
            ) WHERE t <> '' AND n IS NULL GROUP BY t ORDER BY c DESC, t LIMIT 5
            """
        ).fetchall()
        col["dirty"] = [(k, int(v)) for k, v in dirty]

    return col


# The row-identity column carried through the base file. Kept in the internal
# `_rows` table (with __rowid) so writes can resolve which rows to change; the
# model-facing `sheet` view hides it.
ROWID = "__rowid"


def _load_temp(con: duckdb.DuckDBPyConnection, name: str, colnames: list[str], rows: list) -> None:
    """Materialize `rows` into an all-VARCHAR temp table `name` via an in-memory
    CSV — the same bulk path ingest uses, so it scales to a whole-column change
    (100k rowids) without a row-at-a-time INSERT."""
    if not rows:
        coldef = ", ".join(f'"{c}" VARCHAR' for c in colnames)
        con.execute(f'CREATE TEMP TABLE "{name}" ({coldef})')
        return
    buf = io.StringIO()
    w = csv.writer(buf, lineterminator="\n")
    w.writerow(colnames)
    for r in rows:
        w.writerow(r)
    buf.seek(0)
    con.read_csv(buf, header=True, all_varchar=True).to_table(name)


def _apply_deltas(con: duckdb.DuckDBPyConnection, table: str, deltas: list[dict]) -> None:
    """Replay deltas onto the raw base table, in seq order. Values are raw
    strings (the base is all-VARCHAR); typing is re-applied afterward when the
    typed `_rows`/`sheet` are built, so a delta and the base stay consistent."""
    for d in deltas:
        op = d.get("op")
        p = d.get("payload") or {}
        if op == "delete":
            rowids = p.get("rowids") or []
            if not rowids:
                continue
            _load_temp(con, "_del", ["rowid"], [(r,) for r in rowids])
            con.execute(
                f'DELETE FROM "{table}" WHERE "{ROWID}" IN (SELECT CAST(rowid AS BIGINT) FROM _del)'
            )
            con.execute("DROP TABLE _del")
        elif op == "update":
            col = p.get("column")
            rowids = p.get("rowids") or []
            # Constant updates store a scalar `value`; computed ones a `values`
            # list aligned to rowids.
            values = p.get("values")
            if values is None:
                values = [p.get("value", "")] * len(rowids)
            if not col or not rowids:
                continue
            cq = col.replace('"', '""')
            _load_temp(con, "_upd", ["rowid", "val"], list(zip(rowids, values)))
            con.execute(
                f'UPDATE "{table}" SET "{cq}" = _upd.val '
                f'FROM _upd WHERE "{table}"."{ROWID}" = CAST(_upd.rowid AS BIGINT)'
            )
            con.execute("DROP TABLE _upd")
        elif op == "insert":
            cols = p.get("columns") or []
            rows = p.get("rows") or []
            if not cols or not rows:
                continue
            _load_temp(con, "_ins", cols, rows)
            collist = ", ".join(f'"{c.replace(chr(34), chr(34) * 2)}"' for c in cols)
            con.execute(f'INSERT INTO "{table}" ({collist}) SELECT {collist} FROM _ins')
            con.execute("DROP TABLE _ins")
        # ── Schema deltas (column-level) — applied via ALTER so the table's
        # own column set becomes the current schema; profiling + SELECT * then
        # reflect it automatically. ──
        elif op == "drop_column":
            col = p.get("column")
            if col:
                cq = col.replace('"', '""')
                con.execute(f'ALTER TABLE "{table}" DROP COLUMN IF EXISTS "{cq}"')
        elif op == "rename_column":
            frm, to = p.get("from"), p.get("to")
            if frm and to:
                con.execute(
                    f'ALTER TABLE "{table}" RENAME COLUMN "{frm.replace(chr(34), chr(34) * 2)}" '
                    f'TO "{to.replace(chr(34), chr(34) * 2)}"'
                )
        elif op == "add_column":
            name = p.get("name")
            if name:
                con.execute(f'ALTER TABLE "{table}" ADD COLUMN "{name.replace(chr(34), chr(34) * 2)}" VARCHAR')


def _stale_profile_headers(pending: list[dict]) -> Optional[set[str]]:
    """Which column profiles `pending` invalidates. `None` means ALL of them.

    Profiles are aggregates over the column's values, so what invalidates one is
    precise:

      * `update` on column C  -> only C changed; every other column's values and
        the row set are untouched.
      * `drop_column`         -> the remaining columns are untouched.
      * `rename_column`       -> values unchanged; the profile just follows the
        new name (see `_rename_map`).
      * `add_column`          -> profile the new column only.
      * `delete` / `insert`   -> the ROW SET changed, so every count, min/max/sum
        and distinct is stale — and so is the numeric ratio, which decides the
        column's TYPE. Deleting the dirty rows can legitimately flip a column
        from VARCHAR to DOUBLE. Reusing a profile through a row change would
        resurrect the "3 dirty cells break a whole column" scar, so it forces a
        full re-profile.

    Anything unrecognised returns None. A wrong type is far more expensive than
    a slow rebuild.
    """
    stale: set[str] = set()
    for d in pending:
        op = d.get("op")
        p = d.get("payload") or {}
        if op in ("delete", "insert"):
            return None
        if op == "update":
            col = p.get("column")
            if not col:
                return None
            stale.add(col)
        elif op == "add_column":
            name = p.get("name")
            if not name:
                return None
            stale.add(name)
        elif op == "rename_column":
            if not p.get("from") or not p.get("to"):
                return None
        elif op == "drop_column":
            if not p.get("column"):
                return None
        else:
            return None
    return stale


def _rename_map(pending: list[dict]) -> dict[str, str]:
    """old header -> current header, following chained renames, so a cached
    profile can be matched to the column it now belongs to."""
    mapping: dict[str, str] = {}
    for d in pending:
        if d.get("op") != "rename_column":
            continue
        p = d.get("payload") or {}
        frm, to = p.get("from"), p.get("to")
        if not frm or not to:
            continue
        source = next((k for k, v in mapping.items() if v == frm), frm)
        mapping[source] = to
    return mapping


def _rebuild_typed(con: duckdb.DuckDBPyConnection, columns: list[dict]) -> None:
    """(Re)create `_rows` (typed, WITH __rowid) and the model-facing `sheet`
    view over `base_raw`. Cheap relative to profiling (~234 ms at 100k rows)."""
    con.execute(f'DROP VIEW IF EXISTS "{TABLE}"')
    con.execute("DROP TABLE IF EXISTS _rows")
    if not columns:
        con.execute(f'CREATE TABLE "{TABLE}" (empty_sheet VARCHAR)')
        return
    typed = ", ".join(
        (
            f'{_numeric_expr(c["header"])} AS "{c["sql_name"]}"'
            if c["sql_type"] == "DOUBLE"
            else f'"{c["header"]}" AS "{c["sql_name"]}"'
        )
        for c in columns
    )
    con.execute(f'CREATE TABLE _rows AS SELECT "{ROWID}", {typed} FROM base_raw')
    sheet_cols = ", ".join(f'"{c["sql_name"]}"' for c in columns)
    con.execute(f'CREATE VIEW "{TABLE}" AS SELECT {sheet_cols} FROM _rows')


def _advance_profiles(
    con: duckdb.DuckDBPyConnection,
    prev_columns: list[dict],
    effective: list[str],
    sheet_name: str,
    stale: Optional[set[str]],
    renames: dict[str, str],
) -> tuple[list[dict], dict]:
    """Column profiles for `effective`, reusing cached ones where provably safe.

    `stale is None` re-profiles everything.

    **`sql_name` is always re-derived, never reused.** Names are assigned by
    walking `effective` in order exactly as a fresh build does, so an advanced
    projection is byte-identical to a rebuilt one. Reusing the cached name broke
    that: after a rename, `Country` -> `Nation` kept the sql_name `country`, so
    the same sheet had different column names depending on whether the cache
    happened to be warm. Only the expensive part — the statistics — is reused.
    """
    total_rows = int(con.execute('SELECT COUNT(*) FROM "base_raw"').fetchone()[0])
    meta = {"sheet_name": sheet_name or "", "header_row": 0, "data_rows": total_rows}

    by_header = {c["header"]: c for c in prev_columns}
    for old, new in renames.items():
        if old in by_header:
            by_header[new] = {**by_header.pop(old), "header": new}

    columns: list[dict] = []
    taken: set[str] = set()
    for i, header in enumerate(effective):
        sql_name = sanitize_name(header, taken, i)
        taken.add(sql_name)
        cached = by_header.get(header) if stale is not None and header not in stale else None
        if cached is not None:
            columns.append({**cached, "index": i, "header": header, "sql_name": sql_name})
        else:
            columns.append(_profile_one(con, "base_raw", header, sql_name, i))

    return columns, meta


def _build_from_base(
    base_file_url: str, headers: list[str], sheet_name: str, deltas: list[dict]
) -> tuple:
    """Base Parquet + deltas -> typed DuckDB tables. Returns (con, columns, meta).

    Builds `_rows` (typed columns WITH __rowid, for the write path to resolve
    which rows a change touches) and the model-facing `sheet` VIEW over it
    (typed columns WITHOUT __rowid). Reads the file, replays deltas, profiles
    the result, then walls off the filesystem before any model SQL runs.
    """
    started = time.perf_counter()
    path = get_base_file_store().readable_path(base_file_url)

    con = _connect_rw()
    con.execute(f"CREATE TABLE base_raw AS SELECT * FROM read_parquet({_lit(path)})")
    _apply_deltas(con, "base_raw", deltas)

    # Effective columns come from the TABLE after deltas (not the passed-in
    # headers), so drop/rename/add column deltas are reflected everywhere —
    # profile, typed projection, and the schema the model is shown.
    effective = [
        r[0] for r in con.execute("DESCRIBE base_raw").fetchall() if r[0] != ROWID
    ]
    columns, meta = _profile_base(con, "base_raw", effective, sheet_name)
    _rebuild_typed(con, columns)

    # `base_raw` is deliberately KEPT (it used to be dropped here). It is what
    # lets a cached connection be walked forward one delta at a time instead of
    # re-read from Parquet — deltas carry raw strings and must replay onto the
    # raw table, not the typed one. Costs memory, so BASE_CACHE_SIZE is small.

    # Data is materialized; kill file + network access for model SQL.
    _try_settings(con, ("SET disabled_filesystems='LocalFileSystem'",))
    _lock_down(con)

    meta = {**meta, "build_ms": round((time.perf_counter() - started) * 1000, 1)}
    return con, columns, meta


def _base_version(deltas: list[dict]) -> int:
    return deltas[-1]["seq"] if deltas else 0


def _advance_base(
    entry: tuple, sheet_name: str, deltas: list[dict], have: int, want: int
) -> Optional[tuple]:
    """Walk a cached projection forward from delta `have` to `want`.

    Returns the new (con, columns, meta) or None when a forward walk cannot be
    trusted, in which case the caller rebuilds. Replay is safe on the
    locked-down connection: `_load_temp` materializes an in-memory CSV and the
    schema ops are ALTERs, so neither needs filesystem access (verified).
    """
    con, prev_columns, _prev_meta = entry
    pending = [d for d in deltas if int(d.get("seq", 0)) > have]
    if not pending:
        return None
    oldest = min(int(d.get("seq", 0)) for d in pending)
    if oldest > have + 1:
        return None                      # gap — the list doesn't bridge it

    stale = _stale_profile_headers(pending)
    renames = _rename_map(pending)

    started = time.perf_counter()
    _apply_deltas(con, "base_raw", pending)
    effective = [
        r[0] for r in con.execute("DESCRIBE base_raw").fetchall() if r[0] != ROWID
    ]
    columns, meta = _advance_profiles(
        con, prev_columns, effective, sheet_name, stale, renames
    )
    _rebuild_typed(con, columns)
    meta = {
        **meta,
        "build_ms": round((time.perf_counter() - started) * 1000, 1),
        "incremental": True,
    }
    return con, columns, meta


def get_base_projection(
    base_file_url: str,
    headers: list[str],
    sheet_name: str | None = None,
    deltas: Optional[list[dict]] = None,
) -> tuple:
    """Cached (con, columns, meta) for a base-file sheet at its current delta
    version.

    Cached per BASE FILE and advanced incrementally, not keyed by version. The
    version-keyed cache it replaces was correct but discarded a fully built
    projection on every write, so the next AI turn paid a full rebuild
    (1.9-5.5 s measured, of which profiling is 70-90%). Since the log is
    append-only, most writes can be walked forward instead — and a write that
    touches one column, or only the schema, does not invalidate the other
    columns' profiles at all.

    Falls back to a full rebuild whenever a forward walk can't be trusted: the
    version went backwards (an undo shrank the log), the delta list has a gap,
    or the pending ops could have changed the ROW SET and therefore every
    column's type. Serving a stale projection would be a silently-wrong answer.
    """
    deltas = deltas or []
    want = _base_version(deltas)
    hit = _base_cache.get(base_file_url)

    if hit is not None:
        entry, have = hit
        if have == want:
            _base_cache.move_to_end(base_file_url)
            return entry
        if have < want:
            advanced = _advance_base(entry, sheet_name or "", deltas, have, want)
            if advanced is not None:
                _base_cache[base_file_url] = (advanced, want)
                _base_cache.move_to_end(base_file_url)
                return advanced
        # Backwards (undo) or unbridgeable — the cached tables cannot be walked
        # to the requested state.
        try:
            entry[0].close()
        except duckdb.Error:
            pass
        _base_cache.pop(base_file_url, None)

    result = _build_from_base(base_file_url, headers, sheet_name or "", deltas)
    _base_cache[base_file_url] = (result, want)
    _base_cache.move_to_end(base_file_url)
    while len(_base_cache) > BASE_CACHE_SIZE:
        _, ((old_con, _c, _m), _v) = _base_cache.popitem(last=False)
        try:
            old_con.close()
        except duckdb.Error:
            pass
    return result


def run_queries_base(
    base_file_url: str,
    headers: list[str],
    sheet_name: Optional[str],
    deltas: Optional[list[dict]],
    queries: list[dict],
) -> tuple[str, list[dict]]:
    """run_queries for base-file sheets, at the current delta version."""
    con, _columns, meta = get_base_projection(base_file_url, headers, sheet_name, deltas)
    return _execute_queries(con, meta, queries)
