"""Property tests for the checkpoint+delta pure functions.

Core contract: for any two workbook states a, b —
    apply_delta(a, compute_delta(a, b)) == b   (verified via canonical JSON)
across random cell edits, row inserts/deletes, sorts, multi-tab
add/remove/rename, style and metadata changes. Plus purity (inputs never
mutated), chain reconstruction, checksum verification, and the known
degrade case (empty row dicts appearing) failing loudly at write-time
self-check rather than corrupting.
"""
import json

from hypothesis import given, settings, strategies as st

from app.db.sheet_delta import (
    SheetVersionCorruptError,
    apply_delta,
    canonical_json,
    compute_checksum,
    compute_delta,
    is_delta,
    verify_checksum,
)

# ── State generators ─────────────────────────────────────────────────────────

cell_values = st.one_of(
    st.integers(min_value=-10**9, max_value=10**9),
    st.floats(allow_nan=False, allow_infinity=False, width=32),
    st.text(max_size=20),
)

cells = st.fixed_dictionaries(
    {"v": cell_values},
    optional={"t": st.sampled_from([1, 2]), "s": st.text(max_size=8)},
)

row_keys = st.integers(min_value=0, max_value=60).map(str)
col_keys = st.integers(min_value=0, max_value=15).map(str)

# No empty row dicts: cell-level diffs can't express "row present but empty";
# such states are handled by write-time degrade-to-full (see explicit test).
cell_data = st.dictionaries(
    row_keys, st.dictionaries(col_keys, cells, min_size=1, max_size=6), max_size=25
)


@st.composite
def sheets_dicts(draw):
    n = draw(st.integers(min_value=1, max_value=3))
    result = {}
    for i in range(n):
        sid = f"sheet-{i}"
        result[sid] = {
            "id": sid,
            "name": draw(st.text(min_size=1, max_size=12)),
            "cellData": draw(cell_data),
            "rowCount": draw(st.integers(min_value=1, max_value=10000)),
            "columnCount": draw(st.integers(min_value=1, max_value=100)),
        }
    return result


@st.composite
def workbooks(draw):
    sheets = draw(sheets_dicts())
    wb = {
        "id": draw(st.text(min_size=1, max_size=10)),
        "name": draw(st.text(max_size=12)),
        "sheetOrder": list(sheets.keys()),
        "sheets": sheets,
    }
    if draw(st.booleans()):
        wb["styles"] = draw(
            st.dictionaries(st.text(min_size=1, max_size=6), st.text(max_size=10), max_size=5)
        )
    return wb


# ── Mutations (simulate what edits/sorts/imports do to a workbook) ───────────

@st.composite
def mutated(draw, wb):
    """Return a mutated deep copy of wb."""
    new = json.loads(json.dumps(wb))
    n_ops = draw(st.integers(min_value=1, max_value=8))
    for _ in range(n_ops):
        op = draw(
            st.sampled_from(
                [
                    "set_cell", "del_cell", "insert_row", "delete_row", "sort_rows",
                    "rename_sheet", "add_sheet", "remove_sheet", "meta", "styles",
                ]
            )
        )
        sids = list(new["sheets"].keys())
        sid = draw(st.sampled_from(sids)) if sids else None

        if op == "set_cell" and sid:
            r, c = draw(row_keys), draw(col_keys)
            cd = new["sheets"][sid]["cellData"]
            cd.setdefault(r, {})[c] = draw(cells)
        elif op == "del_cell" and sid:
            cd = new["sheets"][sid]["cellData"]
            rows = [r for r, row in cd.items() if row]
            if rows:
                r = draw(st.sampled_from(rows))
                c = draw(st.sampled_from(list(cd[r].keys())))
                del cd[r][c]
                if not cd[r]:
                    del cd[r]
        elif op == "insert_row" and sid:
            cd = new["sheets"][sid]["cellData"]
            at = draw(st.integers(min_value=0, max_value=30))
            new["sheets"][sid]["cellData"] = {
                (str(int(r) + 1) if int(r) >= at else r): row for r, row in cd.items()
            }
        elif op == "delete_row" and sid:
            cd = new["sheets"][sid]["cellData"]
            if cd:
                at = int(draw(st.sampled_from(list(cd.keys()))))
                new["sheets"][sid]["cellData"] = {
                    (str(int(r) - 1) if int(r) > at else r): row
                    for r, row in cd.items()
                    if int(r) != at
                }
        elif op == "sort_rows" and sid:
            cd = new["sheets"][sid]["cellData"]
            rows = list(cd.values())
            if len(rows) > 1:
                perm = draw(st.permutations(rows))
                new["sheets"][sid]["cellData"] = {
                    r: row for r, row in zip(sorted(cd.keys(), key=int), perm)
                }
        elif op == "rename_sheet" and sid:
            new["sheets"][sid]["name"] = draw(st.text(min_size=1, max_size=12))
        elif op == "add_sheet":
            new_sid = f"sheet-new-{len(new['sheets'])}"
            new["sheets"][new_sid] = {
                "id": new_sid,
                "name": draw(st.text(min_size=1, max_size=12)),
                "cellData": draw(cell_data),
                "rowCount": 1000,
                "columnCount": 20,
            }
            new["sheetOrder"].append(new_sid)
        elif op == "remove_sheet" and sid and len(new["sheets"]) > 1:
            del new["sheets"][sid]
            new["sheetOrder"] = [s for s in new["sheetOrder"] if s != sid]
        elif op == "meta" and sid:
            new["sheets"][sid]["rowCount"] = draw(st.integers(min_value=1, max_value=10000))
            new["name"] = draw(st.text(max_size=12))
        elif op == "styles":
            new["styles"] = draw(
                st.dictionaries(st.text(min_size=1, max_size=6), st.text(max_size=10), max_size=5)
            )
    return new


@st.composite
def state_pairs(draw):
    a = draw(workbooks())
    b = draw(mutated(a))
    return a, b


# ── Properties ───────────────────────────────────────────────────────────────

@settings(max_examples=300, deadline=None)
@given(state_pairs())
def test_roundtrip(pair):
    a, b = pair
    delta = compute_delta(a, b, base_id="00000000-0000-0000-0000-000000000000", chain=1)
    applied = apply_delta(a, delta)
    assert canonical_json(applied) == canonical_json(b)
    verify_checksum(applied, delta)  # must not raise


@settings(max_examples=100, deadline=None)
@given(state_pairs())
def test_purity_inputs_not_mutated(pair):
    a, b = pair
    a_before, b_before = canonical_json(a), canonical_json(b)
    delta = compute_delta(a, b, base_id="x", chain=1)
    apply_delta(a, delta)
    assert canonical_json(a) == a_before
    assert canonical_json(b) == b_before


@settings(max_examples=100, deadline=None)
@given(workbooks())
def test_identical_states_produce_empty_delta(wb):
    delta = compute_delta(wb, wb, base_id="x", chain=1)
    assert "wb" not in delta
    assert "sheets_added" not in delta
    assert "sheets_removed" not in delta
    assert "sheets_changed" not in delta


@settings(max_examples=50, deadline=None)
@given(workbooks(), st.data())
def test_chain_reconstruction(wb, data):
    """Fold a chain of deltas from a full base — final state must match."""
    states = [wb]
    for _ in range(data.draw(st.integers(min_value=2, max_value=6))):
        states.append(data.draw(mutated(states[-1])))
    deltas = [
        compute_delta(states[i], states[i + 1], base_id=str(i), chain=i + 1)
        for i in range(len(states) - 1)
    ]
    current = states[0]
    for d in deltas:
        current = apply_delta(current, d)
        verify_checksum(current, d)
    assert canonical_json(current) == canonical_json(states[-1])


@settings(max_examples=100, deadline=None)
@given(state_pairs())
def test_checksum_catches_tampering(pair):
    a, b = pair
    delta = compute_delta(a, b, base_id="x", chain=1)
    tampered = json.loads(json.dumps(b))
    first_sid = next(iter(tampered["sheets"]))
    tampered["sheets"][first_sid]["cellData"]["999"] = {"999": {"v": "tampered"}}
    try:
        verify_checksum(tampered, delta)
        assert False, "checksum should have caught the tampered state"
    except SheetVersionCorruptError:
        pass


def test_apply_on_wrong_base_fails_loudly():
    a = {"id": "wb", "sheetOrder": ["s1"], "sheets": {"s1": {"id": "s1", "cellData": {}}}}
    b = json.loads(json.dumps(a))
    del b["sheets"]["s1"]
    b["sheetOrder"] = []
    delta = compute_delta(a, b, base_id="x", chain=1)
    wrong_base = {"id": "wb", "sheetOrder": [], "sheets": {}}
    try:
        apply_delta(wrong_base, delta)
        assert False, "removing a sheet absent from the base must raise"
    except SheetVersionCorruptError:
        pass


def test_empty_row_dict_appearing_is_a_degrade_case():
    """cellData gaining an empty row dict can't be expressed as cell ops.
    Contract: the checksum self-check catches it (storage layer then stores
    a full snapshot instead) — it must never pass silently."""
    a = {"id": "wb", "sheetOrder": ["s1"], "sheets": {"s1": {"id": "s1", "cellData": {}}}}
    b = json.loads(json.dumps(a))
    b["sheets"]["s1"]["cellData"]["5"] = {}
    delta = compute_delta(a, b, base_id="x", chain=1)
    applied = apply_delta(a, delta)
    assert canonical_json(applied) != canonical_json(b)  # information was lost...
    try:
        verify_checksum(applied, delta)  # ...and the checksum catches it
        assert False, "self-check must catch the inexpressible state"
    except SheetVersionCorruptError:
        pass


def test_legacy_full_snapshot_is_not_a_delta():
    legacy = {"id": "wb", "sheetOrder": ["s1"], "sheets": {"s1": {"id": "s1", "cellData": {}}}}
    assert not is_delta(legacy)
    assert is_delta({"__kind": "delta", "v": 1})


def test_checksum_stable_across_key_order():
    s1 = {"b": 1, "a": {"y": 2, "x": 3}}
    s2 = {"a": {"x": 3, "y": 2}, "b": 1}
    assert compute_checksum(s1) == compute_checksum(s2)


@settings(max_examples=100, deadline=None)
@given(state_pairs())
def test_budget_bounded_matches_unbounded_or_aborts(pair):
    """A huge budget must produce the identical delta; a tiny budget must
    either abort (None) or produce a still-correct delta (when the change
    was small enough to fit)."""
    a, b = pair
    unbounded = compute_delta(a, b, base_id="x", chain=1)
    huge = compute_delta(a, b, base_id="x", chain=1, max_bytes=10**12)
    assert canonical_json(unbounded) == canonical_json(huge)

    tiny = compute_delta(a, b, base_id="x", chain=1, max_bytes=8)
    if tiny is not None:
        applied = apply_delta(a, tiny)
        assert canonical_json(applied) == canonical_json(b)


def test_budget_aborts_on_sort_shaped_change():
    """A full reshuffle must abort against a 50%-of-full budget."""
    cd = {str(r): {"0": {"v": f"row-{r}", "t": 1}} for r in range(500)}
    a = {"id": "wb", "sheetOrder": ["s1"],
         "sheets": {"s1": {"id": "s1", "cellData": cd}}}
    b = json.loads(json.dumps(a))
    shuffled = list(cd.values())
    shuffled = shuffled[250:] + shuffled[:250]
    b["sheets"]["s1"]["cellData"] = {str(i): r for i, r in enumerate(shuffled)}
    budget = int(0.5 * len(canonical_json(b).encode("utf-8")))
    assert compute_delta(a, b, base_id="x", chain=1, max_bytes=budget) is None
