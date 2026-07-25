"""
Shared SheetVersion creation with the 50-per-sheet retention cap and
checkpoint+delta storage (see app/db/sheet_delta.py for the delta format).

Used by: ai.py (pre-AI-change snapshot), sheets.py restore (pre-restore
snapshot → makes undo redoable), sheets.py PATCH (throttled manual-edit
checkpoints).

Storage policy per new version:
  - first version of a sheet, or every CHECKPOINT_INTERVAL-th → FULL snapshot
  - otherwise a delta vs the previous version's materialized state, UNLESS
    the delta doesn't pay for itself (> DELTA_MAX_RATIO of the full state's
    serialized bytes — sorts/mass deletes abort the diff early) or the
    write-time self-check fails — then FULL. Worst case is always the old
    full-snapshot behavior, never a corrupt chain.

Latency design (the DB is cloud Supabase — round-trips and payload transfer
dominate, not CPU):
  - version states are IMMUTABLE per version id → an in-process LRU cache of
    canonical-JSON states makes the common case (diff against the version we
    just wrote) require NO payload download at all
  - queries that only need kind/base/chain markers select those via JSONB
    operators instead of pulling multi-MB payloads
  - materializing a delta chain costs at most 2 queries (metadata walk +
    batched payload fetch), not one query per chain link
"""
import json
import logging
import time
import uuid
from collections import OrderedDict
from typing import Any, Dict, List, Optional, Tuple

from sqlalchemy import delete as sa_delete, func, update as sa_update
from sqlalchemy.future import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.models import Sheet, SheetVersion
from app.db.sheet_delta import (
    DELTA_KIND,
    SheetVersionCorruptError,
    apply_delta,
    canonical_json,
    checksum_of_canonical,
    compute_delta,
    is_delta,
    _strict_eq,
)

logger = logging.getLogger(__name__)

MAX_VERSIONS_PER_SHEET = 50
CHECKPOINT_INTERVAL = 10  # every ~10th version is a full snapshot
DELTA_MAX_RATIO = 0.5  # delta bytes above this fraction of full bytes → store full
# Cycle/corruption guard for chain walks; chains are ≤ CHECKPOINT_INTERVAL by
# construction, so anything longer means broken chain pointers.
MAX_MATERIALIZE_CHAIN = CHECKPOINT_INTERVAL + 5

# ── Immutable-state cache ────────────────────────────────────────────────────
# version id → canonical JSON of the state that version represents. A version
# row's STATE never changes once written (eviction may rewrite delta→full,
# but that's the same state), so entries never need invalidation. Strings,
# not dicts: ~4MB per 6k-row sheet, bounded memory, and loads() on hit is
# ~100ms vs ~2s for downloading the payload from cloud Postgres.
_STATE_CACHE: "OrderedDict[uuid.UUID, str]" = OrderedDict()
_STATE_CACHE_MAX = 16


def _cache_put(version_id: uuid.UUID, canonical: str) -> None:
    _STATE_CACHE[version_id] = canonical
    _STATE_CACHE.move_to_end(version_id)
    while len(_STATE_CACHE) > _STATE_CACHE_MAX:
        _STATE_CACHE.popitem(last=False)


def _cache_get(version_id: uuid.UUID) -> Optional[Dict[str, Any]]:
    canonical = _STATE_CACHE.get(version_id)
    if canonical is None:
        return None
    _STATE_CACHE.move_to_end(version_id)
    return json.loads(canonical)


# ── Slim metadata access (no payload transfer) ───────────────────────────────

_KIND = SheetVersion.sheet_data.op("->>")("__kind")
_BASE = SheetVersion.sheet_data.op("->>")("base")
_CHAIN = SheetVersion.sheet_data.op("->>")("chain")


async def _fetch_payloads(
    db: AsyncSession, ids: List[uuid.UUID]
) -> Dict[uuid.UUID, Any]:
    result = await db.execute(
        select(SheetVersion.id, SheetVersion.sheet_data).where(SheetVersion.id.in_(ids))
    )
    return {row[0]: row[1] for row in result.all()}


async def materialize_version(db: AsyncSession, version_id: uuid.UUID) -> Dict[str, Any]:
    """Reconstruct the full workbook state a version represents.

    Cache hit → no DB access. Full snapshot → one payload fetch. Delta →
    one metadata query (walk the base chain to the nearest full ancestor or
    cached state), then one batched payload fetch, applying forward with
    every delta's checksum verified. Raises SheetVersionCorruptError on
    missing rows, cycles, or checksum mismatch — callers must treat that as
    a hard failure, never fall back to a possibly-wrong state.
    """
    t0 = time.perf_counter()
    cached = _cache_get(version_id)
    if cached is not None:
        logger.info("materialize %s: cache hit (%.0fms)", version_id, (time.perf_counter() - t0) * 1000)
        return cached

    meta_result = await db.execute(
        select(SheetVersion.sheet_id, _KIND, _BASE).where(SheetVersion.id == version_id)
    )
    meta_row = meta_result.first()
    if meta_row is None:
        raise SheetVersionCorruptError(f"version {version_id} does not exist")
    sheet_id, kind, base = meta_row

    if kind != DELTA_KIND:
        payloads = await _fetch_payloads(db, [version_id])
        state = payloads[version_id]
        _cache_put(version_id, canonical_json(state))
        logger.info("materialize %s: full snapshot (%.0fms)", version_id, (time.perf_counter() - t0) * 1000)
        return state

    # Delta: one small query for ALL of this sheet's version markers, then
    # walk the base pointers in memory.
    meta_result = await db.execute(
        select(SheetVersion.id, _KIND, _BASE).where(SheetVersion.sheet_id == sheet_id)
    )
    meta = {row[0]: (row[1], row[2]) for row in meta_result.all()}

    chain: List[uuid.UUID] = [version_id]  # deltas, newest first
    start_state: Optional[Dict[str, Any]] = None
    ancestor: Optional[uuid.UUID] = None
    current_base = base
    seen = {version_id}
    while True:
        if len(chain) > MAX_MATERIALIZE_CHAIN:
            raise SheetVersionCorruptError(
                f"version chain longer than {MAX_MATERIALIZE_CHAIN} — broken chain pointers"
            )
        try:
            base_id = uuid.UUID(current_base)
        except (TypeError, ValueError):
            raise SheetVersionCorruptError("delta payload has no valid base pointer")
        if base_id in seen:
            raise SheetVersionCorruptError("version chain contains a cycle")
        seen.add(base_id)
        start_state = _cache_get(base_id)
        if start_state is not None:
            break
        if base_id not in meta:
            raise SheetVersionCorruptError(
                f"base version {base_id} is missing (orphaned delta)"
            )
        base_kind, base_base = meta[base_id]
        if base_kind != DELTA_KIND:
            ancestor = base_id
            break
        chain.append(base_id)
        current_base = base_base

    needed = list(chain) + ([ancestor] if ancestor is not None else [])
    payloads = await _fetch_payloads(db, needed)
    if len(payloads) != len(needed):
        missing = set(needed) - set(payloads)
        raise SheetVersionCorruptError(f"version rows vanished mid-walk: {missing}")

    state = payloads[ancestor] if ancestor is not None else start_state
    for vid in reversed(chain):
        delta_payload = payloads[vid]
        state = apply_delta(state, delta_payload)
        canonical = canonical_json(state)
        if checksum_of_canonical(canonical) != delta_payload.get("checksum"):
            raise SheetVersionCorruptError(
                f"checksum mismatch materializing {vid} — refusing to trust this chain"
            )
        _cache_put(vid, canonical)
    logger.info(
        "materialize %s: chain of %d applied (%.0fms)",
        version_id, len(chain), (time.perf_counter() - t0) * 1000,
    )
    return state


async def _build_payload(
    db: AsyncSession, sheet: Sheet, new_state: Dict[str, Any], new_canonical: str
) -> Any:
    """Decide full vs delta for the new version's sheet_data."""
    prev_result = await db.execute(
        select(SheetVersion.id, _KIND, _CHAIN)
        .where(SheetVersion.sheet_id == sheet.id)
        .order_by(SheetVersion.created_at.desc())
        .limit(1)
    )
    prev = prev_result.first()
    if prev is None:
        return new_state  # first version → full
    prev_id, prev_kind, prev_chain_raw = prev
    prev_chain = int(prev_chain_raw) if prev_kind == DELTA_KIND and prev_chain_raw else 0

    if prev_chain + 1 >= CHECKPOINT_INTERVAL:
        logger.info("sheet_version sheet=%s storing full (checkpoint)", sheet.id)
        return new_state

    try:
        prev_state = await materialize_version(db, prev_id)
        full_size = len(new_canonical.encode("utf-8"))
        delta = compute_delta(
            prev_state,
            new_state,
            base_id=str(prev_id),
            chain=prev_chain + 1,
            checksum=checksum_of_canonical(new_canonical),
            max_bytes=int(DELTA_MAX_RATIO * full_size),
        )
        if delta is None:
            logger.info(
                "sheet_version sheet=%s change too large for a delta — storing full",
                sheet.id,
            )
            return new_state
        # Write-time self-check: applying the delta must reproduce new_state
        # EXACTLY (strict equality matches canonical-JSON semantics; catches
        # inexpressible states so they degrade instead of corrupting).
        if not _strict_eq(apply_delta(prev_state, delta), new_state):
            logger.warning(
                "sheet_version sheet=%s delta self-check failed — storing full",
                sheet.id,
            )
            return new_state
        delta_size = len(canonical_json(delta).encode("utf-8"))
        logger.info(
            "sheet_version sheet=%s storing delta chain=%d ratio=%.3f (%dB vs %dB full)",
            sheet.id, prev_chain + 1, delta_size / full_size, delta_size, full_size,
        )
        return delta
    except SheetVersionCorruptError as exc:
        # Broken existing chain must not block new snapshots; a new full
        # starts a healthy chain. The broken rows still fail loudly if
        # someone tries to restore them.
        logger.error(
            "sheet_version sheet=%s previous chain corrupt (%s) — storing full",
            sheet.id, exc,
        )
        return new_state


async def create_sheet_version(
    db: AsyncSession,
    sheet: Sheet,
    message_id: Optional[uuid.UUID] = None,
) -> Optional[SheetVersion]:
    """Snapshot the sheet's CURRENT sheet_data as a SheetVersion.

    Enforces the retention cap (oldest evicted; a delta left at the new
    chain head is materialized into a full first so it's never orphaned).
    Returns the new version (flushed, not committed) or None if the sheet
    has no data to snapshot.
    """
    if not sheet.sheet_data:
        return None
    t0 = time.perf_counter()

    count_result = await db.execute(
        select(func.count(SheetVersion.id)).where(SheetVersion.sheet_id == sheet.id)
    )
    count = count_result.scalar() or 0

    if count >= MAX_VERSIONS_PER_SHEET:
        surplus = count - (MAX_VERSIONS_PER_SHEET - 1)
        oldest_result = await db.execute(
            select(SheetVersion.id, _KIND)
            .where(SheetVersion.sheet_id == sheet.id)
            .order_by(SheetVersion.created_at.asc())
            .limit(surplus + 1)  # +1: the oldest SURVIVOR, to un-orphan it
        )
        rows = oldest_result.all()
        doomed = [row[0] for row in rows[:surplus]]
        survivor = rows[surplus] if len(rows) > surplus else None
        # Eviction integrity: the survivor's base chain runs through the
        # doomed rows — materialize it into a full BEFORE they're deleted.
        if survivor is not None and survivor[1] == DELTA_KIND:
            survivor_state = await materialize_version(db, survivor[0])
            await db.execute(
                sa_update(SheetVersion)
                .where(SheetVersion.id == survivor[0])
                .values(sheet_data=survivor_state)
            )
        await db.execute(sa_delete(SheetVersion).where(SheetVersion.id.in_(doomed)))

    new_state = sheet.sheet_data
    # One serialization, three uses: delta budget/checksum + the state cache.
    new_canonical = canonical_json(new_state)
    payload = await _build_payload(db, sheet, new_state, new_canonical)

    version = SheetVersion(
        id=uuid.uuid4(),
        sheet_id=sheet.id,
        message_id=message_id,
        sheet_data=payload,
    )
    db.add(version)
    await db.flush()
    _cache_put(version.id, new_canonical)
    logger.info(
        "sheet_version sheet=%s created %s kind=%s in %.0fms",
        sheet.id, version.id,
        "delta" if is_delta(payload) else "full",
        (time.perf_counter() - t0) * 1000,
    )
    return version
