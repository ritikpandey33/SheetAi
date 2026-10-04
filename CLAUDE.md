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

> **▶ NEXT SESSION STARTS WITH DEPLOYMENT (the user's decision, 2026-10-05) — before any
> feature.** Frontend on Vercel; backend on an always-on server with a disk (Railway / Render /
> Fly.io / VPS), NOT Vercel functions; database stays on Supabase. Plan and the reasons:
> `docs/plans/2026-10-05-deployment.md`. Nothing for it is written yet (no Dockerfile).
>
> **⏸ Paused 2026-10-05. Read `docs/work_progress/2026-10-05-handoff-where-we-stopped.md`
> first** — what was built 1-4 Oct, what the user has and has not tested, the problems found,
> and what is open. Work is on branch `new-frame` (pushed), not yet merged into `main`.
>
> **🟢 No open problem files (2026-10-03).** The attachment-replay bug and the dead
> `transforms.py` were both fixed; the lessons are in `docs/decisions.md`.
> **Current work: pipeline workflows** — a file arrives, is cleaned and checked, and lands in a
> target sheet in the target's format. Plan: `docs/plans/2026-10-01-workflows-pipeline.md`.
> Built (branch `workflows-pipeline`): the run engine, the Workflows page at `/workflows`,
> PDF/image sources, plain-English rules, email intake; start from
> [`docs/work_progress/2026-10-02-email-intake.md`](docs/work_progress/2026-10-02-email-intake.md).
> Email reads `INBOX_IMAP_USER` / `INBOX_IMAP_PASSWORD` from `backend/.env` (a throwaway Gmail)
> and routes mail by SENDER, not by a `+tag`. **An email goes to EVERY workflow that lists
> its sender, in every account (D27)**, one record per workflow; verified on real mail 2026-10-04.
> Which workflow READS each attachment is one routing call per account (`app/inbox/router.py`,
> D28): workflow cards, a no-model shortlist, then one decision; tested end to end 2026-10-04.
> **State of the code:** every sheet is a Parquet base file + delta log; the AI reads and writes
> through `run_sql` (D22); the agentic layer is built on **pydantic-ai** (`app/ai/agent.py`),
> not LangChain; formatting is stored as rules. The DB is at migration `a3e8d5b1c704`.
> **Workflows full build: every page from the mockups is built (2026-10-04)** — plan
> `docs/plans/2026-10-04-workflow-full-build.md`: run page (D26), assistant panel, create by
> chat (D29, `/workflows/new`), activity log, overview charts, reconciliation (D30), supplier
> upload links (D31, public `/u/:token`). **What was knowingly skipped is in
> `docs/plans/left-for-later.md` — read it before promising a feature exists.**
> **Chat streams (D25):** `/api/ai/chat/stream`, thinking via OpenAI's Responses API;
> verified end to end against the backend, not yet in a browser.
> **Formatting has no undo** (only data deltas do); header-row formatting was never painted until 2026-10-03.
> **Never verified in a browser:** the sheet-only toolbar button, the hide-sidebar button, the
> restyled assistant panel (suggestions, context card) and the removed "Number stored as text"
> marks (2026-10-03, later); drag-and-drop attachments, the `@` menu. The new app frame itself
> was seen working by the user on 2026-10-03.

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
