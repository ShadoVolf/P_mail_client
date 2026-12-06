"""Local storage: SQLite cache of messages, fetch log and reply log.

The client keeps a local copy of every fetched message in
``client_data/cache.db`` so feeds, statistics and cleanup keep working
even when the mail server is unreachable. The database path is a
constructor argument, so tests (and the settings window later) can
point the store at any location.

Schema (created on startup with CREATE TABLE IF NOT EXISTS):

- ``messages``  -- one row per (mailbox, uid); re-upserting the same
  uid updates the message, never duplicates it and never resets the
  read flag (``is_read`` is preserved on re-fetch).
- ``fetch_log`` -- one row per fetch attempt of a mailbox.
- ``reply_log`` -- one row per sent reply (auto or manual).
- ``cleanup_log`` -- one row per cleanup pass of a mailbox (step 11).

Day boundaries in statistics are UTC calendar days. Messages without
a parsable date (``date_ts IS NULL``) are stored and shown in feeds
but are not included in ``get_stats``/``top_senders`` windows.

All failures are reported as ``StorageError`` with a readable message.
"""

from __future__ import annotations

import sqlite3
import threading
import time
from contextlib import contextmanager
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Iterable, Optional

DEFAULT_DB_PATH = "client_data/cache.db"

DEFAULT_TOP_SENDERS_LIMIT = 10


class StorageError(Exception):
    """Raised when the local database cannot be opened, read or written."""


_SCHEMA = """
CREATE TABLE IF NOT EXISTS messages (
    mailbox    TEXT    NOT NULL,
    uid        TEXT    NOT NULL,
    subject    TEXT    NOT NULL DEFAULT '',
    from_      TEXT    NOT NULL DEFAULT '',
    to_        TEXT    NOT NULL DEFAULT '',
    date_ts    REAL,
    size       INTEGER NOT NULL DEFAULT 0,
    body       TEXT    NOT NULL DEFAULT '',
    category   TEXT    NOT NULL DEFAULT '',
    severity   TEXT    NOT NULL DEFAULT '',
    is_read    INTEGER NOT NULL DEFAULT 0,
    fetched_at REAL    NOT NULL,
    PRIMARY KEY (mailbox, uid)
);

CREATE INDEX IF NOT EXISTS idx_messages_date ON messages (mailbox, date_ts);

CREATE TABLE IF NOT EXISTS fetch_log (
    id         INTEGER PRIMARY KEY,
    mailbox    TEXT    NOT NULL,
    started_at REAL    NOT NULL,
    duration_s REAL    NOT NULL DEFAULT 0,
    count      INTEGER NOT NULL DEFAULT 0,
    error      TEXT    NOT NULL DEFAULT ''
);

CREATE INDEX IF NOT EXISTS idx_fetch_log_mailbox ON fetch_log (mailbox, started_at);

CREATE TABLE IF NOT EXISTS reply_log (
    id       INTEGER PRIMARY KEY,
    mailbox  TEXT    NOT NULL,
    uid      TEXT    NOT NULL,
    template TEXT    NOT NULL DEFAULT '',
    sent_at  REAL    NOT NULL,
    ok       INTEGER NOT NULL DEFAULT 0,
    detail   TEXT    NOT NULL DEFAULT ''
);

CREATE INDEX IF NOT EXISTS idx_reply_log_mailbox ON reply_log (mailbox, sent_at);

CREATE TABLE IF NOT EXISTS cleanup_log (
    id         INTEGER PRIMARY KEY,
    mailbox    TEXT    NOT NULL,
    started_at REAL    NOT NULL,
    deleted    INTEGER NOT NULL DEFAULT 0,
    kept       INTEGER NOT NULL DEFAULT 0,
    no_date    INTEGER NOT NULL DEFAULT 0,
    dry_run    INTEGER NOT NULL DEFAULT 0,
    error      TEXT    NOT NULL DEFAULT ''
);

CREATE INDEX IF NOT EXISTS idx_cleanup_log_mailbox ON cleanup_log (mailbox, started_at);
"""


def _norm_mailbox(mailbox: str) -> str:
    """Mailbox logins are lower-case on the server; normalize both ways."""
    return str(mailbox).lower().strip()


def _to_ts(value: Any) -> Optional[float]:
    """datetime or number -> unix timestamp (float); None stays None."""
    if value is None:
        return None
    if isinstance(value, datetime):
        return value.timestamp()
    try:
        return float(value)
    except (TypeError, ValueError):
        raise StorageError(f"cannot interpret {value!r} as a timestamp") from None


class MessageStore:
    """SQLite-backed local cache of fetched messages and logs.

    One connection is shared between threads (the GUI thread and the
    background fetch thread) and every operation is serialized with an
    internal lock. A typical use::

        store = MessageStore()                      # client_data/cache.db
        store.upsert_messages("errors", messages)   # ClientMessage objects
        rows = store.get_messages("errors", text="принтер", is_read=False)
        stats = store.get_stats("errors", days=14)
    """

    def __init__(self, db_path: str | Path = DEFAULT_DB_PATH) -> None:
        self._path = Path(db_path)
        self._lock = threading.RLock()
        try:
            self._path.parent.mkdir(parents=True, exist_ok=True)
            self._conn = sqlite3.connect(str(self._path), check_same_thread=False)
            self._conn.row_factory = sqlite3.Row
        except (OSError, sqlite3.Error) as e:
            raise StorageError(f"cannot open storage {self._path}: {e}") from e
        with self._cursor() as cur:
            cur.executescript(_SCHEMA)

    @contextmanager
    def _cursor(self):
        """Locked cursor; commits on success, rolls back and wraps errors."""
        with self._lock:
            try:
                cur = self._conn.cursor()
                yield cur
                self._conn.commit()
            except sqlite3.Error as e:
                try:
                    self._conn.rollback()
                except sqlite3.Error:
                    pass
                raise StorageError(f"storage operation failed: {e}") from e

    @property
    def db_path(self) -> Path:
        """Path of the SQLite database file."""
        return self._path

    def close(self) -> None:
        """Close the connection; the store can no longer be used."""
        with self._lock:
            try:
                self._conn.close()
            except sqlite3.Error as e:
                raise StorageError(f"cannot close storage: {e}") from e

    def __enter__(self) -> "MessageStore":
        return self

    def __exit__(self, exc_type, exc, tb) -> None:
        self.close()

    # -- messages ----------------------------------------------------

    def _normalize_message(self, mailbox: str, message: Any) -> tuple:
        """dict or ClientMessage -> row tuple for the messages table."""
        if isinstance(message, dict):
            def get(key: str, default: Any = None) -> Any:
                return message.get(key, default)
            date_dt = message.get("date_dt")
            to_value = message.get("to_", message.get("to", ""))
        else:
            def get(key: str, default: Any = None) -> Any:
                return getattr(message, key, default)
            date_dt = getattr(message, "date_dt", None)
            to_value = getattr(message, "to_", None)
            if to_value is None:
                to_value = getattr(message, "to", "")

        uid = str(get("uid", "") or "").strip()
        if not uid:
            raise StorageError("message without uid cannot be stored")

        date_ts = _to_ts(get("date_ts"))
        if date_ts is None:
            date_ts = _to_ts(date_dt.timestamp() if isinstance(date_dt, datetime) else None)

        fetched_at = _to_ts(get("fetched_at"))
        if fetched_at is None:
            fetched_at = time.time()

        return (
            mailbox,
            uid,
            str(get("subject", "") or ""),
            str(get("from_", "") or ""),
            str(to_value or ""),
            date_ts,
            int(get("size", 0) or 0),
            str(get("body", "") or ""),
            str(get("category", "") or ""),
            str(get("severity", "") or ""),
            int(bool(get("is_read", False))),
            float(fetched_at),
        )

    def upsert_messages(self, mailbox: str, messages: Iterable[Any]) -> int:
        """Insert or update messages of one mailbox; returns the count.

        The same (mailbox, uid) pair is updated in place: fields take
        the new values but ``is_read`` keeps its current state, so a
        re-fetch never marks read messages unread again.
        """
        mb = _norm_mailbox(mailbox)
        rows = [self._normalize_message(mb, m) for m in messages]
        if not rows:
            return 0
        with self._cursor() as cur:
            cur.executemany(
                """
                INSERT INTO messages
                    (mailbox, uid, subject, from_, to_, date_ts, size,
                     body, category, severity, is_read, fetched_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(mailbox, uid) DO UPDATE SET
                    subject = excluded.subject,
                    from_ = excluded.from_,
                    to_ = excluded.to_,
                    date_ts = excluded.date_ts,
                    size = excluded.size,
                    body = excluded.body,
                    category = excluded.category,
                    severity = excluded.severity,
                    fetched_at = excluded.fetched_at
                """,
                rows,
            )
        return len(rows)

    def get_messages(
        self,
        mailbox: str,
        *,
        text: str = "",
        date_from: Any = None,
        date_to: Any = None,
        category: Optional[str] = None,
        severity: Optional[str] = None,
        is_read: Optional[bool] = None,
        limit: Optional[int] = None,
        offset: int = 0,
    ) -> list[dict]:
        """Messages of one mailbox, newest first.

        Filters: ``text`` -- case-insensitive substring across subject,
        sender, recipient and body (works for Cyrillic); ``date_from``/
        ``date_to`` -- inclusive period (datetime or unix timestamp);
        ``category``/``severity`` -- exact match; ``is_read`` -- read
        state. ``limit``/``offset`` page over the filtered result.
        """
        mb = _norm_mailbox(mailbox)
        sql = "SELECT * FROM messages WHERE mailbox = ?"
        params: list[Any] = [mb]
        if category is not None:
            sql += " AND category = ?"
            params.append(str(category))
        if severity is not None:
            sql += " AND severity = ?"
            params.append(str(severity))
        if is_read is not None:
            sql += " AND is_read = ?"
            params.append(int(bool(is_read)))
        ts_from = _to_ts(date_from)
        if ts_from is not None:
            sql += " AND date_ts IS NOT NULL AND date_ts >= ?"
            params.append(ts_from)
        ts_to = _to_ts(date_to)
        if ts_to is not None:
            sql += " AND date_ts IS NOT NULL AND date_ts <= ?"
            params.append(ts_to)
        sql += " ORDER BY (date_ts IS NULL) ASC, date_ts DESC, uid DESC"
        with self._cursor() as cur:
            cur.execute(sql, params)
            rows = cur.fetchall()

        needle = text.strip().casefold() if text and text.strip() else None
        result: list[dict] = []
        for row in rows:
            item = dict(row)
            item["is_read"] = bool(item["is_read"])
            if needle is not None:
                haystack = " ".join(
                    part
                    for part in (item["subject"], item["from_"], item["to_"], item["body"])
                    if part
                ).casefold()
                if needle not in haystack:
                    continue
            result.append(item)
        if offset > 0:
            result = result[offset:]
        if limit is not None:
            result = result[: max(0, int(limit))]
        return result

    def mark_read(self, mailbox: str, uids: str | Iterable[str], read: bool = True) -> int:
        """Set the read flag for the given uids; returns the updated count."""
        mb = _norm_mailbox(mailbox)
        if isinstance(uids, str):
            uids = [uids]
        uid_list = [str(u).strip() for u in uids if str(u).strip()]
        if not uid_list:
            return 0
        with self._cursor() as cur:
            cur.executemany(
                "UPDATE messages SET is_read = ? WHERE mailbox = ? AND uid = ?",
                [(int(bool(read)), mb, u) for u in uid_list],
            )
            return cur.rowcount if cur.rowcount > 0 else 0

    def remove_local(self, mailbox: str, uids: Iterable[str] | None = None) -> int:
        """Delete cached messages of one mailbox; returns the deleted count.

        Without ``uids`` the whole local cache of the mailbox is
        removed (the server mailbox is not touched); with ``uids``
        only those messages are removed. Other mailboxes are never
        affected.
        """
        mb = _norm_mailbox(mailbox)
        with self._cursor() as cur:
            if uids is None:
                cur.execute("DELETE FROM messages WHERE mailbox = ?", (mb,))
            else:
                uid_list = [str(u).strip() for u in uids if str(u).strip()]
                if not uid_list:
                    return 0
                cur.executemany(
                    "DELETE FROM messages WHERE mailbox = ? AND uid = ?",
                    [(mb, u) for u in uid_list],
                )
            return cur.rowcount if cur.rowcount > 0 else 0

    def set_classification(
        self, mailbox: str, uid: str, category: str, severity: str = ""
    ) -> int:
        """Store the LLM classification (or a manual one) of one message.

        ``category`` is one of the server categories (error / warning /
        report / junk / unknown), ``severity`` the 1..5 number as text.
        Only these two fields change: the read flag and the message
        content stay as they are. Returns the number of updated rows.
        """
        mb = _norm_mailbox(mailbox)
        key = str(uid).strip()
        if not key:
            raise StorageError("set_classification: uid must not be empty")
        with self._cursor() as cur:
            cur.execute(
                "UPDATE messages SET category = ?, severity = ? WHERE mailbox = ? AND uid = ?",
                (str(category), str(severity), mb, key),
            )
            return cur.rowcount if cur.rowcount > 0 else 0

    def known_uids(self, mailbox: str) -> set[str]:
        """Uids of all cached messages of one mailbox (cheap uid-only scan).

        The fetch procedure of step 9 (scheduler.py) uses it to download
        only messages that are not in the cache yet.
        """
        mb = _norm_mailbox(mailbox)
        with self._cursor() as cur:
            cur.execute(
                "SELECT uid FROM messages WHERE mailbox = ?", (mb,)
            )
            return {str(row["uid"]) for row in cur.fetchall()}

    # -- statistics ---------------------------------------------------

    def _window(self, days: int, now: Any) -> tuple[float, float, date]:
        """Start ts, end ts and last UTC day of the statistics window."""
        if days < 1:
            raise StorageError("days must be >= 1")
        now_ts = _to_ts(now)
        if now_ts is None:
            now_ts = time.time()
        today = datetime.fromtimestamp(now_ts, tz=timezone.utc).date()
        start_day = today - timedelta(days=days - 1)
        start_ts = datetime(
            start_day.year, start_day.month, start_day.day, tzinfo=timezone.utc
        ).timestamp()
        return start_ts, now_ts, today

    def get_stats(self, mailbox: str, days: int, *, now: Any = None) -> dict:
        """Statistics of one mailbox over the last ``days`` UTC days.

        Returns a dict with: ``total_count``/``total_size``/``unread``
        inside the window; ``by_day`` -- a row for every calendar day
        of the window (count and bytes, zeros for empty days);
        ``avg_per_day_count``/``avg_per_day_bytes``; ``categories`` --
        count, bytes and share per category. Messages without a date
        are not included in the window statistics.
        """
        mb = _norm_mailbox(mailbox)
        start_ts, end_ts, today = self._window(int(days), now)
        with self._cursor() as cur:
            cur.execute(
                """
                SELECT * FROM messages
                WHERE mailbox = ? AND date_ts IS NOT NULL
                  AND date_ts >= ? AND date_ts <= ?
                """,
                (mb, start_ts, end_ts),
            )
            rows = cur.fetchall()

        total_count = 0
        total_size = 0
        unread = 0
        by_day: dict[str, list[int]] = {}
        categories: dict[str, list[int]] = {}
        for row in rows:
            total_count += 1
            total_size += int(row["size"])
            unread += 0 if row["is_read"] else 1
            day = datetime.fromtimestamp(row["date_ts"], tz=timezone.utc).date().isoformat()
            bucket = by_day.setdefault(day, [0, 0])
            bucket[0] += 1
            bucket[1] += int(row["size"])
            cat = categories.setdefault(row["category"], [0, 0])
            cat[0] += 1
            cat[1] += int(row["size"])

        day_list: list[dict] = []
        for i in range(int(days)):
            day = (today - timedelta(days=int(days) - 1 - i)).isoformat()
            count, size = by_day.get(day, (0, 0))
            day_list.append({"date": day, "count": count, "bytes": size})

        category_list = [
            {
                "category": name,
                "count": c,
                "bytes": b,
                "share": round(c / total_count, 4) if total_count else 0.0,
            }
            for name, (c, b) in sorted(
                categories.items(), key=lambda kv: (-kv[1][0], kv[0])
            )
        ]

        return {
            "mailbox": mb,
            "days": int(days),
            "total_count": total_count,
            "total_size": total_size,
            "unread": unread,
            "by_day": day_list,
            "avg_per_day_count": round(total_count / int(days), 2),
            "avg_per_day_bytes": round(total_size / int(days), 2),
            "categories": category_list,
        }

    def top_senders(
        self, mailbox: str, days: int, *, limit: int = DEFAULT_TOP_SENDERS_LIMIT, now: Any = None
    ) -> list[dict]:
        """Most active senders of the mailbox over the last ``days`` days.

        Returns up to ``limit`` dicts with ``from_``, ``count``,
        ``bytes`` and ``share`` of the window message count, sorted by
        count (then bytes) descending.
        """
        mb = _norm_mailbox(mailbox)
        start_ts, end_ts, _ = self._window(int(days), now)
        with self._cursor() as cur:
            cur.execute(
                """
                SELECT from_, size FROM messages
                WHERE mailbox = ? AND date_ts IS NOT NULL
                  AND date_ts >= ? AND date_ts <= ?
                """,
                (mb, start_ts, end_ts),
            )
            rows = cur.fetchall()

        senders: dict[str, list[int]] = {}
        for row in rows:
            bucket = senders.setdefault(row["from_"], [0, 0])
            bucket[0] += 1
            bucket[1] += int(row["size"])
        total = sum(c for c, _ in senders.values())

        ranked = sorted(senders.items(), key=lambda kv: (-kv[1][0], -kv[1][1], kv[0]))
        return [
            {
                "from_": sender,
                "count": count,
                "bytes": size,
                "share": round(count / total, 4) if total else 0.0,
            }
            for sender, (count, size) in ranked[: max(0, int(limit))]
        ]

    # -- fetch log ----------------------------------------------------

    def log_fetch(
        self, mailbox: str, started_at: Any, duration_s: float, count: int, error: str = ""
    ) -> int:
        """Append one fetch attempt; returns its id.

        ``error`` is empty for a successful fetch and holds a readable
        failure description otherwise.
        """
        mb = _norm_mailbox(mailbox)
        started = _to_ts(started_at)
        if started is None:
            started = time.time()
        with self._cursor() as cur:
            cur.execute(
                """
                INSERT INTO fetch_log (mailbox, started_at, duration_s, count, error)
                VALUES (?, ?, ?, ?, ?)
                """,
                (mb, started, float(duration_s), int(count), str(error)),
            )
            return int(cur.lastrowid)

    def last_fetch(self, mailbox: str) -> Optional[dict]:
        """The most recent fetch_log row of the mailbox, or None."""
        mb = _norm_mailbox(mailbox)
        with self._cursor() as cur:
            cur.execute(
                "SELECT * FROM fetch_log WHERE mailbox = ? ORDER BY id DESC LIMIT 1",
                (mb,),
            )
            row = cur.fetchone()
        return dict(row) if row is not None else None

    def get_fetch_log(self, mailbox: str, limit: int = 20) -> list[dict]:
        """Recent fetch attempts of the mailbox, newest first."""
        mb = _norm_mailbox(mailbox)
        with self._cursor() as cur:
            cur.execute(
                "SELECT * FROM fetch_log WHERE mailbox = ? ORDER BY id DESC LIMIT ?",
                (mb, max(0, int(limit))),
            )
            return [dict(row) for row in cur.fetchall()]

    # -- reply log ----------------------------------------------------

    def log_reply(
        self, mailbox: str, uid: str, template: str, sent_at: Any, ok: bool, detail: str = ""
    ) -> int:
        """Append one sent reply; returns its id.

        ``template`` names the used reply template, ``ok`` reports the
        delivery result and ``detail`` holds the server answer or the
        failure description.
        """
        mb = _norm_mailbox(mailbox)
        sent = _to_ts(sent_at)
        if sent is None:
            sent = time.time()
        with self._cursor() as cur:
            cur.execute(
                """
                INSERT INTO reply_log (mailbox, uid, template, sent_at, ok, detail)
                VALUES (?, ?, ?, ?, ?, ?)
                """,
                (mb, str(uid), str(template), sent, int(bool(ok)), str(detail)),
            )
            return int(cur.lastrowid)

    def get_reply_log(self, mailbox: str, limit: int = 20) -> list[dict]:
        """Recent replies of the mailbox, newest first."""
        mb = _norm_mailbox(mailbox)
        with self._cursor() as cur:
            cur.execute(
                "SELECT * FROM reply_log WHERE mailbox = ? ORDER BY id DESC LIMIT ?",
                (mb, max(0, int(limit))),
            )
            rows = [dict(row) for row in cur.fetchall()]
        for row in rows:
            row["ok"] = bool(row["ok"])
        return rows

    def replied_uids(self, mailbox: str) -> set[str]:
        """Uids of the messages that already got a successful reply.

        The auto reply procedure of step 13 uses it for the "one reply
        per uid" rule: a repeated fetch of the same message never
        sends a second reply. Manual sends have no source uid, so
        their empty ``uid`` never enters the set.
        """
        mb = _norm_mailbox(mailbox)
        with self._cursor() as cur:
            cur.execute(
                "SELECT DISTINCT uid FROM reply_log"
                " WHERE mailbox = ? AND ok = 1 AND uid != ''",
                (mb,),
            )
            return {str(row["uid"]) for row in cur.fetchall()}

    def last_reply_at(self, mailbox: str) -> Optional[float]:
        """Timestamp of the most recent reply of the mailbox, or None.

        Used by the auto reply pause (min_reply_interval_seconds,
        plan.md step 13).
        """
        mb = _norm_mailbox(mailbox)
        with self._cursor() as cur:
            cur.execute(
                "SELECT MAX(sent_at) AS latest FROM reply_log WHERE mailbox = ?",
                (mb,),
            )
            row = cur.fetchone()
        if row is None or row["latest"] is None:
            return None
        return float(row["latest"])

    # -- cleanup log (step 11) -----------------------------------------

    def log_cleanup(
        self,
        mailbox: str,
        started_at: Any,
        deleted: int,
        kept: int,
        no_date: int,
        dry_run: bool,
        error: str = "",
    ) -> int:
        """Append one cleanup pass; returns its id."""
        mb = _norm_mailbox(mailbox)
        started = _to_ts(started_at)
        if started is None:
            started = time.time()
        with self._cursor() as cur:
            cur.execute(
                """
                INSERT INTO cleanup_log
                    (mailbox, started_at, deleted, kept, no_date, dry_run, error)
                VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    mb,
                    started,
                    int(deleted),
                    int(kept),
                    int(no_date),
                    int(bool(dry_run)),
                    str(error),
                ),
            )
            return int(cur.lastrowid)

    def get_cleanup_log(self, mailbox: str, limit: int = 20) -> list[dict]:
        """Recent cleanup passes of the mailbox, newest first."""
        mb = _norm_mailbox(mailbox)
        with self._cursor() as cur:
            cur.execute(
                "SELECT * FROM cleanup_log WHERE mailbox = ? ORDER BY id DESC LIMIT ?",
                (mb, max(0, int(limit))),
            )
            rows = [dict(row) for row in cur.fetchall()]
        for row in rows:
            row["dry_run"] = bool(row["dry_run"])
        return rows
