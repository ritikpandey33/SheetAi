"""
Product-knowledge reference for the Sheet page AI assistant.

The model calls the `get_product_help` action when the user asks about
SheetAI itself (supported files, capabilities, usage) instead of a data
operation. ai.py resolves the action server-side, feeds the matching
section(s) back to the model in a second round-trip, and the final answer
is composed from that reference — so this content is NEVER in the system
prompt and costs zero tokens on turns that don't ask product questions.

Content rules (same honesty contract as the action vocabulary):
  - Only describe what the app actually does today.
  - Unsupported features are listed explicitly under `limitations` —
    mirror the "NOT YET SUPPORTED — BE HONEST" section of the prompt.

If this reference ever grows large enough that returning whole sections
feels wasteful, add retrieval INSIDE get_product_help() — the action
interface the model uses must stay exactly the same.
"""

PRODUCT_HELP: dict[str, str] = {
    "overview": """\
SheetAI is an AI-powered spreadsheet workspace ("Cursor for spreadsheets").
You organize work into Projects (left sidebar). A project holds uploaded
files and the spreadsheets created from them. Every sheet has a built-in
AI Assistant panel (right side) that can read the sheet and edit it through
chat. There are three main areas:
- Sheet page: the spreadsheet editor with the AI Assistant panel.
- Analytics page: chat-driven data analysis over uploaded files (SQL + charts).
- Dashboard: templates (Medical Billing, Inventory, Invoice Tracker, CRM,
  HR Records, Expense Tracker) and recent files.
All changes to a sheet autosave automatically — the save status is shown in
the sheet header (Saved / Unsaved changes / Saving / Save failed-retrying).""",

    "file_uploads": """\
Supported file uploads, by location:
- Project upload (sidebar "Upload file"):
  - Excel (XLSX/XLS) and CSV: imported INSTANTLY as an editable spreadsheet
    — every workbook tab becomes a sheet tab, numbers stay numbers.
  - PDF: SheetAI detects the tables inside, shows a "Tables Detected"
    preview, and imports the tables you select as sheet tabs.
- Sheet AI Assistant attachments (paperclip in the chat): PDF, PNG, JPG,
  WEBP — up to 5 files. The document's content is extracted into the
  conversation so you can ask about it or have its data appended to the sheet.
- Analytics page uploads: XLSX, XLS, CSV, PDF, PNG, JPG — used for data
  analysis (SQL queries and charts), not for creating editable sheets.
Limits: spreadsheet imports are capped at 100,000 cells; formulas in
imported files arrive as their computed values. Exporting/downloading
sheets as XLSX/CSV is NOT supported yet.""",

    "ai_capabilities": """\
What the Sheet AI Assistant can do today:
- Answer questions about the current sheet — including EXACT totals,
  averages, counts, and lookups over the full data (it reads the real sheet,
  not just a sample).
- Edit cells and ranges, apply formulas, rename headers, clear ranges.
- Insert or delete rows and columns; rename the current sheet tab; create
  new sheet tabs; append rows of data (e.g. from an attached document).
- Bulk conditional operations across ALL rows: delete/update/clear/highlight
  rows matching a condition (equals, contains, greater/less than, empty…),
  delete named columns, delete empty columns.
- Sort data by any column, remove duplicate rows, format cells (bold,
  italic, underline, font/background color, font size), freeze the top
  rows, and merge cells.
- Every AI change that modifies the sheet gets an "Undo this change" button
  in the chat (and a Redo after undoing), backed by version snapshots.
- Conversations are saved per sheet; use the clock icon for history and
  "+ New" to start a fresh conversation.""",

    "limitations": """\
Not supported yet (the assistant will say so rather than pretend):
- Copying rows to another sheet.
- Number/date formats (currency symbols, percentages, date styles) and
  live conditional-formatting rules ("always color cells when X") — one-time
  highlights work fine.
- Charts inside the sheet (the Analytics page can create charts from files).
- Exporting/downloading sheets (XLSX/CSV export).
- Formulas inside imported Excel files (values are imported; formulas are
  not preserved).
Some of these are available manually through the spreadsheet toolbar above
the grid.""",

    "usage_flow": """\
Typical workflow:
1. Create a project (+ button in the sidebar) or pick a Dashboard template.
2. Upload a PDF to the project ("Upload file" in the project's menu).
3. Wait for parsing, then choose which detected tables to import — a new
   spreadsheet opens with one tab per table.
4. Edit directly in the grid (double-click a cell) or ask the AI Assistant:
   "delete rows where Status is Pending", "add a Total column with a
   formula", "highlight amounts over 1000"…
5. Attach a PDF/image in the chat to pull its data into the sheet
   ("append these invoices to my sheet").
6. Everything autosaves; each AI edit can be undone from the chat, and past
   conversations are in the history (clock icon).""",
}

_TOPIC_ALIASES = {
    "capabilities": "ai_capabilities",
    "actions": "ai_capabilities",
    "features": "ai_capabilities",
    "files": "file_uploads",
    "uploads": "file_uploads",
    "file_types": "file_uploads",
    "not_supported": "limitations",
    "unsupported": "limitations",
    "getting_started": "usage_flow",
    "how_to_use": "usage_flow",
}


def get_product_help(topics: list[str] | None = None) -> str:
    """Return the reference sections for the requested topics.

    Unknown or missing topics fall back to the FULL reference — at this size
    that is cheaper and more reliable than guessing which section fits.
    """
    resolved: list[str] = []
    for raw in topics or []:
        key = str(raw or "").strip().lower().replace(" ", "_").replace("-", "_")
        key = _TOPIC_ALIASES.get(key, key)
        if key in PRODUCT_HELP and key not in resolved:
            resolved.append(key)

    if not resolved:
        resolved = list(PRODUCT_HELP.keys())

    return "\n\n".join(f"### {name}\n{PRODUCT_HELP[name]}" for name in resolved)
