"""Data models for messages received from the POP3 server."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from typing import Optional


@dataclass(frozen=True)
class MessageInfo:
    """One entry of the mailbox overview (LIST + UIDL), without the body.

    ``number`` is the 1-based POP3 message number of the current
    session (changes after deletions), ``uid`` is the unique id
    reported by UIDL (stable across sessions), ``size`` is the
    message size in octets reported by LIST.
    """

    number: int
    uid: str
    size: int


@dataclass(frozen=True)
class ClientMessage:
    """One message downloaded from the POP3 server (RETR or TOP).

    ``number`` is the 1-based POP3 message number of the session,
    ``uid`` is the unique id from UIDL, ``size`` is the number of
    received octets. ``from_``/``to``/``subject``/``date`` are the
    parsed header values ("" when a header is missing). ``date_dt``
    is the Date header parsed into a datetime (None when the header
    is missing or malformed). ``body`` is the decoded text/plain
    body with CRLF normalized to LF. ``raw`` are the original
    message bytes as received from the server (headers only for
    TOP fetches).
    """

    number: int
    uid: str
    size: int
    from_: str
    to: str
    subject: str
    date: str
    date_dt: Optional[datetime]
    body: str
    raw: bytes
