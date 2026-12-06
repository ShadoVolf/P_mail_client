"""Mailbox cleanup: manual and automatic by age (plan.md, step 11).

``cleanup_mailbox`` reads the headers of every message in one mailbox
(TOP n 0 -- no bodies are downloaded), parses the Date header and
marks the message for deletion when it is older than N days. Messages
without a parsable date are never deleted (caution rule of the plan);
unread messages survive when ``keep_unread`` is set. Deletion goes
through DELE + QUIT (the server commits it) and the deleted messages
are removed from the local cache as well. ``dry_run`` produces the
same report without touching anything.

Every run is logged into the ``cleanup_log`` table of the local
storage (the report itself is the "журнал" until step 15 moves it to
MySQL). ``cleanup_mailboxes`` applies the same rules to a list of
mailboxes; the controller wraps it for the cleanup dialog and for the
automatic scheduler.
"""

from __future__ import annotations

import time
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Any, Callable, Iterable, Optional, Protocol

from p_mail_client.net.pop3_client import Pop3Client, Pop3ClientError
from p_mail_client.scheduler import FetchScheduler
from p_mail_client.storage import StorageError


class CleanupError(Exception):
    """Raised when cleanup is requested with invalid parameters."""


@dataclass
class CleanupReport:
    """Outcome of one cleanup pass over one mailbox."""

    mailbox: str
    older_than_days: int
    dry_run: bool = False
    scanned: int = 0
    deleted: int = 0
    kept: int = 0
    kept_unread: int = 0
    no_date: int = 0
    error: str = ""
    deleted_uids: list[str] = field(default_factory=list)

    @property
    def failed(self) -> bool:
        return bool(self.error)

    def status_text(self) -> str:
        """One-line status bar text of the pass."""
        if self.error:
            return f"очистка {self.mailbox}: ошибка — {self.error}"
        prefix = "предпросмотр: " if self.dry_run else ""
        return (
            f"{prefix}очистка {self.mailbox}: удалено {self.deleted}, "
            f"оставлено {self.kept}, без даты {self.no_date}"
        )


class _ConfigLike(Protocol):
    """Structural view of Config used by the cleanup functions."""

    @property
    def mailboxes(self) -> list[Any]: ...

    @property
    def server(self) -> Any: ...


class _StoreLike(Protocol):
    def get_messages(self, mailbox: str, **kwargs: Any) -> list[dict]: ...

    def remove_local(self, mailbox: str, uids: Iterable[str]) -> int: ...

    def log_cleanup(
        self,
        mailbox: str,
        started_at: Any,
        deleted: int,
        kept: int,
        no_date: int,
        dry_run: bool,
        error: str = "",
    ) -> int: ...


def _now_dt(now: Optional[float]) -> datetime:
    ts = time.time() if now is None else float(now)
    return datetime.fromtimestamp(ts, tz=timezone.utc)


def _as_utc(value: datetime) -> datetime:
    """Normalize a parsed Date header; a naive value means "-0000"
    (zone unknown) and is conservatively read as UTC so the age
    comparison never mixes naive and aware datetimes (step 14 e2e).
    """
    if value.tzinfo is None:
        return value.replace(tzinfo=timezone.utc)
    return value


def _is_unread(uid: str, cache: dict[str, bool]) -> bool:
    """True when the message is unread in the cache or unknown (caution)."""
    return not cache.get(uid, False)


def cleanup_mailbox(
    config: _ConfigLike,
    store: _StoreLike,
    login: str,
    older_than_days: int,
    *,
    keep_unread: bool = False,
    dry_run: bool = False,
    client_factory: Callable[..., Any] = Pop3Client,
    now: Optional[float] = None,
) -> CleanupReport:
    """Clean one mailbox: delete messages older than ``older_than_days``.

    The rules (plan.md, step 11): only dated messages older than the
    threshold are deleted; a message without a parsable date stays;
    with ``keep_unread`` unread messages stay as well. ``dry_run``
    reports the numbers without changing anything.
    """
    if older_than_days < 0:
        raise CleanupError(f"older_than_days must be >= 0, got {older_than_days}")
    login = str(login).lower().strip()
    mb = config.mailbox(login) if hasattr(config, "mailbox") else None
    password = mb.password if mb is not None else ""
    srv = config.server

    started = time.time()
    report = CleanupReport(
        mailbox=login, older_than_days=int(older_than_days), dry_run=bool(dry_run)
    )
    threshold = _now_dt(now) - timedelta(days=older_than_days)

    client = client_factory(srv.pop3_host, srv.pop3_port, timeout=srv.timeout_seconds)
    try:
        client.login(login, password)
        infos = client.list_messages()
        report.scanned = len(infos)
        cache = {
            str(row.get("uid", "")): bool(row.get("is_read"))
            for row in store.get_messages(login)
        }
        to_delete: list[int] = []
        for info in infos:
            header = client.fetch_headers(info.number)
            date_dt = getattr(header, "date_dt", None)
            if date_dt is None:
                report.no_date += 1
                continue
            if _as_utc(date_dt) >= threshold:
                report.kept += 1
                continue
            if keep_unread and _is_unread(info.uid, cache):
                report.kept += 1
                report.kept_unread += 1
                continue
            if dry_run:
                report.deleted += 1
                report.deleted_uids.append(info.uid)
            else:
                to_delete.append(info.number)
        if not dry_run and to_delete:
            client.delete(to_delete)
            report.deleted = len(to_delete)
            report.deleted_uids = [
                info.uid for info in infos if info.number in set(to_delete)
            ]
            try:
                store.remove_local(login, report.deleted_uids)
            except StorageError:
                pass
    except Pop3ClientError as exc:
        report.error = str(exc)
    finally:
        close = getattr(client, "close", None)
        if callable(close):
            try:
                close()
            except Exception:
                pass

    try:
        store.log_cleanup(
            login,
            started,
            report.deleted,
            report.kept,
            report.no_date,
            report.dry_run,
            report.error,
        )
    except StorageError:
        pass
    return report


def cleanup_mailboxes(
    config: _ConfigLike,
    store: _StoreLike,
    logins: Iterable[str],
    older_than_days: int,
    *,
    keep_unread: bool = False,
    dry_run: bool = False,
    client_factory: Callable[..., Any] = Pop3Client,
    now: Optional[float] = None,
) -> list[CleanupReport]:
    """Clean several mailboxes one by one; failures do not stop the rest."""
    reports: list[CleanupReport] = []
    for login in logins:
        reports.append(
            cleanup_mailbox(
                config,
                store,
                login,
                older_than_days,
                keep_unread=keep_unread,
                dry_run=dry_run,
                client_factory=client_factory,
                now=now,
            )
        )
    return reports


def reports_status_text(reports: list[CleanupReport]) -> str:
    """Status bar text over several cleanup reports (auto run)."""
    if not reports:
        return "автоочистка: нет ящиков"
    deleted = sum(r.deleted for r in reports)
    kept = sum(r.kept for r in reports)
    no_date = sum(r.no_date for r in reports)
    errors = [r.status_text() for r in reports if r.failed]
    prefix = "предпросмотр: " if all(r.dry_run for r in reports) else ""
    parts = [f"{prefix}очистка: удалено {deleted}, оставлено {kept}, без даты {no_date}"]
    if errors:
        parts.append("ошибки: " + "; ".join(errors))
    return " | ".join(parts)


# -- automatic cleanup --------------------------------------------------------


class AutoCleanupScheduler:
    """FetchScheduler-based periodic cleanup (at startup + every interval).

    Reuses :class:`FetchScheduler` (step 9): a daemon thread ticking
    every ``interval_hours`` hours with the first run right after the
    start. The callback cleans the given mailboxes with the given
    rules and returns a status text for the UI queue.
    """

    def __init__(
        self,
        interval_hours: float,
        callback: Callable[[], Any],
        *,
        name: str = "cleanup-scheduler",
    ) -> None:
        # the config enforces >= 1 hour in production; small values are
        # allowed for tests (FetchScheduler lower bound applies)
        seconds = max(float(interval_hours) * 3600.0, 0.05)
        self._scheduler = FetchScheduler(
            seconds, callback, fetch_on_startup=True, name=name
        )

    @property
    def interval_hours(self) -> float:
        return self._scheduler.interval / 3600.0

    @property
    def is_running(self) -> bool:
        return self._scheduler.is_running

    def start(self) -> None:
        self._scheduler.start()

    def stop(self, timeout: float = 5.0) -> None:
        self._scheduler.stop(timeout=timeout)

    def set_interval_hours(self, hours: float) -> None:
        self._scheduler.set_interval(max(float(hours) * 3600.0, 0.05))
