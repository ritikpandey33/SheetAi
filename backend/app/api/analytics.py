"""
Analytics Agent — POST /api/analytics/chat (streaming SSE)

Tools given to the agent:
  1. get_schema()          — lists the user's projects + sheets + column headers
  2. get_sheet_data()      — fetches up to 200 rows from a sheet as JSON
  3. render_chart()        — signals the frontend to render an Apache ECharts chart

The frontend detects the special SSE event type "chart" and renders it with echarts-for-react.
"""
import json
import uuid
import os
from typing import Optional, AsyncIterator

from fastapi import APIRouter, Depends, HTTPException
from fastapi.responses import StreamingResponse
from pydantic import BaseModel
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.future import select
from openai import AsyncOpenAI

from app.db.session import get_db
from app.db.models import User, Project, Sheet, ChatSession, ChatMessage
from app.api.auth import get_current_user

router = APIRouter()


# ── JSON extraction helper ─────────────────────────────────────────────────

import re

def _extract_json(text: str) -> dict | list:
    """Extract JSON from a model response that may include markdown fences or prose."""
    if not text or not text.strip():
        raise ValueError("Model returned empty response")

    # Strip markdown code fences if present
    text_clean = re.sub(r'^```(?:json)?\s*', '', text.strip(), flags=re.MULTILINE)
    text_clean = re.sub(r'```\s*$', '', text_clean, flags=re.MULTILINE).strip()

    # Try direct parse first
    try:
        return json.loads(text_clean)
    except json.JSONDecodeError:
        pass

    # Scan for the first JSON object in the response
    match = re.search(r'\{[\s\S]*\}', text)
    if match:
        try:
            return json.loads(match.group(0))
        except json.JSONDecodeError:
            pass

    # Scan for a JSON array
    match = re.search(r'\[[\s\S]*\]', text)
    if match:
        try:
            return json.loads(match.group(0))
        except json.JSONDecodeError:
            pass

    raise ValueError(f"No JSON found in model response: {text[:200]}")


# ── OpenAI client helper ────────────────────────────────────────────────────

def _get_client() -> tuple[AsyncOpenAI, str]:
    xai_key = os.environ.get("XAI_API_KEY")
    openai_key = os.environ.get("OPENAI_API_KEY")
    if xai_key:
        return AsyncOpenAI(api_key=xai_key, base_url="https://api.x.ai/v1"), os.environ.get("AI_MODEL", "grok-3-mini-fast")
    elif openai_key:
        return AsyncOpenAI(api_key=openai_key), "gpt-4o-mini"
    raise ValueError("No AI API key configured. Set XAI_API_KEY or OPENAI_API_KEY.")


# ── Tool definitions (sent to OpenAI function calling) ─────────────────────

TOOLS = [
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
    {
        "type": "function",
        "function": {
            "name": "render_chart",
            "description": (
                "Renders a beautiful interactive Apache ECharts chart in the user's browser. "
                "Use this when the user asks for a chart, graph, or visualization. "
                "Always call get_sheet_data first to calculate the numbers, then pass them here."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "echarts_option": {
                        "type": "object",
                        "description": (
                            "A valid Apache ECharts 'option' configuration object. "
                            "Example for a bar chart: "
                            '{"title": {"text": "Revenue"}, "tooltip": {}, '
                            '"xAxis": {"data": ["Jan","Feb"]}, "yAxis": {}, '
                            '"series": [{"type": "bar", "data": [100, 200]}]}'
                        ),
                    },
                    "chart_title": {
                        "type": "string",
                        "description": "A short human-readable title for this chart (e.g. 'Revenue by Month')",
                    },
                },
                "required": ["echarts_option", "chart_title"],
            },
        },
    },
]

SYSTEM_PROMPT = """You are an expert Data Analyst AI inside SheetAI, a spreadsheet SaaS. 
Your job is to help users analyze their data and generate beautiful charts and insights.

When a user asks a question:
1. First call get_schema() to understand what data is available.
2. If you need actual numbers, call get_sheet_data(sheet_id) to retrieve the rows.
3. Calculate the answer yourself from the data (count rows, sum columns, find averages, etc).
4. If the user asked for a chart or visualization, call render_chart() with a valid Apache ECharts option config.
5. Always respond in clear, concise English with the answer. Be specific — give exact numbers.

Important rules:
- Never make up data. Always use get_sheet_data() first.
- Use render_chart() only when the user asks for a chart/graph/visualization.
- Keep your final text response short and professional.
- Format numbers nicely (e.g. $1,234.56, not 1234.5678).
"""


# ── Tool execution (runs server-side against real DB) ──────────────────────

async def execute_tool(
    name: str,
    arguments: dict,
    user: User,
    db: AsyncSession,
) -> str:
    """Execute a tool call and return the result as a JSON string."""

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
                # Extract column headers from Univer sheet_data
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

        result = await db.execute(
            select(Sheet).where(Sheet.id == sheet_id, Sheet.user_id == user.id)
        )
        sheet = result.scalars().first()
        if not sheet:
            return json.dumps({"error": "Sheet not found"})

        rows = _extract_rows(sheet.sheet_data, max_rows=200)
        return json.dumps({"sheet_id": sheet_id, "rows": rows, "total_rows": len(rows)})

    elif name == "render_chart":
        # This is handled on the frontend — just acknowledge it
        return json.dumps({"status": "chart_rendered", "chart_title": arguments.get("chart_title", "Chart")})

    return json.dumps({"error": f"Unknown tool: {name}"})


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

        # Get headers from row 0
        row_0 = cell_data.get("0") or cell_data.get(0, {})
        headers = {}
        if row_0:
            for col_idx, cell in row_0.items():
                if isinstance(cell, dict):
                    val = cell.get("v", "")
                    headers[str(col_idx)] = str(val) if val else f"Col {col_idx}"

        # Extract data rows (skip row 0 which is headers)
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
            if any(v for v in row_dict.values()):  # skip fully empty rows
                rows.append(row_dict)

        return rows
    except Exception as e:
        return []


# ── Request / Response schemas ──────────────────────────────────────────────

class AnalyticsChatRequest(BaseModel):
    session_id: Optional[str] = None
    message: str


# ── Streaming endpoint ──────────────────────────────────────────────────────

@router.post("/chat")
async def analytics_chat(
    request: AnalyticsChatRequest,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """
    Streaming analytics chat endpoint.
    Returns Server-Sent Events (SSE):
      data: {"type": "text", "content": "..."}
      data: {"type": "chart", "option": {...}, "title": "..."}
      data: {"type": "session", "session_id": "...", "title": "..."}
      data: {"type": "done"}
      data: {"type": "error", "content": "..."}
    """
    async def stream() -> AsyncIterator[str]:
        try:
            client, model = _get_client()

            # ── Get or create session ───────────────────────────────────────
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

            # ── Load conversation history ───────────────────────────────────
            hist_result = await db.execute(
                select(ChatMessage)
                .where(ChatMessage.session_id == session.id)
                .order_by(ChatMessage.created_at.asc())
            )
            prior = hist_result.scalars().all()
            history = [{"role": m.role, "content": m.content} for m in prior if m.content]

            # ── Save user message ───────────────────────────────────────────
            user_msg = ChatMessage(
                id=uuid.uuid4(),
                session_id=session.id,
                role="user",
                content=request.message,
            )
            db.add(user_msg)
            await db.flush()

            # ── Emit session info to frontend ───────────────────────────────
            yield f"data: {json.dumps({'type': 'session', 'session_id': str(session.id), 'title': session.title})}\n\n"

            # ── Build messages for the agent ────────────────────────────────
            messages = [{"role": "system", "content": SYSTEM_PROMPT}]
            messages.extend(history)
            messages.append({"role": "user", "content": request.message})

            # ── Agentic loop ─────────────────────────────────────────────────
            final_text = ""
            chart_calls = []
            max_iterations = 5

            for _ in range(max_iterations):
                response = await client.chat.completions.create(
                    model=model,
                    messages=messages,
                    tools=TOOLS,
                    tool_choice="auto",
                    temperature=0.2,
                )

                choice = response.choices[0]
                msg = choice.message

                # Add assistant's response to messages history
                messages.append({
                    "role": "assistant",
                    "content": msg.content or "",
                    "tool_calls": [
                        {
                            "id": tc.id,
                            "type": "function",
                            "function": {"name": tc.function.name, "arguments": tc.function.arguments},
                        }
                        for tc in (msg.tool_calls or [])
                    ] if msg.tool_calls else [],
                })

                # If no tool calls — agent is done, stream the final text
                if not msg.tool_calls:
                    final_text = msg.content or ""
                    # Stream word by word for a nice typing effect
                    words = final_text.split(" ")
                    for word in words:
                        yield f"data: {json.dumps({'type': 'text', 'content': word + ' '})}\n\n"
                    break

                # Execute tool calls
                for tool_call in msg.tool_calls:
                    fn_name = tool_call.function.name
                    try:
                        fn_args = json.loads(tool_call.function.arguments)
                    except json.JSONDecodeError:
                        fn_args = {}

                    # Emit a status update so the UI can show "Analyzing data..."
                    status_map = {
                        "get_schema": "🔍 Checking your projects...",
                        "get_sheet_data": "📊 Fetching sheet data...",
                        "render_chart": "🎨 Generating chart...",
                    }
                    yield f"data: {json.dumps({'type': 'status', 'content': status_map.get(fn_name, 'Working...')})}\n\n"

                    tool_result = await execute_tool(fn_name, fn_args, current_user, db)

                    # Special handling for render_chart — emit to frontend directly
                    if fn_name == "render_chart":
                        chart_calls.append({
                            "option": fn_args.get("echarts_option", {}),
                            "title": fn_args.get("chart_title", "Chart"),
                        })
                        yield f"data: {json.dumps({'type': 'chart', 'option': fn_args.get('echarts_option', {}), 'title': fn_args.get('chart_title', 'Chart')})}\n\n"

                    # Add tool result back to messages
                    messages.append({
                        "role": "tool",
                        "tool_call_id": tool_call.id,
                        "content": tool_result,
                    })

            # ── Save assistant message ──────────────────────────────────────
            assistant_msg = ChatMessage(
                id=uuid.uuid4(),
                session_id=session.id,
                role="assistant",
                content=final_text,
                actions_json=chart_calls if chart_calls else None,
            )
            db.add(assistant_msg)
            await db.commit()

            yield f"data: {json.dumps({'type': 'done'})}\n\n"

        except Exception as e:
            print(f"[analytics] Error: {e}")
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


# ── File-based SQL query endpoint (DuckDB pipeline) ────────────────────────

FILE_QUERY_SYSTEM_PROMPT = """You are an expert Data Analyst AI inside SheetAI.
The user has uploaded a spreadsheet file into a DuckDB database. The following tables are available:

{available_tables}

Primary table schema (first sheet = `{primary_table}`):
{schema}

Sample rows from `{primary_table}` (first 5):
{sample_rows}

When the user asks a question:
1. Write a SQL query using the correct table name(s) to answer it.
2. Write a clear, concise explanation of the answer.
3. If the user asks for a chart/graph/visualization, or if a chart would help illustrate the answer, include an Apache ECharts option configuration.

IMPORTANT RULES:
- Use the exact table names listed above. Column names are CASE-SENSITIVE.
- Use double quotes around column names that contain spaces or special characters (e.g., "Billed Amount").
- If the question is about a specific sheet (e.g. "components", "jobs"), use that table.
- Never make up data. Only query what exists in the listed tables.
- Format numbers nicely in the explanation, but keep raw numbers in chart data.
- Keep explanations short and professional.
- ALWAYS respond with ONLY valid JSON — no markdown, no prose outside the JSON.

CHART RULES (critical):
- ONLY include a chart when it genuinely helps visualize the answer.
- The chart "series[].data" field MUST contain the actual hardcoded values from the query result — NOT placeholders like [...] or "query result".
- Example of a correct bar chart for top 3 components:
  "chart": {{"title": {{"text": "Top 3 Components"}}, "xAxis": {{"type": "category", "data": ["Fuel pump", "Shut-off valve", "Fuel rail"]}}, "yAxis": {{"type": "value"}}, "series": [{{"type": "bar", "data": [82, 71, 67], "name": "Count"}}]}}
- Use vibrant colors: ['#6366f1', '#22c55e', '#f59e0b', '#3b82f6', '#ec4899', '#14b8a6'].
- Include tooltip, legend, and animation for a premium feel.
- For pie charts, use: "series": [{{"type": "pie", "data": [{{"name": "X", "value": 10}}, ...], "radius": "60%"}}]

Respond in this exact JSON format:
{{
  "sql": "SELECT ... FROM table_name ...",
  "explanation": "Here is the breakdown...",
  "chart": null
}}

If a chart is needed, replace null with a fully populated Apache ECharts option object with real hardcoded data.
"""


class FileQueryRequest(BaseModel):
    session_id: Optional[str] = None
    message: str
    schema_info: dict  # { columns: [{name, type}], rowCount, sampleRows }
    history: list[dict] = []  # prior messages [{role, content}]


class FileQueryResponse(BaseModel):
    session_id: str
    sql: str
    explanation: str
    chart: Optional[dict] = None


@router.post("/query", response_model=FileQueryResponse)
async def analytics_file_query(
    request: FileQueryRequest,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """
    Generate SQL + optional chart config for a user query against an uploaded file.
    The SQL is executed client-side in DuckDB WASM — this endpoint only generates it.
    """
    import traceback
    try:
        return await _analytics_file_query_inner(request, current_user, db)
    except Exception as e:
        traceback.print_exc()
        raise HTTPException(status_code=500, detail=f"{type(e).__name__}: {str(e)}")


async def _analytics_file_query_inner(
    request: FileQueryRequest,
    current_user: User,
    db: AsyncSession,
):
    client, model = _get_client()

    # Determine available tables
    available_tables_list: list[str] = request.schema_info.get("availableTables", ["user_data"])
    primary_table = available_tables_list[0] if available_tables_list else "user_data"
    all_sheets_schema: dict = request.schema_info.get("allSheetsSchema", {})

    # Build tables description — include columns for each table if we have them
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

    # Format primary table schema + sample for the prompt
    schema_text = "\n".join(
        f"  - {col['name']} ({col['type']})"
        for col in request.schema_info.get("columns", [])
    )
    sample_text = json.dumps(request.schema_info.get("sampleRows", [])[:5], indent=2, default=str)

    system_prompt = FILE_QUERY_SYSTEM_PROMPT.format(
        available_tables=tables_desc,
        primary_table=primary_table,
        schema=schema_text,
        sample_rows=sample_text,
    )

    # Get or create session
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

    # Save user message
    user_msg = ChatMessage(
        id=uuid.uuid4(),
        session_id=session.id,
        role="user",
        content=request.message,
    )
    db.add(user_msg)
    await db.flush()

    # Build messages for GPT
    messages = [{"role": "system", "content": system_prompt}]
    # Add history (last 10 messages for context)
    for h in request.history[-10:]:
        messages.append({"role": h["role"], "content": h["content"]})
    messages.append({"role": "user", "content": request.message})

    # Call GPT with JSON mode
    try:
        response = await client.chat.completions.create(
            model=model,
            messages=messages,
            temperature=0.1,
        )

        raw = response.choices[0].message.content or "{}"
        parsed = _extract_json(raw)
        if not isinstance(parsed, dict):
            parsed = {}

        sql = parsed.get("sql", "SELECT 'No SQL generated' as error")
        explanation = parsed.get("explanation", "I couldn't generate an answer.")
        chart = parsed.get("chart")

    except Exception as e:
        import traceback
        print(f"[analytics/query] ERROR: {e}")
        print(f"[analytics/query] Raw response was: {raw!r}")
        traceback.print_exc()
        sql = ""
        explanation = f"Sorry, I had trouble processing that: {str(e)}"
        chart = None

    # Save assistant message
    assistant_msg = ChatMessage(
        id=uuid.uuid4(),
        session_id=session.id,
        role="assistant",
        content=explanation,
        actions_json={"sql": sql, "chart": chart} if sql else None,
    )
    db.add(assistant_msg)
    await db.commit()

    return FileQueryResponse(
        session_id=str(session.id),
        sql=sql,
        explanation=explanation,
        chart=chart,
    )


# ── Dynamic suggestion chips endpoint ──────────────────────────────────────

class SuggestionsRequest(BaseModel):
    schema_info: dict  # { columns: [{name, type}], rowCount, sampleRows }


@router.post("/suggestions")
async def generate_suggestions(
    request: SuggestionsRequest,
    current_user: User = Depends(get_current_user),
):
    """
    Generate 4 contextual question suggestions based on the uploaded file's schema.
    Called once after a file is uploaded and parsed by DuckDB.
    """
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

        # Handle both { "suggestions": [...] } and direct array formats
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
