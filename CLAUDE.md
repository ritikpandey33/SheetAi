# SheetAI — session guide

**SheetAI** is an AI-native spreadsheet workspace ("Cursor for spreadsheets"): upload a messy
file, talk to it in plain English, get clean, queryable data back at any scale. It sells
*labor* (it does the tedious work), not just answers.

## Start here every session
- Read **`docs/project.md`** (what the product is) and the **latest file in
  `docs/work_progress/`** (what changed most recently) before working on the sheet architecture.
- Doc map + how docs are organised: **`docs/README.md`**.

## Keep the docs current — standing rule (don't wait to be asked)
When you change the product, the design, or fix a problem, update the matching doc **in the same
session**, per the maintenance rules in `docs/README.md`. In short:
- Ship/change a capability → flip its status tag in `docs/project.md` + `docs/architecture.md`.
- Make or reverse a decision → append to `docs/decisions.md` (never wipe; add reversals).
- Learn something painful → add a scar to `docs/decisions.md`.
- Finish a chunk of work → add a dated `docs/work_progress/` file (old → new workflow).
- Investigate a problem → add a `docs/problems/` file; on resolution, fold the lesson into
  `docs/decisions.md`, then delete the problem file.
- **Code wins over docs** when they disagree — fix the doc. Never mark something built that isn't.

## Repo orientation
- `frontend/` — React/Vite/TS + Univer (windowed grid) + Zustand.
- `backend/` — FastAPI + SQLAlchemy async + Supabase Postgres; DuckDB engine; Alembic. Python
  venv: `backend/.venv/Scripts/python.exe`. Sheet-AI model config in `backend/.env`
  (`SHEET_AI_PROVIDER`).
- **Current architecture:** imported sheets are stored as a columnar **Parquet base file + an
  append-only delta log** (not a JSONB blob); the grid is a **windowed renderer**; data writes
  go through **SQL → delta**, and only formatting uses the Univer facade. Details in
  `docs/architecture.md`.
- **The Analytics page works — don't touch it unless explicitly asked.**
