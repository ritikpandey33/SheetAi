from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware

from app.api.auth import router as auth_router
from app.api.projects import router as projects_router

app = FastAPI(title="SheetAI API", description="AI-first spreadsheet SaaS Backend")

# We will restrict this in production
origins = [
    "http://localhost:5173",
    "http://localhost:5174",
    "http://localhost:5175",
    "http://127.0.0.1:5173",
    "http://127.0.0.1:5174",
    "http://127.0.0.1:5175",
]

app.add_middleware(
    CORSMiddleware,
    allow_origins=origins,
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



@app.get("/health")
async def health_check():
    return {"status": "ok", "message": "SheetAI API is running"}
