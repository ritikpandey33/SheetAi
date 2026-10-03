"""Reading an email for a workflow.

The rules that decide what happens to someone's mail, pinned on hand-built
messages: which workflow it is for, whether the sender is allowed, what counts
as an attachment, and what is a logo rather than a document.
"""
import asyncio
from email.message import EmailMessage

import pytest

from app.inbox.mail import (
    Attachment,
    ignore_reason,
    parse_message,
    sender_allowed,
    tag_for,
    workflow_address,
)
from app.inbox.triage import decide

MAILBOX = "panditrahul1028@gmail.com"


def build(*, to="panditrahul1028+wf-3f9a1c@gmail.com", sender="Billing <ap@supplier.com>",
          subject="September invoice", body="Please find the invoice attached.",
          attachments=(), delivered_to=None, message_id="<abc@supplier.com>"):
    m = EmailMessage()
    m["From"] = sender
    m["To"] = to
    if delivered_to:
        m["Delivered-To"] = delivered_to
    m["Subject"] = subject
    m["Date"] = "Wed, 02 Oct 2026 10:15:00 +0530"
    if message_id:
        m["Message-ID"] = message_id
    m.set_content(body)
    for name, ctype, data, inline in attachments:
        maintype, subtype = ctype.split("/")
        m.add_attachment(data, maintype=maintype, subtype=subtype, filename=name,
                         disposition="inline" if inline else "attachment")
    return m.as_bytes()


def test_a_message_is_read_into_its_parts():
    raw = build(attachments=[("inv.pdf", "application/pdf", b"%PDF-1.4 x" * 100, False)])
    mail = parse_message(raw)
    assert mail.from_addr == "ap@supplier.com"
    assert mail.subject == "September invoice"
    assert "invoice attached" in mail.body_text
    assert mail.message_id == "<abc@supplier.com>"
    assert [a.filename for a in mail.attachments] == ["inv.pdf"]
    assert mail.received_at.isoformat() == "2026-10-02T04:45:00"      # stored in UTC


def test_the_tag_names_the_workflow():
    assert tag_for(MAILBOX, ["panditrahul1028+wf-3f9a1c@gmail.com"]) == "wf-3f9a1c"


def test_gmail_dots_and_case_do_not_hide_the_tag():
    assert tag_for(MAILBOX, ["Pandit.Rahul1028+WF-3F9A1C@Gmail.com".lower()]) == "wf-3f9a1c"


@pytest.mark.parametrize("addr", [
    "panditrahul1028@gmail.com",                 # no tag: the user's ordinary mail
    "someoneelse+wf-3f9a1c@gmail.com",           # another mailbox
    "panditrahul1028+wf-3f9a1c@outlook.com",     # another domain
])
def test_mail_not_sent_to_a_workflow_address_is_not_claimed(addr):
    assert tag_for(MAILBOX, [addr]) is None


def test_delivered_to_finds_the_tag_when_the_workflow_was_bcc_d():
    mail = parse_message(build(to="accounts@company.com",
                               delivered_to="panditrahul1028+wf-3f9a1c@gmail.com"))
    assert tag_for(MAILBOX, mail.to_addrs) == "wf-3f9a1c"


def test_the_address_is_built_from_the_mailbox_and_tag():
    assert workflow_address(MAILBOX, "wf-3f9a1c") == "panditrahul1028+wf-3f9a1c@gmail.com"


@pytest.mark.parametrize("sender,allowed,ok", [
    ("ap@supplier.com", ["ap@supplier.com"], True),
    ("AP@Supplier.com", ["ap@supplier.com"], True),
    ("bob@supplier.com", ["@supplier.com"], True),
    ("ap@supplier.com.evil.net", ["@supplier.com"], False),
    ("ap@other.com", ["ap@supplier.com"], False),
    ("me@gmail.com", [], True),            # the user's own address is always allowed
    ("", ["ap@supplier.com"], False),
])
def test_who_may_send(sender, allowed, ok):
    assert sender_allowed(sender, allowed, ["me@gmail.com"]) is ok


def test_a_small_or_inline_image_is_a_logo_not_a_document():
    logo = Attachment(0, "image001.png", "image/png", b"x" * 5_000, inline=True)
    scan = Attachment(1, "receipt.jpg", "image/jpeg", b"x" * 400_000, inline=False)
    assert ignore_reason(logo, accepted=True) is not None
    assert ignore_reason(scan, accepted=True) is None


def test_a_file_type_the_workflow_cannot_read_is_ignored_with_a_reason():
    doc = Attachment(0, "terms.docx", "application/vnd.openxmlformats", b"x" * 50_000, False)
    assert "does not read" in ignore_reason(doc, accepted=False)


def test_a_message_without_message_id_still_gets_a_stable_identity():
    raw = build(message_id=None)
    assert parse_message(raw).message_id == parse_message(raw).message_id
    assert parse_message(raw).message_id.startswith("sha256:")


def test_an_unclear_relevance_answer_is_held_not_acted_on():
    async def garbage(_):
        return {"verdict": "probably"}

    async def boom(_):
        raise RuntimeError("timeout")

    kw = dict(workflow_name="w", columns=["a"], instructions="", email_note="",
              filename="f.pdf", preview="x")
    assert asyncio.run(decide(garbage, **kw))[0] == "unsure"
    assert asyncio.run(decide(boom, **kw))[0] == "unsure"


# ── What the poller asks Gmail for ───────────────────────────────────────────

from datetime import datetime  # noqa: E402

from app.inbox.imap import LABEL, Watch, gmail_query  # noqa: E402


def test_a_sender_watch_finds_only_their_mail_with_attachments_since_switch_on():
    q = gmail_query(Watch("sender", "orders@supplier.com", datetime(2026, 10, 3, 7, 8, 58)))
    assert q == f"from:orders@supplier.com has:attachment after:1791011338 -label:{LABEL}"


def test_a_domain_watch_searches_the_domain():
    assert gmail_query(Watch("sender", "@supplier.com")).startswith("from:supplier.com ")


def test_processed_mail_is_excluded_by_label_not_by_being_read():
    """The user should still see a supplier's email as new in Gmail."""
    q = gmail_query(Watch("tag", "me+wf-1@gmail.com"))
    assert f"-label:{LABEL}" in q and "is:unread" not in q
