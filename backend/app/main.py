import logging

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware
from fastapi.middleware.gzip import GZipMiddleware

# uvicorn only configures its own loggers; without this, every app-level
# logger.info (version storage decisions, restore timings) goes nowhere.
logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s: %(message)s")

from app.api.auth import router as auth_router
from app.api.projects import router as projects_router

app = FastAPI(title="SheetAI API", description="AI-first spreadsheet SaaS Backend")

# In development the Vite proxy eliminates CORS entirely (all requests look same-origin).
# These explicit origins are for production / direct-API access scenarios.
# NOTE: Cannot use ["*"] with allow_credentials=True (CORS spec restriction).
app.add_middleware(
    CORSMiddleware,
    allow_origins=[
        "http://localhost:5173",
        "http://127.0.0.1:5173",
        "http://localhost:3000",
        "http://127.0.0.1:3000",
    ],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

# A 6k-row sheet is ~4MB as JSON but ~400KB gzipped — without this, every
# sheet load/undo-refresh ships the uncompressed 4MB. Level 6: good ratio,
# ~100ms on a 4MB body. (Order note: added last = runs first on responses.)
app.add_middleware(GZipMiddleware, minimum_size=1024, compresslevel=6)

app.include_router(auth_router, prefix="/api/auth", tags=["Auth"])
app.include_router(projects_router, prefix="/api/projects", tags=["Projects"])

from app.api.files import router as files_router
app.include_router(files_router, prefix="/api/files", tags=["Files"])

from app.api.sheets import router as sheets_router
app.include_router(sheets_router, prefix="/api/sheets", tags=["Sheets"])

from app.api.ai import router as ai_router
app.include_router(ai_router, prefix="/api/ai", tags=["AI"])

from app.api.chat import router as chat_router
app.include_router(chat_router, prefix="/api/chat", tags=["Chat"])

# Saved cleaning sequences, replayable on a new file. Their own router because
# a workflow outlives the sheet it was built from.
from app.api.workflows import router as workflows_router
app.include_router(workflows_router, prefix="/api/workflows", tags=["Workflows"])

# Pipeline runs: a file through a workflow. Two routers because a run is
# started under its workflow but then lives on its own.
from app.api.workflow_runs import router as runs_router, workflow_router as workflow_runs_router
app.include_router(workflow_runs_router, prefix="/api/workflows", tags=["Workflows"])
app.include_router(runs_router, prefix="/api/workflow-runs", tags=["Workflows"])

# Upload links: a supplier sends a file to one workflow without an account.
# `public_router` is the only API reachable without signing in besides auth.
from app.api.upload_links import workflow_router as links_router, public_router as public_upload_router
app.include_router(links_router, prefix="/api/workflows", tags=["Workflows"])
app.include_router(public_upload_router, prefix="/api/public/upload", tags=["Public"])

# Reconciliations: two sheets compared by a key, run whenever opened.
from app.api.reconciliations import router as reconciliations_router
app.include_router(reconciliations_router, prefix="/api/reconciliations", tags=["Workflows"])

# Building a workflow by describing it: chat -> draft -> tried on an example.
from app.api.workflow_builder import router as workflow_builder_router
app.include_router(workflow_builder_router, prefix="/api/workflow-builder", tags=["Workflows"])

# The activity log: every event, read back from runs and emails.
from app.api.workflow_activity import router as workflow_activity_router
app.include_router(workflow_activity_router, prefix="/api/workflow-activity", tags=["Workflows"])

# The assistant on the workflow screens: read-only answers from live state.
from app.api.workflow_assistant import router as workflow_assistant_router
app.include_router(workflow_assistant_router, prefix="/api/workflow-assistant", tags=["Workflows"])

# Email intake: a workflow's own address, read from one IMAP mailbox.
from app.api.inbox import router as inbox_router, workflow_router as workflow_inbox_router
app.include_router(workflow_inbox_router, prefix="/api/workflows", tags=["Workflows"])
app.include_router(inbox_router, prefix="/api/inbox", tags=["Inbox"])


@app.on_event("startup")
async def _start_inbox_polling():
    """Poll the workflow mailbox in the background — only when one is
    configured, so a fresh checkout without credentials starts as before."""
    import asyncio
    from app.api.inbox import poll_forever
    from app.inbox.imap import config_from_env

    if config_from_env() is not None:
        app.state.inbox_task = asyncio.create_task(poll_forever())


@app.get("/health")
async def health_check():
    return {"status": "ok", "message": "SheetAI API is running"}
