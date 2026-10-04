"""
Reconciliation: do two sheets agree?

"Razorpay settlement vs Orders": line the rows up by a key (order id), compare
the values that should agree (amount), and say exactly which rows match, which
differ and by how much, and which exist on one side only.

Runs on the connection `pipeline.open_run_connection` builds, with sheet A as
`staging` and sheet B as `base_raw` - both at their current state, locked out
of the filesystem and network.

WHAT COUNTS AS THE SAME
-----------------------
Keys are compared trimmed, case-insensitively, and with a trailing ".0"
removed, because one export writes 24117 and another 24117.0 for the same
order. Values are compared as numbers when both sides are numbers (within half
a paisa/cent, so 2450 and 2450.00 agree) and as trimmed, case-insensitive text
otherwise. A blank and a missing value are the same thing.

WHAT IS SET ASIDE, NOT GUESSED
------------------------------
A row with a blank key cannot be matched to anything. A key that appears more
than once on a side cannot be matched one-to-one - pairing them up would be a
guess presented as a fact. Both are counted and listed separately instead of
being forced into "matched" or "missing".
"""
from __future__ import annotations

from typing import Any

import duckdb

from app.ai.projection import ROWID

class ReconcileError(ValueError):
    """The comparison cannot run. The message is written for the user."""


def _q(name: str) -> str:
    return '"' + str(name).replace('"', '""') + '"'


def _norm(expr: str) -> str:
    return f"regexp_replace(lower(trim(CAST({expr} AS VARCHAR))), '[.]0+$', '')"


def _num(expr: str) -> str:
    return f"TRY_CAST(replace(trim(CAST({expr} AS VARCHAR)), ',', '') AS DOUBLE)"


def _columns(con: duckdb.DuckDBPyConnection, table: str) -> list[str]:
    return [r[0] for r in con.execute(f"DESCRIBE {_q(table)}").fetchall() if r[0] != ROWID]


def _prepare(con, table: str, out: str, key_cols: list[str]) -> None:
    """`out`: the table plus `_k` (normalised key), `_blank`, `_dup`."""
    parts = [f"coalesce({_norm(_q(c))}, '')" for c in key_cols]
    # chr(31) between the parts, so ("ab", "c") and ("a", "bc") stay different keys.
    key = " || chr(31) || ".join(parts)
    blank = " AND ".join(f"{p} = ''" for p in parts)
    con.execute(f"DROP TABLE IF EXISTS {out}")
    con.execute(
        f"CREATE TEMP TABLE {out} AS "
        f"SELECT t.*, ({key}) AS _k, ({blank}) AS _blank, "
        f"       COUNT(*) OVER (PARTITION BY ({key})) > 1 AS _dup "
        f"FROM {_q(table)} t"
    )


def reconcile(
    con: duckdb.DuckDBPyConnection,
    keys: list[list[str]],
    compare: list[list[str]],
    *,
    limit: int = 200,
) -> dict:
    """Compare `staging` (A) with `base_raw` (B).

    keys:    [[column in A, column in B], ...]  - rows with the same key are the same thing
    compare: [[column in A, column in B], ...]  - values that should agree (may be empty)
    """
    a_cols, b_cols = _columns(con, "staging"), _columns(con, "base_raw")
    for pair, what in [(p, "key") for p in keys] + [(p, "compare") for p in compare]:
        if len(pair) != 2 or pair[0] not in a_cols or pair[1] not in b_cols:
            raise ReconcileError(
                f"A {what} column is missing: "
                f"{pair[0] if pair and pair[0] not in a_cols else pair[1] if len(pair) > 1 else '?'} "
                "is not in that sheet any more. Edit the reconciliation and pick the column again."
            )
    if not keys:
        raise ReconcileError("Choose the column that identifies a row in each sheet.")

    _prepare(con, "staging", "_ra", [k[0] for k in keys])
    _prepare(con, "base_raw", "_rb", [k[1] for k in keys])
    ok = "NOT _blank AND NOT _dup"

    def same(i: int) -> str:
        ac, bc = _q(compare[i][0]), _q(compare[i][1])
        na, nb = _num(f"a.{ac}"), _num(f"b.{bc}")
        return (
            f"CASE WHEN {na} IS NOT NULL AND {nb} IS NOT NULL THEN abs({na} - {nb}) < 0.005 "
            f"ELSE coalesce(lower(trim(CAST(a.{ac} AS VARCHAR))), '') = "
            f"     coalesce(lower(trim(CAST(b.{bc} AS VARCHAR))), '') END"
        )

    all_same = " AND ".join(same(i) for i in range(len(compare))) or "TRUE"
    join = "FROM _ra a JOIN _rb b ON a._k = b._k WHERE NOT a._blank AND NOT a._dup AND NOT b._blank AND NOT b._dup"

    def one(sql: str) -> Any:
        return con.execute(sql).fetchone()[0]

    counts = {
        "rows_a": int(one("SELECT COUNT(*) FROM _ra")),
        "rows_b": int(one("SELECT COUNT(*) FROM _rb")),
        "matched": int(one(f"SELECT COUNT(*) {join} AND ({all_same})")),
        "differs": int(one(f"SELECT COUNT(*) {join} AND NOT ({all_same})")),
        "only_a": int(one(f"SELECT COUNT(*) FROM _ra a WHERE {ok} AND NOT EXISTS (SELECT 1 FROM _rb b WHERE b._k = a._k AND NOT b._blank)")),
        "only_b": int(one(f"SELECT COUNT(*) FROM _rb b WHERE {ok} AND NOT EXISTS (SELECT 1 FROM _ra a WHERE a._k = b._k AND NOT a._blank)")),
        "blank_a": int(one("SELECT COUNT(*) FROM _ra WHERE _blank")),
        "blank_b": int(one("SELECT COUNT(*) FROM _rb WHERE _blank")),
        "duplicate_a": int(one("SELECT COUNT(*) FROM _ra WHERE _dup AND NOT _blank")),
        "duplicate_b": int(one("SELECT COUNT(*) FROM _rb WHERE _dup AND NOT _blank")),
        # A row that is fine on its own side, but whose key repeats on the
        # OTHER side: it has several candidates, so it is neither matched nor
        # missing. Counted, so every row of each sheet is in exactly one bucket.
        "ambiguous_a": int(one(f"SELECT COUNT(*) FROM _ra a WHERE {ok} AND EXISTS (SELECT 1 FROM _rb b WHERE b._k = a._k AND b._dup AND NOT b._blank)")),
        "ambiguous_b": int(one(f"SELECT COUNT(*) FROM _rb b WHERE {ok} AND EXISTS (SELECT 1 FROM _ra a WHERE a._k = b._k AND a._dup AND NOT a._blank)")),
    }

    # Totals of the first compared column, when it is money-like on both sides.
    sums: dict = {}
    if compare:
        na, nb = _num(f"a.{_q(compare[0][0])}"), _num(f"b.{_q(compare[0][1])}")
        row = con.execute(
            f"SELECT SUM(CASE WHEN ({all_same}) THEN {na} END), "
            f"       SUM(CASE WHEN NOT ({all_same}) THEN {na} - {nb} END) {join}"
        ).fetchone()
        sums["matched"], sums["difference"] = row[0], row[1]
        sums["only_a"] = one(
            f"SELECT SUM({_num(_q(compare[0][0]))}) FROM _ra a WHERE {ok} "
            "AND NOT EXISTS (SELECT 1 FROM _rb b WHERE b._k = a._k AND NOT b._blank)")
        sums["only_b"] = one(
            f"SELECT SUM({_num(_q(compare[0][1]))}) FROM _rb b WHERE {ok} "
            "AND NOT EXISTS (SELECT 1 FROM _ra a WHERE a._k = b._k AND NOT a._blank)")

    def rows(sql: str) -> list[dict]:
        cur = con.execute(sql)
        names = [d[0] for d in cur.description]
        return [dict(zip(names, r)) for r in cur.fetchall()]

    key_sel = ", ".join(f"a.{_q(k[0])} AS k{i}" for i, k in enumerate(keys))
    cmp_sel = "".join(
        f", a.{_q(c[0])} AS a{i}, b.{_q(c[1])} AS b{i}" for i, c in enumerate(compare)
    )
    diff_sel = (
        f", {_num('a.' + _q(compare[0][0]))} - {_num('b.' + _q(compare[0][1]))} AS diff"
        if compare else ", NULL AS diff"
    )

    def paired(where: str) -> list[dict]:
        out = []
        for r in rows(f"SELECT {key_sel}{cmp_sel}{diff_sel} {join} AND {where} "
                      f"ORDER BY a.{_q(ROWID)} LIMIT {int(limit)}"):
            out.append({
                "key": [r[f"k{i}"] for i in range(len(keys))],
                "a": [r[f"a{i}"] for i in range(len(compare))],
                "b": [r[f"b{i}"] for i in range(len(compare))],
                "diff": r["diff"],
                # Which compared pairs disagree, by position.
                "unequal": [],
            })
        return out

    differs = paired(f"NOT ({all_same})")
    if differs and len(compare) > 1:
        flags = rows(
            "SELECT " + ", ".join(f"NOT ({same(i)}) AS u{i}" for i in range(len(compare)))
            + f" {join} AND NOT ({all_same}) ORDER BY a.{_q(ROWID)} LIMIT {int(limit)}"
        )
        for d, f in zip(differs, flags):
            d["unequal"] = [i for i in range(len(compare)) if f[f"u{i}"]]
    else:
        for d in differs:
            d["unequal"] = [0] if compare else []

    def side(table: str, cols: list[str], lead: list[str], where: str) -> list[dict]:
        # The key and the compared columns first - they are why the row is
        # listed - then whatever else fits.
        show = (lead + [c for c in cols if c not in lead])[:10]
        sel = ", ".join(f"t.{_q(c)}" for c in show)
        data = con.execute(
            f"SELECT {sel} FROM {table} t WHERE {where} ORDER BY t.{_q(ROWID)} LIMIT {int(limit)}"
        ).fetchall()
        return [dict(zip(show, r)) for r in data]

    lead_a = list(dict.fromkeys([k[0] for k in keys] + [c[0] for c in compare]))
    lead_b = list(dict.fromkeys([k[1] for k in keys] + [c[1] for c in compare]))
    not_in_b = "NOT t._blank AND NOT t._dup AND NOT EXISTS (SELECT 1 FROM _rb b WHERE b._k = t._k AND NOT b._blank)"
    not_in_a = "NOT t._blank AND NOT t._dup AND NOT EXISTS (SELECT 1 FROM _ra a WHERE a._k = t._k AND NOT a._blank)"
    return {
        "counts": counts,
        "sums": {k: (round(float(v), 2) if v is not None else None) for k, v in sums.items()},
        "differs": differs,
        "matched": paired(f"({all_same})")[:50],
        "only_a": side("_ra", a_cols, lead_a, not_in_b),
        "only_b": side("_rb", b_cols, lead_b, not_in_a),
        "duplicate_a": side("_ra", a_cols, lead_a, "t._dup AND NOT t._blank"),
        "duplicate_b": side("_rb", b_cols, lead_b, "t._dup AND NOT t._blank"),
        "columns_a": a_cols,
        "columns_b": b_cols,
    }
