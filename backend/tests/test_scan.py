"""The upload scan: what is wrong with this sheet, before anyone asks.

Two of these tests exist because the first version silently found nothing:

  * the date-column test counted DISTINCT values, and expiry dates cluster — a
    300-row roster with four distinct dates never qualified as a date column,
    so "2 licenses have expired" was never reported
  * "03/15/2027" starts with a zero, so a date column was reported as holding
    leading-zero identifiers

Both were invisible: the scan returned a plausible-looking report either way.
A detector that silently finds nothing is worse than no detector, because the
user reads a clean report and trusts it.
"""
import datetime as dt

import pytest

from app.ai.projection import ROWID, _connect_rw, _lit, _profile_base
from app.ai.scan import (
    dea_is_valid,
    looks_like_npi,
    npi_is_valid,
    parse_date,
    scan_sheet,
)
from app.files.ingest import ingest_rows_to_base


# ── Checksums ────────────────────────────────────────────────────────────────

def valid_npi(seed: int) -> str:
    """Generate an NPI that passes its own check digit."""
    base = f"{1000000000 + seed * 37:09d}"[:9]
    payload = "80840" + base
    total, double = 0, True
    for ch in reversed(payload):
        n = int(ch)
        if double:
            n *= 2
            if n > 9:
                n -= 9
        total += n
        double = not double
    return base + str((10 - total % 10) % 10)


def valid_dea(seed: int) -> str:
    d = [int(c) for c in f"{seed % 1000000:06d}"]
    return "AB" + "".join(map(str, d)) + str(
        (d[0] + d[2] + d[4] + 2 * (d[1] + d[3] + d[5])) % 10
    )


@pytest.mark.parametrize("npi", ["1234567893", "1245319599"])
def test_real_npis_pass(npi):
    """Canonical NPIs published as valid examples."""
    assert npi_is_valid(npi)


@pytest.mark.parametrize(
    "bad", ["1234567890", "123456789", "12345678931", "", "abcdefghij", None]
)
def test_broken_npis_fail(bad):
    assert not npi_is_valid(bad)


def test_a_single_wrong_digit_is_always_caught():
    """The reason a checksum beats a length check. Luhn catches EVERY
    single-digit error, which is the most common typo."""
    good = valid_npi(3)
    for pos in range(10):
        for d in "0123456789":
            if d == good[pos]:
                continue
            assert not npi_is_valid(good[:pos] + d + good[pos + 1:])


def test_adjacent_transpositions_are_caught_except_the_known_blind_spot():
    """Luhn catches every adjacent swap EXCEPT 09 <-> 90.

    Stated precisely rather than generously: an earlier version of this test
    asserted that all transpositions are caught, which is false, and it failed
    on the first NPI it was given. A test that overstates a guarantee is worse
    than no test — it is a claim someone will later rely on.
    """
    good = valid_npi(7)
    checked = 0
    for i in range(9):
        a, b = good[i], good[i + 1]
        if a == b:
            continue                    # swapping equal digits changes nothing
        swapped = good[:i] + b + a + good[i + 2:]
        if {a, b} == {"0", "9"}:
            continue                    # the documented blind spot
        assert not npi_is_valid(swapped), f"missed swap of {a}{b} at {i}"
        checked += 1
    assert checked > 0


def test_dea_checksum():
    assert dea_is_valid("AB1234563")
    assert not dea_is_valid("AB1234567")     # last digit wrong
    assert not dea_is_valid("XY123456")      # too short


def test_npi_detection_does_not_fire_on_phone_numbers():
    """Every US dataset has a 10-digit phone column. Random 10-digit numbers
    pass the NPI check about 10% of the time, so the 70% floor is what keeps
    this from reporting nonsense against 'Phone'."""
    phones = [f"415555{i:04d}" for i in range(200)]
    assert not looks_like_npi("Phone", phones)
    assert looks_like_npi("Phone", [valid_npi(i) for i in range(200)])


def test_a_column_NAMED_npi_is_checked_even_if_mostly_broken():
    """The case that matters most: a roster where the identifiers are wrong.
    Content-sniffing alone would decide it is not an NPI column and say
    nothing."""
    assert looks_like_npi("NPI", ["9999999999"] * 50)


def test_date_parsing_labels_the_format():
    assert parse_date("2026-03-15") == (dt.date(2026, 3, 15), "YYYY-MM-DD")
    assert parse_date("03/15/2026")[1] == "MM/DD/YYYY"
    assert parse_date("not a date") == (None, None)


# ── End to end ───────────────────────────────────────────────────────────────

@pytest.fixture
def scan(tmp_path, monkeypatch):
    """Build a sheet from headers+rows and return its scan report."""
    from app.files.base_store import get_base_file_store

    monkeypatch.setattr(get_base_file_store(), "root", str(tmp_path))
    n = {"i": 0}

    def run(headers, rows):
        n["i"] += 1
        dest = str(tmp_path / f"s{n['i']}.parquet")
        ingest_rows_to_base(headers, rows, dest)
        con = _connect_rw()
        con.execute(f"CREATE TABLE base_raw AS SELECT * FROM read_parquet({_lit(dest)})")
        cols = [r[0] for r in con.execute("DESCRIBE base_raw").fetchall() if r[0] != ROWID]
        profiles, meta = _profile_base(con, "base_raw", cols, "S")
        return scan_sheet(con, profiles, meta)

    return run


def kinds(report):
    return {f["kind"] for f in report["findings"]}


def find(report, kind):
    return next(f for f in report["findings"] if f["kind"] == kind)


def roster(overrides=None, n=60):
    """A plausible provider roster. `overrides` maps row index -> (col, value)."""
    rows = [
        [valid_npi(i), f"Provider {i}", "Cardiology", valid_dea(i), "2027-06-30"]
        for i in range(n)
    ]
    for idx, (col, val) in (overrides or {}).items():
        rows[idx][col] = val
    return ["NPI", "Provider Name", "Specialty", "DEA", "License Expiration"], rows


def test_a_clean_roster_reports_nothing(scan):
    """The most important test. A detector that cries wolf on good data gets
    ignored, and then the real findings go unread too."""
    report = scan(*roster())
    assert report["findings"] == [], report["findings"]


def test_an_invalid_npi_is_an_error(scan):
    report = scan(*roster({10: (0, "1234567890")}))
    f = find(report, "npi_invalid")
    assert f["severity"] == "error"
    assert f["count"] == 1
    assert "1234567890" in f["examples"]


def test_expired_licenses_are_found(scan):
    """REGRESSION. Expiry dates cluster on a handful of values, and the first
    version required 5 distinct parseable dates before it would look at a
    column — so it skipped exactly the columns this check exists for, and
    reported a clean sheet."""
    report = scan(*roster({3: (4, "2024-01-15"), 4: (4, "2025-03-02")}))
    f = find(report, "expired")
    assert f["severity"] == "error"
    assert f["count"] == 2


def test_a_date_column_is_not_called_an_identifier(scan):
    """REGRESSION. "03/15/2027" starts with a zero. The leading-zero finding
    fired on it and told the user their expiry dates were identifiers."""
    report = scan(*roster({5: (4, "03/15/2027")}))
    leading = [f for f in report["findings"] if f["kind"] == "leading_zero_ids"]
    assert leading == []
    assert "mixed_date_formats" in kinds(report)


def test_future_dates_are_not_reported(scan):
    """Only past dates in a column NAMED as an expiry. Otherwise every date
    column in every sheet becomes a finding."""
    report = scan(*roster())
    assert "expired" not in kinds(report)


def test_a_past_date_in_a_non_expiry_column_is_ignored(scan):
    """A date of birth is in the past by definition."""
    headers = ["NPI", "Date of Birth"]
    rows = [[valid_npi(i), "1980-05-04"] for i in range(30)]
    assert "expired" not in kinds(scan(headers, rows))


def test_scientific_notation_is_reported_as_data_loss(scan):
    """Excel turning an identifier into 1.23457E+09 destroys it. We must not
    offer to 'fix' something that is unrecoverable."""
    report = scan(*roster({7: (0, "1.23457E+09")}))
    f = find(report, "scientific_notation")
    assert f["severity"] == "error"
    assert f["fix_goal"] is None, "we cannot recover these; do not pretend to"


def test_a_repeated_identifier_is_flagged(scan):
    report = scan(*roster({8: (0, valid_npi(9))}))
    f = find(report, "duplicate_identifier")
    assert f["count"] == 1                    # one row beyond the first


def test_case_variants_are_found(scan):
    report = scan(*roster({11: (2, "CARDIOLOGY")}))
    assert "case_variants" in kinds(report)


def test_padding_is_found(scan):
    report = scan(*roster({12: (1, "  Provider 12  ")}))
    assert "whitespace" in kinds(report)


def test_empty_template_columns_are_reported(scan):
    headers = ["NPI", "Name", "UnusedTemplateColumn"]
    rows = [[valid_npi(i), f"P{i}", ""] for i in range(30)]
    f = find(scan(headers, rows), "empty_columns")
    assert "UnusedTemplateColumn" in f["examples"]


def test_duplicate_rows_are_counted_beyond_the_first(scan):
    headers = ["NPI", "Name"]
    rows = [[valid_npi(i), f"P{i}"] for i in range(30)]
    rows.append(list(rows[0]))
    rows.append(list(rows[0]))
    f = find(scan(headers, rows), "duplicate_rows")
    assert f["count"] == 2                    # 3 copies, 2 beyond the first


def test_leading_zero_identifiers_are_flagged_but_not_offered_a_fix(scan):
    """These must stay text. The finding exists to stop someone converting
    007 into 7."""
    headers = ["Code", "Name"]
    rows = [[f"{i:05d}", f"P{i}"] for i in range(30)]
    f = find(scan(headers, rows), "leading_zero_ids")
    assert f["fix_goal"] is None


def test_errors_sort_above_warnings(scan):
    report = scan(*roster({10: (0, "1234567890"), 12: (1, "  padded  ")}))
    severities = [f["severity"] for f in report["findings"]]
    assert severities == sorted(severities, key=lambda s: {"error": 0, "warning": 1, "info": 2}[s])


def test_every_finding_is_actionable_or_honest(scan):
    """A finding either carries a goal the agent can act on, or explicitly
    carries None because we cannot safely repair it. Nothing in between."""
    report = scan(*roster({10: (0, "1234567890"), 7: (0, "1.23457E+09")}))
    for f in report["findings"]:
        assert f["fix_goal"] is None or isinstance(f["fix_goal"], str)
        assert f["title"] and f["count"] >= 0


# ── Junk rows collapse into ONE finding ──────────────────────────────────────

def test_rows_that_are_empty_except_a_placeholder_are_one_finding(scan):
    """From a real upload. 79 rows contained nothing but
    `DrawingID = "NO DRAWING"`, and reporting it per column produced NINE
    findings — "79 rows have no PartNumber", "79 rows have no PartDesc" ... —
    burying the one fact that mattered: 79 rows are junk.

    Nine true statements adding up to a misleading report is still a bad
    report.
    """
    headers = ["PartNumber", "PartDesc", "ModelName", "Qty", "DrawingID"]
    rows = [[f"KX{i}", f"Part {i}", "W6X52", "4", "DRW-1"] for i in range(40)]
    rows += [["", "", "", "", "NO DRAWING"] for _ in range(10)]

    report = scan(headers, rows)
    junk = find(report, "near_empty_rows")
    assert junk["count"] == 10
    assert "DrawingID" in junk["title"]
    assert any("NO DRAWING" in e for e in junk["examples"])

    # And the blank columns must NOT each be reported again.
    assert "blanks" not in kinds(report), [f["title"] for f in report["findings"]]


def test_genuine_partial_blanks_are_still_reported(scan):
    """The collapse must not swallow real gaps: a row missing ONE field is
    incomplete, not junk."""
    headers = ["PartNumber", "PartDesc", "ModelName", "Qty", "DrawingID"]
    rows = [[f"KX{i}", f"Part {i}", "W6X52", "4", "DRW-1"] for i in range(40)]
    for r in rows[:10]:
        r[3] = ""                       # only Qty missing

    report = scan(headers, rows)
    assert "near_empty_rows" not in kinds(report)
    blanks = find(report, "blanks")
    assert blanks["column"] == "Qty"
    assert blanks["count"] == 10


def test_a_narrow_sheet_is_never_called_near_empty(scan):
    """With 2 or 3 columns, "mostly blank" has no meaning — a row with one of
    two fields filled is ordinary."""
    headers = ["Vendor", "Note"]
    rows = [["Acme", ""] for _ in range(30)]
    assert "near_empty_rows" not in kinds(scan(headers, rows))


# The shape pre-check in parse_date is a speed shortcut: it must reject only
# what no format could parse. A date it wrongly rejects silently disappears
# from every date finding.
@pytest.mark.parametrize("text", [
    "2024-01-31", "2024-1-5", "31/01/2024", "1/2/2024", "10/8/2014",
    "31.01.2024", "1.2.2024", "31-Jan-2024", "5-jan-2024",
    "Jan 31, 2024", "Jan 5, 2024", "  2024-01-31  ",
])
def test_every_supported_date_shape_still_parses(text):
    assert parse_date(text)[0] is not None


@pytest.mark.parametrize("text", ["535113847", "142509.72", "Europe", "1.5", "2024", "A-12-B"])
def test_non_dates_are_rejected(text):
    assert parse_date(text) == (None, None)
