"""The router: which workflow a document is for, at a cost that does not grow
with the number of workflows."""
import asyncio

from app.inbox import router as R


def run(coro):
    return asyncio.run(coro)


SALES = {"id": "s", "name": "Sales orders",
         "card": "Order confirmations from suppliers. One row per order: order id, order date, "
                 "ship date, units sold, unit price, total revenue.",
         "columns": ["Order ID", "Order Date", "Ship Date", "Units Sold", "Total Revenue"]}
CATALOGUE = {"id": "c", "name": "Product catalogue",
             "card": "Product catalogues and price lists. One row per product: SKU, product name, "
                     "category, pack size, list price.",
             "columns": ["SKU", "Product Name", "Category", "List Price"]}


# ── Cards ────────────────────────────────────────────────────────────────────

def test_card_hash_changes_only_with_what_the_card_describes():
    h = R.card_hash("Sales", ["A", "B"], "invoices")
    assert h == R.card_hash("Sales", ["A", "B"], "  invoices  ")
    assert h != R.card_hash("Sales", ["A", "C"], "invoices")
    assert h != R.card_hash("Sales 2", ["A", "B"], "invoices")
    assert h != R.card_hash("Sales", ["A", "B"], "credit notes")


def test_a_saved_card_is_reused_until_the_workflow_changes():
    h = R.card_hash("Sales", ["A"], "")
    source = {"card": {"text": "takes orders", "hash": h}}
    assert R.stored_card(source, h) == "takes orders"
    assert R.stored_card(source, R.card_hash("Sales", ["A", "B"], "")) is None
    assert R.stored_card({}, h) is None


def test_a_failed_card_call_still_leaves_a_usable_card():
    async def broken(_messages):
        raise RuntimeError("model down")
    card = run(R.write_card(broken, "Sales", ["Order ID", "Units"], "one row per order"))
    assert "Order ID" in card and "one row per order" in card


# ── Shortlist ────────────────────────────────────────────────────────────────

def test_a_handful_of_candidates_is_not_shortlisted():
    assert R.shortlist("anything", [SALES, CATALOGUE]) == [SALES, CATALOGUE]


def test_the_right_workflow_survives_a_shortlist_of_many():
    noise = [
        {"id": f"n{i}", "name": f"Payroll {i}",
         "card": "Monthly payroll registers: employee, basic salary, deductions, net pay.",
         "columns": ["Employee", "Basic", "Deductions", "Net Pay"]}
        for i in range(40)
    ]
    doc = "ORDER CONFIRMATION  Order ID 900000203  Order Date 9/25/2026  Ship Date 9/20/2026  Units Sold 40"
    picked = R.shortlist(doc, noise[:20] + [SALES] + noise[20:] + [CATALOGUE], k=5)
    assert len(picked) == 5
    assert picked[0]["id"] == "s"


# ── Route ────────────────────────────────────────────────────────────────────

def test_one_call_answers_for_every_candidate():
    calls = []

    async def model(messages):
        calls.append(messages)
        return {"kind": "order confirmation", "workflows": [
            {"n": 1, "decision": "yes", "reason": "has order rows"},
            {"n": 2, "decision": "no", "reason": "not a product list"},
        ]}

    kind, answers = run(R.route(model, email_note="Subject: orders", filename="o.pdf",
                                preview="Order ID 1", candidates=[SALES, CATALOGUE]))
    assert len(calls) == 1
    assert kind == "order confirmation"
    assert answers == {"s": ("yes", "has order rows"), "c": ("no", "not a product list")}
    # The model saw both cards, numbered, and nothing about any other workflow.
    assert "1. Sales orders" in calls[0][1]["content"] and "2. Product catalogue" in calls[0][1]["content"]


def test_a_missing_or_malformed_answer_is_unsure_never_yes():
    async def model(_messages):
        return {"workflows": [{"n": 1, "decision": "definitely"}, {"n": 9, "decision": "yes"}, "junk"]}

    _kind, answers = run(R.route(model, email_note="", filename="x.pdf", preview="",
                                 candidates=[SALES, CATALOGUE]))
    assert answers["s"][0] == "unsure"
    assert answers["c"][0] == "unsure"


def test_a_failed_call_holds_the_document_for_the_user():
    async def model(_messages):
        raise RuntimeError("timeout")

    _kind, answers = run(R.route(model, email_note="", filename="x.pdf", preview="",
                                 candidates=[SALES, CATALOGUE]))
    assert {d for d, _r in answers.values()} == {"unsure"}


def test_the_reason_names_the_workflow_that_took_it():
    assert "it went to Sales orders" in R.elsewhere_reason("order confirmation", "Not a product list.", ["Sales orders"])
    assert R.elsewhere_reason("brochure", "", []) == "Brochure is not something this workflow takes."


# ── When the router is unsure, the workflow looks for itself ─────────────────

from app.inbox import triage as T  # noqa: E402


def test_the_workflows_own_check_sees_more_than_the_router_did():
    long_doc = "cover letter " * 400 + "ORDER TABLE Order ID 900000203"   # the table is past 2,500 chars
    shallow = T.build_messages(workflow_name="Sales", columns=["Order ID"], instructions="",
                               email_note="Subject: x", filename="o.pdf", preview=long_doc)
    deep = T.build_messages(workflow_name="Sales", columns=["Order ID"], instructions="",
                            email_note="Subject: x", filename="o.pdf", preview=long_doc,
                            sample_rows=[["900000201", "Europe"]],
                            rules=["ship date must be on or after the order date"],
                            preview_chars=T.DEEP_PREVIEW_CHARS)
    assert "ORDER TABLE" not in shallow[1]["content"]
    assert "ORDER TABLE" in deep[1]["content"]
    assert "900000201" in deep[1]["content"]
    assert "ship date must be on or after the order date" in deep[1]["content"]
