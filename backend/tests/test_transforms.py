"""Tests for column transforms (`SET column = f(column)`).

Closes `docs/problems/2026-07-14-01` P1. The fixture is shaped after the real
maritime ERP export that exposed the gap: numbers stored as text with currency
and thousands separators, a handful of genuinely un-parseable values, doubled
internal spaces, vendor names spelled four ways, group labels present only on
the first row, and an ID column with leading zeros that must NOT be turned into
integers.

The rule these tests exist to enforce: **a transform never guesses.** Anything
it does not clearly understand is left exactly as it was, and the count of what
it could not convert is reported before commit. Silently rewriting a
half-understood value into a confident wrong one is the P0 failure class.
"""
import duckdb
import pytest

from app.ai.transforms import (
    TransformError,
    preview,
    update_sql,
    value_select,
)

ROWS = [
    (1, "  ACME   corp ", "$1,234.50", "12/09/2015", "MIURA CO.", "007", "North"),
    (2, "globex", "(45.00)", "2015-09-12", "Miura Co Ltd", "012", ""),
    (3, "Initech  Ltd", "n/a", "9/17/2014", "MIURA", "033", ""),
    (4, "hooli", "1 234,5", "31-12-2016", "miura co.", "041", "South"),
    (5, "  Stark ", "  99 ", "", "Wayne Enterprises", "055", ""),
    (6, "umbrella", "12.5%", "2016-01-05", "", "066", ""),
]


@pytest.fixture
def con():
    c = duckdb.connect()
    c.execute(
        "CREATE TABLE t (__rowid BIGINT, name VARCHAR, amt VARCHAR, dt VARCHAR, "
        "vendor VARCHAR, code VARCHAR, region VARCHAR)"
    )
    for r in ROWS:
        c.execute("INSERT INTO t VALUES (?,?,?,?,?,?,?)", list(r))
    return c


def apply(con, col, fn, args=None):
    con.execute(update_sql("t", col, fn, args or {}))
    return [r[0] for r in con.execute(f'SELECT "{col}" FROM t ORDER BY __rowid').fetchall()]


# ── the transforms ──────────────────────────────────────────────────────────

def test_trim_strips_ends_and_collapses_doubled_spaces(con):
    assert apply(con, "name", "trim") == [
        "ACME corp", "globex", "Initech Ltd", "hooli", "Stark", "umbrella",
    ]


def test_upper_lower_title(con):
    assert apply(con, "name", "upper")[0] == "ACME CORP"
    assert apply(con, "name", "lower")[0] == "acme corp"
    con.execute("UPDATE t SET name = '  ACME   corp '")
    assert apply(con, "name", "title")[0] == "Acme Corp"


def test_to_number_converts_the_convertible(con):
    got = apply(con, "amt", "to_number")
    assert got[0] == "1234.50"      # $1,234.50
    assert got[1] == "-45.00"       # (45.00) accounting negative
    assert got[4] == "99"           # surrounding whitespace
    assert got[5] == "12.5"         # trailing percent


def test_to_number_leaves_what_it_cannot_understand_ALONE(con):
    """The whole point. 'n/a' must not become blank, and '1 234,5' is ambiguous
    (European decimal comma?) so it must not silently become 12345."""
    got = apply(con, "amt", "to_number")
    assert got[2] == "n/a"
    assert got[3] == "1 234,5"


def test_to_number_does_not_destroy_leading_zero_ids(con):
    """'007' is an identifier. It may pass through, but it must never come out
    as '7' — that is the scar this codebase already carries."""
    assert apply(con, "code", "to_number") == ["007", "012", "033", "041", "055", "066"]


def test_to_date_normalises_and_keeps_unparseable_text(con):
    got = apply(con, "dt", "to_date")
    assert got[1] == "2015-09-12"
    assert got[2] == "2014-09-17"
    assert got[3] == "2016-12-31"
    assert got[4] == ""            # blank stays blank, not a bogus epoch date


def test_to_date_format_order_decides_ambiguous_dates(con):
    """12/09/2015 is genuinely ambiguous. Which reading wins is a choice the
    caller makes explicit — which is why preview shows before/after pairs."""
    con.execute("UPDATE t SET dt = '12/09/2015'")
    assert apply(con, "dt", "to_date", {"formats": ["%m/%d/%Y"]})[0] == "2015-12-09"
    con.execute("UPDATE t SET dt = '12/09/2015'")
    assert apply(con, "dt", "to_date", {"formats": ["%d/%m/%Y"]})[0] == "2015-09-12"


def test_map_values_folds_spellings_case_and_space_insensitively(con):
    got = apply(con, "vendor", "map_values", {"mapping": {
        "MIURA CO.": "Miura", "Miura Co Ltd": "Miura", "MIURA": "Miura",
    }})
    assert got[:4] == ["Miura", "Miura", "Miura", "Miura"]
    assert got[4] == "Wayne Enterprises"   # unmapped values untouched


def test_replace_literal_and_regex(con):
    assert apply(con, "vendor", "replace", {"find": "CO.", "replace": "Co"})[0] == "MIURA Co"
    con.execute("UPDATE t SET vendor = 'MIURA CO.'")
    assert apply(con, "vendor", "replace",
                 {"find": "[0-9]+", "replace": "#", "regex": True})[0] == "MIURA CO."


def test_extract_keeps_the_original_when_nothing_matches(con):
    got = apply(con, "amt", "extract", {"pattern": "([0-9]+)", "group": 1})
    assert got[0] == "1"
    assert got[2] == "n/a"      # no digits -> left alone, NOT blanked


def test_fill_down_carries_the_last_non_blank_value(con):
    assert apply(con, "region", "fill_down") == [
        "North", "North", "North", "South", "South", "South",
    ]


# ── preview: what makes a transform reviewable ──────────────────────────────

def test_preview_reports_changed_and_unchanged_without_committing(con):
    p = preview(con, "t", "amt", "to_number")
    assert p["changed"] == 4
    assert p["unchanged"] == 2          # 'n/a' and '1 234,5'
    # Nothing was written.
    assert con.execute("SELECT amt FROM t ORDER BY __rowid").fetchall()[0][0] == "$1,234.50"


def test_preview_samples_are_real_before_after_pairs(con):
    p = preview(con, "t", "amt", "to_number", samples=2)
    assert len(p["samples"]) == 2
    assert p["samples"][0] == {"before": "$1,234.50", "after": "1234.50"}


def test_preview_is_computed_by_the_same_expression_that_commits(con):
    """Preview and commit must not be able to drift apart."""
    p = preview(con, "t", "vendor", "map_values",
                {"mapping": {"MIURA": "Miura"}})
    before = p["changed"]
    con.execute(update_sql("t", "vendor", "map_values", {"mapping": {"MIURA": "Miura"}}))
    after = con.execute(
        "SELECT count(*) FROM t WHERE vendor = 'Miura'"
    ).fetchone()[0]
    assert before == after == 1


# ── failure modes ───────────────────────────────────────────────────────────

def test_unknown_transform_names_the_valid_ones(con):
    with pytest.raises(TransformError, match="unknown transform"):
        value_select("t", "amt", "make_it_nice")


def test_missing_required_args_fail_loudly(con):
    with pytest.raises(TransformError, match="'find' is required"):
        value_select("t", "amt", "replace", {})
    with pytest.raises(TransformError, match="'pattern' is required"):
        value_select("t", "amt", "extract", {})
    with pytest.raises(TransformError, match="non-empty object"):
        value_select("t", "amt", "map_values", {"mapping": {}})


def test_quotes_in_args_cannot_break_out_of_the_sql(con):
    """Args come from the model; they reach DuckDB only as escaped literals."""
    got = apply(con, "vendor", "replace",
                {"find": "MIURA", "replace": "O'Brien'; DROP TABLE t; --"})
    assert got[0] == "O'Brien'; DROP TABLE t; -- CO."
    assert con.execute("SELECT count(*) FROM t").fetchone()[0] == 6


def test_transform_only_touches_rows_it_actually_changes(con):
    """The UPDATE carries `after IS DISTINCT FROM before`, so a no-op row is
    never rewritten — which keeps 'changed' counts honest."""
    con.execute(update_sql("t", "name", "trim"))
    p = preview(con, "t", "name", "trim")
    assert p["changed"] == 0
