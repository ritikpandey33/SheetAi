"""
Create a BASE-FILE sheet from data that did not come from an uploaded file.

Uploaded CSV/XLSX already takes the fast path (`ingest_csv_to_base` straight
from the upload stream). Everything else — templates, PDF extractions,
browser-parsed imports — used to be stored as a Univer JSON blob in
`sheets.sheet_data`, which meant two storage models, two read paths, and two
write paths for the same product surface. The blob half could not be queried
with SQL, so the AI could not edit those sheets at all once writes became
generated SQL (D22).

This module is the bridge that let the blob mode be deleted: convert once, at
creation, and every sheet in the product is a Parquet base + delta log.
"""
from __future__ import annotations

import asyncio
import os
import uuid
from typing import Any

from app.files.base_store import get_base_file_store
from app.files.ingest import (
    base_file_key,
    ingest_rows_to_base,
    univer_to_rows,
)

_WORK_DIR = "uploads"


def _build(sheet_id: uuid.UUID, headers: list[str], rows: list[list[str]]) -> dict:
    """Blocking half: rows -> Parquet -> object store. Runs in a thread."""
    os.makedirs(_WORK_DIR, exist_ok=True)
    tmp_parquet = os.path.join(_WORK_DIR, f"{uuid.uuid4().hex}.parquet")
    try:
        info = ingest_rows_to_base(headers, rows, tmp_parquet)
        url = get_base_file_store().put(tmp_parquet, base_file_key(sheet_id))
        return {
            "base_file_url": url,
            "row_count": info["row_count"],
            "columns": info["columns"],
        }
    finally:
        if os.path.exists(tmp_parquet):
            os.remove(tmp_parquet)


async def base_from_rows(
    sheet_id: uuid.UUID, headers: list[str], rows: list[list[str]]
) -> dict:
    """Build a base file from headers + rows.

    Returns the fields a `Sheet` row needs: `base_file_url`, `row_count`,
    `columns`. Parquet encoding is CPU-bound, so it is kept off the event loop.
    """
    return await asyncio.to_thread(_build, sheet_id, headers, rows)


async def base_from_univer(sheet_id: uuid.UUID, sheet_data: Any) -> dict:
    """Build a base file from a Univer snapshot (template, PDF, client import).

    An empty snapshot still yields a valid sheet — one placeholder column, zero
    rows — because a sheet with no base file would fall back to a storage mode
    that no longer exists.
    """
    headers, rows = await asyncio.to_thread(univer_to_rows, sheet_data)
    if not headers:
        headers, rows = ["Column 1"], []
    return await base_from_rows(sheet_id, headers, rows)
