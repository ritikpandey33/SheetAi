"""
Reading an email: who sent it, which workflow it is for, what is attached.

Pure — no network, no database — so every rule about what counts as a real
attachment and which sender is allowed is testable on a hand-built message.

HOW AN EMAIL FINDS ITS WORKFLOW
-------------------------------
Each workflow gets its own address by plus-addressing one mailbox:
`inbox+<tag>@gmail.com`. Gmail delivers every `+anything` to the same inbox
and keeps the full address in the headers, so the tag after the `+` names the
workflow. One mailbox, no domain, nothing public — which is what makes this
usable on a laptop before anything is deployed.
"""
from __future__ import annotations

import email
import email.policy
import hashlib
import re
from dataclasses import dataclass, field
from datetime import datetime, timezone
from email.message import EmailMessage
from email.utils import getaddresses, parsedate_to_datetime
from typing import Optional

# An image smaller than this, or one referenced from the body, is almost always
# a logo or a signature, not a document someone meant to send.
SMALL_IMAGE_BYTES = 20_000
_IMAGE_TYPES = ("image/",)

_TAG = re.compile(r"^[a-z0-9][a-z0-9-]{1,40}$")


@dataclass
class Attachment:
    index: int
    filename: str
    content_type: str
    data: bytes
    inline: bool

    @property
    def size(self) -> int:
        return len(self.data)

    @property
    def sha256(self) -> str:
        return hashlib.sha256(self.data).hexdigest()


@dataclass
class InboundMail:
    message_id: str
    from_addr: str
    to_addrs: list[str]
    subject: str
    body_text: str
    received_at: datetime
    attachments: list[Attachment] = field(default_factory=list)


def _addr(value: str) -> str:
    return value.strip().lower()


def parse_message(raw: bytes) -> InboundMail:
    msg: EmailMessage = email.message_from_bytes(raw, policy=email.policy.default)

    from_list = getaddresses([str(msg.get("From", ""))])
    from_addr = _addr(from_list[0][1]) if from_list else ""

    # Every header an address can arrive in. Delivered-To is what Gmail sets to
    # the exact plus address; To/Cc cover a sender who addressed it directly.
    to_values = []
    for h in ("Delivered-To", "X-Original-To", "To", "Cc"):
        to_values.extend(str(v) for v in (msg.get_all(h) or []))
    to_addrs = []
    for _name, a in getaddresses(to_values):
        a = _addr(a)
        if a and a not in to_addrs:
            to_addrs.append(a)

    try:
        received = parsedate_to_datetime(str(msg.get("Date")))
        if received.tzinfo is not None:
            received = received.astimezone(timezone.utc).replace(tzinfo=None)
    except (TypeError, ValueError):
        received = datetime.utcnow()

    body = msg.get_body(preferencelist=("plain", "html"))
    body_text = ""
    if body is not None:
        try:
            body_text = body.get_content()
        except (LookupError, ValueError):
            body_text = ""
        if body.get_content_type() == "text/html":
            body_text = re.sub(r"<[^>]+>", " ", body_text)
    body_text = re.sub(r"[ \t]+", " ", body_text).strip()

    attachments: list[Attachment] = []
    for part in msg.walk():
        if part.is_multipart():
            continue
        filename = part.get_filename()
        disposition = (part.get_content_disposition() or "").lower()
        if not filename and disposition != "attachment":
            continue                                     # the body itself
        data = part.get_payload(decode=True) or b""
        if not data:
            continue
        attachments.append(Attachment(
            index=len(attachments),
            filename=filename or f"attachment-{len(attachments) + 1}",
            content_type=part.get_content_type(),
            data=data,
            inline=disposition == "inline" or bool(part.get("Content-ID")),
        ))

    message_id = str(msg.get("Message-ID", "")).strip()
    if not message_id:
        # No Message-ID is rare but legal. A digest of the raw bytes keeps the
        # "never process the same email twice" guarantee anyway.
        message_id = "sha256:" + hashlib.sha256(raw).hexdigest()

    return InboundMail(
        message_id=message_id,
        from_addr=from_addr,
        to_addrs=to_addrs,
        subject=str(msg.get("Subject", "") or "").strip(),
        body_text=body_text[:20_000],
        received_at=received,
        attachments=attachments,
    )


# ── Addresses ────────────────────────────────────────────────────────────────

def split_mailbox(address: str) -> tuple[str, str]:
    local, _, domain = address.lower().partition("@")
    return local, domain


def workflow_address(mailbox: str, tag: str) -> str:
    """`inbox@gmail.com` + `wf-3f9a1c` -> `inbox+wf-3f9a1c@gmail.com`."""
    local, domain = split_mailbox(mailbox)
    local = local.split("+", 1)[0]
    return f"{local}+{tag}@{domain}"


def tag_for(mailbox: str, to_addrs: list[str]) -> Optional[str]:
    """The workflow tag this message was sent to, if it was sent to one.

    Only `<this mailbox's name>+<tag>@<this mailbox's domain>` counts. Gmail
    ignores dots in the local part, so they are ignored here too.
    """
    local, domain = split_mailbox(mailbox)
    want = local.split("+", 1)[0].replace(".", "")
    for a in to_addrs:
        a_local, a_domain = split_mailbox(a)
        if a_domain != domain or "+" not in a_local:
            continue
        base, tag = a_local.split("+", 1)
        if base.replace(".", "") == want and _TAG.match(tag):
            return tag
    return None


def sender_allowed(sender: str, allowed: list[str], always: list[str]) -> bool:
    """Exact addresses, or `@domain.com` for anyone at that domain.

    `always` is the user's own addresses: someone forwarding a supplier's
    email by hand is the one it arrives from, and must not be turned away.
    """
    sender = _addr(sender)
    if not sender:
        return False
    for entry in [*allowed, *always]:
        e = _addr(entry)
        if not e:
            continue
        if e.startswith("@"):
            if sender.endswith(e):
                return True
        elif sender == e:
            return True
    return False


# ── Attachments that are not documents ───────────────────────────────────────

def ignore_reason(att: Attachment, accepted: bool) -> Optional[str]:
    """Why an attachment is not even worth reading, or None.

    Cheap and certain only: anything that needs judgement goes to the
    relevance check instead.
    """
    if att.content_type.startswith(_IMAGE_TYPES) and (
        att.inline or att.size < SMALL_IMAGE_BYTES
    ):
        return "looks like a logo or signature image"
    if not accepted:
        return "this workflow does not read that kind of file"
    return None


def email_note(mail: InboundMail) -> str:
    """What the model is shown about the email a document arrived with."""
    body = mail.body_text[:1_500]
    return f"From: {mail.from_addr}\nSubject: {mail.subject}\n\n{body}".strip()
