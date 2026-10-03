"""
Pulling workflow mail out of one IMAP mailbox.

Blocking (imaplib); callers run it in a thread.

WHAT IS FETCHED
---------------
The mailbox is the user's real, everyday inbox — suppliers write to the
address they already know. So mail is found by WHO SENT IT: for each workflow,
messages with attachments from the senders on its list, received after email
was switched on for it. A workflow's `+tag` address is also searched, as an
optional extra for senders the user forwards from.

Nothing else in the inbox is read, and nothing is marked read. A processed
message gets the Gmail label `SheetAI` instead, and every search excludes that
label — so the user still sees the supplier's email as new, and the app never
processes it twice. (On a non-Gmail server, where labels do not exist, it falls
back to marking processed mail as read.)

A message is labelled only after it has been recorded, so a crash in between
means it is fetched again, where the unique Message-ID makes the second pass a
no-op.
"""
from __future__ import annotations

import imaplib
import os
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Optional

LABEL = "SheetAI"


@dataclass
class ImapConfig:
    host: str
    user: str
    password: str

    @property
    def mailbox(self) -> str:
        return self.user


@dataclass
class Watch:
    """One thing to look for.

    kind "sender": attachments from `value` (an address, or "@domain.com").
    kind "tag":    anything sent to the workflow's `+tag` address `value`.
    `since`: only mail received after this moment (UTC).
    """
    kind: str
    value: str
    since: Optional[datetime] = None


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


def _is_gmail(con: imaplib.IMAP4_SSL) -> bool:
    return "X-GM-EXT-1" in (con.capabilities or ())


def gmail_query(w: Watch) -> str:
    """Gmail search syntax for one watch. `after:` takes a Unix timestamp,
    which is exact to the second — a date would also match the hours before
    email was switched on."""
    parts = []
    if w.kind == "tag":
        parts.append(f"{{to:{w.value} deliveredto:{w.value}}}")
    else:
        sender = w.value.lstrip("@") if w.value.startswith("@") else w.value
        parts.append(f"from:{sender} has:attachment")
    if w.since is not None:
        since = w.since.replace(tzinfo=timezone.utc) if w.since.tzinfo is None else w.since
        parts.append(f"after:{int(since.timestamp())}")
    parts.append(f"-label:{LABEL}")
    return " ".join(parts)


def _search(con: imaplib.IMAP4_SSL, w: Watch) -> list[bytes]:
    """UIDs matching one watch, found BY THE SERVER. A real inbox can hold
    thousands of unread messages; reading headers one by one to find ours took
    minutes per poll on the first mailbox tried."""
    if _is_gmail(con):
        typ, data = con.uid("SEARCH", "X-GM-RAW", f'"{gmail_query(w)}"')
    else:
        crit = ["UNSEEN", "TO" if w.kind == "tag" else "FROM", f'"{w.value.lstrip("@")}"']
        if w.since is not None:
            crit += ["SINCE", w.since.strftime("%d-%b-%Y")]
        typ, data = con.uid("SEARCH", None, *crit)
    if typ != "OK" or not data or not data[0]:
        return []
    return data[0].split()


def fetch_workflow_mail(
    cfg: ImapConfig, watches: list[Watch], limit: int = 50
) -> list[tuple[bytes, bytes]]:
    """Messages matching any watch: [(uid, raw)]. Fetched with PEEK, so
    reading them does not mark them read."""
    if not watches:
        return []
    con = _connect(cfg)
    try:
        uids: list[bytes] = []
        for w in watches:
            for uid in _search(con, w):
                if uid not in uids:
                    uids.append(uid)
        out: list[tuple[bytes, bytes]] = []
        for uid in sorted(uids, key=int)[-limit:]:
            typ, parts = con.uid("FETCH", uid, "(BODY.PEEK[])")
            if typ == "OK" and parts and isinstance(parts[0], tuple):
                out.append((uid, parts[0][1]))
        return out
    finally:
        try:
            con.logout()
        except Exception:                                 # noqa: BLE001
            pass


def mark_processed(cfg: ImapConfig, uids: list[bytes]) -> None:
    """Label processed mail (Gmail), or mark it read where labels do not exist."""
    if not uids:
        return
    con = _connect(cfg)
    try:
        gmail = _is_gmail(con)
        for uid in uids:
            if gmail:
                # Gmail creates the label the first time it is used.
                con.uid("STORE", uid, "+X-GM-LABELS", f"({LABEL})")
            else:
                con.uid("STORE", uid, "+FLAGS", "(\\Seen)")
    finally:
        try:
            con.logout()
        except Exception:                                 # noqa: BLE001
            pass
