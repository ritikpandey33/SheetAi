"""Reconciliation: two sheets lined up by a key, and nothing guessed.

The engine reads `staging` (A) and `base_raw` (B), so the tests build exactly
those two tables.
"""
import duckdb
import pytest

from app.ai.reconcile import ReconcileError, reconcile


def con_with(a_rows, b_rows):
    con = duckdb.connect()
    con.execute('CREATE TABLE staging ("__rowid" BIGINT, "Payment" VARCHAR, "Order" VARCHAR, "Paid" VARCHAR)')
    con.execute('CREATE TABLE base_raw ("__rowid" BIGINT, "Order ID" VARCHAR, "Amount" VARCHAR, "Customer" VARCHAR)')
    for i, r in enumerate(a_rows, 1):
        con.execute("INSERT INTO staging VALUES (?, ?, ?, ?)", [i, *r])
    for i, r in enumerate(b_rows, 1):
        con.execute("INSERT INTO base_raw VALUES (?, ?, ?, ?)", [i, *r])
    return con


KEYS = [["Order", "Order ID"]]
COMPARE = [["Paid", "Amount"]]


@pytest.fixture
def con():
    return con_with(
        a_rows=[
            ["pay_1", "ORD-1", "2,450.00"],     # matches (formatting differs only)
            ["pay_2", "ord-2 ", "1080"],        # differs: 1080 vs 1180; key case/space differs
            ["pay_3", "ORD-3", "500"],          # in A only
            ["pay_4", "", "75"],                # blank key
            ["pay_5", "ORD-9", "10"],           # key twice in A
            ["pay_6", "ORD-9", "10"],
            ["pay_7", "24117.0", "99"],         # 24117.0 == 24117
        ],
        b_rows=[
            ["ORD-1", "2450", "Asha"],
            ["ORD-2", "1180", "Ben"],
            ["ORD-4", "300", "Chen"],           # in B only
            ["ORD-9", "10", "Dia"],
            ["24117", "99.00", "Eli"],
        ],
    )


def test_every_row_lands_in_exactly_one_bucket(con):
    c = reconcile(con, KEYS, COMPARE)["counts"]
    assert (c["matched"], c["differs"], c["only_a"], c["blank_a"], c["duplicate_a"]) == (2, 1, 1, 1, 2)
    assert c["matched"] + c["differs"] + c["only_a"] + c["blank_a"] + c["duplicate_a"] + c["ambiguous_a"] == c["rows_a"]
    # ...and on the other side too. ORD-9 is once in B but twice in A: it is
    # neither matched nor missing, and it must still be counted.
    assert c["ambiguous_b"] == 1
    assert c["matched"] + c["differs"] + c["only_b"] + c["blank_b"] + c["duplicate_b"] + c["ambiguous_b"] == c["rows_b"]


def test_formatting_is_not_a_difference(con):
    r = reconcile(con, KEYS, COMPARE)
    matched_keys = {m["key"][0] for m in r["matched"]}
    assert matched_keys == {"ORD-1", "24117.0"}       # 2,450.00 == 2450; 24117.0 == 24117


def test_a_difference_says_by_how_much(con):
    d = reconcile(con, KEYS, COMPARE)["differs"]
    assert len(d) == 1
    assert d[0]["a"] == ["1080"] and d[0]["b"] == ["1180"]
    assert d[0]["diff"] == -100.0                      # A minus B
    assert d[0]["unequal"] == [0]


def test_rows_on_one_side_only(con):
    r = reconcile(con, KEYS, COMPARE)
    assert [x["Order"] for x in r["only_a"]] == ["ORD-3"]
    # ORD-9 is in B once but twice in A: it is not "missing from A", it is ambiguous.
    assert [x["Order ID"] for x in r["only_b"]] == ["ORD-4"]


def test_a_repeated_key_is_set_aside_not_paired_by_guess(con):
    r = reconcile(con, KEYS, COMPARE)
    assert [x["Payment"] for x in r["duplicate_a"]] == ["pay_5", "pay_6"]
    assert "ORD-9" not in {m["key"][0] for m in r["matched"]}


def test_sums_of_the_first_compared_column(con):
    s = reconcile(con, KEYS, COMPARE)["sums"]
    assert s["matched"] == 2549.0        # 2450 + 99
    assert s["difference"] == -100.0
    assert s["only_a"] == 500.0 and s["only_b"] == 300.0


def test_text_values_compare_without_case_or_padding():
    con = con_with([["p", "K1", " Paid "]], [["K1", "paid", "x"]])
    assert reconcile(con, KEYS, COMPARE)["counts"]["matched"] == 1


def test_no_compare_columns_matches_on_the_key_alone(con):
    c = reconcile(con, KEYS, [])["counts"]
    assert (c["matched"], c["differs"]) == (3, 0)


def test_a_missing_column_is_said_plainly(con):
    with pytest.raises(ReconcileError):
        reconcile(con, [["Order", "Nope"]], COMPARE)
