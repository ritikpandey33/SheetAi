"""
Tell the user what is wrong with their sheet, before they have to ask.

THE PROBLEM THIS SOLVES
-----------------------
The product promises to do tedious work. But on upload it said nothing, so the
user had to already know what the tedious work was and describe it — on a file
with 6,096 rows and 23 columns that nobody can eyeball. That inverts the whole
value proposition and leaves a blank chat box where the pitch should be.

WHY THESE CHECKS AND NOT "AI, FIND PROBLEMS"
-------------------------------------------
Every finding here is DETERMINISTIC. An NPI either passes its check digit or it
does not; a date is either in the past or it is not. No model is involved in
detection, which means:

  * the counts are exact and defensible ("12 of 340", not "several")
  * it costs nothing per scan and cannot hallucinate a problem
  * it runs in the same second the file lands

The model's job starts AFTER: each finding carries a `fix_goal`, a plain
sentence handed to the agent when the user clicks Fix. Detection is arithmetic;
repair is language.

WHY HEALTHCARE-SPECIFIC CHECKS
------------------------------
A generic "you have blank cells" report is a commodity. "12 of your 340 NPIs
fail their check digit and 3 licenses expired last month" is not, and it is the
difference between a demo that impresses and one that shrugs. NPI and DEA both
carry checksums that can be verified offline, with no registry lookup and no
network call — so the sharpest findings in the report are also the cheapest.
"""
from __future__ import annotations

import datetime as _dt
import re
from typing import Any, Optional

# ── Identifier checksums (offline, exact) ────────────────────────────────────

def npi_is_valid(value: Any) -> bool:
    """A 10-digit NPI whose last digit is a Luhn check over `80840` + first 9.

    The 80840 prefix is the ISO 7812 issuer for US healthcare, and it is what
    makes this a real check rather than a length test: a transposed or mistyped
    digit fails it ~90% of the time.
    """
    digits = "".join(c for c in str(value) if c.isdigit())
    if len(digits) != 10:
        return False
    payload = "80840" + digits[:9]
    total, double = 0, True
    for ch in reversed(payload):
        n = int(ch)
        if double:
            n *= 2
            if n > 9:
                n -= 9
        total += n
        double = not double
    return (10 - total % 10) % 10 == int(digits[9])


def dea_is_valid(value: Any) -> bool:
    """Two letters then seven digits, the last a checksum over the other six."""
    text = str(value).strip().upper().replace(" ", "").replace("-", "")
    if len(text) != 9 or not text[:2].isalpha() or not text[2:].isdigit():
        return False
    d = [int(c) for c in text[2:]]
    return (d[0] + d[2] + d[4] + 2 * (d[1] + d[3] + d[5])) % 10 == d[6]


# Excel turns a long identifier into a float and prints it like this. The value
# is then unrecoverable — 1.23457E+09 has lost its last digits for good — so
# this is reported as data LOSS, not as a formatting nit.
SCIENTIFIC = re.compile(r"^-?\d(?:\.\d+)?[eE][+-]?\d+$")

# Dates as they actually appear in exports, most specific first.
DATE_FORMATS = [
    ("%Y-%m-%d", "YYYY-MM-DD"),
    ("%d/%m/%Y", "DD/MM/YYYY"),
    ("%m/%d/%Y", "MM/DD/YYYY"),
    ("%d-%b-%Y", "DD-Mon-YYYY"),
    ("%b %d, %Y", "Mon DD, YYYY"),
    ("%d.%m.%Y", "DD.MM.YYYY"),
]

# The rough shape of every format above, checked before any strptime. It only
# ever rejects text none of them could accept, so it changes no result — but a
# failed strptime raises, and an ID or money column has ~100k distinct values
# times six formats. Without it the scan took 19-25 s on a 100k-row sales
# sheet, nearly all of it here (measured 2026-10-03). Keep it a SUPERSET of the
# formats: a value it wrongly rejects is a date the scan silently stops seeing.
_DATE_SHAPE = re.compile(
    r"^(?:\d{1,4}[-/.]\d{1,2}[-/.]\d{1,4}"     # 2024-01-31, 31/01/2024, 31.01.2024
    r"|\d{1,2}-[A-Za-z]{3}-\d{1,4}"             # 31-Jan-2024
    r"|[A-Za-z]{3} {1,2}\d{1,2}, *\d{1,4})$"     # Jan 31, 2024
)


def parse_date(text: str) -> tuple[Optional[_dt.date], Optional[str]]:
    """(date, format label). Both None when nothing matches."""
    t = str(text).strip()
    if not t or not _DATE_SHAPE.match(t):
        return None, None
    for fmt, label in DATE_FORMATS:
        try:
            return _dt.datetime.strptime(t, fmt).date(), label
        except ValueError:
            continue
    return None, None


# ── Column identification ────────────────────────────────────────────────────
#
# By CONTENT first, name second. Headers in real exports are unreliable — the
# whole ingest layer exists because of that — and a column called "Provider ID"
# holding NPIs is more common than one helpfully called "NPI".

_NPI_NAME = re.compile(r"\bnpi\b|national.?provider", re.I)
_DEA_NAME = re.compile(r"\bdea\b", re.I)
_EXPIRY_NAME = re.compile(r"expir|expiry|valid.?(un)?til|renew", re.I)


def looks_like_npi(header: str, values: list[str]) -> bool:
    """Named NPI, or overwhelmingly made of numbers that pass the check digit.

    The check-digit RATE is what separates NPIs from the other 10-digit column
    every US dataset has: phone numbers. Random 10-digit numbers pass by chance
    about 10% of the time, so a 70% floor cannot be reached by accident — while
    still catching a column where a real minority is broken, which is exactly
    the case worth reporting.
    """
    if not values:
        return False
    if _NPI_NAME.search(header or ""):
        return True
    ten_digit = [v for v in values if len(re.sub(r"\D", "", v)) == 10]
    if len(ten_digit) < max(5, 0.9 * len(values)):
        return False
    passing = sum(1 for v in ten_digit if npi_is_valid(v))
    return passing >= 0.7 * len(ten_digit)


def looks_like_dea(header: str, values: list[str]) -> bool:
    if not values:
        return False
    if _DEA_NAME.search(header or ""):
        return True
    shaped = [v for v in values if re.fullmatch(r"[A-Za-z]{2}\d{7}", v.strip())]
    if len(shaped) < max(5, 0.9 * len(values)):
        return False
    return sum(1 for v in shaped if dea_is_valid(v)) >= 0.7 * len(shaped)


# ── Findings ─────────────────────────────────────────────────────────────────

def _finding(
    kind: str,
    severity: str,
    title: str,
    count: int,
    *,
    column: Optional[str] = None,
    detail: str = "",
    examples: Optional[list[str]] = None,
    fix_goal: Optional[str] = None,
) -> dict:
    return {
        "kind": kind,
        # error   = this will break something downstream
        # warning = probably wrong, a human should look
        # info    = worth knowing, not necessarily wrong
        "severity": severity,
        "title": title,
        "count": count,
        "column": column,
        "detail": detail,
        # Real values, so the user can confirm the finding is real rather than
        # taking our word for it. Capped — this goes in a UI card.
        "examples": (examples or [])[:5],
        # The sentence handed to the agent when they click Fix. None means we
        # can detect it but should not pretend we can safely repair it.
        "fix_goal": fix_goal,
    }


SEVERITY_ORDER = {"error": 0, "warning": 1, "info": 2}


def _values_with_counts(con, column: str) -> list[tuple[str, int]]:
    """Distinct non-empty values of a column, with how often each occurs.

    Read from `base_raw`, never the typed `sheet` view: typing is a read-time
    interpretation, and it has already hidden the very defects being looked for
    — a leading zero, a scientific-notation blowout, a stray space.

    Grouping rather than fetching every row is what keeps a 100k-row scan cheap
    for the checks that care about the SET of values (case variants, padding)
    rather than about individual rows.
    """
    safe = column.replace('"', '""')
    empty = "''"
    rows = con.execute(
        f'SELECT "{safe}" AS v, COUNT(*) AS n FROM base_raw '
        f'WHERE "{safe}" IS NOT NULL AND "{safe}" <> {empty} GROUP BY 1'
    ).fetchall()
    return [(str(v), int(n)) for v, n in rows]


def _check_identifiers(col: dict, values: list[tuple[str, int]]) -> list[dict]:
    """NPI / DEA check digits, and Excel's silent destruction of long numbers."""
    out: list[dict] = []
    header = col["header"]
    flat = [v for v, _ in values]

    # Scientific notation FIRST: it is data loss, not a formatting problem, and
    # it also explains why the checksums below might be failing.
    sci = [(v, n) for v, n in values if SCIENTIFIC.match(v.strip())]
    if sci:
        total = sum(n for _, n in sci)
        out.append(_finding(
            "scientific_notation", "error",
            f'{total} value(s) in "{header}" were destroyed by Excel',
            total, column=header,
            detail="Excel converted these to floating point and printed them in "
                   "scientific notation. The original digits are GONE - they "
                   "cannot be recovered from this file, only re-exported from "
                   "the source with the column formatted as text.",
            examples=[v for v, _ in sci],
            fix_goal=None,      # honestly unrecoverable; do not offer a repair
        ))

    is_npi = looks_like_npi(header, flat)
    is_dea = looks_like_dea(header, flat)

    if is_npi:
        bad = [(v, n) for v, n in values if not npi_is_valid(v)]
        if bad:
            total = sum(n for _, n in bad)
            out.append(_finding(
                "npi_invalid", "error",
                f'{total} NPI(s) in "{header}" fail their check digit',
                total, column=header,
                detail="An NPI's last digit is a checksum over the other nine. "
                       "These will be rejected by any system that validates "
                       "them, and a claim filed against one is denied.",
                examples=[v for v, _ in bad],
                fix_goal=f'Show me every row where "{header}" is not a valid '
                         f"10-digit NPI, so I can correct them. Do not guess "
                         f"replacement values.",
            ))

    if is_dea:
        bad = [(v, n) for v, n in values if not dea_is_valid(v)]
        if bad:
            total = sum(n for _, n in bad)
            out.append(_finding(
                "dea_invalid", "error",
                f'{total} DEA number(s) in "{header}" fail their checksum',
                total, column=header,
                detail="A DEA number's last digit is a checksum over the six "
                       "before it. These are mistyped or truncated.",
                examples=[v for v, _ in bad],
                fix_goal=f'List the rows where "{header}" is not a valid DEA '
                         f"number so they can be corrected at source.",
            ))

    # A repeated IDENTIFIER is a duplicate record - a different and more serious
    # thing than a repeated name.
    if is_npi or is_dea:
        dupes = [(v, n) for v, n in values if n > 1]
        if dupes:
            extra = sum(n - 1 for _, n in dupes)
            out.append(_finding(
                "duplicate_identifier", "warning",
                f'{len(dupes)} identifier(s) in "{header}" appear more than once',
                extra, column=header,
                detail=f"{extra} row(s) beyond the first occurrence. An "
                       "identifier is meant to be unique, so these are either "
                       "duplicate records or one entity split across rows.",
                examples=[f"{v} x{n}" for v, n in dupes],
                fix_goal=f'Show the rows where "{header}" is duplicated, so I can '
                         f"see whether they are true duplicates.",
            ))
    return out


def _check_dates(col: dict, values: list[tuple[str, int]]) -> list[dict]:
    """Mixed formats, and credentials that have already expired."""
    out: list[dict] = []
    header = col["header"]
    parsed = [(v, n) + parse_date(v) for v, n in values]
    dated = [(v, n, d, f) for v, n, d, f in parsed if d is not None]
    # Measured over ROWS, not distinct values. Expiry dates cluster hard - a
    # 300-row roster can have four distinct dates - and an earlier version
    # required 5 distinct parseable values, so it silently skipped exactly the
    # columns this check exists for. Caught only by planting known-expired
    # dates in a test roster and noticing nothing was reported.
    rows_total = sum(n for _, n in values)
    rows_dated = sum(n for _, n, _, _ in dated)
    if rows_total < 5 or rows_dated < 0.8 * rows_total:
        return out                       # not a date column

    formats = {f for _, _, _, f in dated}
    if len(formats) > 1:
        out.append(_finding(
            "mixed_date_formats", "warning",
            f'"{header}" mixes {len(formats)} date formats',
            sum(n for _, n, _, _ in dated), column=header,
            detail="Formats present: " + ", ".join(sorted(formats)) +
                   ". One column with two formats sorts wrongly and is "
                   "ambiguous: 03/04 is two different days depending on which.",
            examples=[v for v, _, _, _ in dated[:5]],
            fix_goal=f'Standardise every value in "{header}" to YYYY-MM-DD.',
        ))

    # Only when the NAME says it is an expiry. A past date in "Date of Birth" is
    # not a finding, and reporting it teaches the user to ignore the report.
    if _EXPIRY_NAME.search(header or ""):
        today = _dt.date.today()
        expired = [(v, n, d) for v, n, d, _ in dated if d < today]
        if expired:
            total = sum(n for _, n, _ in expired)
            out.append(_finding(
                "expired", "error",
                f'{total} row(s) have already expired in "{header}"',
                total, column=header,
                detail=f"Dates before {today.isoformat()}. If this column "
                       "governs eligibility, those rows are not currently valid.",
                examples=[v for v, _, _ in sorted(expired, key=lambda t: t[2])],
                fix_goal=f'Show me every row where "{header}" is in the past, '
                         f"most overdue first.",
            ))
    return out


def _check_hygiene(col: dict, values: list[tuple[str, int]]) -> list[dict]:
    """Defects that are not domain-specific but silently break grouping."""
    out: list[dict] = []
    header = col["header"]

    padded = [(v, n) for v, n in values if v != v.strip()]
    if padded:
        total = sum(n for _, n in padded)
        out.append(_finding(
            "whitespace", "warning",
            f'{total} value(s) in "{header}" have leading or trailing spaces',
            total, column=header,
            detail="Invisible in the grid, but ' Acme' and 'Acme' are two "
                   "different values to every GROUP BY, join and lookup.",
            examples=[repr(v) for v, _ in padded],
            fix_goal=f'Trim leading and trailing whitespace from "{header}".',
        ))

    # Values identical once case and spacing are ignored. Reported only when
    # they genuinely collapse, so "USA"/"usa" shows up and "NY"/"NJ" does not.
    groups: dict[str, list[tuple[str, int]]] = {}
    for v, n in values:
        groups.setdefault(" ".join(v.split()).casefold(), []).append((v, n))
    variants = {k: g for k, g in groups.items() if len({v for v, _ in g}) > 1}
    if variants:
        affected = sum(n for g in variants.values() for _, n in g)
        sample = list(variants.values())[:3]
        out.append(_finding(
            "case_variants", "warning",
            f'{len(variants)} value(s) in "{header}" are written several ways',
            affected, column=header,
            detail="The same value with different capitalisation or spacing. "
                   "Each spelling counts as its own category in any total.",
            examples=[" / ".join(sorted({v for v, _ in g})) for g in sample],
            fix_goal=f'Fold the case and spacing variants in "{header}" into one '
                     f"spelling each, keeping the most common form.",
        ))
    return out


def _check_shape(con, columns: list[dict], total_rows: int) -> list[dict]:
    """Sheet-level findings: empty columns, duplicate rows, numbers as text."""
    out: list[dict] = []

    empty_cols = [c["header"] for c in columns if c["total"] == 0]
    if empty_cols:
        out.append(_finding(
            "empty_columns", "info",
            f"{len(empty_cols)} column(s) are completely empty",
            len(empty_cols),
            detail="Not a single value in any row: " + ", ".join(empty_cols[:8]) +
                   ("..." if len(empty_cols) > 8 else "") +
                   ". Usually template columns nobody filled in.",
            examples=empty_cols,
            fix_goal="Drop the columns that are completely empty.",
        ))

    # Numbers held as text: the defect that silently breaks SUM and sorting.
    text_numbers = [
        c for c in columns
        if c["sql_type"] == "VARCHAR" and c["numeric"] > 0
        and c["numeric"] >= 0.9 * max(c["total"], 1) and not c.get("leading_zero")
    ]
    for c in text_numbers:
        out.append(_finding(
            "numbers_as_text", "warning",
            f'{c["numeric"]} value(s) in "{c["header"]}" are numbers stored as text',
            c["numeric"], column=c["header"],
            detail="Sorting puts 9 after 144, filters compare alphabetically, "
                   "and totals either fail or silently skip rows.",
            fix_goal=f'Convert "{c["header"]}" to numbers, leaving any value '
                     f"that is not a clean number as it is.",
        ))

    # Leading zeros are the OPPOSITE finding: they look numeric but must not be
    # converted. Called out so nobody 'helpfully' fixes them.
    for c in columns:
        # Digits only. A date like 03/15/2027 also "starts with a zero", and
        # calling it an identifier is worse than saying nothing.
        looks_numeric_id = c["sql_type"] == "VARCHAR" and c["numeric"] >= 0.9 * max(c["total"], 1)
        if c.get("leading_zero") and looks_numeric_id:
            out.append(_finding(
                "leading_zero_ids", "info",
                f'"{c["header"]}" holds identifiers with leading zeros',
                c["total"], column=c["header"],
                detail="These must stay text. Converting them to numbers turns "
                       "007 into 7 and destroys the identifier.",
                fix_goal=None,
            ))

    names = [c["header"] for c in columns]
    if names and total_rows:
        cols_sql = ", ".join('"' + n.replace('"', '""') + '"' for n in names)
        dupes = con.execute(
            f"SELECT COUNT(*) FROM (SELECT {cols_sql}, COUNT(*) AS n "
            f"FROM base_raw GROUP BY ALL HAVING COUNT(*) > 1)"
        ).fetchone()[0]
        if dupes:
            extra = con.execute(
                f"SELECT COALESCE(SUM(n - 1), 0) FROM (SELECT {cols_sql}, "
                f"COUNT(*) AS n FROM base_raw GROUP BY ALL HAVING COUNT(*) > 1)"
            ).fetchone()[0]
            out.append(_finding(
                "duplicate_rows", "warning",
                f"{int(extra)} duplicate row(s)",
                int(extra),
                detail=f"{dupes} distinct row(s) appear more than once, "
                       f"{int(extra)} copies beyond the first. Every count and "
                       "total in this sheet is currently overstated.",
                fix_goal="Remove rows that are exact duplicates of another row, "
                         "keeping one of each.",
            ))
    return out


def scan_sheet(con, columns: list[dict], meta: dict) -> dict:
    """Every finding for a sheet, worst first.

    `con` is a built projection connection (it has `base_raw`), `columns` its
    profiles. No model is called: detection is arithmetic, and that is what
    makes the counts defensible.
    """
    findings: list[dict] = []
    total_rows = int(meta.get("data_rows") or 0)
    live = [c for c in columns if c["total"] > 0]

    # Structurally-empty rows FIRST, so their blanks are not then re-counted
    # once per column. See _near_empty_rows for the case that forced this.
    near = _near_empty_rows(con, live) if live else {}
    if near:
        held = ", ".join(f'{n}' for n, _ in near["held"][:3])
        findings.append(_finding(
            "near_empty_rows", "warning",
            f"{near['count']} row(s) are empty apart from "
            f"{held or 'a stray value'}",
            near["count"],
            detail=f"These rows fill {near['threshold']} column(s) or fewer out "
                   f"of {len(live)}. They are almost always placeholders or "
                   "export artefacts rather than records.",
            examples=near["examples"],
            fix_goal="Delete the rows that are empty except for one or two "
                     "placeholder values.",
        ))

    blanks = _blanks_excluding(con, live, near, total_rows) if live else {}
    remaining_rows = total_rows - near.get("count", 0)

    for col in columns:
        if col["total"] == 0:
            continue                     # empty columns are a shape finding
        values = _values_with_counts(con, col["header"])
        if not values:
            continue
        findings.extend(_check_identifiers(col, values))
        findings.extend(_check_dates(col, values))
        findings.extend(_check_hygiene(col, values))

        # Blanks among the REAL rows. The junk rows are already reported once,
        # above; counting them again here is how one problem became nine.
        gaps = blanks.get(col["header"], col["empty"])
        if gaps and remaining_rows and gaps >= 0.01 * remaining_rows:
            findings.append(_finding(
                "blanks", "warning",
                f'{gaps} row(s) have no "{col["header"]}"',
                gaps, column=col["header"],
                detail=f'{gaps} of {remaining_rows} real rows '
                       f'({gaps * 100 // max(remaining_rows, 1)}%) are blank. '
                       "If this field is required downstream, those rows fail.",
                fix_goal=f'Show me the rows where "{col["header"]}" is blank.',
            ))

    findings.extend(_check_shape(con, columns, total_rows))
    findings.sort(key=lambda f: (SEVERITY_ORDER.get(f["severity"], 9), -f["count"]))

    return {
        "total_rows": total_rows,
        "total_columns": len(columns),
        "findings": findings,
        "counts": {
            level: sum(1 for f in findings if f["severity"] == level)
            for level in ("error", "warning", "info")
        },
    }


def _blank(col: str) -> str:
    safe = col.replace('"', '""')
    return f'("{safe}" IS NULL OR "{safe}" = \'\')'


def _near_empty_rows(con, columns: list[dict]) -> dict:
    """Rows that are blank in almost every column, and what little they hold.

    THE reason this exists: a real sheet had 79 rows containing nothing but
    `DrawingID = "NO DRAWING"`. Reported per column, that became NINE separate
    findings — "79 rows have no PartNumber", "79 rows have no PartDesc", and so
    on — burying the one fact the user needed, which is that 79 rows are junk.

    Nine true statements that add up to a misleading report is still a bad
    report. Collapse them.
    """
    names = [c["header"] for c in columns]
    if len(names) < 4:
        return {}                       # too narrow for "mostly blank" to mean anything

    filled_expr = " + ".join(f"CASE WHEN {_blank(n)} THEN 0 ELSE 1 END" for n in names)
    # A row filling under a fifth of its columns is structurally empty rather
    # than merely incomplete. Below 4 columns the ratio is meaningless, hence
    # the guard above.
    threshold = max(1, len(names) // 5)

    rows = con.execute(
        f"SELECT COUNT(*) FROM base_raw WHERE ({filled_expr}) <= {threshold} "
        f"AND ({filled_expr}) > 0"
    ).fetchone()[0]
    if not rows:
        return {}

    # Which columns those rows DO fill - that is the tell ("NO DRAWING").
    held = []
    for n in names:
        c = con.execute(
            f"SELECT COUNT(*) FROM base_raw WHERE ({filled_expr}) <= {threshold} "
            f"AND ({filled_expr}) > 0 AND NOT {_blank(n)}"
        ).fetchone()[0]
        if c:
            held.append((n, c))
    held.sort(key=lambda t: -t[1])

    examples = []
    if held:
        top = held[0][0].replace('"', '""')
        examples = [
            f'{held[0][0]} = {v!r}'
            for (v,) in con.execute(
                f'SELECT DISTINCT "{top}" FROM base_raw WHERE ({filled_expr}) <= '
                f'{threshold} AND ({filled_expr}) > 0 AND NOT {_blank(held[0][0])} LIMIT 3'
            ).fetchall()
        ]

    return {
        "count": int(rows),
        "threshold": threshold,
        "held": held,
        "examples": examples,
        "filled_expr": filled_expr,
    }


def _blanks_excluding(con, columns: list[dict], near: dict, total_rows: int) -> dict:
    """Blank counts per column, ignoring the structurally-empty rows.

    Without this the same 79 junk rows are counted again in every column, and
    the report says the same thing twenty times.
    """
    names = [c["header"] for c in columns]
    if not names:
        return {}
    where = ""
    if near:
        where = f"WHERE ({near['filled_expr']}) > {near['threshold']}"
    parts = ", ".join(
        f"SUM(CASE WHEN {_blank(n)} THEN 1 ELSE 0 END) AS c{i}"
        for i, n in enumerate(names)
    )
    row = con.execute(f"SELECT {parts} FROM base_raw {where}").fetchone()
    return {n: int(row[i] or 0) for i, n in enumerate(names)}
