"""
Pipelines: an incoming file becomes rows in a target sheet, in the target's
format, after the workflow's rules have had their say.

THE SHAPE OF A RUN
------------------
The incoming file is staged as an ordinary (hidden) sheet. That is what makes
this module small: cleaning steps replay on the staging sheet with the workflow
code that already exists (`workflows.preflight`), and a row that fails a rule
simply stays in staging, where it can be opened in the normal grid and fixed.

What is left for this module is the part between two sheets:

  check   which staging rows does each rule hold back?
  plan    which rows go to this target, shaped how, and which are duplicates?
  land    write those rows to a Parquet the target replays (`insert_file`)

WHY ONE CONNECTION HOLDS BOTH SHEETS
------------------------------------
Mapping, routing and rules are SQL written by the model or the user. Dedupe
needs the target's existing keys. So staging and target sit side by side as
`staging` and `base_raw`, and the connection is locked out of the filesystem
and the network BEFORE any of that SQL runs — same reason, same mechanism, as
the projection's lockdown.

WHY PLANNING EXECUTES
---------------------
Same principle as `count_write_sql` and `workflows.preflight`: the counts shown
before landing are measured by building the exact rows that will land, not by
estimating them. A preview that only resembles the commit eventually disagrees
with it.
"""
from __future__ import annotations

import os
import re
import uuid
from typing import Any, Iterable, Optional

import duckdb

from app.ai.projection import (
    ROWID,
    UnsafeSQLError,
    _apply_deltas,
    _attach_tables,
    _connect_rw,
    _lit,
    _lock_down,
    _try_settings,
    validate_sql,
)
from app.files.base_store import get_base_file_store


class PipelineError(ValueError):
    """The run cannot proceed. The message is written for the user."""


def _q(name: str) -> str:
    return '"' + str(name).replace('"', '""') + '"'


def _first_line(e: Exception) -> str:
    return str(e).split("\n")[0][:300]


# ── Connection ───────────────────────────────────────────────────────────────

def open_run_connection(
    staging_url: str,
    staging_deltas: list[dict],
    target_url: str,
    target_deltas: list[dict],
    target_attachments: Optional[list[dict]] = None,
) -> duckdb.DuckDBPyConnection:
    """`staging` and `base_raw` (the target) at their current state, locked down.

    Staging is built under the name `base_raw` first and renamed afterwards:
    its `sql` deltas are stored verbatim and name `base_raw`, so they can only
    be replayed onto a table called that.
    """
    store = get_base_file_store()
    con = _connect_rw()
    try:
        con.execute(
            "CREATE TABLE base_raw AS SELECT * FROM read_parquet("
            f"{_lit(store.readable_path(staging_url))})"
        )
        _apply_deltas(con, "base_raw", staging_deltas or [])
        con.execute("ALTER TABLE base_raw RENAME TO staging")

        con.execute(
            "CREATE TABLE base_raw AS SELECT * FROM read_parquet("
            f"{_lit(store.readable_path(target_url))})"
        )
        _attach_tables(con, target_attachments or [])
        _apply_deltas(con, "base_raw", target_deltas or [])

        # Held rows accumulate here, one INSERT per blocking rule.
        con.execute(f"CREATE TABLE _blocked ({_q(ROWID)} BIGINT)")
        # Every rule failure, blocking or not, per row - so a held row can say
        # WHICH rule it broke, not just that something did.
        con.execute(f"CREATE TABLE _rule_fail ({_q(ROWID)} BIGINT, rule_id VARCHAR)")
    except Exception:
        con.close()
        raise

    _try_settings(con, ("SET disabled_filesystems='LocalFileSystem'",))
    _lock_down(con)
    return con


def open_staging_connection(
    staging_url: str, staging_deltas: list[dict],
    attachments: Optional[list[dict]] = None,
) -> duckdb.DuckDBPyConnection:
    """Just the staging sheet as `base_raw`, locked down, for replaying steps.

    Deliberately NOT `get_base_projection`: that profiles every column (most of
    its cost) and takes a slot in a cache sized for the sheets a user has open.
    A run needs neither, and must not evict the sheet someone is working in.
    """
    con = _connect_rw()
    try:
        con.execute(
            "CREATE TABLE base_raw AS SELECT * FROM read_parquet("
            f"{_lit(get_base_file_store().readable_path(staging_url))})"
        )
        _attach_tables(con, attachments or [])
        _apply_deltas(con, "base_raw", staging_deltas or [])
    except Exception:
        con.close()
        raise
    _try_settings(con, ("SET disabled_filesystems='LocalFileSystem'",))
    _lock_down(con)
    return con


def table_columns(con: duckdb.DuckDBPyConnection, table: str) -> list[str]:
    return [r[0] for r in con.execute(f"DESCRIBE {_q(table)}").fetchall() if r[0] != ROWID]


# ── Rules ────────────────────────────────────────────────────────────────────

def check_rules(con: duckdb.DuckDBPyConnection, rules: list[dict]) -> list[dict]:
    """Run every rule against `staging`. Blocking failures go into `_blocked`.

    A rule is a predicate that must be TRUE for a row to pass. A predicate that
    evaluates to NULL counts as a failure: an empty cell is NULL here, not '',
    so `"Qty" > 0` on a blank Qty is NULL — and a row we cannot confirm is good
    is not one to wave through.

    A rule that cannot run at all (a column it names is gone) raises. Skipping
    it would land rows the user explicitly asked to have checked.
    """
    results: list[dict] = []
    for i, rule in enumerate(rules or []):
        name = rule.get("name") or f"Rule {i + 1}"
        predicate = (rule.get("predicate_sql") or "").strip()
        if not predicate:
            raise PipelineError(f"Rule '{name}' has no condition to check")
        severity = "warn" if rule.get("severity") == "warn" else "block"
        failing = (
            f"SELECT s.{_q(ROWID)} FROM staging s "
            f"WHERE NOT COALESCE(CAST(({predicate}) AS BOOLEAN), FALSE)"
        )
        try:
            text = validate_sql(failing)
            count = int(con.execute(f"SELECT COUNT(*) FROM ({text}) f").fetchone()[0])
            if severity == "block" and count:
                con.execute(f"INSERT INTO _blocked {text}")
            if count and _has_table(con, "_rule_fail"):
                con.execute(
                    f"INSERT INTO _rule_fail SELECT f.{_q(ROWID)}, "
                    f"{_lit(str(rule.get('id') or name))} FROM ({text}) f"
                )
        except (UnsafeSQLError, duckdb.Error) as e:
            raise PipelineError(
                f"Rule '{name}' cannot be checked on this file: {_first_line(e)}"
            ) from e
        results.append({
            "id": rule.get("id"),
            "name": name,
            "severity": severity,
            "failing": count,
        })
    return results


RULE_PROMPT = """You turn a plain-English data rule into ONE DuckDB boolean expression.

The expression is evaluated per row of a table aliased `s`. A row PASSES when it is TRUE.

Return ONLY a JSON object: {"name": "<3-6 word label>", "predicate_sql": "<expression>"}
If the rule cannot be expressed with the given columns, return
{"predicate_sql": "", "problem": "<one sentence saying what is missing>"}.

Rules for the expression:
- Refer to columns as s."Exact Column Name", using ONLY the columns listed.
- EVERY column is text. Compare numbers with TRY_CAST(replace(s."Col", ',', '') AS DOUBLE).
- Dates: TRY_CAST(... AS DATE) ONLY understands 2026-09-14. Look at the SAMPLE VALUES and use
  TRY_STRPTIME(s."Col", '<format>') with the format they are actually written in, e.g.
  '%m/%d/%Y' for 9/14/2026 or '%d/%m/%Y' for 14/09/2026. With NO samples, the format is
  unknown, so try every common form, day-first before month-first:
  COALESCE(TRY_CAST(s."Col" AS DATE), TRY_STRPTIME(s."Col", '%d/%m/%Y'), TRY_STRPTIME(s."Col", '%m/%d/%Y'))
  (an impossible day-first reading such as 9/21/2026 is NULL, so the month-first one is used).
- Money and other computed decimals are never compared with =. "a must equal b times c" is:
  abs(<a> - <b> * <c>) < 0.01
- A blank cell is NULL, not ''. "must be present" is: s."Col" IS NOT NULL AND trim(s."Col") <> ''
- A NULL result counts as a failure, so do not add your own NULL handling unless the rule
  says blanks are allowed - then write: s."Col" IS NULL OR (<condition>)
- No subqueries, no semicolons, no SELECT. Just the expression."""


def try_predicate(predicate: str, columns: list[str]) -> Optional[str]:
    """Run a rule against an EMPTY table with these columns. Returns the
    database error, or None when it runs.

    Catches a misspelt column or bad syntax when the rule is written. It says
    nothing about whether the rule means what the user meant — the count of
    rows it holds back on a real file is what shows that.
    """
    con = duckdb.connect()
    try:
        coldef = ", ".join(f"{_q(c)} VARCHAR" for c in columns)
        con.execute(f"CREATE TABLE staging ({_q(ROWID)} BIGINT, {coldef})")
        _try_settings(con, ("SET disabled_filesystems='LocalFileSystem'",))
        _lock_down(con)
        text = validate_sql(
            f"SELECT s.{_q(ROWID)} FROM staging s "
            f"WHERE NOT COALESCE(CAST(({predicate}) AS BOOLEAN), FALSE)"
        )
        con.execute(text).fetchall()
        return None
    except (UnsafeSQLError, duckdb.Error) as e:
        return _first_line(e)
    finally:
        con.close()


def open_sample_connection(
    base_url: str, deltas: list[dict], limit: int = 500,
    attachments: Optional[list[dict]] = None,
) -> duckdb.DuckDBPyConnection:
    """A sheet's first rows as `staging`, locked down, for trying a rule on."""
    con = open_staging_connection(base_url, deltas, attachments)
    con.execute(f"CREATE TEMP TABLE staging AS SELECT * FROM base_raw LIMIT {int(limit)}")
    return con


def sample_values(con: duckdb.DuckDBPyConnection, per_column: int = 4) -> dict[str, list[str]]:
    """A few distinct non-blank values per column — what the model needs to
    see to know that this sheet writes dates as 9/14/2026, not 2026-09-14."""
    out: dict[str, list[str]] = {}
    for c in table_columns(con, "staging"):
        rows = con.execute(
            f"SELECT DISTINCT {_q(c)} FROM staging "
            f"WHERE {_q(c)} IS NOT NULL AND trim({_q(c)}) <> '' LIMIT {int(per_column)}"
        ).fetchall()
        if rows:
            out[c] = [str(r[0])[:40] for r in rows]
    return out


def count_failing(con: duckdb.DuckDBPyConnection, predicate: str) -> tuple[int, int]:
    """(rows failing, rows checked) for a rule on the `staging` table."""
    text = validate_sql(
        f"SELECT s.{_q(ROWID)} FROM staging s "
        f"WHERE NOT COALESCE(CAST(({predicate}) AS BOOLEAN), FALSE)"
    )
    failing = int(con.execute(f"SELECT COUNT(*) FROM ({text}) f").fetchone()[0])
    total = int(con.execute("SELECT COUNT(*) FROM staging").fetchone()[0])
    return failing, total


def _has_table(con: duckdb.DuckDBPyConnection, name: str) -> bool:
    return bool(con.execute(
        "SELECT COUNT(*) FROM duckdb_tables() WHERE table_name = ?", [name]
    ).fetchone()[0])


def release_rows(con: duckdb.DuckDBPyConnection, rowids: Iterable[int]) -> None:
    """Rows the user chose to add although a rule held them ("add anyway").

    Removed from `_blocked` only: the rule still ran and its failure is still
    recorded in `_rule_fail`, so the row can show what it was let through for.
    """
    ids = [int(i) for i in rowids]
    if ids:
        con.execute(
            f"DELETE FROM _blocked WHERE {_q(ROWID)} IN ({', '.join(map(str, ids))})"
        )


def blocked_count(con: duckdb.DuckDBPyConnection) -> int:
    return int(
        con.execute(f"SELECT COUNT(DISTINCT {_q(ROWID)}) FROM _blocked").fetchone()[0]
    )


# ── Planning a landing ───────────────────────────────────────────────────────

def _resolve_mapping(
    con: duckdb.DuckDBPyConnection, mapping: Optional[dict]
) -> dict[str, str]:
    """target column -> SQL expression over `staging s`.

    Columns are matched by name (ignoring case and surrounding spaces), and an
    explicit mapping OVERRIDES that per column rather than replacing it — so a
    user only has to say something about the columns whose names differ.
    Nothing resolving at all is an error rather than a landing of blank rows.
    """
    target_cols = table_columns(con, "base_raw")
    explicit = {c: str(e) for c, e in (mapping or {}).items() if str(e).strip()}
    unknown = [c for c in explicit if c not in target_cols]
    if unknown:
        raise PipelineError(
            "The target sheet has no column named "
            + ", ".join(f"'{c}'" for c in unknown)
        )

    by_name = {c.strip().lower(): c for c in table_columns(con, "staging")}
    resolved = {
        c: f"s.{_q(by_name[c.strip().lower()])}"
        for c in target_cols
        if c.strip().lower() in by_name
    }
    resolved.update(explicit)
    if not resolved:
        raise PipelineError(
            "None of the incoming columns match the target sheet's columns. "
            "This workflow needs a column mapping."
        )
    return resolved


def plan_landing(
    con: duckdb.DuckDBPyConnection, target: dict,
    left_out: Iterable[int] = (), already_added: Iterable[int] = (),
) -> dict:
    """Build the exact rows that would land in `base_raw`, as table `_land`.

    Returns the measured counts. Nothing leaves the connection: `_land` is a
    temp table, read back by `landing_rows` only when the run is committed.
    Call `check_rules` first — rows in `_blocked` are excluded.

    `left_out`: staging rows the user chose not to add. `already_added`: rows
    an earlier landing of this run put in the target - a run lands again after
    held rows are fixed, and must not add the first batch twice.
    """
    mapping = _resolve_mapping(con, target.get("mapping"))
    target_cols = table_columns(con, "base_raw")
    route = (target.get("route_where") or "").strip()
    key = [c for c in (target.get("dedupe_key") or []) if c]
    missing_key = [c for c in key if c not in target_cols]
    if missing_key:
        raise PipelineError(
            "Duplicate check uses a column the target does not have: "
            + ", ".join(missing_key)
        )

    selects = [f"s.{_q(ROWID)} AS _src"] + [
        f"CAST(({mapping[c]}) AS VARCHAR) AS {_q(c)}" if c in mapping
        else f"CAST(NULL AS VARCHAR) AS {_q(c)}"
        for c in target_cols
    ]
    candidates = f"SELECT {', '.join(selects)} FROM staging s"
    if route:
        candidates += f" WHERE ({route})"

    for t in ("_cand", "_keep", "_land", "_skip"):
        con.execute(f"DROP TABLE IF EXISTS {t}")
    con.execute("CREATE TEMP TABLE _skip (src BIGINT, why VARCHAR)")
    for why, ids in (("left_out", left_out), ("already", already_added)):
        ids = sorted({int(i) for i in ids})
        if ids:
            con.execute(
                "INSERT INTO _skip SELECT unnest(?::BIGINT[]), ?", [ids, why]
            )
    try:
        con.execute(f"CREATE TEMP TABLE _cand AS {validate_sql(candidates)}")
    except (UnsafeSQLError, duckdb.Error) as e:
        raise PipelineError(
            f"The column mapping cannot run on this file: {_first_line(e)}"
        ) from e

    routed = int(con.execute("SELECT COUNT(*) FROM _cand").fetchone()[0])
    skipped = {
        why: int(n) for why, n in con.execute(
            "SELECT why, COUNT(*) FROM _cand JOIN _skip ON _src = src GROUP BY why"
        ).fetchall()
    }
    held = int(con.execute(
        f"SELECT COUNT(*) FROM _cand WHERE _src IN (SELECT {_q(ROWID)} FROM _blocked) "
        "AND _src NOT IN (SELECT src FROM _skip)"
    ).fetchone()[0])

    passing = (
        f"SELECT * FROM _cand WHERE _src NOT IN (SELECT {_q(ROWID)} FROM _blocked) "
        "AND _src NOT IN (SELECT src FROM _skip)"
    )
    if key:
        # A row is a duplicate when its key already exists in the target, or
        # when an earlier row of this same file carries it. Blank and NULL are
        # the same key. A row whose key is entirely blank is never a duplicate:
        # otherwise every row missing its invoice number would collapse to one.
        norm = lambda alias: ", ".join(f"COALESCE({alias}.{_q(c)}, '')" for c in key)
        has_key = " OR ".join(f"COALESCE(c.{_q(c)}, '') <> ''" for c in key)
        match = " AND ".join(
            f"COALESCE(b.{_q(c)}, '') = COALESCE(c.{_q(c)}, '')" for c in key
        )
        con.execute(
            "CREATE TEMP TABLE _keep AS SELECT * EXCLUDE (_n) FROM ("
            f"  SELECT c.*, ROW_NUMBER() OVER (PARTITION BY {norm('c')} ORDER BY c._src) AS _n"
            f"  FROM ({passing}) c"
            f") c WHERE NOT ({has_key}) OR ("
            f"  c._n = 1 AND NOT EXISTS (SELECT 1 FROM base_raw b WHERE {match}))"
        )
    else:
        con.execute(f"CREATE TEMP TABLE _keep AS {passing}")

    cols = ", ".join(_q(c) for c in target_cols)
    con.execute(
        "CREATE TEMP TABLE _land AS "
        f"SELECT (SELECT COALESCE(MAX({_q(ROWID)}), 0) FROM base_raw)"
        f"       + ROW_NUMBER() OVER (ORDER BY _src) AS {_q(ROWID)}, {cols} "
        "FROM _keep"
    )
    landing = int(con.execute("SELECT COUNT(*) FROM _land").fetchone()[0])
    left = skipped.get("left_out", 0)
    already = skipped.get("already", 0)
    return {
        "routed": routed,
        "held": held,
        "left_out": left,
        "already_added": already,
        "duplicates": routed - held - left - already - landing,
        "landing": landing,
        "columns_filled": [c for c in target_cols if c in mapping],
        "columns_empty": [c for c in target_cols if c not in mapping],
    }


def kept_sources(con: duckdb.DuckDBPyConnection) -> list[int]:
    """The staging rows that `_land` was built from. Recorded on the run when
    it lands, so a later landing of the same run skips them."""
    return [int(r[0]) for r in con.execute("SELECT _src FROM _keep ORDER BY _src").fetchall()]


_COLUMN_REF = re.compile(r's\."((?:[^"]|"")+)"')


def _rule_columns(predicate: str) -> list[str]:
    """The staging columns a rule reads, from its `s."Column"` references."""
    seen: list[str] = []
    for m in _COLUMN_REF.finditer(predicate or ""):
        name = m.group(1).replace('""', '"')
        if name not in seen:
            seen.append(name)
    return seen


def run_detail(
    con: duckdb.DuckDBPyConnection, target: dict, rules: list[dict],
    *, limit: int = 200,
) -> dict:
    """What the user needs to decide about a run, after `plan_landing`.

    Rows are shown in the TARGET's columns - the shape they will land in.
    Each held row lists the rules it broke and which of its cells those rules
    read, so the UI can point at the value instead of at the row.
    """
    target_cols = table_columns(con, "base_raw")
    mapping = _resolve_mapping(con, target.get("mapping"))
    # target column -> staging column, where the target column is a plain copy
    # of one incoming column. Only those cells can be edited from the run page:
    # an edit is written to the incoming file, and a computed column has no
    # single cell there to write to.
    plain = re.compile(r'^s\."((?:[^"]|"")+)"$')
    source_of: dict[str, str] = {}
    for col, expr in mapping.items():
        m = plain.match(expr.strip())
        if m:
            source_of[col] = m.group(1).replace('""', '"')
    target_of = {src.lower(): col for col, src in source_of.items()}

    def rows(sql: str, params: Optional[list] = None) -> list[dict]:
        cur = con.execute(sql, params or [])
        names = [d[0] for d in cur.description]
        return [dict(zip(names, r)) for r in cur.fetchall()]

    def shaped(r: dict) -> dict:
        return {"rowid": int(r["_src"]), "values": {c: r.get(c) for c in target_cols}}

    by_id = {str(r.get("id") or r.get("name")): r for r in rules}
    fails: dict[int, list[str]] = {}
    for rid, rule_id in con.execute(
        f"SELECT {_q(ROWID)}, rule_id FROM _rule_fail ORDER BY 1"
    ).fetchall():
        fails.setdefault(int(rid), []).append(rule_id)

    def failed(src: int) -> list[dict]:
        out = []
        for rule_id in fails.get(src, []):
            rule = by_id.get(rule_id, {})
            cols = [
                target_of[c.lower()] for c in _rule_columns(rule.get("predicate_sql", ""))
                if c.lower() in target_of
            ]
            out.append({
                "rule_id": rule_id,
                "name": rule.get("name") or rule_id,
                "text": rule.get("text") or rule.get("name") or "",
                "severity": "warn" if rule.get("severity") == "warn" else "block",
                "columns": cols,
            })
        return out

    held = [
        {**shaped(r), "failed": failed(int(r["_src"]))}
        for r in rows(
            f"SELECT * FROM _cand WHERE _src IN (SELECT {_q(ROWID)} FROM _blocked) "
            f"AND _src NOT IN (SELECT src FROM _skip) ORDER BY _src LIMIT {int(limit)}"
        )
    ]
    left_out = [
        {**shaped(r), "failed": failed(int(r["_src"]))}
        for r in rows(
            "SELECT * FROM _cand WHERE _src IN (SELECT src FROM _skip WHERE why = 'left_out') "
            f"ORDER BY _src LIMIT {int(limit)}"
        )
    ]
    to_add = [
        {**shaped(r), "failed": failed(int(r["_src"]))}
        for r in rows(f"SELECT * FROM _keep ORDER BY _src LIMIT {int(limit)}")
    ]
    duplicates = [
        shaped(r) for r in rows(
            f"SELECT * FROM _cand WHERE _src NOT IN (SELECT {_q(ROWID)} FROM _blocked) "
            "AND _src NOT IN (SELECT src FROM _skip) "
            f"AND _src NOT IN (SELECT _src FROM _keep) ORDER BY _src LIMIT {int(limit)}"
        )
    ]
    return {
        "columns": target_cols,
        "editable": source_of,
        "to_add": to_add,
        "held": held,
        "left_out": left_out,
        "duplicates": duplicates,
        "dedupe_key": [c for c in (target.get("dedupe_key") or []) if c],
    }


def fix_value_sql(staging_column: str, rowid: int, value: Optional[str]) -> str:
    """The change to the incoming file that a fixed cell is stored as.

    Written against `base_raw`, the name a staging sheet's own changes are
    replayed onto. A blank becomes NULL: that is what a blank cell is here.
    """
    v = "NULL" if value is None or str(value).strip() == "" else _lit(str(value))
    return f"UPDATE base_raw SET {_q(staging_column)} = {v} WHERE {_q(ROWID)} = {int(rowid)}"


def landing_rows(con: duckdb.DuckDBPyConnection) -> tuple[list[str], list[tuple]]:
    """The planned rows, `__rowid` first, in landing order."""
    cur = con.execute(f"SELECT * FROM _land ORDER BY {_q(ROWID)}")
    return [d[0] for d in cur.description], cur.fetchall()


# ── Writing the landing file ─────────────────────────────────────────────────

def write_landing_parquet(columns: list[str], rows: list[tuple], dest_path: str) -> int:
    """Rows -> Parquet with a BIGINT `__rowid` and every other column VARCHAR.

    Written by a SEPARATE connection: the run connection is locked out of the
    filesystem, which is the point of it. Goes through a temporary CSV for the
    same reason `ingest_rows_to_base` does — it is the bulk path, and NULL has
    to survive the trip as NULL (an unquoted empty field), not become ''.
    """
    if ROWID not in columns:
        raise PipelineError(f"landing rows are missing {ROWID}")
    os.makedirs(os.path.dirname(os.path.abspath(dest_path)), exist_ok=True)
    tmp = os.path.join(
        os.path.dirname(os.path.abspath(dest_path)), f"_land_{uuid.uuid4().hex}.csv"
    )
    con = duckdb.connect()
    try:
        with open(tmp, "w", encoding="utf-8", newline="") as fh:
            # Written by hand rather than with csv.writer: what matters here is
            # that NULL leaves as an UNQUOTED empty field and '' as a quoted
            # one, which is how read_csv tells them apart — and csv.writer only
            # learned to do that in Python 3.12.
            rid = columns.index(ROWID)
            fh.write(",".join(_csv_field(c) for c in columns) + "\n")
            for r in rows:
                fh.write(",".join(
                    str(int(v)) if i == rid else _csv_field(v)
                    for i, v in enumerate(r)
                ) + "\n")
        types = ", ".join(
            f"{_lit(c)}: {'BIGINT' if c == ROWID else 'VARCHAR'}" for c in columns
        )
        con.execute(
            f"COPY (SELECT * FROM read_csv({_lit(tmp)}, header = true, "
            f"columns = {{{types}}}, quote = '\"', escape = '\"', "
            f"allow_quoted_nulls = false)) "
            f"TO {_lit(dest_path)} (FORMAT PARQUET, COMPRESSION zstd)"
        )
    finally:
        con.close()
        if os.path.exists(tmp):
            os.remove(tmp)
    return len(rows)


def _csv_field(v: Any) -> str:
    if v is None:
        return ""
    return '"' + str(v).replace('"', '""') + '"'


def landing_file_key(run_id: str | uuid.UUID, sheet_id: str | uuid.UUID) -> str:
    """Namespaced away from sheet base files and attachments. The suffix makes
    a re-landing after an undo a NEW object, not a rewrite of one a cached
    connection may still have open."""
    return f"landing/{run_id}/{sheet_id}-{uuid.uuid4().hex[:8]}.parquet"


def landing_delta(url: str, rows: int, source_name: str) -> dict:
    """The one delta a landing appends to its target."""
    return {
        "op": "insert_file",
        "payload": {"url": url, "rows": rows},
        "summary": f"Added {rows:,} row(s) from {source_name}",
    }


# ── Workflow definition ──────────────────────────────────────────────────────

def clean_rules(rules: Any) -> list[dict]:
    out = []
    for i, r in enumerate(rules or []):
        if not isinstance(r, dict):
            continue
        predicate = str(r.get("predicate_sql") or "").strip()
        if not predicate:
            continue
        out.append({
            "id": str(r.get("id") or uuid.uuid4().hex[:8]),
            "name": str(r.get("name") or f"Rule {i + 1}").strip(),
            "text": str(r.get("text") or "").strip(),
            "predicate_sql": predicate,
            "severity": "warn" if r.get("severity") == "warn" else "block",
        })
    return out


def clean_targets(targets: Any) -> list[dict]:
    out = []
    for t in targets or []:
        if not isinstance(t, dict) or not t.get("sheet_id"):
            continue
        mapping = t.get("mapping") or {}
        out.append({
            "sheet_id": str(t["sheet_id"]),
            "mapping": {str(k): str(v) for k, v in mapping.items()} if isinstance(mapping, dict) else {},
            "route_where": str(t.get("route_where") or "").strip(),
            "dedupe_key": [str(c) for c in (t.get("dedupe_key") or []) if c],
        })
    return out
