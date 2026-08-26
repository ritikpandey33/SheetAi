# SheetAI — session guide

**SheetAI** is an AI-native spreadsheet workspace ("Cursor for spreadsheets"): upload a messy
file, talk to it in plain English, get clean, queryable data back at any scale. It sells
*labor* (it does the tedious work), not just answers.

## Start here every session
- **List `docs/problems/` first and read anything marked open.** These are active blockers and
  unfinished discussions — they outrank the work log. If one says "discuss before implementing",
  bring it to the user rather than starting to code.
- Read **`docs/project.md`** (what the product is) and the **latest file in
  `docs/work_progress/`** (what changed most recently) before working on the sheet architecture.
  Note the log is sorted by *filename*, so the newest work is not always last — skim the recent
  dates rather than trusting the tail.
- Doc map + how docs are organised: **`docs/README.md`**.

> **🟢 No open problem files (2026-08-26).** The write-path blocker is resolved: the AI now
> changes data by writing **SQL through `run_sql`**, and the enumerated write vocabulary is
> deleted (`docs/decisions.md` D22, which supersedes D21). Start from the latest work-progress
> entry: [`docs/work_progress/2026-08-26-sql-write-path.md`](docs/work_progress/2026-08-26-sql-write-path.md).
> Blob storage is **deleted** — every sheet is a Parquet base file + delta log, the Analytics
> page is gone, and the migration dropping `sheet_data`/`storage_mode` has been **applied**
> (`d3f9c1b7a204`; the DB is an empty slate apart from users + projects).
> **Known gap:** `api/ai.py` ends every turn with `validated["actions"] = []`, so formatting
> (`format_cells`, `highlight_rows_where`, `freeze_row`, …) never reaches the grid. The facade
> lane is unwired — see the latest work_progress entry.
> **The agentic layer is now unblocked** — agreed direction is LangChain **deepagents** on
> LangGraph for orchestration only, keeping `run_sql` as the general tool. All of this work is
> uncommitted, in the working tree.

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
  **Typecheck with `npx tsc -b` (or `-p tsconfig.app.json`), NEVER
  `-p tsconfig.json`** — the root config is `{"files": [], "references": [...]}`,
  so `tsc -p tsconfig.json` checks ZERO files and reports success no matter what
  is broken. That false green let a missing `export` reach the browser as a
  blank page on 2026-08-26.
- `backend/` — FastAPI + SQLAlchemy async + Supabase Postgres; DuckDB engine; Alembic. Python
  venv: `backend/.venv/Scripts/python.exe`. Sheet-AI model config in `backend/.env`
  (`SHEET_AI_PROVIDER`).
- **Current architecture:** imported sheets are stored as a columnar **Parquet base file + an
  append-only delta log** (not a JSONB blob); the grid is a **windowed renderer**; data writes
  go through **SQL → delta**, and only formatting uses the Univer facade. Details in
  `docs/architecture.md`.
- **The Analytics page works — don't touch it unless explicitly asked.**
