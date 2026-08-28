"""
Sheet-document access + the single deterministic full-data scan.

The read PATH is now generated SQL (see `projection.py`); this module holds the
document reader and ONE scan whose result feeds all three consumers D7
identified for column profiles:

  1. **Prompt text** — most read questions answer straight from it, zero tool
     rounds (~700 tokens vs a 3-4 s round trip).
  2. **The DuckDB type schema** — `TRY_CAST` targets are chosen from the
     measured numeric ratio. Without this, `SUM(qty)` hard-errors because 3
     dirty cells out of 5,888 poison the column (architecture.md §4).
  3. **The column names**, printed already double-quoted so the model can paste
     them verbatim. There is ONE name per column, used for reads and writes
     alike: the real header. The sanitized alias (`Pos.No.` -> `pos_no`) was
     removed on 2026-08-26 — it gave every column two names, and the model
     mixed them up, spending queries on `column "Pos.No." not found`.
     Uniqueness comes from ingest (DuckDB splits `Locationdescription` /
     `LocationDescription` into `..._1`), not from sanitizing here.

REMOVED 2026-07-19: `read_range`, `aggregate`, `count_rows_where`,
`list_empty_columns`, `inspect_column`. They were a fixed vocabulary over an
unbounded question space (decisions.md D1); `inspect_column` and `aggregate`
also recomputed, verbatim, statistics the profile had already put in the
prompt. `run_sql` replaces all five.

sheet_data comes in two shapes (the same duality buildCleanData handles on the
frontend): the PDF parser writes {"sheets": {<id>: {...}}, "sheetOrder": [...]}
and templates write {"sheets": [ {...} ]}. Both are normalized here.
"""
import re
from typing import Any, Optional

# A column is typed numeric in the DuckDB projection when at least this share
# of its non-empty values parse as numbers. The maritime file's Qty column is
# 5,962/5,965 numeric — 3 dirty cells must not force the whole column to text.
NUMERIC_RATIO = 0.90

# Distinct-value tracking cap. Beyond this a column is reported as "200+" and
# top-N only; the profile must never grow with row count.
MAX_DISTINCT = 200

# Characters stripped before a value is treated as a number. This list is the
# SINGLE SOURCE OF TRUTH — projection.py generates the matching SQL replace()
# chain from it, so "is this numeric?" and "can TRY_CAST do it?" can never
# disagree. A mismatch would type a column DOUBLE and then NULL every value.
NUMERIC_STRIP = (",", "$", "%")

# Leading-zero values are IDs, not numbers ("007" must not become 7). A column
# containing any of these stays text no matter how well it parses — the scar
# that says coerce conservatively.
_LEADING_ZERO = re.compile(r"^0\d")


# ── sheet_data normalization ─────────────────────────────────────────────────

def _list_sheets(sheet_data: Any) -> list[dict]:
    """Return the sheets as a list of dicts regardless of stored shape."""
    if not isinstance(sheet_data, dict):
        return []
    raw = sheet_data.get("sheets")
    if isinstance(raw, list):
        return [s for s in raw if isinstance(s, dict)]
    if isinstance(raw, dict):
        order = sheet_data.get("sheetOrder")
        if isinstance(order, list):
            ordered = [raw[k] for k in order if isinstance(raw.get(k), dict)]
            if ordered:
                return ordered
        return [s for s in raw.values() if isinstance(s, dict)]
    return []


def _cell_value(cell_data: dict, row: int, col: int) -> str:
    row_data = cell_data.get(str(row)) or cell_data.get(row)
    if not isinstance(row_data, dict):
        return ""
    cell = row_data.get(str(col)) or row_data.get(col)
    if not isinstance(cell, dict):
        return ""
    val = cell.get("v")
    if val is None:
        val = cell.get("f")
    if val is None:
        return ""
    # A whole number arrives as a JSON number, parses to a Python float, and
    # `str()` then writes it back as "0.0". Excel stores integers as doubles, so
    # a browser-parsed sheet imports every whole number with a spurious decimal
    # — found in a real file where "Pos.No." was stored as 0.0 / 4.0 / -24.0.
    # Values are stored EXACTLY as they arrived (ingest.py), which makes this
    # the one place to get it right.
    if isinstance(val, float) and val == int(val) and abs(val) < 2 ** 53:
        return str(int(val))
    return str(val).strip()


def get_extent(cell_data: dict) -> tuple[int, int]:
    """(max_row, max_col) of populated cells; (-1, -1) when empty."""
    max_row, max_col = -1, -1
    for row_key, row in cell_data.items():
        if not isinstance(row, dict):
            continue
        try:
            r = int(row_key)
        except (TypeError, ValueError):
            continue
        row_has_data = False
        for col_key, cell in row.items():
            if not isinstance(cell, dict):
                continue
            v = cell.get("v")
            if v is None:
                v = cell.get("f")
            if v is not None and str(v).strip() != "":
                row_has_data = True
                try:
                    c = int(col_key)
                except (TypeError, ValueError):
                    continue
                if c > max_col:
                    max_col = c
        if row_has_data and r > max_row:
            max_row = r
    return max_row, max_col


# ── Numbers & identifiers ────────────────────────────────────────────────────

def parse_number(raw: str) -> Optional[float]:
    """Parse a cell string as a number using exactly the normalization the SQL
    projection applies. Returns None when it is not numeric."""
    cleaned = raw
    for ch in NUMERIC_STRIP:
        cleaned = cleaned.replace(ch, "")
    try:
        return float(cleaned)
    except ValueError:
        return None


def detect_header_row(cell_data: dict) -> int:
    """Locate the header row: the EARLIEST of the first 5 rows that is
    "dense enough" — count >= max(2, 50% of the densest early row). A 1-cell
    row (lone revision tag etc.) can only be the header if the whole table
    is single-column. Mirrors frontend univerAdapter.ts::detectHeaderRow —
    keep in sync.

    NARROW-TABLE GUARD (added 2026-08-26): when the widest early row has only
    one or two populated cells, the `max(2, ...)` floor makes the threshold
    EQUAL the max, so any row that is not completely full gets skipped — and a
    2-column sheet whose header has one blank (`["Vendor", ""]`) loses its
    first data row, silently, to being mistaken for the header. There is no
    real density signal to read at that width, so row 0 wins unless it is
    empty. Wide tables (the revision-tag case this function exists for) are
    unaffected: `1.24` above 12 real headers still resolves to row 1.
    """
    counts = []
    for r in range(5):
        row = cell_data.get(str(r)) or cell_data.get(r)
        n = 0
        if isinstance(row, dict):
            for cell in row.values():
                if not isinstance(cell, dict):
                    continue
                v = cell.get("v")
                if v is None:
                    v = cell.get("f")
                if v is not None and str(v).strip() != "":
                    n += 1
        counts.append(n)
    max_count = max(counts)
    if max_count <= 0:
        return 0
    if max_count == 1:
        return next((i for i, c in enumerate(counts) if c == 1), 0)
    if max_count == 2:
        # Too narrow to distinguish a sparse header from a data row.
        return next((i for i, c in enumerate(counts) if c > 0), 0)
    threshold = max(2, -(-max_count // 2))  # ceil(max/2)
    return next((i for i, c in enumerate(counts) if c >= threshold), 0)


# ── Prompt rendering ─────────────────────────────────────────────────────────

def render_profiles(columns: list[dict], meta: dict) -> str:
    """Render the scan as the prompt's schema + statistics block.

    This IS the text-to-SQL schema: name, type, cardinality and real sample
    values are exactly what a SQL-generating model needs, and the same lines
    answer most questions outright.
    """
    if not columns:
        return ""

    lines = [
        f"Table: sheet   ({meta.get('data_rows', 0)} data rows, "
        f"{len(columns)} columns)"
    ]
    for col in columns:
        # ASCII only: this block is logged as well as prompted, and a Windows
        # cp1252 console raises UnicodeEncodeError on arrows/symbols.
        # The name is printed READY TO PASTE, double-quoted. Headers carry dots,
        # spaces and brackets (`Pos.No.`, `Qty (kg)`), so an unquoted name is a
        # syntax error — and the same quoted name works against `sheet` and
        # `base_raw` alike, which is the point of there being only one.
        head = f'- sheet."{col["sql_name"]}"  {col["sql_type"]}'
        if col["total"] == 0:
            lines.append(f"{head}  — EMPTY (0 values, {col['empty']} empty cells)")
            continue

        distinct = "200+" if col["distinct_capped"] else str(col["distinct"])
        # 60-char cap keeps real-world names (long company names) intact — a
        # 24-char cut left the model unable to name values it was told it knew.
        label = "All values" if col["all_values_shown"] else "Top"
        top_s = ", ".join(f"{k[:60]!r}x{v}" for k, v in col["top"])
        line = (
            f"{head}\n"
            f"    {col['total']} values ({col['numeric']} numeric, "
            f"{col['text']} text, {col['empty']} empty), {distinct} distinct. "
            f"{label}: {top_s}"
        )
        if "sum" in col:
            line += (
                f"\n    min {col['min']:g}, max {col['max']:g}, sum {col['sum']:g}"
            )
        if col["dirty"] and col["sql_type"] == "DOUBLE":
            named = ", ".join(f"{k[:40]!r}x{v}" for k, v in col["dirty"])
            line += (
                f"\n    ! {col['text']} value(s) will not cast to a number and "
                f"become NULL in SQL: {named}"
            )
        if col["leading_zero"]:
            line += (
                "\n    ! kept as VARCHAR - values have leading zeros "
                "(identifiers, not quantities)"
            )
        lines.append(line)

    return "\n".join(lines)



def render_attachments(attached: list[dict]) -> str:
    """Tell the model which OTHER tables it can query and join against.

    Columns only, no statistics. An attachment is reference data the user is
    matching against, not the thing being analysed, so profiling it would spend
    prompt budget (and a full scan per column) on data that mostly needs to be
    joined, not described. If the model wants to know what is in one, it can
    ask with read_sql — which is one round trip, paid only when it matters.
    """
    if not attached:
        return ""

    lines = [
        "",
        "ATTACHED TABLES - extra files the user added to this sheet. They live "
        "in the same database, so you can JOIN them to `sheet` directly. They "
        "are READ-ONLY: never write to one.",
    ]
    for a in attached:
        cols = ", ".join(f'"{c}"' for c in a.get("columns", []))
        lines.append(
            f'- {a["table_name"]}  ({a.get("row_count", 0)} rows, '
            f'from {a.get("filename", "?")})\n    columns: {cols}'
        )
    return "\n".join(lines) + "\n"
