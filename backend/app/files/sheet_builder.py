"""
sheet_builder.py — Converts parsed markdown tables into Univer workbook snapshots.

Two modes:
1. detect_tables() — scans markdown, returns preview metadata (name, row_count, headers, preview_rows)
2. create_multi_sheet_snapshot() — builds a Univer workbook with separate sheet tabs for selected tables
"""
import uuid
import re
from typing import Dict, Any, List, Optional


# ── Table Detection ──────────────────────────────────────────────────────

def detect_tables(markdown_text: str) -> List[Dict[str, Any]]:
    """
    Scan markdown text and detect all tables.
    Returns a list of table metadata for preview:
      [{
        "index": 0,
        "name": "Inventory Stock Report",
        "headers": ["SKU", "Product Name", "Category", ...],
        "row_count": 30,
        "preview_rows": [["SKU-1001", "4K Smart TV", "Television", ...], ...]  # first 3 rows
      }, ...]
    """
    raw_tables = _parse_markdown_tables_with_context(markdown_text)

    results = []
    for i, table_info in enumerate(raw_tables):
        rows = table_info["rows"]
        if not rows:
            continue

        headers = rows[0] if rows else []
        data_rows = rows[1:] if len(rows) > 1 else []
        preview_rows = data_rows[:3]  # First 3 data rows for preview

        name = table_info.get("name") or f"Table {i + 1}"

        results.append({
            "index": i,
            "name": name,
            "headers": headers,
            "row_count": len(data_rows),  # Excludes header
            "col_count": len(headers),
            "preview_rows": preview_rows,
        })

    # Cap at 20 tables
    if len(results) > 20:
        results = results[:20]

    return results


def _parse_markdown_tables_with_context(markdown_text: str) -> List[Dict[str, Any]]:
    """
    Parse markdown and extract tables with their preceding headings for naming.
    Returns: [{"name": "heading or None", "rows": [[cells], [cells], ...]}, ...]
    """
    tables = []
    current_table_rows: List[List[str]] = []
    last_heading: Optional[str] = None
    in_table = False

    for line in markdown_text.split('\n'):
        stripped = line.strip()

        # Detect headings (## Heading or # Heading)
        heading_match = re.match(r'^#{1,3}\s+(.+)$', stripped)
        if heading_match and not in_table:
            last_heading = heading_match.group(1).strip()
            continue

        # Detect table rows
        if stripped.startswith('|') and stripped.endswith('|'):
            in_table = True
            # Skip separator lines like |---|---|
            if re.match(r'^\|[\s\-\|:]+\|$', stripped):
                continue
            cells = [cell.strip() for cell in stripped.split('|')[1:-1]]
            current_table_rows.append(cells)
        else:
            if in_table and current_table_rows:
                # End of a table — save it
                tables.append({
                    "name": last_heading,
                    "rows": current_table_rows,
                })
                current_table_rows = []
                last_heading = None
            in_table = False

            # Also check if this non-table line is a heading for the next table
            if heading_match:
                last_heading = heading_match.group(1).strip()

    # Handle last table
    if current_table_rows:
        tables.append({
            "name": last_heading,
            "rows": current_table_rows,
        })

    # Fallback: if no tables found, create one from all text lines
    if not tables and markdown_text.strip():
        fallback_rows = [[line] for line in markdown_text.split('\n') if line.strip()]
        if fallback_rows:
            tables.append({"name": "Data", "rows": fallback_rows})

    return tables


def extract_tables(markdown_text: str) -> List[Dict[str, Any]]:
    """
    Extract all tables from markdown with FULL rows (not the 3-row previews
    that detect_tables() returns). Used by the analytics extract endpoint so
    PDF/image tables can be loaded into DuckDB.

    Returns: [{"name": "heading or None", "rows": [[cells], ...]}, ...]
    """
    return [t for t in _parse_markdown_tables_with_context(markdown_text) if t.get("rows")]


# ── Snapshot Builders ────────────────────────────────────────────────────

def _coerce_cell_value(value: str):
    """Store numeric-looking cells as real numbers so sorting, formulas and
    aggregates behave numerically (string "93" sorts lexicographically —
    93, 88, 7... — which is how this bug was found).

    Deliberately conservative: leading-zero values ("007", zip codes),
    thousands separators, currency symbols, and anything else stays a string
    untouched — misreading an ID as a number is worse than a text sort.
    """
    s = value.strip()
    if not re.match(r"^-?(?:0|[1-9]\d*)(?:\.\d+)?$", s):
        return value
    try:
        num = float(s)
    except ValueError:
        return value
    if num.is_integer() and "." not in s and abs(num) < 2**53:
        return int(num)
    return num

def create_multi_sheet_snapshot(
    markdown_text: str,
    selected_indices: Optional[List[int]] = None,
) -> Dict[str, Any]:
    """
    Build a Univer workbook snapshot with separate sheet tabs for selected tables.
    If selected_indices is None, includes ALL tables.
    """
    raw_tables = _parse_markdown_tables_with_context(markdown_text)
    workbook_id = f"workbook-{uuid.uuid4().hex[:8]}"

    sheets = {}
    sheet_order = []

    for i, table_info in enumerate(raw_tables):
        # Skip if not selected
        if selected_indices is not None and i not in selected_indices:
            continue

        # Cap at 20
        if len(sheet_order) >= 20:
            break

        rows = table_info["rows"]
        if not rows:
            continue

        sheet_id = f"sheet-{uuid.uuid4().hex[:8]}"
        name = table_info.get("name") or f"Table {i + 1}"

        # Build cellData
        cell_data: Dict[str, Dict[str, Any]] = {}
        max_col = 0
        for r_idx, row in enumerate(rows):
            cell_data[str(r_idx)] = {}
            for c_idx, cell_value in enumerate(row):
                if cell_value:
                    # Header row stays text; data cells get numeric coercion.
                    # Explicit type tag required: Univer's sort stringifies
                    # untagged cells (1=string, 2=number).
                    v = cell_value if r_idx == 0 else _coerce_cell_value(cell_value)
                    t = 2 if isinstance(v, (int, float)) and not isinstance(v, bool) else 1
                    cell_data[str(r_idx)][str(c_idx)] = {"v": v, "t": t}
                max_col = max(max_col, c_idx)

        sheets[sheet_id] = {
            "id": sheet_id,
            "name": name,
            "cellData": cell_data,
            "rowCount": max(1000, len(rows) + 50),
            "columnCount": max(20, max_col + 5),
        }
        sheet_order.append(sheet_id)

    # Fallback — if nothing was selected/found, create empty sheet
    if not sheet_order:
        sheet_id = f"sheet-{uuid.uuid4().hex[:8]}"
        sheets[sheet_id] = {
            "id": sheet_id,
            "name": "Sheet 1",
            "cellData": {},
            "rowCount": 1000,
            "columnCount": 20,
        }
        sheet_order.append(sheet_id)

    return {
        "id": workbook_id,
        "name": "Parsed Document",
        "sheetOrder": sheet_order,
        "sheets": sheets,
    }


# ── Legacy function (kept for backward compat) ──────────────────────────

def build_sheet_from_markdown(markdown_text: str) -> Dict[str, Any]:
    """Legacy: creates a workbook with ALL tables as separate sheets."""
    return create_multi_sheet_snapshot(markdown_text, selected_indices=None)
