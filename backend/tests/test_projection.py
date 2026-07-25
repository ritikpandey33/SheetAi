"""Tests for the DuckDB projection and the run_sql read path.

The cases here are the defects that actually bit us on real customer data, not
synthetic happy paths (a test written by the system's own author is biased —
so these are written from the scar list in docs/decisions.md):

  * 3 dirty cells in 5,888 made read_csv_auto infer VARCHAR and SUM() hard-error
  * "007" is an identifier; casting it to 7 destroys data
  * Locationdescription / LocationDescription collide when sanitized
  * model-written SQL must not be able to mutate or touch the filesystem
  * the questions v1 could not express at all (group-by, compound conditions)
"""
import pytest

from app.ai.projection import (
    UnsafeSQLError,
    get_projection,
    run_queries,
    validate_sql,
)
from app.ai.sheet_tools import column_profiles, profile_columns, sanitize_name


# ── Fixtures ─────────────────────────────────────────────────────────────────

def _cell(v):
    return {"v": v}


def build_sheet(headers, rows, name="Sheet1", junk_rows=0):
    """Build a sheet_data document. junk_rows prepends non-table rows above the
    header, which is what real ERP exports look like."""
    cell_data = {}
    r = 0
    for _ in range(junk_rows):
        cell_data[str(r)] = {"0": _cell("REVISION 4")}
        r += 1
    cell_data[str(r)] = {str(i): _cell(h) for i, h in enumerate(headers)}
    r += 1
    for row in rows:
        cell_data[str(r)] = {
            str(i): _cell(v) for i, v in enumerate(row) if v is not None
        }
        r += 1
    return {"sheets": [{"name": name, "cellData": cell_data}]}


@pytest.fixture
def maritime():
    """Mirrors the real maritime export's defect profile."""
    headers = [
        "Maker", "Sub.Component.Name", "Qty",
        "Locationdescription", "LocationDescription", "PartCode",
    ]
    makers = ["MIURA CO.", "MIURA", "ALFA LAVAL"]
    rows = []
    for i in range(1, 201):
        qty = "1 1" if i in (25, 33, 34) else str(i % 7 + 1)
        rows.append([
            makers[i % 3], f"COMP-{i % 5}", qty,
            f"loc{i % 4}", f"LOC{i % 4}", f"00{i}",
        ])
    return build_sheet(headers, rows)


# ── Typing: the scar that broke SUM ──────────────────────────────────────────

def test_dirty_cells_do_not_break_sum(maritime):
    """3 unparseable values must NULL themselves, not poison the column type."""
    text, records = run_queries(maritime, "Sheet1", [
        {"purpose": "total", "sql": "SELECT SUM(qty) AS total FROM sheet"},
    ])
    assert records[0]["error"] is None
    # 197 clean rows; the 3 dirty ones contribute nothing rather than erroring
    expected = sum(i % 7 + 1 for i in range(1, 201) if i not in (25, 33, 34))
    assert str(expected) in text


def test_dirty_values_become_null_not_zero(maritime):
    _, records = run_queries(maritime, "Sheet1", [
        {"purpose": "nulls", "sql": "SELECT COUNT(*) - COUNT(qty) AS n FROM sheet"},
    ])
    assert records[0]["error"] is None
    assert records[0]["row_count"] == 1


def test_leading_zero_ids_stay_text(maritime):
    """"007" is an identifier. A DOUBLE column would silently rewrite it to 7."""
    columns, _ = profile_columns(maritime, "Sheet1")
    part = next(c for c in columns if c["header"] == "PartCode")
    assert part["sql_type"] == "VARCHAR"
    assert part["leading_zero"] is True

    _, records = run_queries(maritime, "Sheet1", [
        {"purpose": "id", "sql": "SELECT partcode FROM sheet WHERE partcode = '007'"},
    ])
    assert records[0]["row_count"] == 1


def test_numeric_column_typed_double(maritime):
    columns, _ = profile_columns(maritime, "Sheet1")
    qty = next(c for c in columns if c["header"] == "Qty")
    assert qty["sql_type"] == "DOUBLE"


def test_python_and_sql_agree_on_what_is_numeric():
    """parse_number and the TRY_CAST chain must never disagree — a mismatch
    types a column DOUBLE and then NULLs every value in it."""
    sheet = build_sheet(["Amount"], [["1,234"], ["$500"], ["12%"], ["77"]])
    columns, _ = profile_columns(sheet, "Sheet1")
    assert columns[0]["sql_type"] == "DOUBLE"

    _, records = run_queries(sheet, "Sheet1", [
        {"purpose": "sum", "sql": "SELECT SUM(amount) s, COUNT(amount) n FROM sheet"},
    ])
    assert records[0]["error"] is None
    assert records[0]["row_count"] == 1
    # All four parsed: 1234 + 500 + 12 + 77
    text, _ = run_queries(sheet, "Sheet1", [
        {"purpose": "sum", "sql": "SELECT SUM(amount) AS s FROM sheet"},
    ])
    assert "1823" in text


# ── Header sanitization ──────────────────────────────────────────────────────

def test_duplicate_headers_disambiguated(maritime):
    columns, _ = profile_columns(maritime, "Sheet1")
    names = [c["sql_name"] for c in columns]
    assert len(names) == len(set(names))
    assert "locationdescription" in names
    assert "locationdescription_2" in names


def test_duplicate_columns_keep_their_own_data(maritime):
    text, records = run_queries(maritime, "Sheet1", [
        {"purpose": "both", "sql":
            "SELECT locationdescription, locationdescription_2 FROM sheet LIMIT 1"},
    ])
    assert records[0]["error"] is None
    assert "loc" in text and "LOC" in text


@pytest.mark.parametrize("header,expected", [
    ("Sub.Component.Name", "sub_component_name"),
    ("  Spaced  Out  ", "spaced_out"),
    ("2024 Total", "c_2024_total"),
    ("!!!", "col_a"),
    ("Qty (kg)", "qty_kg"),
])
def test_sanitize_name(header, expected):
    assert sanitize_name(header, set(), 0) == expected


def test_sanitize_is_deterministic(maritime):
    """Cached SQL stays valid only if names never shuffle between rebuilds."""
    first = [c["sql_name"] for c in profile_columns(maritime, "Sheet1")[0]]
    second = [c["sql_name"] for c in profile_columns(maritime, "Sheet1")[0]]
    assert first == second


# ── The questions v1 could not answer at all ─────────────────────────────────

def test_group_by_ranking(maritime):
    """"top 3 sub-components by total Qty" — 3 model calls and an "I can't" in
    v1; one query here."""
    text, records = run_queries(maritime, "Sheet1", [
        {"purpose": "top 3", "sql":
            "SELECT sub_component_name, SUM(qty) t FROM sheet "
            "GROUP BY 1 ORDER BY t DESC LIMIT 3"},
    ])
    assert records[0]["error"] is None
    assert records[0]["row_count"] == 3


def test_compound_condition(maritime):
    """AND/OR — impossible with count_rows_where's single-column shape."""
    _, records = run_queries(maritime, "Sheet1", [
        {"purpose": "compound", "sql":
            "SELECT COUNT(*) FROM sheet WHERE maker = 'MIURA CO.' AND qty > 3"},
    ])
    assert records[0]["error"] is None


# ── Safety: this SQL is written by a model ───────────────────────────────────

@pytest.mark.parametrize("sql", [
    "DROP TABLE sheet",
    "DELETE FROM sheet",
    "INSERT INTO sheet VALUES ('x')",
    "UPDATE sheet SET qty = 0",
    "CREATE TABLE evil (a INT)",
    "ATTACH 'evil.db'",
    "COPY sheet TO '/tmp/leak.csv'",
    "PRAGMA version",
    "SELECT 1; DROP TABLE sheet",
    "",
])
def test_rejects_non_select(sql):
    with pytest.raises(UnsafeSQLError):
        validate_sql(sql)


@pytest.mark.parametrize("sql", [
    "SELECT * FROM sheet",
    "  select qty from sheet  ",
    "WITH t AS (SELECT 1 AS a) SELECT * FROM t",
    "SELECT * FROM sheet;",
    "(SELECT 1)",
])
def test_accepts_read_only_select(sql):
    assert validate_sql(sql)


def test_string_literal_is_not_mistaken_for_a_keyword():
    """A blocklist regex would false-positive here; the parser does not."""
    assert validate_sql("SELECT * FROM sheet WHERE maker = 'delete set drop'")


def test_external_file_access_blocked(maritime, tmp_path):
    """`SELECT * FROM read_csv_auto(...)` is a VALID SELECT, so the parser check
    cannot stop it — the filesystem lockdown must.

    Uses a file that definitely EXISTS, so a pass cannot come from "no such
    file"; the error has to be a permission refusal.
    """
    secret = tmp_path / "secret.csv"
    secret.write_text("col\ntop-secret-value\n", encoding="utf-8")

    _, records = run_queries(maritime, "Sheet1", [
        {"purpose": "exfil", "sql":
            f"SELECT * FROM read_csv_auto('{secret.as_posix()}')"},
    ])
    assert records[0]["error"] is not None
    assert "permission" in records[0]["error"].lower()


def test_network_access_blocked(maritime):
    """httpfs exfiltration — the second lockdown layer."""
    _, records = run_queries(maritime, "Sheet1", [
        {"purpose": "exfil", "sql":
            "SELECT * FROM read_csv_auto('https://example.com/x.csv')"},
    ])
    assert records[0]["error"] is not None


def test_mutation_attempt_does_not_alter_projection(maritime):
    run_queries(maritime, "Sheet1", [
        {"purpose": "bad", "sql": "DELETE FROM sheet"},
    ])
    _, records = run_queries(maritime, "Sheet1", [
        {"purpose": "count", "sql": "SELECT COUNT(*) FROM sheet"},
    ])
    assert records[0]["error"] is None
    assert records[0]["row_count"] == 1


# ── Batching ─────────────────────────────────────────────────────────────────

def test_batch_runs_every_query(maritime):
    _, records = run_queries(maritime, "Sheet1", [
        {"purpose": "a", "sql": "SELECT COUNT(*) FROM sheet"},
        {"purpose": "b", "sql": "SELECT SUM(qty) FROM sheet"},
        {"purpose": "c", "sql": "SELECT COUNT(DISTINCT maker) FROM sheet"},
    ])
    assert len(records) == 3
    assert all(r["error"] is None for r in records)


def test_one_bad_query_does_not_void_the_batch(maritime):
    """Partial failure must be isolated so the model retries only the bad one."""
    _, records = run_queries(maritime, "Sheet1", [
        {"purpose": "good", "sql": "SELECT COUNT(*) FROM sheet"},
        {"purpose": "bad", "sql": "SELECT nonexistent_column FROM sheet"},
        {"purpose": "also good", "sql": "SELECT SUM(qty) FROM sheet"},
    ])
    assert records[0]["error"] is None
    assert records[1]["error"] is not None
    assert records[2]["error"] is None


def test_error_message_is_actionable(maritime):
    """The model fixes its own SQL from DuckDB's message — keep it verbatim."""
    _, records = run_queries(maritime, "Sheet1", [
        {"purpose": "typo", "sql": "SELECT qtyy FROM sheet"},
    ])
    assert "qty" in records[0]["error"].lower()


def test_batch_is_capped(maritime):
    records = run_queries(maritime, "Sheet1", [
        {"purpose": str(i), "sql": "SELECT 1"} for i in range(20)
    ])[1]
    assert len(records) == 6


# ── Truncation honesty ───────────────────────────────────────────────────────

def test_large_result_is_marked_truncated(maritime):
    text, _ = run_queries(maritime, "Sheet1", [
        {"purpose": "all rows", "sql": "SELECT * FROM sheet"},
    ])
    assert "[TRUNCATED" in text


def test_truncation_states_the_real_total(maritime):
    text, _ = run_queries(maritime, "Sheet1", [
        {"purpose": "all rows", "sql": "SELECT maker FROM sheet"},
    ])
    assert "of 200 rows" in text


# ── Cache invalidation ───────────────────────────────────────────────────────

def test_edit_invalidates_projection(maritime):
    _, records = run_queries(maritime, "Sheet1", [
        {"purpose": "n", "sql": "SELECT COUNT(*) AS n FROM sheet"},
    ])
    assert records[0]["error"] is None

    # Same document, one row appended — the checksum changes, so the next
    # query must see the new row. Serving the cached projection here is the
    # confidently-wrong-answer failure this design fears most.
    cell_data = maritime["sheets"][0]["cellData"]
    cell_data["201"] = {"0": _cell("NEW MAKER"), "2": _cell("999")}

    text, _ = run_queries(maritime, "Sheet1", [
        {"purpose": "n", "sql": "SELECT COUNT(*) AS n FROM sheet"},
    ])
    assert "201" in text


def test_identical_document_reuses_projection(maritime):
    con_a, _, _ = get_projection(maritime, "Sheet1")
    con_b, _, _ = get_projection(maritime, "Sheet1")
    assert con_a is con_b


# ── Degenerate documents ─────────────────────────────────────────────────────

def test_empty_sheet_does_not_crash():
    text, records = run_queries({"sheets": []}, None, [
        {"purpose": "x", "sql": "SELECT COUNT(*) FROM sheet"},
    ])
    assert isinstance(text, str)


def test_header_only_sheet():
    sheet = build_sheet(["A", "B"], [])
    text, _ = run_queries(sheet, "Sheet1", [
        {"purpose": "x", "sql": "SELECT COUNT(*) FROM sheet"},
    ])
    assert isinstance(text, str)


def test_junk_rows_above_header_are_skipped():
    """Real exports carry revision tags above the table; they are not data."""
    sheet = build_sheet(["Name", "Qty"], [["a", "5"], ["b", "7"]], junk_rows=2)
    text, records = run_queries(sheet, "Sheet1", [
        {"purpose": "sum", "sql": "SELECT SUM(qty) AS s, COUNT(*) AS n FROM sheet"},
    ])
    assert records[0]["error"] is None
    assert "12" in text


def test_profile_text_carries_the_sql_names(maritime):
    """The profile IS the schema prompt — without names the model can't query."""
    text = column_profiles(maritime, "Sheet1")
    assert "sheet.qty DOUBLE" in text
    assert "sheet.locationdescription_2" in text
    assert "Sub.Component.Name  ->  sheet.sub_component_name" in text


def test_profile_names_the_dirty_values(maritime):
    """Defect #4: count the minority AND say what it is."""
    text = column_profiles(maritime, "Sheet1")
    assert "'1 1'x3" in text
