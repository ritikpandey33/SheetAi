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
  3. **The SQL name map** — sanitized, collision-free identifiers, so the model
     can write SQL against headers like `Sub.Component.Name` and the duplicate
     pair `Locationdescription` / `LocationDescription`.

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


def get_active_sheet_cells(
    sheet_data: Any, sheet_name: Optional[str] = None
) -> tuple[dict, str]:
    """Return (cellData, resolved_sheet_name) for the named sheet.

    Falls back to the first sheet when the name is missing/unknown, so a
    stale name from the client degrades gracefully instead of erroring.
    """
    sheets = _list_sheets(sheet_data)
    if not sheets:
        return {}, ""
    chosen = sheets[0]
    if sheet_name:
        for s in sheets:
            if str(s.get("name", "")).strip().lower() == sheet_name.strip().lower():
                chosen = s
                break
    cell_data = chosen.get("cellData")
    return (cell_data if isinstance(cell_data, dict) else {}), str(chosen.get("name", ""))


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
    return "" if val is None else str(val).strip()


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


def detect_header_row(cell_data: dict) -> int:
    """Locate the header row: the EARLIEST of the first 5 rows that is
    "dense enough" — count >= max(2, 50% of the densest early row). A 1-cell
    row (lone revision tag etc.) can only be the header if the whole table
    is single-column. Mirrors frontend univerAdapter.ts::detectHeaderRow —
    keep in sync."""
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
    threshold = max(2, -(-max_count // 2))  # ceil(max/2)
    return next((i for i, c in enumerate(counts) if c >= threshold), 0)


def col_letter(index: int) -> str:
    """0-based column index → spreadsheet letter (0 → A, 26 → AA)."""
    if index < 26:
        return chr(65 + index)
    return chr(64 + index // 26) + chr(65 + index % 26)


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


def sanitize_name(header: str, taken: set[str], index: int) -> str:
    """Header → a safe, unique SQL identifier.

    Deterministic: the same headers in the same order always produce the same
    names, so cached SQL stays valid across rebuilds. Collisions get a numeric
    suffix — the real file carries `Locationdescription` and
    `LocationDescription`, which sanitize identically and MUST stay distinct.
    """
    name = re.sub(r"[^0-9a-zA-Z]+", "_", header.strip().lower()).strip("_")
    if not name:
        name = f"col_{col_letter(index).lower()}"
    if name[0].isdigit():
        name = f"c_{name}"
    if name not in taken:
        return name
    n = 2
    while f"{name}_{n}" in taken:
        n += 1
    return f"{name}_{n}"


# ── The one scan ─────────────────────────────────────────────────────────────

def profile_columns(
    sheet_data: Any, sheet_name: Optional[str] = None, top_n: int = 5
) -> tuple[list[dict], dict]:
    """Full-data scan → structured per-column profile + table metadata.

    ONE pass over the sheet serves the prompt, the DuckDB schema and the name
    map. Cost is measured at ~155-163 ms on 96,868 cells, and it grows with
    COLUMN count, not row count.

    Returns (columns, meta) where each column dict carries:
        index, header, sql_name, sql_type, numeric, text, empty,
        distinct (int) / distinct_capped (bool), top (ranked pairs),
        dirty (named minority values), min/max/sum for numeric columns.
    """
    cell_data, resolved = get_active_sheet_cells(sheet_data, sheet_name)
    meta = {"sheet_name": resolved, "header_row": 0, "data_rows": 0}
    if not cell_data:
        return [], meta

    max_row, max_col = get_extent(cell_data)
    header_row = detect_header_row(cell_data)
    meta["header_row"] = header_row
    if max_row <= header_row:
        return [], meta
    meta["data_rows"] = max_row - header_row

    columns: list[dict] = []
    taken: set[str] = set()

    for c in range(0, max_col + 1):
        header = _cell_value(cell_data, header_row, c)
        if not header:
            continue

        numeric = text = empty = 0
        nums: list[float] = []
        counts: dict[str, int] = {}
        non_numeric: dict[str, int] = {}
        has_leading_zero = False

        for r in range(header_row + 1, max_row + 1):
            raw = _cell_value(cell_data, r, c)
            if raw == "":
                empty += 1
                continue
            if len(counts) < MAX_DISTINCT:
                counts[raw] = counts.get(raw, 0) + 1
            value = parse_number(raw)
            if value is None:
                text += 1
                # Defect #4: NAME the minority values, don't just count them.
                # "3 non-numeric: '1 1'x3" tells the user WHICH cells are dirty.
                if len(non_numeric) < 5:
                    non_numeric[raw] = non_numeric.get(raw, 0) + 1
            else:
                numeric += 1
                nums.append(value)
                if _LEADING_ZERO.match(raw):
                    has_leading_zero = True

        total = numeric + text
        sql_name = sanitize_name(header, taken, c)
        taken.add(sql_name)

        # Typing decision (architecture.md §4). Leading zeros veto DOUBLE even
        # at a 100% parse rate: "007" is an identifier, and casting it to 7
        # silently destroys the user's data.
        is_numeric = (
            total > 0
            and not has_leading_zero
            and (numeric / total) >= NUMERIC_RATIO
        )

        col: dict[str, Any] = {
            "index": c,
            "header": header,
            "sql_name": sql_name,
            "sql_type": "DOUBLE" if is_numeric else "VARCHAR",
            "numeric": numeric,
            "text": text,
            "empty": empty,
            "total": total,
            "distinct": len(counts),
            "distinct_capped": len(counts) >= MAX_DISTINCT,
            "top": sorted(counts.items(), key=lambda kv: -kv[1])[
                : (len(counts) if len(counts) <= 12 else top_n)
            ],
            "all_values_shown": len(counts) <= 12 and len(counts) < MAX_DISTINCT,
            "dirty": sorted(non_numeric.items(), key=lambda kv: -kv[1]),
            "leading_zero": has_leading_zero,
        }
        if nums:
            col["min"] = min(nums)
            col["max"] = max(nums)
            col["sum"] = sum(nums)
        columns.append(col)

    return columns, meta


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
        head = f"- {col['header']}  ->  sheet.{col['sql_name']} {col['sql_type']}"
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


def column_profiles(
    sheet_data: Any, sheet_name: Optional[str] = None, top_n: int = 5
) -> str:
    """Convenience wrapper: scan + render in one call."""
    columns, meta = profile_columns(sheet_data, sheet_name, top_n)
    return render_profiles(columns, meta)
