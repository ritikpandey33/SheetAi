"""
Pulling workflow mail out of one IMAP mailbox.

Blocking (imaplib); callers run it in a thread.

The mailbox is the user's own. This module must not disturb any mail that is
not addressed to a workflow: it searches for each workflow's exact address,
fetches only those messages (without marking them read), and marks them read
only after they have been recorded — so a crash in between means the message
is fetched again, where the unique Message-ID makes the second pass a no-op.
"""
from __future__ import annotations

import imaplib
import os
from dataclasses import dataclass
from typing import Optional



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


def _search(con: imaplib.IMAP4_SSL, address: str) -> list[bytes]:
    """UIDs of unread mail sent to one workflow address, found BY THE SERVER.

    A real mailbox can hold thousands of unread messages (the first one tried
    had 12,232). Reading their headers one by one to find ours took minutes
    per poll, so the server is asked directly: Gmail's own search where it is
    available (it matches the exact plus address in To and Delivered-To),
    plain IMAP `TO` elsewhere.
    """
    if "X-GM-EXT-1" in (con.capabilities or ()):
        query = f'{{to:{address} deliveredto:{address}}} is:unread'
        typ, data = con.uid("SEARCH", "X-GM-RAW", f'"{query}"')
    else:
        typ, data = con.uid("SEARCH", None, "UNSEEN", "TO", f'"{address}"')
    if typ != "OK" or not data or not data[0]:
        return []
    return data[0].split()


def fetch_workflow_mail(
    cfg: ImapConfig, addresses: list[str], limit: int = 50
) -> list[tuple[bytes, bytes]]:
    """Unread messages sent to any of these workflow addresses: [(uid, raw)]."""
    if not addresses:
        return []
    con = _connect(cfg)
    try:
        uids: list[bytes] = []
        for address in addresses:
            for uid in _search(con, address):
                if uid not in uids:
                    uids.append(uid)
        out: list[tuple[bytes, bytes]] = []
        for uid in sorted(uids, key=int)[-limit:]:
            # PEEK: reading must not mark it read. Only a message that was
            # recorded is marked, by mark_seen, afterwards.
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
