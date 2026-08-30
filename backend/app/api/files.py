import asyncio
import os
import shutil
import uuid
from fastapi import APIRouter, Depends, UploadFile, File as FastAPIFile, Form, BackgroundTasks, HTTPException
from pydantic import BaseModel
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.future import select
from typing import List, Optional

from app.api.auth import get_current_user
from app.db.session import AsyncSessionLocal, get_db
from app.db.models import User, Project, File, Sheet

from app.files.parsers import parse_pdf_to_markdown, parse_file_bytes_to_markdown
from app.files.sheet_builder import detect_tables, create_multi_sheet_snapshot
from app.files.ingest import (
    base_file_key,
    ingest_csv_to_base,
    ingest_rows_to_base,
    ingest_xlsx_to_base,
    xlsx_sheets,
)
from app.files.base_sheet import base_from_univer
from app.files.base_store import get_base_file_store
from app.db.cleanup import purge_file

router = APIRouter()


# ── Background Task ──────────────────────────────────────────────────────

async def process_file_task(file_id: str, file_path: str, project_id: str, user_id: str):
    """
    Parse PDF → detect tables → store preview metadata.
    Does NOT create sheets yet — waits for user selection.
    """
    async with AsyncSessionLocal() as db:
        try:
            # Mark as processing
            result = await db.execute(select(File).where(File.id == file_id))
            db_file = result.scalars().first()
            if not db_file:
                return
            db_file.parse_status = "processing"
            await db.commit()

            # Parse with LlamaParse
            markdown_text = await parse_pdf_to_markdown(file_path)

            # Detect tables
            tables = detect_tables(markdown_text)

            # Store results
            db_file.parsed_content = markdown_text
            db_file.table_metadata = tables
            db_file.parse_status = "tables_ready"
            await db.commit()

        except Exception as e:
            print(f"Error processing file {file_id}: {e}")
            await db.rollback()
            result = await db.execute(select(File).where(File.id == file_id))
            db_file = result.scalars().first()
            if db_file:
                db_file.parse_status = "failed"
                await db.commit()
        finally:
            if os.path.exists(file_path):
                try:
                    os.remove(file_path)
                except:
                    pass


# ── Upload ───────────────────────────────────────────────────────────────

@router.post("/upload")
async def upload_file(
    background_tasks: BackgroundTasks,
    file: UploadFile = FastAPIFile(...),
    project_id: str = Form(...),
    current_user: User = Depends(get_current_user)
):
    async with AsyncSessionLocal() as db:
        # Verify project belongs to user
        result = await db.execute(select(Project).where(Project.id == project_id, Project.user_id == current_user.id))
        project = result.scalars().first()

        if not project:
            raise HTTPException(status_code=404, detail="Project not found")

        # Save file locally for processing
        uploads_dir = "uploads"
        os.makedirs(uploads_dir, exist_ok=True)

        file_ext = os.path.splitext(file.filename)[1] if file.filename else ".pdf"
        temp_filename = f"{uuid.uuid4().hex}{file_ext}"
        file_path = os.path.join(uploads_dir, temp_filename)

        with open(file_path, "wb") as buffer:
            shutil.copyfileobj(file.file, buffer)

        # Create File record
        new_file = File(
            project_id=project.id,
            user_id=current_user.id,
            original_filename=file.filename or "unknown.pdf",
            file_type="pdf",
            storage_url=file_path,
            parse_status="pending"
        )
        db.add(new_file)
        await db.commit()
        await db.refresh(new_file)

        # Schedule processing task
        background_tasks.add_task(
            process_file_task,
            file_id=str(new_file.id),
            file_path=file_path,
            project_id=str(project.id),
            user_id=str(current_user.id)
        )

        return {
            "message": "File uploaded successfully. Processing started.",
            "file_id": str(new_file.id),
            "status": "pending"
        }


# ── Status & Preview ────────────────────────────────────────────────────

@router.get("/{file_id}/status")
async def get_file_status(
    file_id: str,
    current_user: User = Depends(get_current_user)
):
    async with AsyncSessionLocal() as db:
        result = await db.execute(select(File).where(File.id == file_id, File.user_id == current_user.id))
        db_file = result.scalars().first()

        if not db_file:
            raise HTTPException(status_code=404, detail="File not found")

        response = {
            "file_id": str(db_file.id),
            "status": db_file.parse_status,
            "original_filename": db_file.original_filename,
        }

        # Include table preview when tables are ready
        if db_file.parse_status == "tables_ready" and db_file.table_metadata:
            response["tables"] = db_file.table_metadata

        return response


# ── Create Sheets from Selection ─────────────────────────────────────────

class CreateSheetsRequest(BaseModel):
    selected_indices: List[int]


# ── Client-side spreadsheet import (XLSX/XLS/CSV) ────────────────────────
# The BROWSER parses the file with SheetJS and sends a ready-made Univer
# snapshot — no server parsing, no background task, no LlamaParse cost.
# Scales by design: the heavy work runs on each user's own machine.

MAX_IMPORT_CELLS = 10_000_000  # whole-snapshot autosave makes huge sheets pathological

class ImportSheetRequest(BaseModel):
    project_id: str
    filename: str
    file_type: str  # xlsx | xls | csv
    sheet_data: dict


def _count_snapshot_cells(sheet_data: dict) -> int:
    total = 0
    sheets = sheet_data.get("sheets")
    if isinstance(sheets, dict):
        for s in sheets.values():
            cd = s.get("cellData") if isinstance(s, dict) else None
            if isinstance(cd, dict):
                total += sum(len(r) for r in cd.values() if isinstance(r, dict))
    return total


@router.post("/import-sheet")
async def import_sheet(
    request: ImportSheetRequest,
    current_user: User = Depends(get_current_user),
):
    async with AsyncSessionLocal() as db:
        result = await db.execute(
            select(Project).where(
                Project.id == request.project_id, Project.user_id == current_user.id
            )
        )
        project = result.scalars().first()
        if not project:
            raise HTTPException(status_code=404, detail="Project not found")

        if request.file_type not in ("xlsx", "xls", "csv"):
            raise HTTPException(status_code=400, detail=f"Unsupported file type: {request.file_type}")

        sheets = request.sheet_data.get("sheets")
        order = request.sheet_data.get("sheetOrder")
        if not isinstance(sheets, dict) or not sheets or not isinstance(order, list):
            raise HTTPException(status_code=400, detail="Malformed sheet data")

        # Never trust the client's cap — enforce server-side too
        cells = _count_snapshot_cells(request.sheet_data)
        if cells > MAX_IMPORT_CELLS:
            raise HTTPException(
                status_code=413,
                detail=f"Spreadsheet too large: {cells:,} cells (limit {MAX_IMPORT_CELLS:,}).",
            )

        new_file = File(
            project_id=project.id,
            user_id=current_user.id,
            original_filename=request.filename,
            file_type=request.file_type,
            storage_url="client-import",  # parsed in the browser; no original stored
            parse_status="done",
        )
        db.add(new_file)
        await db.flush()

        base_name = request.filename.rsplit(".", 1)[0] or request.filename
        sheet_id = uuid.uuid4()
        base = await base_from_univer(sheet_id, request.sheet_data)
        new_sheet = Sheet(
            id=sheet_id,
            file_id=new_file.id,
            project_id=project.id,
            user_id=current_user.id,
            name=base_name,
            base_file_url=base["base_file_url"],
            base_row_count=base["row_count"],
            base_col_schema=base["columns"],
            row_count=base["row_count"],
            col_count=len(base["columns"]),
        )
        db.add(new_sheet)
        await db.commit()
        await db.refresh(new_sheet)

        return {
            "file_id": str(new_file.id),
            "sheet_id": str(new_sheet.id),
            "project_id": str(project.id),
            "sheet_count": len(sheets),
            "cell_count": cells,
        }


# ── Base-file import (Slice 1: the path that replaces the JSONB blob) ────
# The browser sends the RAW file; the server streams it into DuckDB and out as
# a Parquet base file with a stable __rowid. No whole-workbook JSON is ever
# built — that inflation (12 MB CSV -> 39 MB JSON -> one INSERT) is what makes
# large imports hang today.

@router.post("/import-base")
async def import_base(
    file: UploadFile = FastAPIFile(...),
    project_id: str = Form(...),
    current_user: User = Depends(get_current_user),
):
    filename = file.filename or "upload.csv"
    ext = filename.lower().rsplit(".", 1)[-1] if "." in filename else ""
    # One loader, a reader per file type. XLSX used to be parsed in the browser
    # and POSTed as JSON; calamine reads the file itself, faster and with the
    # same output (see ingest.py for the four readers that were measured).
    reader = {"csv": ingest_csv_to_base, "xlsx": ingest_xlsx_to_base,
              "xls": ingest_xlsx_to_base}.get(ext)
    if reader is None:
        raise HTTPException(
            status_code=400,
            detail="Upload a .csv, .xlsx or .xls file.",
        )

    async with AsyncSessionLocal() as db:
        result = await db.execute(
            select(Project).where(
                Project.id == project_id, Project.user_id == current_user.id
            )
        )
        project = result.scalars().first()
        if not project:
            raise HTTPException(status_code=404, detail="Project not found")

        uploads_dir = "uploads"
        os.makedirs(uploads_dir, exist_ok=True)
        tmp_src = os.path.join(uploads_dir, f"{uuid.uuid4().hex}.{ext}")

        try:
            # Stream to disk — never hold the upload in memory.
            with open(tmp_src, "wb") as buffer:
                shutil.copyfileobj(file.file, buffer)

            # A workbook is often SEVERAL tables, not one. A real upload here
            # carried SPARES, COMPONENTS and JOBS; importing only the first
            # silently discarded two thirds of it, and the user found out by
            # asking the AI where their other sheets had gone.
            #
            # Each tab becomes its own File + Sheet, because one Sheet is one
            # base file is one table — that is the data model, and it is also
            # what lets the AI join two of them later via attachments.
            src_abs = os.path.abspath(tmp_src)
            if ext == "csv":
                tables = [(None, None)]          # one table, read by the reader
            else:
                tables = [(name, (headers, rows))
                          for name, headers, rows in
                          await asyncio.to_thread(xlsx_sheets, src_abs)]
                if not tables:
                    raise HTTPException(
                        status_code=400,
                        detail="That workbook has no readable sheets.",
                    )

            stem = filename.rsplit(".", 1)[0] or filename
            created = []

            for tab_name, table in tables:
                sheet_id = uuid.uuid4()
                tmp_parquet = os.path.join(uploads_dir, f"{uuid.uuid4().hex}.parquet")
                try:
                    # CPU-bound and multi-second on large files: keep it off the
                    # event loop or it stalls every other request on this worker.
                    if table is None:
                        info = await asyncio.to_thread(
                            reader, src_abs, os.path.abspath(tmp_parquet)
                        )
                    else:
                        headers, rows = table
                        info = await asyncio.to_thread(
                            ingest_rows_to_base, headers, rows,
                            os.path.abspath(tmp_parquet),
                        )
                    base_url = await asyncio.to_thread(
                        get_base_file_store().put, tmp_parquet,
                        base_file_key(sheet_id),
                    )
                finally:
                    if os.path.exists(tmp_parquet):
                        try:
                            os.remove(tmp_parquet)
                        except OSError:
                            pass

                # One File row per tab. The sidebar lists files, so a workbook
                # imported as a single File would hide every tab but the first
                # behind a row the user cannot expand.
                label = stem if tab_name is None else f"{stem} - {tab_name}"
                new_file = File(
                    project_id=project.id,
                    user_id=current_user.id,
                    original_filename=(
                        filename if tab_name is None else f"{filename} [{tab_name}]"
                    ),
                    file_type=ext,
                    storage_url=base_url,
                    parse_status="done",
                )
                db.add(new_file)
                await db.flush()

                db.add(Sheet(
                    id=sheet_id,
                    file_id=new_file.id,
                    project_id=project.id,
                    user_id=current_user.id,
                    name=label,
                    base_file_url=base_url,
                    base_row_count=info["row_count"],
                    base_col_schema=info["columns"],
                    row_count=info["row_count"],
                    col_count=len(info["columns"]),
                ))
                created.append({
                    "file_id": str(new_file.id),
                    "sheet_id": str(sheet_id),
                    "name": label,
                    "row_count": info["row_count"],
                    "columns": [c["name"] for c in info["columns"]],
                })

            await db.commit()

            first = created[0]
            return {
                # The first sheet, so existing callers that navigate straight to
                # `sheet_id` keep working unchanged.
                "file_id": first["file_id"],
                "sheet_id": first["sheet_id"],
                "project_id": str(project.id),
                "row_count": first["row_count"],
                "columns": first["columns"],
                # Every tab that was imported. One entry for a CSV.
                "sheets": created,
                "ingest_ms": info["build_ms"],
                "base_bytes": info["bytes"],
                "sheet_count": len(created),
            }
        except HTTPException:
            raise
        except Exception as e:
            print(f"[import-base] Failed for {filename}: {e}")
            raise HTTPException(status_code=500, detail=f"Import failed: {e}")
        finally:
            # Per-tab parquet files are cleaned up inside the loop; only the
            # uploaded source is left to remove here.
            if os.path.exists(tmp_src):
                try:
                    os.remove(tmp_src)
                except OSError:
                    pass


@router.post("/{file_id}/create-sheets")
async def create_sheets_from_selection(
    file_id: str,
    request: CreateSheetsRequest,
    current_user: User = Depends(get_current_user),
):
    async with AsyncSessionLocal() as db:
        result = await db.execute(
            select(File).where(File.id == file_id, File.user_id == current_user.id)
        )
        db_file = result.scalars().first()

        if not db_file:
            raise HTTPException(status_code=404, detail="File not found")

        if db_file.parse_status != "tables_ready":
            raise HTTPException(status_code=400, detail=f"File is not ready for sheet creation (status: {db_file.parse_status})")

        if not db_file.parsed_content:
            raise HTTPException(status_code=400, detail="No parsed content available")

        if not request.selected_indices:
            raise HTTPException(status_code=400, detail="No tables selected")

        # Build multi-sheet workbook from selected tables
        univer_json = create_multi_sheet_snapshot(
            db_file.parsed_content,
            selected_indices=request.selected_indices,
        )

        # Extracted tables become a base file like every other sheet, so the
        # AI can query and edit them with SQL. Only the FIRST selected table
        # becomes the sheet's data — a base file is one table, by definition.
        sheet_id = uuid.uuid4()
        base = await base_from_univer(sheet_id, univer_json)

        new_sheet = Sheet(
            id=sheet_id,
            file_id=file_id,
            project_id=db_file.project_id,
            user_id=current_user.id,
            name=db_file.original_filename.replace(".pdf", ""),
            base_file_url=base["base_file_url"],
            base_row_count=base["row_count"],
            base_col_schema=base["columns"],
            row_count=base["row_count"],
            col_count=len(base["columns"]),
        )
        db.add(new_sheet)

        # Mark file as done
        db_file.parse_status = "done"
        await db.commit()
        await db.refresh(new_sheet)

        return {
            "sheet_id": str(new_sheet.id),
            # project_id lets the frontend navigate straight to the new sheet
            # instead of scanning a possibly-stale projects list for the file
            "project_id": str(db_file.project_id),
            "message": f"Created workbook with {len(request.selected_indices)} sheet(s)",
            "sheet_count": len(request.selected_indices),
        }


# ── Re-process File ──────────────────────────────────────────────────────

@router.post("/{file_id}/reprocess")
async def reprocess_file(
    file_id: str,
    background_tasks: BackgroundTasks,
    current_user: User = Depends(get_current_user),
):
    async with AsyncSessionLocal() as db:
        result = await db.execute(
            select(File).where(File.id == file_id, File.user_id == current_user.id)
        )
        db_file = result.scalars().first()

        if not db_file:
            raise HTTPException(status_code=404, detail="File not found")

        # Delete existing sheets for this file
        existing_sheets = await db.execute(
            select(Sheet).where(Sheet.file_id == file_id)
        )
        for sheet in existing_sheets.scalars().all():
            await db.delete(sheet)

        # Reset file state
        db_file.parse_status = "pending"
        db_file.parsed_content = None
        db_file.table_metadata = None
        await db.commit()

        # Re-parse if the file still exists on disk
        if db_file.storage_url and os.path.exists(db_file.storage_url):
            background_tasks.add_task(
                process_file_task,
                file_id=str(db_file.id),
                file_path=db_file.storage_url,
                project_id=str(db_file.project_id),
                user_id=str(current_user.id),
            )
            return {"message": "Re-processing started", "status": "pending"}
        else:
            db_file.parse_status = "failed"
            await db.commit()
            raise HTTPException(
                status_code=400,
                detail="Original file no longer available. Please re-upload.",
            )


# ── Chat File Extraction ─────────────────────────────────────────────────

@router.post("/extract-for-chat")
async def extract_for_chat(
    files: List[UploadFile] = FastAPIFile(...),
    current_user: User = Depends(get_current_user),
):
    """
    Extract text/tables from one or more uploaded files for use as AI chat context.

    - All files are processed IN PARALLEL via asyncio.gather
    - Returns a combined markdown string to be prepended to the user's chat message
    - No DB writes, no background tasks — synchronous HTTP response
    - Supports PDF, PNG, JPG, JPEG (anything LlamaParse accepts)
    """
    if not files:
        raise HTTPException(status_code=400, detail="No files provided")

    # Cap at 5 files per request to avoid abuse
    if len(files) > 5:
        raise HTTPException(status_code=400, detail="Maximum 5 files per chat message")

    async def extract_single(file: UploadFile) -> tuple[str, str]:
        """Read file bytes and extract markdown. Returns (filename, markdown)."""
        file_bytes = await file.read()
        filename = file.filename or "document"

        # Basic size guard — 50MB max per file
        if len(file_bytes) > 50 * 1024 * 1024:
            return filename, f"[File too large to process: {filename}]"

        try:
            markdown = await parse_file_bytes_to_markdown(file_bytes, filename)
            return filename, markdown if markdown.strip() else f"[No extractable content found in {filename}]"
        except Exception as e:
            print(f"[extract-for-chat] Failed to parse {filename}: {e}")
            return filename, f"[Failed to extract content from {filename}]"

    # Extract all files in parallel
    results = await asyncio.gather(*[extract_single(f) for f in files])

    # Combine into a single context block
    parts = []
    for i, (filename, markdown) in enumerate(results):
        header = f"[Attached Document {i + 1}: {filename}]" if len(results) > 1 else f"[Attached Document: {filename}]"
        parts.append(f"{header}\n{markdown}")

    combined_markdown = "\n\n---\n\n".join(parts)

    return {"markdown": combined_markdown, "file_count": len(results)}


# ── Delete ───────────────────────────────────────────────────────────────

@router.delete("/{file_id}")
async def delete_file(
    file_id: str,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """Delete an uploaded file and the sheet(s) built from it.

    A workspace you cannot clear out is one people stop trusting with real
    files: the only way to undo a bad upload was to delete the whole project.

    This removes the sheet, its delta log, its chat history and its Parquet
    base file. There is no soft delete and no trash — see the confirmation in
    the UI, which is where the "are you sure" belongs.
    """
    result = await db.execute(
        select(File).where(File.id == file_id, File.user_id == current_user.id)
    )
    db_file = result.scalars().first()
    if not db_file:
        raise HTTPException(status_code=404, detail="File not found")

    name = db_file.original_filename
    sheets = await purge_file(db, db_file)
    await db.commit()
    return {"deleted": True, "filename": name, "sheets_deleted": sheets}
