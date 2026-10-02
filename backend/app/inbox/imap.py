"""
Pulling workflow mail out of one IMAP mailbox.

Blocking (imaplib); callers run it in a thread.

The mailbox is the user's own. This module must not disturb any mail that is
not addressed to a workflow, so it peeks at headers first, fetches only
`+tag` messages in full, and marks only those as read — and only after they
have been recorded, so a crash in between means the message is fetched again,
where the unique Message-ID makes the second pass a no-op.
"""
from __future__ import annotations

import imaplib
import os
from dataclasses import dataclass
from typing import Optional

from app.inbox.mail import parse_message, tag_for

_HEADERS = "BODY.PEEK[HEADER.FIELDS (TO CC DELIVERED-TO X-ORIGINAL-TO)]"


@dataclass
class ImapConfig:
    host: str
    user: str
    password: str

    @property
    def mailbox(self) -> str:
        return self.user


def config_from_env() -> Optional[ImapConfig]:
    user = os.environ.get("INBOX_IMAP_USER", "").strip()
    password = os.environ.get("INBOX_IMAP_PASSWORD", "").strip()
    if not user or not password:
        return None
    return ImapConfig(
        host=os.environ.get("INBOX_IMAP_HOST", "imap.gmail.com").strip(),
        user=user,
        # Gmail shows app passwords in groups of four; the spaces are not part of it.
        password=password.replace(" ", ""),
    )


def _connect(cfg: ImapConfig) -> imaplib.IMAP4_SSL:
    con = imaplib.IMAP4_SSL(cfg.host)
    con.login(cfg.user, cfg.password)
    con.select("INBOX")
    return con


def fetch_workflow_mail(cfg: ImapConfig, limit: int = 50) -> list[tuple[bytes, bytes]]:
    """Unread messages sent to a `+tag` address: [(uid, raw message)]."""
    con = _connect(cfg)
    try:
        typ, data = con.uid("SEARCH", None, "UNSEEN")
        if typ != "OK" or not data or not data[0]:
            return []
        uids = data[0].split()[-500:]                   # newest, bounded
        wanted: list[bytes] = []
        for uid in uids:
            typ, parts = con.uid("FETCH", uid, f"({_HEADERS})")
            if typ != "OK" or not parts or not isinstance(parts[0], tuple):
                continue
            headers = parts[0][1]
            if tag_for(cfg.mailbox, parse_message(headers + b"\r\n").to_addrs):
                wanted.append(uid)
        out: list[tuple[bytes, bytes]] = []
        for uid in wanted[-limit:]:
            typ, parts = con.uid("FETCH", uid, "(BODY.PEEK[])")
            if typ == "OK" and parts and isinstance(parts[0], tuple):
                out.append((uid, parts[0][1]))
        return out
    finally:
        try:
            con.logout()
        except Exception:                                 # noqa: BLE001
            pass


def mark_seen(cfg: ImapConfig, uids: list[bytes]) -> None:
    if not uids:
        return
    con = _connect(cfg)
    try:
        for uid in uids:
            con.uid("STORE", uid, "+FLAGS", "(\\Seen)")
    finally:
        try:
            con.logout()
        except Exception:                                 # noqa: BLE001
            pass
