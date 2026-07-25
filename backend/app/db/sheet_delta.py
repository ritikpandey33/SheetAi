"""
Pure functions for checkpoint+delta version storage.

A SheetVersion row's sheet_data JSONB holds either:
  - a FULL snapshot: the raw Univer workbook JSON, exactly as today (legacy
    rows and every ~10th "checkpoint" version) — no marker key, or
  - a DELTA: our own diff format against the previous version's state,
    marked with {"__kind": "delta", ...}.

The delta format is ours, computed by diffing two workbook states — it never
models or replays Univer's internal mutations, so Univer upgrades can't
break stored history. cellData is diffed cell-by-cell (the bulk of the
bytes); every other changed key (styles, merges, sheet metadata, sheetOrder,
names, counts) is replaced wholesale.

Deltas are forward-only: they store the NEW value of each changed cell plus
deletions. Reconstruction is nearest-full-ancestor + forward applies, so old
values would be dead weight (storing them would double every delta).

Delta payload:
{
  "__kind": "delta",
  "v": 1,
  "base": "<uuid of the previous SheetVersion row>",
  "chain": <n>,              # deltas since the last full (1 = right after)
  "checksum": "<sha256>",    # of the state this version represents
  "wb": {"set": {...}, "del": [...]},          # workbook keys except "sheets"
  "sheets_added": {sheetId: <full sheet obj>},
  "sheets_removed": [sheetId, ...],
  "sheets_changed": {
    sheetId: {
      "props": {"set": {...}, "del": [...]},   # sheet keys except "cellData"
      "cells_set": {"r,c": <cell obj>},
      "cells_del": ["r,c", ...]
    }
  }
}
Empty sections are omitted.
"""
import hashlib
import json
from typing import Any, Dict, List, Optional, Tuple

DELTA_KIND = "delta"
DELTA_FORMAT_VERSION = 1


class SheetVersionCorruptError(Exception):
    """A version chain cannot be materialized to a trustworthy state
    (missing base row, checksum mismatch, cycle). Restore must FAIL LOUDLY
    on this — never silently restore wrong data."""


def is_delta(payload: Any) -> bool:
    return isinstance(payload, dict) and payload.get("__kind") == DELTA_KIND


def canonical_json(state: Any) -> str:
    """Deterministic serialization — key order independent, so a checksum
    computed before the JSONB round-trip matches one computed after."""
    return json.dumps(state, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


def compute_checksum(state: Any) -> str:
    return hashlib.sha256(canonical_json(state).encode("utf-8")).hexdigest()


def checksum_of_canonical(canonical: str) -> str:
    """Checksum from an already-serialized canonical string — lets callers
    serialize a 4MB state once and reuse it (size, checksum, cache)."""
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def canonical_size(obj: Any) -> int:
    return len(canonical_json(obj).encode("utf-8"))


def _clone(obj: Any) -> Any:
    # JSON round-trip: faster than copy.deepcopy for plain-JSON data and
    # guarantees the result is JSONB-representable.
    return json.loads(json.dumps(obj))


def _strict_eq(a: Any, b: Any) -> bool:
    """Equality that matches canonical-JSON equality exactly. Python's ==
    says 0 == 0.0 == False and -0.0 == 0.0, but their JSON differs — a diff
    built on == would skip those changes and break the checksum."""
    if type(a) is not type(b):
        return False
    if isinstance(a, dict):
        if len(a) != len(b):
            return False
        return all(k in b and _strict_eq(v, b[k]) for k, v in a.items())
    if isinstance(a, list):
        return len(a) == len(b) and all(map(_strict_eq, a, b))
    if isinstance(a, float):
        return repr(a) == repr(b)  # json dumps floats via repr; catches -0.0
    return a == b


def _diff_flat(
    old: Dict[str, Any], new: Dict[str, Any], exclude: frozenset
) -> Tuple[Dict[str, Any], List[str]]:
    """Wholesale key-level diff: changed/added keys → set, missing keys → del."""
    set_: Dict[str, Any] = {}
    del_: List[str] = []
    for key, value in new.items():
        if key in exclude:
            continue
        if key not in old or not _strict_eq(old[key], value):
            set_[key] = value
    for key in old:
        if key not in exclude and key not in new:
            del_.append(key)
    return set_, sorted(del_)


def _diff_cells(
    old_cells: Dict[str, Any], new_cells: Dict[str, Any], budget: "_Budget"
) -> Tuple[Dict[str, Any], List[str]]:
    """Cell-level diff of Univer cellData ({row: {col: cell}})."""
    cells_set: Dict[str, Any] = {}
    cells_del: List[str] = []
    old_cells = old_cells or {}
    new_cells = new_cells or {}
    for r, new_row in new_cells.items():
        old_row = old_cells.get(r) or {}
        for c, cell in (new_row or {}).items():
            if c not in old_row or not _strict_eq(old_row[c], cell):
                key = f"{r},{c}"
                budget.add(cell, key_overhead=len(key) + 6)
                cells_set[key] = cell
    for r, old_row in old_cells.items():
        new_row = new_cells.get(r) or {}
        for c in (old_row or {}):
            if c not in new_row:
                key = f"{r},{c}"
                budget.add(None, key_overhead=len(key) + 4)
                cells_del.append(key)
    return cells_set, sorted(cells_del)


class _Budget:
    """Running serialized-size estimate with early abort. Sort-like changes
    blow the budget within the first rows — we must not spend seconds
    building a 4MB delta only to discard it for a full snapshot."""

    class Exceeded(Exception):
        pass

    def __init__(self, max_bytes: Optional[int]):
        self.max_bytes = max_bytes
        self.spent = 0

    def add(self, obj: Any, key_overhead: int = 0) -> None:
        if self.max_bytes is None:
            return
        self.spent += len(canonical_json(obj)) + key_overhead
        if self.spent > self.max_bytes:
            raise _Budget.Exceeded


def compute_delta(
    old_state: Dict[str, Any],
    new_state: Dict[str, Any],
    *,
    base_id: str,
    chain: int,
    checksum: Optional[str] = None,
    max_bytes: Optional[int] = None,
) -> Optional[Dict[str, Any]]:
    """Diff two workbook states into a delta payload. Pure — mutates neither.

    `checksum`: pass a precomputed checksum of new_state to skip a full
    reserialization. `max_bytes`: abort and return None as soon as the
    delta's estimated size exceeds it (caller stores a full instead).
    """
    budget = _Budget(max_bytes)
    payload: Dict[str, Any] = {
        "__kind": DELTA_KIND,
        "v": DELTA_FORMAT_VERSION,
        "base": str(base_id),
        "chain": chain,
        "checksum": checksum if checksum is not None else compute_checksum(new_state),
    }

    try:
        wb_set, wb_del = _diff_flat(old_state, new_state, exclude=frozenset({"sheets"}))
        if wb_set or wb_del:
            budget.add(wb_set)
            payload["wb"] = {}
            if wb_set:
                payload["wb"]["set"] = _clone(wb_set)
            if wb_del:
                payload["wb"]["del"] = wb_del

        old_sheets = old_state.get("sheets") or {}
        new_sheets = new_state.get("sheets") or {}

        added: Dict[str, Any] = {}
        for sid, sheet in new_sheets.items():
            if sid not in old_sheets:
                budget.add(sheet)
                added[sid] = _clone(sheet)
        removed = sorted(sid for sid in old_sheets if sid not in new_sheets)
        changed: Dict[str, Any] = {}

        for sid, new_sheet in new_sheets.items():
            old_sheet = old_sheets.get(sid)
            if old_sheet is None or _strict_eq(old_sheet, new_sheet):
                continue
            entry: Dict[str, Any] = {}
            props_set, props_del = _diff_flat(
                old_sheet, new_sheet, exclude=frozenset({"cellData"})
            )
            if props_set or props_del:
                budget.add(props_set)
                entry["props"] = {}
                if props_set:
                    entry["props"]["set"] = _clone(props_set)
                if props_del:
                    entry["props"]["del"] = props_del
            cells_set, cells_del = _diff_cells(
                old_sheet.get("cellData"), new_sheet.get("cellData"), budget
            )
            if cells_set:
                entry["cells_set"] = _clone(cells_set)
            if cells_del:
                entry["cells_del"] = cells_del
            if entry:
                changed[sid] = entry
    except _Budget.Exceeded:
        return None

    if added:
        payload["sheets_added"] = added
    if removed:
        payload["sheets_removed"] = removed
    if changed:
        payload["sheets_changed"] = changed
    return payload


def apply_delta(base_state: Dict[str, Any], delta: Dict[str, Any]) -> Dict[str, Any]:
    """Apply a delta to a base state, returning the new state.
    Pure — mutates neither input. Raises SheetVersionCorruptError on a
    structurally inapplicable delta (references a sheet that isn't there)."""
    if not is_delta(delta):
        raise SheetVersionCorruptError("payload is not a delta")

    state = _clone(base_state)

    wb = delta.get("wb") or {}
    for key, value in (wb.get("set") or {}).items():
        state[key] = value
    for key in wb.get("del") or []:
        state.pop(key, None)

    sheets = state.setdefault("sheets", {})

    for sid in delta.get("sheets_removed") or []:
        if sid not in sheets:
            raise SheetVersionCorruptError(f"delta removes unknown sheet {sid}")
        del sheets[sid]

    for sid, sheet in (delta.get("sheets_added") or {}).items():
        sheets[sid] = _clone(sheet)

    for sid, entry in (delta.get("sheets_changed") or {}).items():
        sheet = sheets.get(sid)
        if sheet is None:
            raise SheetVersionCorruptError(f"delta changes unknown sheet {sid}")
        props = entry.get("props") or {}
        for key, value in (props.get("set") or {}).items():
            sheet[key] = value
        for key in props.get("del") or []:
            sheet.pop(key, None)

        cells_set = entry.get("cells_set") or {}
        cells_del = entry.get("cells_del") or []
        if cells_set or cells_del:
            cell_data = sheet.setdefault("cellData", {})
            for key, cell in cells_set.items():
                r, c = key.split(",", 1)
                cell_data.setdefault(r, {})[c] = cell
            for key in cells_del:
                r, c = key.split(",", 1)
                row = cell_data.get(r)
                if row is not None:
                    row.pop(c, None)
                    if not row:
                        del cell_data[r]

    return state


def verify_checksum(state: Dict[str, Any], delta: Dict[str, Any]) -> None:
    """Raise loudly if the materialized state doesn't match the checksum the
    delta was written with."""
    expected = delta.get("checksum")
    actual = compute_checksum(state)
    if expected != actual:
        raise SheetVersionCorruptError(
            f"checksum mismatch: stored {expected!r}, materialized {actual!r}"
        )
