from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware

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

from app.api.analytics import router as analytics_router
app.include_router(analytics_router, prefix="/api/analytics", tags=["Analytics"])


@app.get("/health")
async def health_check():
    return {"status": "ok", "message": "SheetAI API is running"}
