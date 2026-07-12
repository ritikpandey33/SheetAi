"""
Server-side data tools for the Sheet AI assistant: read_range and aggregate.

These are resolved in ai.py against the sheet's persisted sheet_data (the
frontend flushes pending autosaves before each chat message, so the DB copy
is current). This closes the read half of the feedback loop WITHOUT a
frontend round-trip: the model plans → tool runs here → model answers from
real data. The 5 sample rows in the prompt remain a type hint only.

sheet_data comes in two shapes (same duality buildCleanData handles on the
frontend): the PDF parser writes {"sheets": {<id>: {...}}, "sheetOrder": [...]}
and templates write {"sheets": [ {...} ]}. Both are normalized here.
"""
import re
from typing import Any, Optional

# Hard caps so a tool result can never blow up the prompt
MAX_CELLS = 600
MAX_CHARS = 8000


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


# ── A1-notation parsing ──────────────────────────────────────────────────────

def _col_to_index(col: str) -> int:
    result = 0
    for ch in col.upper():
        result = result * 26 + (ord(ch) - 64)
    return result - 1


def _parse_cell(ref: str) -> tuple[int, int]:
    m = re.match(r"^([A-Za-z]+)(\d+)$", ref.strip())
    if not m:
        raise ValueError(f"Invalid cell reference: {ref!r}")
    return int(m.group(2)) - 1, _col_to_index(m.group(1))


def _find_column(cell_data: dict, max_col: int, column: str, header_row: int) -> int:
    """Header-name → column index (case-insensitive); also accepts a letter."""
    target = column.strip().lower()
    for c in range(0, max_col + 1):
        if _cell_value(cell_data, header_row, c).lower() == target:
            return c
    if re.match(r"^[A-Za-z]{1,3}$", column.strip()):
        return _col_to_index(column.strip())
    return -1


# ── Tools ────────────────────────────────────────────────────────────────────

def read_range(sheet_data: Any, params: dict, sheet_name: Optional[str] = None) -> str:
    """Read cell values for an A1-style range (e.g. "A1:C50") or a whole
    column by header name ({"column": "Amount"}). Returns compact text,
    hard-capped so huge ranges can't flood the prompt."""
    cell_data, resolved = get_active_sheet_cells(sheet_data, sheet_name)
    if not cell_data:
        return "The sheet is empty — no data to read."
    max_row, max_col = get_extent(cell_data)

    range_str = str(params.get("range", "") or "").strip()
    column = str(params.get("column", "") or "").strip()

    if range_str:
        parts = range_str.split(":")
        try:
            r1, c1 = _parse_cell(parts[0])
            r2, c2 = _parse_cell(parts[1]) if len(parts) > 1 else (r1, c1)
        except ValueError as e:
            return f"read_range error: {e}"
        r1, r2 = min(r1, r2), min(max(r1, r2), max_row)
        c1, c2 = min(c1, c2), min(max(c1, c2), max_col)
    elif column:
        header_row = detect_header_row(cell_data)
        col_idx = _find_column(cell_data, max_col, column, header_row)
        if col_idx == -1:
            return f"read_range error: no column named {column!r} (checked the header row)."
        r1, r2, c1, c2 = header_row, max_row, col_idx, col_idx
    else:
        return "read_range error: provide either 'range' (e.g. \"A1:C50\") or 'column' (a header name)."

    if r2 < r1 or c2 < c1:
        return "read_range: the requested range is outside the sheet's data."

    lines: list[str] = []
    cells_used = 0
    truncated = False
    for r in range(r1, r2 + 1):
        if cells_used >= MAX_CELLS or sum(len(x) for x in lines) > MAX_CHARS:
            truncated = True
            break
        row_vals = []
        for c in range(c1, c2 + 1):
            row_vals.append(_cell_value(cell_data, r, c))
            cells_used += 1
        lines.append(f"Row {r + 1}: " + " | ".join(row_vals))

    header = f"Data from sheet '{resolved}' (rows {r1 + 1}-{r2 + 1}):"
    if truncated:
        header += f" [TRUNCATED at {MAX_CELLS} cells — use 'aggregate' for totals/stats over full columns]"
    return header + "\n" + "\n".join(lines)


def aggregate(sheet_data: Any, params: dict, sheet_name: Optional[str] = None) -> str:
    """Exact aggregate over a FULL column, computed here in Python — the
    model never needs the raw numbers, so this works identically for 50 or
    50,000 rows. Operations: sum, avg, min, max, count, count_empty."""
    cell_data, resolved = get_active_sheet_cells(sheet_data, sheet_name)
    if not cell_data:
        return "The sheet is empty — nothing to aggregate."
    max_row, max_col = get_extent(cell_data)

    column = str(params.get("column", "") or "").strip()
    operation = str(params.get("operation", "sum") or "sum").strip().lower()
    if not column:
        return "aggregate error: 'column' (a header name) is required."
    header_row = detect_header_row(cell_data)
    col_idx = _find_column(cell_data, max_col, column, header_row)
    if col_idx == -1:
        headers = [_cell_value(cell_data, header_row, c) for c in range(0, max_col + 1)]
        return f"aggregate error: no column named {column!r}. Available: {', '.join(h for h in headers if h)}"

    numbers: list[float] = []
    non_numeric = 0
    empty = 0
    total_rows = 0
    for r in range(header_row + 1, max_row + 1):
        raw = _cell_value(cell_data, r, col_idx)
        total_rows += 1
        if raw == "":
            empty += 1
            continue
        try:
            numbers.append(float(raw.replace(",", "").replace("$", "").replace("%", "")))
        except ValueError:
            non_numeric += 1

    if operation == "count":
        result = f"count of non-empty values = {total_rows - empty}"
    elif operation == "count_empty":
        result = f"count of empty cells = {empty}"
    elif not numbers:
        return (
            f"aggregate: column '{column}' has no numeric values "
            f"({total_rows - empty} non-empty cells, all non-numeric)."
        )
    elif operation == "sum":
        result = f"sum = {sum(numbers):g}"
    elif operation in ("avg", "average", "mean"):
        result = f"average = {sum(numbers) / len(numbers):g}"
    elif operation == "min":
        result = f"min = {min(numbers):g}"
    elif operation == "max":
        result = f"max = {max(numbers):g}"
    else:
        return f"aggregate error: unknown operation {operation!r}. Use sum, avg, min, max, count, or count_empty."

    return (
        f"Sheet '{resolved}', column '{column}' ({total_rows} data rows, "
        f"{len(numbers)} numeric, {non_numeric} non-numeric, {empty} empty): {result}"
    )
