"""Column transforms — `SET column = f(column)`.

This closes the gap recorded as `docs/problems/2026-07-14-01` P1: every other
write action is either a literal or a filter-plus-constant, so there was no way
to express "trim this column", "convert these text numbers to real numbers", or
"standardise these dates". Data cleaning is almost entirely made of those, so
without this the cleaning vertical cannot execute its own plan.

Three decisions shape this module:

**1. A named whitelist, not model-written SQL.** The read path is SELECT-only,
enforced by DuckDB's parser. A WRITE path driven by arbitrary model SQL is a far
larger risk surface and is not previewable in any meaningful way. Named
transforms are auditable, and each one can state exactly what it will do.

**2. Transforms never guess.** A value that does not clearly match what the
transform expects is left EXACTLY as it was. `to_number` rewrites `$1,234.50`
and `(45.00)`, and leaves `n/a` and the ambiguous `1 234,5` untouched — a
half-understood value must not be silently rewritten into a confident wrong one.
The count of what changed vs. what didn't is reported, so "5,747 converted, 3
could not" is visible before committing.

**3. Everything funnels through one SELECT.** `value_select()` produces
(__rowid, before, after) rows; the UPDATE and the preview are both built from
it. So what you are shown in the preview is computed by the same expression that
will run — they cannot drift apart.

Values stay VARCHAR because the base file is all-VARCHAR by design: `to_number`
normalises the TEXT so that the read layer's profiler will then type the column
as DOUBLE. Typing remains the read layer's job (architecture.md S6).
"""
from __future__ import annotations

from typing import Any

ROWID = "__rowid"


class TransformError(ValueError):
    """A transform request that cannot be built (unknown fn, bad args)."""


def _lit(v: Any) -> str:
    """A SQL string literal. Model-supplied args reach DuckDB only through here."""
    return "'" + str("" if v is None else v).replace("'", "''") + "'"


def _ident(name: str) -> str:
    return '"' + str(name).replace('"', '""') + '"'


# Common date layouts, tried in order. Ambiguous inputs (12/09/2015) resolve to
# the FIRST matching entry, which is why the preview showing before/after pairs
# matters more here than anywhere else — day/month order is a judgement call the
# user has to see and confirm.
_DATE_FORMATS = [
    "%Y-%m-%d", "%m/%d/%Y", "%d/%m/%Y", "%Y/%m/%d",
    "%d-%m-%Y", "%m-%d-%Y", "%d.%m.%Y",
    "%d %b %Y", "%b %d, %Y", "%d %B %Y", "%B %d, %Y",
    "%Y-%m-%d %H:%M:%S", "%m/%d/%Y %H:%M",
]

# A value worth treating as a number: optional sign/paren/currency, digits with
# optional thousands separators, optional decimals, optional trailing percent.
# Anything else is left alone rather than coerced.
_NUMLIKE = r"^[-+(]?\s*[$€£₹¥]?\s*[0-9][0-9,]*(\.[0-9]+)?\s*%?\s*\)?$"

# Squash internal whitespace runs and strip the ends. Real exports are full of
# doubled spaces, so trim without collapsing leaves the column still dirty.
def _clean_ws(c: str) -> str:
    return f"trim(regexp_replace({c}, '\\s+', ' ', 'g'))"


def _to_number(c: str) -> str:
    stripped = (
        f"regexp_replace(regexp_replace(trim({c}), '[^0-9.,\\-]', '', 'g'), ',', '', 'g')"
    )
    # (45.00) is accounting notation for negative.
    signed = (
        f"CASE WHEN regexp_matches(trim({c}), '^\\(.*\\)$') "
        f"THEN '-' || {stripped} ELSE {stripped} END"
    )
    return (
        f"CASE WHEN regexp_matches(trim({c}), {_lit(_NUMLIKE)}) "
        f"AND try_cast({signed} AS DOUBLE) IS NOT NULL "
        f"THEN {signed} ELSE {c} END"
    )


def _to_date(c: str, args: dict) -> str:
    fmts = args.get("formats") or _DATE_FORMATS
    if not isinstance(fmts, list) or not fmts:
        raise TransformError("to_date: 'formats' must be a non-empty list")
    out = str(args.get("output") or "%Y-%m-%d")
    fmt_list = "[" + ", ".join(_lit(f) for f in fmts) + "]"
    parsed = f"try_strptime(trim({c}), {fmt_list})"
    # Unparseable dates keep their original text.
    return f"coalesce(strftime({parsed}, {_lit(out)}), {c})"


def _title(c: str) -> str:
    # This DuckDB build has no initcap(); do it per word.
    words = f"string_split(lower({_clean_ws(c)}), ' ')"
    return (
        f"array_to_string(list_transform({words}, w -> "
        f"CASE WHEN length(w) > 0 THEN upper(w[1]) || w[2:] ELSE w END), ' ')"
    )


def _replace(c: str, args: dict) -> str:
    find = args.get("find")
    if find in (None, ""):
        raise TransformError("replace: 'find' is required")
    repl = args.get("replace", "")
    if args.get("regex"):
        return f"regexp_replace({c}, {_lit(find)}, {_lit(repl)}, 'g')"
    return f"replace({c}, {_lit(find)}, {_lit(repl)})"


def _extract(c: str, args: dict) -> str:
    pattern = args.get("pattern")
    if not pattern:
        raise TransformError("extract: 'pattern' is required")
    group = int(args.get("group", 1))
    got = f"regexp_extract({c}, {_lit(pattern)}, {group})"
    # No match -> keep the original rather than blanking the cell.
    return f"CASE WHEN {got} = '' THEN {c} ELSE {got} END"


def _map_values(c: str, args: dict) -> str:
    """Fold spelling variants onto one value. Matching is trimmed and
    case-insensitive, because that is exactly what the variants differ by."""
    mapping = args.get("mapping")
    if not isinstance(mapping, dict) or not mapping:
        raise TransformError("map_values: 'mapping' must be a non-empty object")
    key = f"lower(trim({c}))"
    whens = " ".join(
        f"WHEN {key} = lower(trim({_lit(old)})) THEN {_lit(new)}"
        for old, new in mapping.items()
    )
    return f"CASE {whens} ELSE {c} END"


# Scalar transforms: column expression in, column expression out.
_SCALAR = {
    "trim": lambda c, a: _clean_ws(c),
    "upper": lambda c, a: f"upper({_clean_ws(c)})",
    "lower": lambda c, a: f"lower({_clean_ws(c)})",
    "title": lambda c, a: _title(c),
    "to_number": lambda c, a: _to_number(c),
    "to_date": _to_date,
    "replace": _replace,
    "extract": _extract,
    "map_values": _map_values,
}

# fill_down needs a window, not a scalar expression, so it is built separately.
TRANSFORMS = sorted([*_SCALAR.keys(), "fill_down"])


def value_select(table: str, header: str, fn: str, args: dict | None = None) -> str:
    """`SELECT __rowid, before, after FROM table` for one transform.

    The single source of truth for what a transform does: the UPDATE and the
    preview are both built from this, so the preview cannot show one thing and
    the commit do another.
    """
    args = args or {}
    c = _ident(header)
    t = _ident(table)

    if fn == "fill_down":
        # Carry the last non-blank value downward in __rowid order — the fix for
        # exports that only label the first row of each group.
        after = (
            f"coalesce(last_value(nullif(trim({c}), '') IGNORE NULLS) OVER "
            f"(ORDER BY {_ident(ROWID)} ROWS BETWEEN UNBOUNDED PRECEDING AND CURRENT ROW), {c})"
        )
    elif fn in _SCALAR:
        after = _SCALAR[fn](c, args)
    else:
        raise TransformError(
            f"unknown transform {fn!r} (available: {', '.join(TRANSFORMS)})"
        )

    return (
        f'SELECT {_ident(ROWID)} AS rid, {c} AS before, {after} AS after FROM {t}'
    )


def update_sql(table: str, header: str, fn: str, args: dict | None = None) -> str:
    """The UPDATE that applies a transform, touching only rows it changes."""
    t = _ident(table)
    return (
        f'UPDATE {t} SET {_ident(header)} = s.after '
        f'FROM ({value_select(table, header, fn, args)}) s '
        f'WHERE {t}.{_ident(ROWID)} = s.rid AND s.after IS DISTINCT FROM s.before'
    )


def preview(con, table: str, header: str, fn: str, args: dict | None = None,
            samples: int = 5) -> dict:
    """What this transform would do, without doing it.

    Returns {changed, unchanged, blank, samples:[{before, after}]}. `unchanged`
    is the honest half: it is how the user learns that 3 of 5,750 values could
    not be converted BEFORE committing, rather than discovering it later.
    """
    sel = value_select(table, header, fn, args)
    changed, unchanged, blank = con.execute(
        f"""
        SELECT count(*) FILTER (WHERE after IS DISTINCT FROM before),
               count(*) FILTER (WHERE after IS NOT DISTINCT FROM before),
               count(*) FILTER (WHERE coalesce(trim(before), '') = '')
        FROM ({sel})
        """
    ).fetchone()

    rows = con.execute(
        f"""
        SELECT before, after FROM ({sel})
        WHERE after IS DISTINCT FROM before
        ORDER BY rid LIMIT {int(samples)}
        """
    ).fetchall()

    return {
        "changed": int(changed or 0),
        "unchanged": int(unchanged or 0),
        "blank": int(blank or 0),
        "samples": [{"before": b, "after": a} for b, a in rows],
    }
