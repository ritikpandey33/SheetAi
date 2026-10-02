"""Documents into fixed columns.

The model call is a stand-in here; what is tested is everything around it that
has to hold whatever the model does:

  * a value the document does not contain marks its row, so a run holds it back
  * a real value survives the differences between printed text and a copy of it
    (spacing, markdown table pipes, "1,234.50" vs "1234.5")
  * a row of the wrong width is dropped, never padded under the wrong headers
  * a long document is read in pieces, each told how the document began
"""
import asyncio

import pytest

from app.files.extract import (
    SOURCE_FILE,
    UNVERIFIED,
    ExtractionError,
    SourceText,
    chunks,
    extract_rows,
    rows_from_response,
    unverified_columns,
)

DOC = """# TAX INVOICE
Invoice No: INV-2291    Date: 12/09/2026
Supplier: Miura Co. Ltd

| Item | Qty | Rate | Amount |
|---|---|---|---|
| Gasket set | 4 | 1,250.00 | 5,000.00 |
| O-ring 40mm | 12 | 35.50 | 426.00 |

Grand Total: 5,426.00
"""
COLS = ["Invoice No", "Date", "Supplier", "Item", "Qty", "Amount"]


def run(text, columns, answer, **kw):
    async def call(_messages):
        return answer
    return asyncio.run(extract_rows(text, columns, call, filename="inv.pdf", **kw))


def test_rows_come_back_in_the_asked_columns_plus_two_bookkeeping_ones():
    out = run(DOC, COLS, {"rows": [
        ["INV-2291", "12/09/2026", "Miura Co. Ltd", "Gasket set", "4", "5,000.00"],
        ["INV-2291", "12/09/2026", "Miura Co. Ltd", "O-ring 40mm", "12", "426.00"],
    ]})
    assert out["headers"] == COLS + [SOURCE_FILE, UNVERIFIED]
    assert out["rows"][0] == ["INV-2291", "12/09/2026", "Miura Co. Ltd", "Gasket set",
                              "4", "5,000.00", "inv.pdf", ""]
    assert (out["extracted"], out["unverified"], out["dropped"]) == (2, 0, 0)


def test_a_value_the_document_does_not_contain_marks_its_row():
    out = run(DOC, COLS, {"rows": [
        ["INV-2291", "12/09/2026", "Miura Co. Ltd", "Gasket set", "4", "5,000.00"],
        ["INV-2292", "12/09/2026", "Acme Marine", "O-ring 40mm", "12", "426.00"],
    ]})
    assert out["unverified"] == 1
    assert out["rows"][0][-1] == ""
    assert out["rows"][1][-1] == "Invoice No, Supplier"


def test_a_reformatted_date_is_flagged_because_it_is_no_longer_checkable():
    """The prompt forbids reformatting for exactly this reason: a tidied value
    cannot be told apart from an invented one."""
    out = run(DOC, COLS, {"rows": [
        ["INV-2291", "2026-09-12", "Miura Co. Ltd", "Gasket set", "4", "5,000.00"]]})
    assert out["rows"][0][-1] == "Date"


@pytest.mark.parametrize("value", [
    "5000", "5000.00", "5,000.00", "5,000", "INV-2291", "inv-2291",
    "Miura Co. Ltd", "MiuraCo.Ltd", "O-ring 40mm", "35.5",
])
def test_a_real_value_survives_how_it_was_copied(value):
    assert SourceText(DOC).contains(value)


@pytest.mark.parametrize("value", ["5001", "INV-2292", "Acme", "13/09/2026", "0.5"])
def test_an_invented_value_is_not_found(value):
    assert not SourceText(DOC).contains(value)


def test_blank_cells_are_not_treated_as_unverified():
    assert unverified_columns(["INV-2291", None], ["a", "b"], SourceText(DOC)) == []


def test_a_row_of_the_wrong_width_is_dropped_not_padded():
    out = run(DOC, COLS, {"rows": [
        ["INV-2291", "12/09/2026", "Miura Co. Ltd", "Gasket set", "4", "5,000.00"],
        ["INV-2291", "Gasket set"],
    ]})
    assert (out["extracted"], out["dropped"]) == (1, 1)


def test_rows_given_as_objects_are_accepted():
    rows = rows_from_response(
        {"rows": [{"Item": "Gasket set", "Qty": "4"}]}, ["Item", "Qty", "Amount"])
    assert rows == [["Gasket set", "4", None]]


def test_an_entirely_empty_row_is_not_a_row():
    assert rows_from_response({"rows": [[None, "", "  "]]}, ["a", "b", "c"]) == []


def test_a_response_without_rows_is_an_error():
    with pytest.raises(ExtractionError):
        run(DOC, COLS, {"result": "ok"})


def test_an_unreadable_document_is_an_error_before_any_model_call():
    called = []

    async def call(m):
        called.append(m)
        return {"rows": []}

    with pytest.raises(ExtractionError, match="No text"):
        asyncio.run(extract_rows("   ", COLS, call))
    assert called == []


def test_a_long_document_is_read_in_pieces_each_told_how_it_began():
    line = "| Bolt M8 | 10 | 2.00 | 20.00 |\n"
    text = "Invoice No: INV-77\n" + line * 900            # ~27k characters
    assert len(chunks(text)) == 3
    seen = []

    async def call(messages):
        seen.append(messages[1]["content"])
        return {"rows": [["INV-77", "Bolt M8"]]}

    out = asyncio.run(extract_rows(text, ["Invoice No", "Item"], call))
    assert out["extracted"] == 3 and out["unverified"] == 0
    assert "START OF THE DOCUMENT" not in seen[0]
    assert all("START OF THE DOCUMENT" in s and "INV-77" in s for s in seen[1:])


def test_chunks_never_cut_a_line():
    text = "".join(f"row {i} " + "x" * 50 + "\n" for i in range(600))
    parts = chunks(text, size=1000)
    assert "".join(parts) == text
    assert all(p.endswith("\n") for p in parts)


def test_instructions_and_the_email_reach_the_model():
    seen = []

    async def call(messages):
        seen.append(messages[1]["content"])
        return {"rows": []}

    asyncio.run(extract_rows(DOC, COLS, call, instructions="Amount excludes GST",
                             email_note="Subject: September invoice"))
    assert "Amount excludes GST" in seen[0] and "September invoice" in seen[0]
