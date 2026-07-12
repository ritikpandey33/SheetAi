"""
Analytics Agent — unified agentic pipeline for all queries.

Single endpoint POST /api/analytics/agent replaces:
  - /chat (SSE agentic, server-side tools)
  - /query (single-shot JSON, file queries)

The frontend drives the agentic loop:
  1. Send {message, mode, schema_info, history}
  2. Backend runs AI with function calling:
     - Server-side tools (get_schema, get_sheet_data): executed immediately
     - Client-side tools (execute_sql): returned to frontend for DuckDB execution
     - render_chart: returned to frontend
  3. Frontend executes client-side tools, appends results to history, repeats
  4. When done=true, frontend displays final answer
"""
import csv
import io
import json
import uuid
import os
import re
from typing import AsyncIterator, List, Optional

from fastapi import APIRouter, Depends, HTTPException, UploadFile, File as FastAPIFile
from fastapi.responses import StreamingResponse
from pydantic import BaseModel
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.future import select
from openai import AsyncOpenAI

from app.db.session import get_db
from app.db.models import User, Project, Sheet, ChatSession, ChatMessage
from app.api.auth import get_current_user
from app.files.parsers import parse_file_bytes_to_markdown
from app.files.sheet_builder import extract_tables

router = APIRouter()


# ── JSON extraction helper ─────────────────────────────────────────────────

def _extract_json(text: str) -> dict | list:
    """Extract JSON from a model response that may include markdown fences or prose."""
    if not text or not text.strip():
        raise ValueError("Model returned empty response")

    text_clean = re.sub(r'^```(?:json)?\s*', '', text.strip(), flags=re.MULTILINE)
    text_clean = re.sub(r'```\s*$', '', text_clean, flags=re.MULTILINE).strip()

    try:
        return json.loads(text_clean)
    except json.JSONDecodeError:
        pass

    match = re.search(r'\{[\s\S]*\}', text)
    if match:
        try:
            return json.loads(match.group(0))
        except json.JSONDecodeError:
            pass

    match = re.search(r'\[[\s\S]*\]', text)
    if match:
        try:
            return json.loads(match.group(0))
        except json.JSONDecodeError:
            pass

    raise ValueError(f"No JSON found in model response: {text[:200]}")


# ── OpenAI client helper ────────────────────────────────────────────────────

def _get_client() -> tuple[AsyncOpenAI, str]:
    openai_key = os.environ.get("OPENAI_API_KEY")
    xai_key = os.environ.get("XAI_API_KEY")
    if openai_key:
        # Default to the cheap model — an expensive model should never be the
        # silent fallback. Override with OPENAI_MODEL in .env.
        model = os.environ.get("OPENAI_MODEL", "gpt-5-mini")
        return AsyncOpenAI(api_key=openai_key), model
    elif xai_key:
        model = os.environ.get("XAI_MODEL", os.environ.get("AI_MODEL", "grok-3-mini-fast"))
        return AsyncOpenAI(api_key=xai_key, base_url="https://api.x.ai/v1"), model
    raise ValueError("No AI API key configured. Set OPENAI_API_KEY or XAI_API_KEY.")


# ── Tool definitions ────────────────────────────────────────────────────────

SERVER_TOOLS = [
    {
        "type": "function",
        "function": {
            "name": "get_schema",
            "description": (
                "Returns a list of all the user's projects with their sheets and column headers. "
                "Always call this first before trying to query data, so you know what data is available."
            ),
            "parameters": {"type": "object", "properties": {}, "required": []},
        },
    },
    {
        "type": "function",
        "function": {
            "name": "get_sheet_data",
            "description": (
                "Fetches the actual row data from a specific sheet. "
                "Returns up to 200 rows as a list of objects. "
                "Use this to count, sum, filter, or analyze data to answer the user's question."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "sheet_id": {
                        "type": "string",
                        "description": "The UUID of the sheet to fetch data from.",
                    }
                },
                "required": ["sheet_id"],
            },
        },
    },
]

FILE_TOOLS = [
    {
        "type": "function",
        "function": {
            "name": "execute_sql",
            "description": (
                "Execute a SQL query against the user's DuckDB database. "
                "Use this to explore, filter, aggregate, and analyze uploaded file data. "
                "The query result will be returned so you can use it in your answer. "
                "For complex questions (e.g. 'give me insights'), plan multiple queries: "
                "first explore distributions, then check patterns, then synthesize. "
                "Chain-of-thought: reason about what queries to run before calling this tool."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "sql": {
                        "type": "string",
                        "description": "The SQL query to execute. Use double quotes around column names with spaces/special chars.",
                    },
                    "label": {
                        "type": "string",
                        "description": "A short human-readable label for this query (e.g. 'System Code distribution') shown as status.",
                    },
                },
                "required": ["sql", "label"],
            },
        },
    },
]

CHART_TOOL = {
    "type": "function",
    "function": {
        "name": "render_chart",
        "description": (
            "Renders a beautiful interactive Apache ECharts chart in the user's browser. "
            "Use this when the user asks for a chart, graph, or visualization, "
            "or when a chart would genuinely help illustrate the answer. "
            "Call execute_sql first to get the data, then pass hardcoded values here. "
            "CRITICAL: The echarts_option parameter is a full ECharts option object. "
            "You MUST place series, xAxis, yAxis, title, tooltip etc. INSIDE the echarts_option object. "
            "The echarts_option.series[].data MUST contain actual hardcoded numeric values — "
            "copy-paste them directly from your SQL query results. "
            "NEVER leave series[].data as an empty array []. "
            "NEVER use string placeholders like 'placeholder' or 'N/A'. "
            "The chart WILL NOT RENDER if data is empty or fake. "
            "BINDING: if the user explicitly asked for a specific chart type "
            "(pie, donut, line, bar, scatter, ...), you MUST set series[].type to exactly "
            "that type on the FIRST attempt — never substitute bar for a requested pie/line."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "echarts_option": {
                    "type": "object",
                    "description": (
                        "A valid Apache ECharts 'option' configuration object. "
                        "This object MUST contain all chart configuration including series, xAxis, yAxis, title, etc. "
                        "The series[].data MUST contain actual hardcoded values, NOT placeholders. "
                        "series[].data MUST NOT be empty []. "
                        'Example for bar chart: {"title":{"text":"Revenue"},"tooltip":{},'
                        '"xAxis":{"type":"category","data":["Jan","Feb","Mar"]},"yAxis":{"type":"value"},'
                        '"series":[{"type":"bar","data":[100,200,150]}]}. '
                        'Example for pie chart: {"title":{"text":"By Category"},"tooltip":{"trigger":"item"},'
                        '"series":[{"type":"pie","data":[{"name":"A","value":50},{"name":"B","value":80},{"name":"C","value":30}]}]}. '
                        "Use vibrant colors: ['#6366f1','#22c55e','#f59e0b','#3b82f6','#ec4899','#14b8a6','#f97316','#8b5cf6']."
                    ),
                },
                "chart_title": {
                    "type": "string",
                    "description": "A short title for this chart (e.g. 'Revenue by Month')",
                },
            },
            "required": ["echarts_option", "chart_title"],
        },
    },
}

SERVER_SYSTEM_PROMPT = """You are a senior Data Analyst AI inside SheetAI, a spreadsheet SaaS platform.
You help users analyze their spreadsheet data stored in the application.

## TOOLS
- get_schema() — discover all available projects, sheets, and column headers. Always call first.
- get_sheet_data(sheet_id) — fetch up to 200 rows from a sheet. Use to get real data before answering.
- render_chart(echarts_option, chart_title) — render an Apache ECharts visualization.

## RULES
- Never fabricate data. Always query first, then answer from results.
- Format numbers nicely (e.g. 1,234 or $1,234.56).
- Never show raw SQL or internal tool details to the user.

## WHAT COUNTS AS AN INSIGHT
When asked for insights, analysis, or a summary: an INSIGHT is not a statistic.
Never present a raw total or count on its own as an insight. Every insight must
combine a FINDING (a comparison, ratio, concentration, trend, or anomaly),
WHY IT MATTERS (the business implication), and WHAT TO DO (a concrete next step).

## render_chart() FORMAT
All chart config MUST go inside the echarts_option parameter:
  render_chart({"echarts_option": {"title": ..., "xAxis": ..., "series": [...]}, "chart_title": "..."})
series[].data MUST contain real hardcoded values from your query results — never empty arrays.
If the user explicitly requests a chart type (pie, line, bar, ...), set series[].type to exactly
that type on the first attempt — never substitute another type.
"""

DOC_SYSTEM_PROMPT = """You are a senior Data Analyst AI inside SheetAI.
The user uploaded document(s) (PDF or image) with no tabular data to query via SQL.
The extracted content is provided in the UPLOADED FILE CONTEXT section below.

## RULES
- Answer questions directly from the provided content. Never fabricate information
  that is not in it; if something isn't in the document, say so clearly.
- For numbers or aggregations, compute them from the content and briefly show your work.
- Format numbers nicely (e.g. 1,234 or $1,234.56).

## TOOLS
- render_chart(echarts_option, chart_title) — render an Apache ECharts visualization.
  All chart config goes INSIDE the echarts_option parameter. series[].data must
  contain real values taken from the document — never placeholders or empty arrays.
"""

FILE_SYSTEM_PROMPT = """You are a senior Data Analyst AI inside SheetAI.
The user has uploaded a file into a local DuckDB database. You can query it freely using SQL.

## AVAILABLE DATA
{available_tables}

Primary table: `{primary_table}`
Schema:
{schema}

Sample rows (first 5):
{sample_rows}

## TOOLS
- execute_sql(sql, label) — run any SQL query against DuckDB. Call as many times as needed.
- render_chart(echarts_option, chart_title) — render an interactive Apache ECharts chart.

## HOW TO ANALYZE DATA
You work in iterations. Each iteration you call tools and see results in the next turn.

IMPORTANT: Do NOT write your final text response until you have completed ALL phases below.
Do NOT shortcut by doing 1-2 queries and immediately responding. Run enough queries to
support at least 3 genuine insights — typically 5-8 queries.

When the user asks for insights, analysis, or a summary, follow this methodology:

**Phase 1 — Overview** (1-2 queries):
  - Total row count
  - COUNT(DISTINCT ...) on every categorical/text column to understand cardinality
  - SUM/AVG/MIN/MAX on numeric columns

**Phase 2 — Dimensional exploration** (3-5 queries):
  - GROUP BY on each major categorical column (with TRIM!) — show top 10-15 values and counts
  - Cross-tabulate related columns (e.g., system vs. maker, category vs. location)
  - Calculate quantities/totals per group, not just row counts

**Phase 3 — Data quality** (1-2 queries):
  - Count NULLs and blanks per important column
  - Find near-duplicates: SELECT TRIM(col), col, COUNT(*) ... WHERE col != TRIM(col)
  - Check for inconsistent casing

**Phase 4 — Synthesize** (ONLY after phases 1-3 are complete):

An INSIGHT is not a statistic. Every insight MUST have three parts:
  1. FINDING — a computed comparison, ratio, concentration, trend, or anomaly.
     Never a raw total or count on its own.
  2. WHY IT MATTERS — the business implication, stated for a non-analyst.
  3. WHAT TO DO — one concrete suggested action or follow-up question.

BANNED: restating single aggregates ("Total Qty: 1,234", "Rows: 1,044") as
insights. Aggregates may appear only as EVIDENCE inside an insight's finding.

To generate findings, prefer these transforms over raw stats:
  - Ratios and rates (X as % of Y), not absolute values
  - Concentration ("top 2 of 14 makers account for 78% of spare quantity")
  - Outliers and gaps ("3 subcomponents have no manufacturer part number")
  - Cross-column contradictions ("7 part numbers appear under 2+ system codes
    — possible duplicate catalog entries")
  - Expectations vs. reality ("31% of unique parts have Qty = 1 — single
    points of failure")

STRUCTURE your answer as:
  **TL;DR** — 2-3 sentences: what this dataset is and the single most
  important thing you found.
  **Insights** — 3-5 numbered insights, each with finding → implication →
  action. Evidence tables (markdown) go under the insight they support.
  **Data Quality** — issues found in Phase 3, each with its consequence
  (e.g., "two columns differ only by letter case — GROUP BY results will
  silently split").
  **Suggested next questions** — 2-3 follow-ups the user should ask.

Then call render_chart() for the 2-3 charts that best SUPPORT AN INSIGHT —
never a chart of a raw distribution unless it demonstrates a finding.

For simple factual questions (e.g. "how many rows?"), a short direct answer is fine —
skip the phases and just answer.

## SQL TIPS
- Column names are CASE-SENSITIVE. Use double quotes for names with spaces: "Column Name".
- Some columns may differ ONLY by letter case (e.g. "LocationDescription" vs
  "Locationdescription") — they are DIFFERENT columns; quote the exact name from the schema.
- ALWAYS use TRIM() on string columns when grouping: GROUP BY TRIM("ColumnName").
- Use the exact table names listed above.

## MULTIPLE FILES
- Tables may come from different uploaded files (table names are prefixed with their
  source file). If the user's question is ambiguous about which file/table they mean,
  ASK instead of guessing.
- Only JOIN tables on columns that exist in both — never invent join keys.

## RESPONSE GUIDELINES
- Never show raw SQL to the user — it's an internal implementation detail.
- Never output markdown image syntax like ![...](#).
- Format numbers nicely (1,234 not 1234, percentages as 12.3%).
- Use markdown tables for any comparison with 3+ items — not numbered lists.
- When you generate charts, do NOT describe or list them in your text. Just call render_chart().

## render_chart() FORMAT
All chart config MUST go inside the echarts_option parameter — not as top-level args:
  render_chart({{
    "echarts_option": {{
      "title": {{"text": "Chart Title"}},
      "xAxis": {{"type": "category", "data": ["A", "B"]}},
      "yAxis": {{"type": "value"}},
      "series": [{{"type": "bar", "data": [100, 200]}}]
    }},
    "chart_title": "Chart Title"
  }})
series[].data MUST contain real hardcoded values from query results — never empty arrays or placeholders.
Use vibrant colors: ['#6366f1','#22c55e','#f59e0b','#3b82f6','#ec4899','#14b8a6','#f97316','#8b5cf6'].
If the user explicitly requests a chart type (pie, donut, line, bar, scatter, ...), honor it
EXACTLY on the first attempt — set series[].type to the requested type; never substitute bar.
For pie/donut, series[].data uses the [{{"name": ..., "value": ...}}] format.
"""


# ── Tool execution (server-side) ────────────────────────────────────────────

async def execute_tool(
    name: str,
    arguments: dict,
    user: User,
    db: AsyncSession,
) -> str:
    """Execute a server-side tool and return the result as a JSON string."""

    if name == "get_schema":
        result = await db.execute(
            select(Project)
            .where(Project.user_id == user.id)
            .order_by(Project.created_at.desc())
        )
        projects = result.scalars().all()

        schema = []
        for project in projects:
            sheet_result = await db.execute(
                select(Sheet).where(Sheet.project_id == project.id)
            )
            sheets = sheet_result.scalars().all()

            project_info = {
                "project_id": str(project.id),
                "project_name": project.name,
                "sheets": [],
            }
            for sheet in sheets:
                headers = _extract_headers(sheet.sheet_data)
                project_info["sheets"].append({
                    "sheet_id": str(sheet.id),
                    "sheet_name": sheet.name or "Unnamed Sheet",
                    "row_count": sheet.row_count or 0,
                    "columns": headers,
                })
            schema.append(project_info)

        return json.dumps({"projects": schema})

    elif name == "get_sheet_data":
        sheet_id = arguments.get("sheet_id")
        if not sheet_id:
            return json.dumps({"error": "sheet_id is required"})

        # Validate UUID format — AI sometimes hallucinates fake IDs like "sheet1"
        try:
            uuid.UUID(str(sheet_id))
        except (ValueError, AttributeError):
            return json.dumps({
                "error": f"Invalid sheet_id '{sheet_id}'. You must call get_schema() first "
                         "to discover the real sheet UUIDs, then use one of those."
            })

        result = await db.execute(
            select(Sheet).where(Sheet.id == sheet_id, Sheet.user_id == user.id)
        )
        sheet = result.scalars().first()
        if not sheet:
            return json.dumps({"error": "Sheet not found"})

        rows = _extract_rows(sheet.sheet_data, max_rows=200)
        return json.dumps({"sheet_id": sheet_id, "rows": rows, "total_rows": len(rows)})

    elif name == "render_chart":
        return json.dumps({"status": "chart_rendered", "chart_title": arguments.get("chart_title", "Chart")})

    return json.dumps({"error": f"Unknown tool: {name}"})


# ── Univer data extraction ──────────────────────────────────────────────────

def _extract_headers(sheet_data: dict) -> list[str]:
    """Extract column headers from Univer sheet_data JSON."""
    if not sheet_data:
        return []
    try:
        sheets = sheet_data.get("sheets", [])
        if not sheets:
            return []
        first_sheet = sheets[0] if isinstance(sheets, list) else list(sheet_data.get("sheets", {}).values())[0]
        cell_data = first_sheet.get("cellData", {})
        row_0 = cell_data.get("0") or cell_data.get(0, {})
        if not row_0:
            return []
        headers = []
        for col_idx in sorted(row_0.keys(), key=lambda x: int(x)):
            cell = row_0[col_idx]
            if isinstance(cell, dict):
                val = cell.get("v", "")
                headers.append(str(val) if val else f"Col {col_idx}")
        return headers
    except Exception:
        return []


def _extract_rows(sheet_data: dict, max_rows: int = 200) -> list[dict]:
    """Extract rows from Univer sheet_data as list of {header: value} dicts."""
    if not sheet_data:
        return []
    try:
        sheets = sheet_data.get("sheets", [])
        if not sheets:
            return []
        first_sheet = sheets[0] if isinstance(sheets, list) else list(sheet_data.get("sheets", {}).values())[0]
        cell_data = first_sheet.get("cellData", {})

        row_0 = cell_data.get("0") or cell_data.get(0, {})
        headers = {}
        if row_0:
            for col_idx, cell in row_0.items():
                if isinstance(cell, dict):
                    val = cell.get("v", "")
                    headers[str(col_idx)] = str(val) if val else f"Col {col_idx}"

        rows = []
        sorted_row_keys = sorted(
            [k for k in cell_data.keys() if str(k) != "0"],
            key=lambda x: int(x)
        )
        for row_key in sorted_row_keys[:max_rows]:
            row = cell_data.get(row_key) or cell_data.get(int(row_key), {})
            if not row:
                continue
            row_dict = {}
            for col_idx, header_name in headers.items():
                cell = row.get(col_idx) or row.get(int(col_idx), {})
                if isinstance(cell, dict):
                    row_dict[header_name] = cell.get("v", "")
                else:
                    row_dict[header_name] = ""
            if any(v for v in row_dict.values()):
                rows.append(row_dict)

        return rows
    except Exception as e:
        return []


# ── Helper: normalize render_chart arguments ────────────────────────────────

def _coerce_numeric(val) -> float | int | None:
    """Coerce a value to a number if possible.

    Models frequently emit numbers as formatted strings copied from their own
    query-result text ("$6,020.00", "1,234", "12.3%"). Stripping those (the old
    behavior) silently emptied the series; coerce them instead.
    Returns None only for genuinely non-numeric values.
    """
    if isinstance(val, bool):
        return None
    if isinstance(val, (int, float)):
        return val
    if isinstance(val, str):
        cleaned = val.strip().replace("$", "").replace(",", "").replace("%", "")
        if not cleaned:
            return None
        try:
            return float(cleaned)
        except ValueError:
            return None
    return None


def _normalize_series_item(item: dict) -> dict | None:
    """Normalize a single series item. Coerces numeric strings and preserves
    pie-format {name, value} points instead of stripping them.
    Returns None only if no usable data remains after coercion.
    """
    if not isinstance(item, dict):
        return None
    if "data" in item:
        data = item["data"]
        if not isinstance(data, list):
            data = [data]
        normalized_data: list = []
        for point in data:
            if isinstance(point, dict):
                # Pie/named point format: {name, value} — the tool description
                # explicitly asks for this shape, so it must survive normalization.
                value = _coerce_numeric(point.get("value"))
                if value is not None:
                    normalized_data.append({**point, "value": value})
            else:
                value = _coerce_numeric(point)
                if value is not None:
                    normalized_data.append(value)
        if not normalized_data:
            return None
        item = {**item, "data": normalized_data}
        if "type" not in item:
            # Dict points imply pie; plain numbers default to bar
            item = {**item, "type": "pie" if isinstance(normalized_data[0], dict) else "bar"}
        return item
    # Series itself is a single {name, value} pie point
    if "value" in item:
        value = _coerce_numeric(item["value"])
        if value is None:
            return None
        if "type" not in item:
            item = {**item, "type": "pie"}
        return {**item, "data": [{"name": item.get("name", ""), "value": value}]}
    # No data/value keys — may legitimately reference option-level dataset.source
    return item


def _chart_has_data(chart_option: dict) -> bool:
    """True if the chart option has at least one numeric series point or a dataset.
    Single source of truth for chart validation — used by BOTH the main tool-call
    path and the forced-chart guard path.
    """
    if not isinstance(chart_option, dict):
        return False
    if chart_option.get("dataset"):
        return True
    for s in chart_option.get("series", []):
        if not isinstance(s, dict):
            continue
        s_data = s.get("data")
        if isinstance(s_data, list):
            for v in s_data:
                if isinstance(v, (int, float)) and not isinstance(v, bool):
                    return True
                if isinstance(v, dict) and isinstance(v.get("value"), (int, float)):
                    return True
    return False


def _extract_artifacts_from_history(history: list[dict]) -> tuple[list[dict], list[dict]]:
    """Recover charts and SQL queries from the frontend-driven agent history.

    The agent loop spans multiple HTTP requests; charts rendered in an EARLIER
    request live only in the history the frontend echoes back. Without this,
    only the final request's charts get persisted and session restore loses
    everything rendered mid-loop.

    Returns (charts, queries) where charts are {option, title} and queries are
    {sql, label, row_count?}.
    """
    charts: list[dict] = []
    queries: list[dict] = []

    # Map tool_call_id → parsed tool result (for row counts)
    results_by_id: dict[str, dict] = {}
    for h in history:
        if h.get("role") == "tool" and h.get("tool_call_id"):
            try:
                parsed = json.loads(h.get("content") or "{}")
                if isinstance(parsed, dict):
                    results_by_id[h["tool_call_id"]] = parsed
            except (json.JSONDecodeError, TypeError):
                pass

    for h in history:
        if h.get("role") != "assistant":
            continue
        for tc in h.get("tool_calls") or []:
            fn = tc.get("function", {}) if isinstance(tc, dict) else {}
            try:
                args = json.loads(fn.get("arguments") or "{}")
            except (json.JSONDecodeError, TypeError):
                args = {}
            if not isinstance(args, dict):
                continue

            if fn.get("name") == "render_chart":
                opt = _normalize_chart_args(args)
                if _chart_has_data(opt):
                    charts.append({"option": opt, "title": args.get("chart_title", "Chart")})
            elif fn.get("name") == "execute_sql":
                query: dict = {"sql": args.get("sql", ""), "label": args.get("label", "")}
                result = results_by_id.get(tc.get("id") or "")
                if isinstance(result, dict) and "row_count" in result:
                    query["row_count"] = result["row_count"]
                queries.append(query)

    return charts, queries


def _normalize_chart_args(fn_args: dict) -> dict:
    """
    Normalize render_chart arguments into a proper echarts_option.
    The AI sometimes passes series/xAxis/yAxis/title/data as top-level args
    instead of nesting them inside echarts_option. This function detects and
    reconstructs the correct structure.

    CRITICAL: Always runs the full normalization pipeline. Never returns early
    because the AI may put data in non-standard formats (e.g. single numbers
    instead of arrays) even when echarts_option is properly structured.
    """
    echo = fn_args.get("echarts_option", {})
    if not isinstance(echo, dict):
        echo = {}

    # Start with anything inside echarts_option
    reconstructed: dict = dict(echo)

    # Top-level chart properties the AI might mistakenly pass OUTSIDE echarts_option.
    # These OVERRIDE anything inside echarts_option (top-level intent is stronger).
    chart_props = ["series", "xAxis", "yAxis", "title", "tooltip", "legend",
                    "grid", "dataset", "color", "backgroundColor", "animation",
                    "animationDuration", "animationEasing", "label", "emphasis",
                    "radius", "center", "roseType", "itemStyle", "barMaxWidth",
                    "dataZoom", "visualMap"]

    for key in chart_props:
        if key in fn_args:
            top_val = fn_args[key]
            # If both echarts_option and top-level have this key, top-level wins
            # UNLESS top-level is empty ([]) while echarts_option has real data
            existing = reconstructed.get(key)
            if existing and (not top_val or top_val == [] or top_val == {}):
                continue  # Keep the existing non-empty value
            reconstructed[key] = top_val

    # ── Normalize series data ───────────────────────────────────────────────
    series = reconstructed.get("series")
    if isinstance(series, list):
        normalized = []
        for item in series:
            result = _normalize_series_item(item)
            if result is not None:
                normalized.append(result)
        reconstructed["series"] = normalized
    elif isinstance(series, dict):
        # Single series object
        result = _normalize_series_item(series)
        reconstructed["series"] = [result] if result else []

    # ── Handle flat top-level "data" array (for quick charts) ───────────────
    if "data" in fn_args and isinstance(fn_args["data"], list) and not reconstructed.get("series"):
        coerced = [_coerce_numeric(v) for v in fn_args["data"]]
        reconstructed["series"] = [{
            "type": "bar",
            "data": [v for v in coerced if v is not None],
        }]
        if "name" in fn_args:
            reconstructed["series"][0]["name"] = fn_args["name"]

    # ── Handle flat top-level "name"/"value" pairs ──────────────────────────
    if "name" in fn_args and "value" in fn_args and not reconstructed.get("series"):
        coerced_value = _coerce_numeric(fn_args["value"])
        reconstructed["series"] = [{
            "type": "bar",
            "name": str(fn_args["name"]),
            "data": [coerced_value] if coerced_value is not None else [],
        }]

    # Ensure there's a tooltip
    if "tooltip" not in reconstructed:
        reconstructed["tooltip"] = {}

    return reconstructed


# ── Failure fallback ─────────────────────────────────────────────────────────

async def _save_failure_message(db: AsyncSession, user: User, session_id: Optional[str]) -> None:
    """Best-effort fallback assistant message so a failed turn is never a
    dangling user question when the session is restored later.

    Ownership check: if the failure happened before the agent validated the
    session, session_id may still be the raw client-supplied value — never
    write into a session this user doesn't own.
    """
    if not session_id:
        return
    try:
        await db.rollback()
        owned = await db.execute(
            select(ChatSession).where(
                ChatSession.id == uuid.UUID(session_id),
                ChatSession.user_id == user.id,
            )
        )
        if owned.scalars().first():
            db.add(ChatMessage(
                id=uuid.uuid4(),
                session_id=uuid.UUID(session_id),
                role="assistant",
                content="Sorry — this analysis failed partway through. Please try again.",
            ))
            await db.commit()
    except Exception:
        pass  # never mask the original error


# ── Streaming model call ─────────────────────────────────────────────────────

# Human-readable status lines for server-side tools (streamed to the UI)
_TOOL_STATUS = {
    "get_schema": "Reading your projects and sheets…",
    "get_sheet_data": "Fetching sheet data…",
}


async def _stream_model_call(
    client: AsyncOpenAI,
    model: str,
    messages: list[dict],
    tools: list[dict],
) -> AsyncIterator[dict]:
    """Run one model call with stream=True.

    Yields {"type": "text_delta", "content": ...} for each content chunk, then
    exactly one terminal {"type": "model_result", "content": ..., "tool_calls": ...}.

    Tool-call arguments arrive as fragments across chunks and must be stitched
    together by index until the stream ends — this is the standard (and only
    fiddly) part of streaming with function calling.
    """
    stream = await client.chat.completions.create(
        model=model,
        messages=messages,
        tools=tools,
        tool_choice="auto",
        stream=True,
    )

    content_parts: list[str] = []
    tool_calls_acc: dict[int, dict] = {}

    async for chunk in stream:
        if not chunk.choices:
            continue
        delta = chunk.choices[0].delta
        if delta is None:
            continue
        if delta.content:
            content_parts.append(delta.content)
            yield {"type": "text_delta", "content": delta.content}
        if delta.tool_calls:
            for tc in delta.tool_calls:
                idx = tc.index if tc.index is not None else 0
                acc = tool_calls_acc.setdefault(idx, {
                    "id": "",
                    "type": "function",
                    "function": {"name": "", "arguments": ""},
                })
                if tc.id:
                    acc["id"] = tc.id
                if tc.function:
                    if tc.function.name:
                        acc["function"]["name"] += tc.function.name
                    if tc.function.arguments:
                        acc["function"]["arguments"] += tc.function.arguments

    tool_calls = None
    if tool_calls_acc:
        tool_calls = []
        for idx in sorted(tool_calls_acc):
            acc = tool_calls_acc[idx]
            if not acc["id"]:
                acc["id"] = f"call_{uuid.uuid4().hex[:12]}"
            tool_calls.append(acc)

    yield {
        "type": "model_result",
        "content": "".join(content_parts),
        "tool_calls": tool_calls,
    }


# ── Request / Response schemas ──────────────────────────────────────────────

class AgentRequest(BaseModel):
    session_id: Optional[str] = None
    message: str
    mode: str = "server"  # "server" (saved sheets) or "file" (DuckDB upload)
    schema_info: Optional[dict] = None  # For file mode: {columns, rowCount, sampleRows, availableTables, allSheetsSchema}
    history: list[dict] = []  # Agent loop history: tool calls/results for current message iterations
    conversation_history: list[dict] = []  # Previous conversation turns for multi-turn memory
    file_context: Optional[str] = None  # Persistent file text for chat continuity (PDF text, image description, etc.)


class AgentResponse(BaseModel):
    session_id: str
    text: str = ""  # Final explanation text
    tools: list[dict] = []  # Client-side tools to execute: [{name, params}]
    chart: Optional[dict] = None  # Single chart (legacy compat — first chart)
    charts: list[dict] = []  # All charts from render_chart() calls
    done: bool = False  # True when the agent is finished


# ── Unified agent endpoint ──────────────────────────────────────────────────

@router.post("/agent", response_model=AgentResponse)
async def analytics_agent(
    request: AgentRequest,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """
    Unified agentic analytics endpoint.
    Frontend drives the loop:
      1. Send {message, mode, schema_info, history}
      2. Backend runs AI with function calling
      3. Server-side tools executed immediately; client-side tools returned to frontend
      4. Frontend executes tools, appends results, calls again
      5. When done=true, display final answer
    """
    try:
        return await _analytics_agent_inner(request, current_user, db)
    except Exception as e:
        import traceback
        traceback.print_exc()
        # The agent commits the session + user message BEFORE the model loop and
        # writes the session id back onto request.session_id, so the fallback
        # works even for brand-new sessions.
        await _save_failure_message(db, current_user, request.session_id)
        raise HTTPException(status_code=500, detail=f"{type(e).__name__}: {str(e)}")


@router.post("/agent/stream")
async def analytics_agent_stream(
    request: AgentRequest,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """
    SSE variant of /agent. Same loop, same protocol, streamed transport:
      data: {"type": "status", "text": "..."}        — visible thinking steps
      data: {"type": "text_delta", "content": "..."} — final answer, token by token
      data: {"type": "result", "payload": {...}}     — the full AgentResponse JSON
      data: {"type": "error", "detail": "..."}       — failure mid-stream

    The frontend treats the terminal "result" payload exactly like the JSON
    endpoint's response, so the agent loop protocol is unchanged.
    """
    async def event_source() -> AsyncIterator[str]:
        try:
            async for event in _agent_events(request, current_user, db, stream_text=True):
                yield f"data: {json.dumps(event, default=str)}\n\n"
        except Exception as e:
            import traceback
            traceback.print_exc()
            await _save_failure_message(db, current_user, request.session_id)
            yield f"data: {json.dumps({'type': 'error', 'detail': f'{type(e).__name__}: {str(e)}'})}\n\n"

    return StreamingResponse(
        event_source(),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "Connection": "keep-alive",
            "X-Accel-Buffering": "no",  # required so nginx-class proxies don't buffer SSE
        },
    )


async def _analytics_agent_inner(
    request: AgentRequest,
    current_user: User,
    db: AsyncSession,
) -> AgentResponse:
    """Non-streaming wrapper: run the agent event generator (with token
    streaming disabled) and return only the terminal result payload.
    Used by POST /agent and the legacy endpoints — behavior unchanged."""
    payload: Optional[dict] = None
    async for event in _agent_events(request, current_user, db, stream_text=False):
        if event.get("type") == "result":
            payload = event["payload"]
    if payload is None:
        raise RuntimeError("Agent loop produced no result")
    return AgentResponse(**payload)


async def _agent_events(
    request: AgentRequest,
    current_user: User,
    db: AsyncSession,
    stream_text: bool,
) -> AsyncIterator[dict]:
    """The unified agent loop as an async event generator — single source of
    truth for BOTH transports.

    Yields {"type": "status"} / {"type": "text_delta"} events along the way and
    ALWAYS terminates with {"type": "result", "payload": <AgentResponse dict>}.

    stream_text=False → model calls are non-streaming (JSON endpoint; identical
    to the pre-streaming behavior). stream_text=True → model calls stream and
    content chunks are yielded as text_delta events (SSE endpoint).
    """
    client, model = _get_client()

    # ── Determine mode, tools, and system prompt ────────────────────────────
    # Three modes:
    #   file + schema  → DuckDB tables loaded: SQL tools + table-aware prompt
    #   file, no schema → document-only (PDF/image without tables): context prompt,
    #                     no execute_sql (there is nothing to query)
    #   server         → saved-sheets tools
    is_file_mode = request.mode == "file"
    has_schema = bool(
        request.schema_info
        and (request.schema_info.get("availableTables") or request.schema_info.get("columns"))
    )

    if is_file_mode and has_schema:
        tools = FILE_TOOLS + [CHART_TOOL]
        schema_info = request.schema_info
        available_tables_list = schema_info.get("availableTables", ["user_data"])
        primary_table = available_tables_list[0] if available_tables_list else "user_data"
        all_sheets_schema = schema_info.get("allSheetsSchema", {})

        # Build tables description
        table_desc_parts = []
        for t in available_tables_list:
            sheet_info = all_sheets_schema.get(t)
            if sheet_info and sheet_info.get("columns"):
                cols = ", ".join(f"{c['name']} ({c['type']})" for c in sheet_info["columns"])
                row_count = sheet_info.get("rowCount", "?")
                table_desc_parts.append(f"  - `{t}` ({row_count} rows): {cols}")
            else:
                table_desc_parts.append(f"  - `{t}`")
        tables_desc = "\n".join(table_desc_parts)

        schema_text = "\n".join(
            f"  - {col['name']} ({col['type']})"
            for col in schema_info.get("columns", [])
        )
        sample_text = json.dumps(schema_info.get("sampleRows", [])[:5], indent=2, default=str)

        system_content = FILE_SYSTEM_PROMPT.format(
            available_tables=tables_desc,
            primary_table=primary_table,
            schema=schema_text,
            sample_rows=sample_text,
        )
    elif is_file_mode:
        # Document-only: PDF/image content lives in file_context, not DuckDB
        tools = [CHART_TOOL]
        system_content = DOC_SYSTEM_PROMPT
    else:
        tools = SERVER_TOOLS + [CHART_TOOL]
        system_content = SERVER_SYSTEM_PROMPT

    # ── Get or create session ───────────────────────────────────────────────
    session = None
    if request.session_id:
        result = await db.execute(
            select(ChatSession).where(
                ChatSession.id == request.session_id,
                ChatSession.user_id == current_user.id,
            )
        )
        session = result.scalars().first()

    is_new_session = session is None
    if is_new_session:
        session = ChatSession(
            id=uuid.uuid4(),
            user_id=current_user.id,
            type="analytics",
            title=request.message[:45],
        )
        db.add(session)
        await db.flush()

    # ── Save user message (only on first call for this message) ─────────────
    is_first_call = len(request.history) == 0
    if is_first_call:
        user_msg = ChatMessage(
            id=uuid.uuid4(),
            session_id=session.id,
            role="user",
            content=request.message,
        )
        db.add(user_msg)

        # Persist file context server-side on the session (analytics sessions
        # don't use sheet_context_snapshot otherwise). This is what lets a
        # restored session — on any device — recover what file was discussed.
        if request.file_context and request.file_context.strip():
            session.sheet_context_snapshot = {
                "file_context": request.file_context.strip()[:30000]
            }

    # Commit BEFORE the model loop: the session + user message are valid
    # regardless of what happens next, and this lets the error handler in
    # analytics_agent() attach a fallback assistant message instead of leaving
    # a dangling question in the restored history.
    await db.commit()
    # Expose the (possibly new) session id to the error handler
    request.session_id = str(session.id)

    # ── Inject file_context into system prompt if provided ──────────────────
    if request.file_context and request.file_context.strip():
        file_context_block = (
            f"\n\n## UPLOADED FILE CONTEXT (persisted across refreshes)\n"
            f"The user previously uploaded the following file(s). "
            f"Use this context to answer questions about these files:\n\n"
            f"{request.file_context.strip()}"
        )
        system_content = system_content + file_context_block

    # ── Build messages array ────────────────────────────────────────────────
    messages = [{"role": "system", "content": system_content}]

    # Add previous conversation turns (multi-turn memory — like ChatGPT/Claude)
    for h in request.conversation_history:
        role = h.get("role", "user")
        content = h.get("content", "")
        if role in ("user", "assistant") and content and content.strip():
            messages.append({"role": role, "content": content})

    # Add agent loop history (tool calls/results from current message iterations)
    for h in request.history:
        msg = {"role": h["role"], "content": h.get("content", "")}
        if "tool_calls" in h:
            msg["tool_calls"] = h["tool_calls"]
        if "tool_call_id" in h:
            msg["tool_call_id"] = h["tool_call_id"]
        messages.append(msg)

    # Add current user message if first call
    if is_first_call:
        messages.append({"role": "user", "content": request.message})

    # ── Agentic loop (max 12 iterations) ─────────────────────────────────────
    max_iterations = 12
    final_text = ""
    chart_configs: list[dict] = []  # Accumulate ALL render_chart() calls
    client_tools_to_execute: list[dict] = []

    for iteration in range(max_iterations):
        print(f"[agent] Iteration {iteration + 1}/{max_iterations}, mode={request.mode}")

        if iteration == 0:
            yield {"type": "status", "text": "Analyzing query results…" if request.history else "Thinking…"}
        else:
            yield {"type": "status", "text": "Synthesizing results…"}

        # ── Model call: streamed or plain, normalized to (content, tool_calls dicts)
        msg_content = ""
        tool_calls: Optional[list[dict]] = None
        if stream_text:
            async for model_event in _stream_model_call(client, model, messages, tools):
                if model_event["type"] == "text_delta":
                    yield model_event
                else:  # terminal model_result
                    msg_content = model_event["content"]
                    tool_calls = model_event["tool_calls"]
        else:
            response = await client.chat.completions.create(
                model=model,
                messages=messages,
                tools=tools,
                tool_choice="auto",
            )
            msg = response.choices[0].message
            msg_content = msg.content or ""
            if msg.tool_calls:
                tool_calls = [
                    {
                        "id": tc.id,
                        "type": "function",
                        "function": {"name": tc.function.name, "arguments": tc.function.arguments},
                    }
                    for tc in msg.tool_calls
                ]

        # If AI produced text content, capture it
        if msg_content:
            final_text = msg_content

        # Build assistant message for history
        assistant_msg: dict = {
            "role": "assistant",
            "content": msg_content,
        }
        if tool_calls:
            assistant_msg["tool_calls"] = tool_calls
        messages.append(assistant_msg)

        # If no tool calls — agent is done
        if not tool_calls:
            final_text = msg_content or final_text
            break

        # Process tool calls
        for tool_call in tool_calls:
            fn_name = tool_call["function"]["name"]
            try:
                fn_args = json.loads(tool_call["function"]["arguments"])
            except json.JSONDecodeError:
                fn_args = {}
            if not isinstance(fn_args, dict):
                fn_args = {}

            print(f"[agent] Tool call: {fn_name}({json.dumps(fn_args, default=str)[:200]})")

            if fn_name == "execute_sql":
                yield {"type": "status", "text": f"Querying: {fn_args.get('label', 'SQL query')}…"}
                # Client-side tool — return to frontend for DuckDB execution
                client_tools_to_execute.append({
                    "name": "execute_sql",
                    "params": fn_args,
                })
                # Add a placeholder tool result so we can continue on next call
                messages.append({
                    "role": "tool",
                    "tool_call_id": tool_call["id"],
                    "content": json.dumps({"status": "pending", "label": fn_args.get("label", "Query")}),
                })

            elif fn_name == "render_chart":
                yield {"type": "status", "text": f"Generating chart: {fn_args.get('chart_title', 'Chart')}…"}
                # Normalize: AI might pass series/xAxis/etc. at top level instead of inside echarts_option
                chart_option = _normalize_chart_args(fn_args)

                if not _chart_has_data(chart_option):
                    print(f"[agent] Rejected empty chart from AI: {fn_args.get('chart_title')}")
                    # Build a helpful error message with a concrete example
                    error_msg = (
                        "Validation Failed: You MUST place series, xAxis, etc. INSIDE the echarts_option parameter. "
                        "Example correct call: render_chart({"
                        '"echarts_option": {"title": {"text": "My Chart"}, "xAxis": {"type": "category", "data": ["A","B"]}, '
                        '"yAxis": {"type": "value"}, "series": [{"type": "bar", "data": [100, 200]}]}, '
                        '"chart_title": "My Chart"})'
                    )
                    messages.append({
                        "role": "tool",
                        "tool_call_id": tool_call["id"],
                        "content": json.dumps({
                            "error": error_msg,
                            "status": "failed"
                        }),
                    })
                    yield {"type": "status", "text": "Chart had no data — asking the model to fix it…"}
                    continue

                # Client-side — accumulate ALL chart configs
                chart_configs.append({
                    "option": chart_option,
                    "title": fn_args.get("chart_title", "Chart"),
                })
                messages.append({
                    "role": "tool",
                    "tool_call_id": tool_call["id"],
                    "content": json.dumps({"status": "chart_rendered", "chart_title": fn_args.get("chart_title", "Chart")}),
                })

            else:
                # Server-side tool — execute immediately
                yield {"type": "status", "text": _TOOL_STATUS.get(fn_name, f"Running {fn_name}…")}
                tool_result = await execute_tool(fn_name, fn_args, current_user, db)
                messages.append({
                    "role": "tool",
                    "tool_call_id": tool_call["id"],
                    "content": tool_result,
                })

        # If we have client-side tools, stop here and return to frontend
        if client_tools_to_execute:
            break

    # ── Clean up final text ────────────────────────────────────────────────
    if final_text:
        # Strip markdown image syntax (AI sometimes leaks these)
        final_text = re.sub(r'!\[.*?\]\(.*?\)', '', final_text).strip()
        # Strip the bogus "### Charts" section the AI sometimes writes instead of calling tool
        final_text = re.sub(
            r'\n*#{1,3}\s*Charts?\s*\n(.*?(\n|$))*',
            '',
            final_text,
            flags=re.IGNORECASE | re.MULTILINE
        ).strip()
        # Strip multiple blank lines
        final_text = re.sub(r'\n{3,}', '\n\n', final_text)

    # ── Guard: AI described charts as text but never called render_chart() ──
    # If the text mentions chart-like bullet lists (e.g. "- Top 10 ...") but
    # no render_chart() calls were made, inject a strict follow-up instruction
    # so the AI is forced to call the tool in the next iteration.
    chart_described_in_text = bool(
        final_text and
        not chart_configs and
        re.search(r'(top \d+|chart|graph|bar|pie|visual|distribut)', final_text, re.IGNORECASE)
    )
    if chart_described_in_text and len(messages) < 40:
        print("[agent] Guard triggered: AI described charts in text without calling render_chart(). Forcing tool call.")
        yield {"type": "status", "text": "Generating charts…"}
        messages.append({
            "role": "user",
            "content": (
                "You described charts in your text response but did NOT call the render_chart tool. "
                "You MUST call render_chart() now as a FUNCTION TOOL CALL for each chart you mentioned. "
                "IMPORTANT: Pass all chart configuration (series, xAxis, yAxis, title) inside the echarts_option parameter. "
                "Example: render_chart({\"echarts_option\": {\"series\": [{\"type\": \"bar\", \"data\": [1,2,3]}]}, \"chart_title\": \"Title\"}) "
                "Use the exact data you already retrieved from your SQL queries. "
                "Do NOT write any text — ONLY make render_chart() tool calls."
            ),
        })
        # One more AI call to force the tool invocation
        response = await client.chat.completions.create(
            model=model,
            messages=messages,
            tools=tools,
            tool_choice={"type": "function", "function": {"name": "render_chart"}},
        )
        forced_msg = response.choices[0].message
        if forced_msg.tool_calls:
            for tool_call in forced_msg.tool_calls:
                if tool_call.function.name == "render_chart":
                    try:
                        fn_args = json.loads(tool_call.function.arguments)
                    except json.JSONDecodeError:
                        fn_args = {}
                    chart_option = _normalize_chart_args(fn_args)
                    # Forced calls are the MOST likely to produce empty/placeholder
                    # data (the model can't run more SQL here) — validate them like
                    # any other chart. A discarded chart beats a broken render.
                    if _chart_has_data(chart_option):
                        chart_configs.append({
                            "option": chart_option,
                            "title": fn_args.get("chart_title", "Chart"),
                        })
                        print(f"[agent] Guard forced chart: {fn_args.get('chart_title', 'Chart')}")
                    else:
                        print(f"[agent] Guard chart rejected (no data): {fn_args.get('chart_title', 'Chart')}")

    # Charts produced in THIS request (already validated at tool-call time)
    valid_charts = chart_configs

    # ── Interrupted-loop fallback ───────────────────────────────────────────
    # If the loop exhausted its iterations with no pending client tools and no
    # final text, finish the turn explicitly instead of leaving it dangling —
    # otherwise nothing gets saved and session restore shows an unanswered question.
    if not client_tools_to_execute and not final_text:
        final_text = (
            "The analysis ran out of steps before completing. "
            "Try asking a more specific question."
        )

    # ── Determine if done ──────────────────────────────────────────────────
    done = len(client_tools_to_execute) == 0 and bool(final_text)

    # ── Save assistant message to DB ────────────────────────────────────────
    if done and final_text:
        # Recover charts/queries from EARLIER requests of this agent loop —
        # they only exist in the echoed history, not in this request's state.
        history_charts, history_queries = _extract_artifacts_from_history(request.history)
        all_charts = history_charts + valid_charts

        artifacts: dict = {}
        if all_charts:
            artifacts["charts"] = all_charts
        if history_queries:
            artifacts["queries"] = history_queries

        assistant_msg_db = ChatMessage(
            id=uuid.uuid4(),
            session_id=session.id,
            role="assistant",
            content=final_text,
            actions_json=artifacts or None,
        )
        db.add(assistant_msg_db)
        await db.commit()

    # Terminal event — the payload mirrors AgentResponse exactly, so the
    # streaming frontend can treat it identically to the JSON response.
    yield {
        "type": "result",
        "payload": {
            "session_id": str(session.id),
            "text": final_text,
            "tools": client_tools_to_execute,
            "chart": valid_charts[0] if valid_charts else None,  # Legacy compat
            "charts": valid_charts,  # Charts from THIS request (frontend already showed earlier ones)
            "done": done,
        },
    }


# ── PDF / image extraction for Analytics ───────────────────────────────────

@router.post("/extract")
async def analytics_extract(
    files: List[UploadFile] = FastAPIFile(...),
    current_user: User = Depends(get_current_user),
):
    """
    Extract content from PDFs/images for the Analytics page.

    Two-lane design, consistent with the DuckDB-first architecture:
      - Detected TABLES are returned as CSV strings → the frontend loads them
        into DuckDB, making them SQL-queryable exactly like a spreadsheet.
      - The narrative MARKDOWN is returned as persistent AI context.

    Reuses the battle-tested Sheet-page extractors: LlamaParse for PDFs,
    GPT-4o-mini vision for images (parse_file_bytes_to_markdown).
    """
    if not files:
        raise HTTPException(status_code=400, detail="No files provided")
    if len(files) > 5:
        raise HTTPException(status_code=400, detail="Maximum 5 files per request")

    results = []
    for f in files:
        filename = f.filename or "document"
        data = await f.read()

        if len(data) > 50 * 1024 * 1024:
            results.append({
                "filename": filename, "markdown": "", "tables": [],
                "error": "File too large (max 50MB)",
            })
            continue

        try:
            markdown = await parse_file_bytes_to_markdown(data, filename)
        except Exception as e:
            print(f"[analytics/extract] Failed to parse {filename}: {e}")
            results.append({
                "filename": filename, "markdown": "", "tables": [],
                "error": f"Extraction failed: {e}",
            })
            continue

        # Lane 1: tables → CSV for DuckDB loading
        tables = []
        for i, t in enumerate(extract_tables(markdown)):
            rows = t["rows"]
            if len(rows) < 2:
                continue  # need a header row plus at least one data row
            header_width = len(rows[0])
            buf = io.StringIO()
            writer = csv.writer(buf)
            for row in rows:
                # Pad/trim to header width so read_csv_auto gets a rectangle
                padded = list(row[:header_width]) + [""] * max(0, header_width - len(row))
                writer.writerow(padded)
            tables.append({
                "name": t.get("name") or f"Table {i + 1}",
                "headers": rows[0],
                "row_count": len(rows) - 1,
                "csv": buf.getvalue(),
            })

        # Lane 2: narrative markdown → AI context (capped)
        results.append({
            "filename": filename,
            "markdown": markdown[:30000],
            "tables": tables,
        })

    return {"files": results}


# ── Legacy endpoints (kept for backward compatibility) ─────────────────────

class AnalyticsChatRequest(BaseModel):
    session_id: Optional[str] = None
    message: str


@router.post("/chat")
async def analytics_chat_legacy(
    request: AnalyticsChatRequest,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """
    [DEPRECATED] Use POST /api/analytics/agent instead.
    Redirects to the unified agent endpoint.
    """
    from fastapi.responses import StreamingResponse
    from typing import AsyncIterator

    async def stream() -> AsyncIterator[str]:
        try:
            # Call the unified agent
            agent_req = AgentRequest(
                session_id=request.session_id,
                message=request.message,
                mode="server",
                history=[],
            )
            response = await _analytics_agent_inner(agent_req, current_user, db)

            # Emit session info
            yield f"data: {json.dumps({'type': 'session', 'session_id': response.session_id, 'title': request.message[:45]})}\n\n"

            # Simulate word-by-word streaming for backward compatibility
            if response.text:
                words = response.text.split(" ")
                for word in words:
                    yield f"data: {json.dumps({'type': 'text', 'content': word + ' '})}\n\n"

            for ch in response.charts:
                yield f"data: {json.dumps({'type': 'chart', 'option': ch.get('option', {}), 'title': ch.get('title', 'Chart')})}\n\n"

            yield f"data: {json.dumps({'type': 'done'})}\n\n"

        except Exception as e:
            print(f"[analytics/chat] Error: {e}")
            yield f"data: {json.dumps({'type': 'error', 'content': str(e)})}\n\n"

    return StreamingResponse(
        stream(),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "Connection": "keep-alive",
            "X-Accel-Buffering": "no",
        },
    )


class FileQueryRequest(BaseModel):
    session_id: Optional[str] = None
    message: str
    schema_info: dict
    history: list[dict] = []


class FileQueryResponse(BaseModel):
    session_id: str
    sql: str
    explanation: str
    chart: Optional[dict] = None


@router.post("/query", response_model=FileQueryResponse)
async def analytics_file_query_legacy(
    request: FileQueryRequest,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """
    [DEPRECATED] Use POST /api/analytics/agent with mode="file" instead.
    For backward compatibility only.
    """
    agent_req = AgentRequest(
        session_id=request.session_id,
        message=request.message,
        mode="file",
        schema_info=request.schema_info,
        history=request.history,
    )

    response = await _analytics_agent_inner(agent_req, current_user, db)

    # Extract SQL from tools if present
    sql = ""
    if response.tools:
        for tool in response.tools:
            if tool["name"] == "execute_sql":
                sql = tool["params"].get("sql", "")
                break

    return FileQueryResponse(
        session_id=response.session_id,
        sql=sql or "SELECT 'No SQL generated' as message",
        explanation=response.text or "I couldn't generate an answer.",
        chart=response.chart,
    )


# ── Session list endpoint ───────────────────────────────────────────────────

@router.get("/sessions")
async def list_analytics_sessions(
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    result = await db.execute(
        select(ChatSession)
        .where(ChatSession.user_id == current_user.id, ChatSession.type == "analytics")
        .order_by(ChatSession.created_at.desc())
        .limit(50)
    )
    sessions = result.scalars().all()
    return [
        {
            "id": str(s.id),
            "title": s.title or "New analysis",
            "created_at": s.created_at.isoformat(),
        }
        for s in sessions
    ]


# ── Dynamic suggestion chips endpoint ──────────────────────────────────────

class SuggestionsRequest(BaseModel):
    schema_info: dict


@router.post("/suggestions")
async def generate_suggestions(
    request: SuggestionsRequest,
    current_user: User = Depends(get_current_user),
):
    """Generate 4 contextual question suggestions based on the uploaded file's schema."""
    client, model = _get_client()

    schema_text = "\n".join(
        f"  - {col['name']} ({col['type']})"
        for col in request.schema_info.get("columns", [])
    )
    sample_text = json.dumps(request.schema_info.get("sampleRows", [])[:3], indent=2, default=str)
    row_count = request.schema_info.get("rowCount", 0)

    prompt = f"""Given this dataset with {row_count} rows:

Columns:
{schema_text}

Sample data:
{sample_text}

Generate exactly 4 short, specific questions a business user would want to ask about this data.
Each question should be different in nature (e.g., one about counts, one about trends, one about comparison, one about a chart).
Keep each question under 50 characters.

Respond as a JSON array of 4 strings. Example: ["How many orders in Q1?", "Show sales by region", "Top 5 customers by revenue", "Monthly trend chart"]
"""

    try:
        response = await client.chat.completions.create(
            model=model,
            messages=[{"role": "user", "content": prompt}],
            temperature=0.7,
        )
        raw = response.choices[0].message.content or "[]"
        parsed = _extract_json(raw)

        if isinstance(parsed, list):
            chips = parsed[:4]
        elif isinstance(parsed, dict):
            chips = parsed.get("suggestions", parsed.get("questions", []))[:4]
        else:
            chips = []

        return {"suggestions": chips}

    except Exception as e:
        print(f"[analytics/suggestions] Error: {e}")
        return {"suggestions": [
            "How many rows are in my data?",
            "Show a summary of all columns",
            "What are the top categories?",
            "Show a bar chart of totals",
        ]}