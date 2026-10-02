"""
The DuckDB projection: a typed, read-only view over a sheet's BASE FILE, plus
the `run_sql` tool that both queries and writes it.

Truth model (decisions.md D14, D22): truth is the immutable Parquet base file
plus the append-only delta log. This module builds a queryable projection of
that truth — `base_raw` (all-VARCHAR, the write target and replay surface) and
`_rows`/`sheet` (typed, what reads see) — and caches it per base file,
advancing it forward as deltas arrive rather than rebuilding.

Two rules that must not be relaxed:
  * READS are SELECT-only and WRITES may only target `base_raw`, both enforced
    by DuckDB's own parser (`validate_sql`). The model writes this SQL;
    isolation is non-negotiable (D2).
  * A write is never applied to the projection directly. It is appended to the
    delta log and replayed, which is what keeps it undoable (architecture §10).
    `count_write_sql` runs the statement only to COUNT it, then rolls back.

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
import logging
from typing import Any, Optional

import duckdb

from app.ai.sheet_tools import (
    MAX_DISTINCT,
    NUMERIC_RATIO,
    NUMERIC_STRIP,
)
from app.ai.transforms import update_sql
from app.files.base_store import get_base_file_store

logger = logging.getLogger(__name__)

TABLE = "sheet"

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

# The one table a generated WRITE may target. Writes replay onto the raw
# all-VARCHAR base (columns named by their DISPLAY header), never the typed
# projection — so preview and commit run in the same address space and cannot
# disagree. Reads keep using the typed `sheet` view.
WRITE_TABLE = "base_raw"
# ALTER is included so column drop/rename/add stay expressible: they are DDL,
# not DML, and without them the SQL write path would be a capability REGRESSION
# against the action vocabulary it replaced.
_WRITE_TYPES = ("UPDATE", "DELETE", "INSERT", "ALTER")
_WRITE_STARTS_OK = re.compile(r"^\s*(?:update|delete|insert|alter)\s", re.IGNORECASE)
_WRITE_TARGET = re.compile(
    r"^\s*(?:update\s+|delete\s+from\s+|insert\s+into\s+|alter\s+table\s+)"
    r"[\"`\[]?([A-Za-z_][A-Za-z0-9_]*)",
    re.IGNORECASE,
)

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


# ── Validation ───────────────────────────────────────────────────────────────

class UnsafeSQLError(ValueError):
    """The model produced SQL that is not a single statement of the kind
    expected here (a read-only SELECT, or a write against the base table)."""


def is_write_sql(sql: str) -> bool:
    """True when `sql` parses as a single UPDATE/DELETE/INSERT.

    Used to ROUTE a model-written query — read vs write — before validating it.
    Never a security check on its own: whichever way it routes, the statement
    still goes through `validate_sql`, which is what actually enforces the
    single-statement and target-table rules.
    """
    text = (sql or "").strip().rstrip(";").strip()
    if not text:
        return False
    try:
        statements = duckdb.extract_statements(text)
    except duckdb.Error:
        return False
    return (
        len(statements) == 1
        and statements[0].type.name in _WRITE_TYPES
    )


def validate_sql(sql: str, allow_write: bool = False) -> str:
    """Return the SQL if it is exactly one statement of the allowed kind.

    `allow_write=False` (the default, and every read path): only a single
    read-only SELECT.
    `allow_write=True`: additionally permits ONE UPDATE / DELETE / INSERT, and
    only against `WRITE_TABLE`. Writes are stored verbatim as a delta and
    replayed on every projection rebuild, so the statement must be a complete,
    self-contained recipe — which is exactly what this check enforces.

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

    kind = statements[0].type.name
    if kind in _WRITE_TYPES:
        if not allow_write:
            raise UnsafeSQLError(
                f"only SELECT is allowed here (got {kind})."
            )
        # DDL and other statement types are excluded by the type check above;
        # the leading keyword additionally rules out anything DuckDB happens to
        # classify as a write but that does not read as one.
        if not _WRITE_STARTS_OK.match(text):
            raise UnsafeSQLError(
                "a write must start with UPDATE, DELETE or INSERT"
            )
        target = _WRITE_TARGET.match(text)
        if not target or target.group(1).lower() != WRITE_TABLE:
            named = target.group(1) if target else "?"
            raise UnsafeSQLError(
                f"writes must target {WRITE_TABLE} (got {named!r}). "
                f"Use the DISPLAY column names in double quotes, e.g. "
                f'UPDATE {WRITE_TABLE} SET "Qty" = ... — every value there is '
                f"text, so compare numbers with TRY_CAST."
            )
        return text

    if kind != "SELECT":
        raise UnsafeSQLError(
            f"only SELECT is allowed here (got {kind})."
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
# The model-facing contract: a typed table named `sheet`, sanitized column
# names, and `render_profiles`-ready stats, built from a columnar Parquet base
# file plus its delta log. This is the only read path there is.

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
        # ONE NAME EVERYWHERE. `sql_name` used to be a sanitized alias
        # (`Pos.No.` -> `pos_no`) so the model could write unquoted SQL. That
        # gave every column TWO names — the alias on the read view, the real
        # header on the write table — and the model reliably mixed them up,
        # burning queries on `column "Pos.No." not found`. `headers` comes from
        # DESCRIBE, so these names are already unique and already deduplicated
        # at ingest; quoting is all they ever needed.
        sql_name = header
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
        elif op == "insert_file":
            # A workflow run landing its rows. The rows live in their own
            # Parquet, already in THIS table's columns with `__rowid` assigned
            # at land time — so the delta stays a few bytes however many rows
            # arrived, which an `insert` op (every value inline in JSONB) does
            # not. A missing file raises on purpose: skipping it would hand
            # back a sheet that has silently lost a whole delivery.
            url = p.get("url")
            if url:
                path = get_base_file_store().readable_path(url)
                names = [
                    r[0] for r in con.execute(
                        f"DESCRIBE SELECT * FROM read_parquet({_lit(path)})"
                    ).fetchall()
                ]
                collist = ", ".join(f'"{c.replace(chr(34), chr(34) * 2)}"' for c in names)
                con.execute(
                    f'INSERT INTO "{table}" ({collist}) '
                    f"SELECT {collist} FROM read_parquet({_lit(path)})"
                )
        elif op == "sql":
            # A model-written UPDATE/DELETE/INSERT, stored VERBATIM. Same
            # principle as `transform` — the delta is the recipe, not the
            # 100k results it produces — but with no fixed vocabulary: the
            # statement itself is the capability. Validated against
            # WRITE_TABLE before it was ever committed; re-validated here
            # because replay executes whatever the log holds.
            stmt = p.get("sql")
            if stmt:
                con.execute(validate_sql(stmt, allow_write=True))
        elif op == "transform":
            # Stores the OPERATION, not the result. A transform gives every row a
            # different value, so recording 100k outputs in the payload would be
            # absurd; recording `{column, fn, args}` is a few bytes and replays
            # deterministically. Undo still just drops the batch.
            col, fn = p.get("column"), p.get("fn")
            if col and fn:
                con.execute(update_sql(table, col, fn, p.get("args") or {}))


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
        if op in ("update", "transform"):
            # Both rewrite values within ONE column and leave the row set alone,
            # so only that column's profile is stale. A transform very often
            # changes the column's TYPE (that is the point of `to_number`), which
            # is exactly why it must be re-profiled rather than assumed.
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
        sql_name = header      # one name everywhere — see _profile_base
        taken.add(sql_name)
        cached = by_header.get(header) if stale is not None and header not in stale else None
        if cached is not None:
            columns.append({**cached, "index": i, "header": header, "sql_name": sql_name})
        else:
            columns.append(_profile_one(con, "base_raw", header, sql_name, i))

    return columns, meta


def _attach_tables(
    con: duckdb.DuckDBPyConnection, attachments: list[dict]
) -> list[dict]:
    """Load each attachment's Parquet as its own table in the SAME connection.

    That co-location is the whole feature: once `vendors` sits beside `sheet`,
    "match these against my vendor list" is an ordinary JOIN and needs no new
    tool, no new write vocabulary, and no cross-database anything.

    Must run BEFORE the filesystem is walled off — read_parquet needs file
    access, and after _lock_down there is none. Returns the schema of each
    table loaded, for the prompt.
    """
    loaded: list[dict] = []
    for a in attachments:
        name = a.get("table_name")
        url = a.get("base_file_url")
        if not name or not url:
            continue
        try:
            path = get_base_file_store().readable_path(url)
            con.execute(
                f'CREATE OR REPLACE TABLE "{name}" AS SELECT * FROM read_parquet({_lit(path)})'
            )
            cols = [
                r[0] for r in con.execute(f'DESCRIBE "{name}"').fetchall() if r[0] != ROWID
            ]
            rows = int(con.execute(f'SELECT COUNT(*) FROM "{name}"').fetchone()[0])
        except (duckdb.Error, FileNotFoundError, ValueError):
            # One unreadable attachment must not take the sheet down with it.
            # The model simply won't be told about a table it cannot query.
            logger.warning("could not attach %s (%s)", name, url, exc_info=True)
            continue
        loaded.append({"table_name": name, "columns": cols, "row_count": rows,
                       "filename": a.get("original_filename") or name})
    return loaded


def _build_from_base(
    base_file_url: str,
    headers: list[str],
    sheet_name: str,
    deltas: list[dict],
    attachments: Optional[list[dict]] = None,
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

    # Attachments load here, while the filesystem is still reachable.
    attached = _attach_tables(con, attachments or [])

    # Data is materialized; kill file + network access for model SQL.
    _try_settings(con, ("SET disabled_filesystems='LocalFileSystem'",))
    _lock_down(con)

    meta = {
        **meta,
        "build_ms": round((time.perf_counter() - started) * 1000, 1),
        "attachments": attached,
    }
    return con, columns, meta


def _base_version(deltas: list[dict]) -> int:
    return deltas[-1]["seq"] if deltas else 0


def _attach_fingerprint(attachments: Optional[list[dict]]) -> tuple:
    """Identity of the attachment SET, for cache invalidation.

    Attachments are independent of the delta log, so the delta version alone
    cannot see them change. Without this, attaching a file to a sheet whose
    projection is already cached would appear to do nothing at all: the model
    would keep querying a connection that has no such table, and report the
    file as missing when it is sitting right there.
    """
    return tuple(
        sorted(
            (a.get("table_name") or "", a.get("base_file_url") or "")
            for a in (attachments or [])
        )
    )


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
    if any(d.get("op") == "insert_file" for d in pending):
        # A landed run is read from its Parquet, and this connection was locked
        # out of the filesystem when it was built. Rebuild instead.
        return None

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
    attachments: Optional[list[dict]] = None,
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
    want_attach = _attach_fingerprint(attachments)
    hit = _base_cache.get(base_file_url)

    if hit is not None:
        entry, (have_attach, have) = hit
        # An attachment added or removed means tables the cached connection
        # does not have (or has and shouldn't). It cannot be walked forward:
        # the connection is locked out of the filesystem after build, so
        # read_parquet is no longer available to it. Rebuild.
        if have_attach != want_attach:
            have = -1                                     # force the rebuild below
        elif have == want:
            _base_cache.move_to_end(base_file_url)
            return entry
        if 0 <= have < want:
            advanced = _advance_base(entry, sheet_name or "", deltas, have, want)
            if advanced is not None:
                # Attachment info is carried forward: an incremental walk does
                # not touch those tables, and re-deriving it would need the
                # filesystem this connection no longer has.
                con_a, cols_a, meta_a = advanced
                advanced = (con_a, cols_a,
                            {**meta_a, "attachments": entry[2].get("attachments", [])})
                _base_cache[base_file_url] = (advanced, (want_attach, want))
                _base_cache.move_to_end(base_file_url)
                return advanced
        # Backwards (undo) or unbridgeable — the cached tables cannot be walked
        # to the requested state.
        try:
            entry[0].close()
        except duckdb.Error:
            pass
        _base_cache.pop(base_file_url, None)

    result = _build_from_base(
        base_file_url, headers, sheet_name or "", deltas, attachments
    )
    _base_cache[base_file_url] = (result, (want_attach, want))
    _base_cache.move_to_end(base_file_url)
    while len(_base_cache) > BASE_CACHE_SIZE:
        _, ((old_con, _c, _m), _v) = _base_cache.popitem(last=False)
        try:
            old_con.close()
        except duckdb.Error:
            pass
    return result


def evict(base_file_url: str) -> None:
    """Drop the cached projection for a base file and close its connection.

    Called before a base file is deleted. DuckDB holds the Parquet open, and on
    Windows an open handle makes os.remove fail outright — so eviction is not a
    tidiness step, it is what makes deletion possible at all.
    """
    hit = _base_cache.pop(base_file_url, None)
    if hit is None:
        return
    (con, _columns, _meta), _version = hit
    try:
        con.close()
    except duckdb.Error:
        pass


def run_queries_base(
    base_file_url: str,
    headers: list[str],
    sheet_name: Optional[str],
    deltas: Optional[list[dict]],
    queries: list[dict],
    attachments: Optional[list[dict]] = None,
) -> tuple[str, list[dict]]:
    """run_queries for base-file sheets, at the current delta version."""
    con, _columns, meta = get_base_projection(
        base_file_url, headers, sheet_name, deltas, attachments
    )
    return _execute_queries(con, meta, queries)


def count_write_sql(
    base_file_url: str,
    headers: list[str],
    sheet_name: Optional[str],
    deltas: Optional[list[dict]],
    sql: str,
    attachments: Optional[list[dict]] = None,
) -> int:
    """Affected-row count for a model-written write, WITHOUT committing it.

    Runs the real statement against the real table inside a transaction and
    rolls it back. The count is therefore measured by the same statement that
    will later be replayed — a preview cannot report one number and the commit
    produce another, which is the failure mode the old preview-on-`_rows` /
    replay-on-`base_raw` split actually had.

    Rolling back also keeps the cached projection at its current delta version.
    The write is committed by APPENDING THE DELTA, never by mutating here: if
    this mutated the connection too, the next `_advance_base` would replay the
    same statement onto an already-changed table and apply it twice.
    """
    text = validate_sql(sql, allow_write=True)
    con, _columns, _meta = get_base_projection(
        base_file_url, headers, sheet_name, deltas, attachments
    )
    con.execute("BEGIN TRANSACTION")
    try:
        row = con.execute(text).fetchone()
        # UPDATE/DELETE/INSERT return a one-row count. ALTER returns nothing —
        # report 1 (one schema change) rather than 0, which callers read as
        # "nothing happened" and would surface as a phantom no-op.
        return int(row[0]) if row else 1
    finally:
        con.execute("ROLLBACK")
