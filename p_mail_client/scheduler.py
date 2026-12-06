"""Background fetch by interval (plan.md, step 9).

Two parts live here:

- :func:`fetch_mailboxes` -- the fetch procedure itself. For every
  configured mailbox it opens a POP3 session, reads the mailbox
  overview (LIST + UIDL), downloads only the messages whose uid is not
  in the local cache yet, upserts them into the store and writes a
  ``fetch_log`` row. The result is a :class:`FetchReport` with the
  per-mailbox new counts and errors.

- :class:`FetchScheduler` -- a daemon thread that calls the fetch
  procedure (the ``callback``) every ``interval`` seconds. The first
  fetch runs immediately on start when ``fetch_on_startup`` is on. The
  interval can be changed live (``set_interval``), a running scheduler
  is never restarted for that. An exception or a network error inside
  the callback does not stop the scheduler: the next tick just retries
  and the error is remembered in ``last_error``.

The scheduler never touches DearPyGui: results are delivered to the
GUI through the report queue drained by the main render loop
(risk section of plan.md).
"""

from __future__ import annotations

import threading
import time
from dataclasses import dataclass, field
from typing import Any, Callable, Optional, Protocol

from p_mail_client.net.pop3_client import Pop3Client, Pop3ClientError
from p_mail_client.storage import MessageStore, StorageError

#: Smallest accepted interval (tests use fractions of a second).
MIN_INTERVAL_SECONDS = 0.05


class SchedulerError(Exception):
    """Raised when the scheduler is used incorrectly (bad interval...)."""


class _Pop3Factory(Protocol):
    """Constructor of a POP3 client (``Pop3Client`` or a test stub)."""

    def __call__(self, host: str, port: int, timeout: float = 10.0) -> Any: ...


# -- fetch report -------------------------------------------------------------


@dataclass
class MailboxFetchResult:
    """Fetch outcome of one mailbox."""

    mailbox: str
    new_count: int = 0
    total: int = 0
    error: str = ""

    @property
    def failed(self) -> bool:
        """True when this mailbox could not be fetched."""
        return bool(self.error)


@dataclass
class FetchReport:
    """Aggregated outcome of one fetch pass over all mailboxes."""

    started_at: float = 0.0
    duration_s: float = 0.0
    results: list[MailboxFetchResult] = field(default_factory=list)
    #: True when the pass was skipped because the previous one is
    #: still running (the scheduler never runs two fetches in parallel).
    skipped: bool = False

    @property
    def new_total(self) -> int:
        """Sum of new messages over all successfully fetched mailboxes."""
        return sum(item.new_count for item in self.results if not item.failed)

    @property
    def errors(self) -> list[str]:
        """Readable error strings of failed mailboxes."""
        return [f"{item.mailbox}: {item.error}" for item in self.results if item.failed]

    @property
    def has_errors(self) -> bool:
        return any(item.failed for item in self.results)

    def status_text(self) -> str:
        """One-line status bar text: new messages and fetch errors."""
        if self.skipped:
            return "выборка пропущена: предыдущая ещё выполняется"
        parts = [f"новых: {self.new_total}"]
        if self.errors:
            parts.append("ошибки: " + "; ".join(self.errors))
        return " | ".join(parts)


# -- fetch procedure ----------------------------------------------------------


class _ConfigLike(Protocol):
    """Structural view of Config used by the fetch procedure."""

    @property
    def mailboxes(self) -> list[Any]: ...

    @property
    def server(self) -> Any: ...


def fetch_mailboxes(
    config: _ConfigLike,
    store: MessageStore,
    *,
    client_factory: _Pop3Factory = Pop3Client,
    login: str = "",
    password: str = "",
    on_new_message: Optional[Callable[[str, Any], Any]] = None,
) -> FetchReport:
    """Fetch all configured mailboxes; only new (uid) messages are downloaded.

    For every mailbox of the config: POP3 login -> LIST/UIDL overview
    -> RETR of messages whose uid is missing in the local cache ->
    upsert into the store -> ``fetch_log`` row. One failed mailbox
    does not stop the others: its error lands in the report.

    ``on_new_message(mailbox, message)`` is called for every freshly
    downloaded message right before the upsert (step 13: the auto
    reply collector). Its exceptions are swallowed so a broken
    collector can never break the fetch itself.
    """
    srv = config.server
    started = time.time()
    t_start = time.monotonic()
    results: list[MailboxFetchResult] = []

    for mb in config.mailboxes:
        t0 = time.monotonic()
        error = ""
        new_count = 0
        total = 0
        client = client_factory(srv.pop3_host, srv.pop3_port, timeout=srv.timeout_seconds)
        try:
            client.login(mb.login, mb.password)
            infos = client.list_messages()
            total = len(infos)
            known = store.known_uids(mb.login)
            fresh: list[Any] = []
            for info in infos:
                if info.uid and info.uid in known:
                    continue
                message = client.fetch_message(info.number)
                fresh.append(message)
                if on_new_message is not None:
                    try:
                        on_new_message(mb.login, message)
                    except Exception:
                        pass  # a collector failure must not break the fetch
            new_count = store.upsert_messages(mb.login, fresh)
            store.log_fetch(mb.login, started, time.monotonic() - t0, new_count)
        except (Pop3ClientError, StorageError) as exc:
            error = str(exc)
            try:
                store.log_fetch(
                    mb.login, started, time.monotonic() - t0, 0, error=error
                )
            except StorageError:
                pass
        finally:
            close = getattr(client, "close", None)
            if callable(close):
                try:
                    close()
                except Exception:
                    pass
        results.append(
            MailboxFetchResult(mailbox=mb.login, new_count=new_count, total=total, error=error)
        )

    return FetchReport(
        started_at=started,
        duration_s=round(time.monotonic() - t_start, 3),
        results=results,
    )


# -- scheduler ----------------------------------------------------------------


class FetchScheduler:
    """Runs ``callback()`` every ``interval`` seconds in a daemon thread.

    Typical use (see AppController in main.py)::

        scheduler = FetchScheduler(30, controller.background_fetch,
                                   fetch_on_startup=True)
        scheduler.start()
        ...
        scheduler.set_interval(60)      # live change, no restart
        ...
        scheduler.stop()

    Guarantees:

    - the callback is executed by one thread only; while a callback is
      still running, the next tick is simply skipped, never queued;
    - an exception inside the callback is caught and stored in
      ``last_error``; the thread keeps running;
    - ``stop()`` wakes the thread immediately and joins it.
    """

    def __init__(
        self,
        interval: float,
        callback: Callable[[], Any],
        *,
        fetch_on_startup: bool = True,
        name: str = "fetch-scheduler",
    ) -> None:
        self._interval = float(interval)
        if self._interval < MIN_INTERVAL_SECONDS:
            raise SchedulerError(
                f"interval must be >= {MIN_INTERVAL_SECONDS} s, got {interval}"
            )
        self._callback = callback
        self._fetch_on_startup = bool(fetch_on_startup)
        self._name = name
        self._lock = threading.Lock()
        self._stop_event = threading.Event()
        self._wake = threading.Event()
        self._thread: Optional[threading.Thread] = None
        self._interval_pending = False
        self._next_fetch_at: Optional[float] = None
        self._last_error = ""
        self._ticks = 0

    # -- introspection ---------------------------------------------

    @property
    def interval(self) -> float:
        """Current interval in seconds."""
        return self._interval

    @property
    def is_running(self) -> bool:
        """True while the background thread is alive."""
        thread = self._thread
        return thread is not None and thread.is_alive()

    @property
    def tick_count(self) -> int:
        """How many times the callback has been started."""
        return self._ticks

    @property
    def last_error(self) -> str:
        """Message of the last callback exception ("" when none)."""
        return self._last_error

    @property
    def next_fetch_at(self) -> Optional[float]:
        """Unix timestamp of the planned next tick, or None."""
        with self._lock:
            return self._next_fetch_at

    def seconds_until_next(self) -> int:
        """Whole seconds to the next planned tick (>= 0)."""
        with self._lock:
            nfa = self._next_fetch_at
            interval = self._interval
        if nfa is None:
            return int(interval)
        return max(0, int(round(nfa - time.time())))

    # -- lifecycle --------------------------------------------------

    def start(self) -> None:
        """Start the background thread; a no-op when already running."""
        with self._lock:
            if self._thread is not None and self._thread.is_alive():
                return
            self._stop_event.clear()
            self._wake.clear()
            self._interval_pending = False
            self._thread = threading.Thread(
                target=self._run, name=self._name, daemon=True
            )
            self._thread.start()

    def stop(self, timeout: float = 5.0) -> None:
        """Wake the thread, signal stop and join it."""
        with self._lock:
            thread = self._thread
        if thread is None:
            return
        self._stop_event.set()
        self._wake.set()
        thread.join(timeout=timeout)
        with self._lock:
            if self._thread is thread:
                self._thread = None
            self._next_fetch_at = None

    def set_interval(self, seconds: float) -> None:
        """Apply a new interval live; the running scheduler picks it up."""
        seconds = float(seconds)
        if seconds < MIN_INTERVAL_SECONDS:
            raise SchedulerError(
                f"interval must be >= {MIN_INTERVAL_SECONDS} s, got {seconds}"
            )
        with self._lock:
            self._interval = seconds
            self._interval_pending = True
        self._wake.set()

    # -- thread body -------------------------------------------------

    def _run(self) -> None:
        if self._fetch_on_startup:
            self._tick()
        while not self._stop_event.is_set():
            with self._lock:
                interval = self._interval
            with self._lock:
                self._next_fetch_at = time.time() + interval
            woken_by_change = self._wake.wait(interval)
            self._wake.clear()
            with self._lock:
                self._next_fetch_at = None
            if self._stop_event.is_set():
                break
            if woken_by_change and self._interval_pending:
                # Interval change: restart the wait with the new value
                # instead of fetching immediately.
                with self._lock:
                    self._interval_pending = False
                continue
            self._tick()

    def _tick(self) -> None:
        try:
            self._ticks += 1
            self._callback()
        except Exception as exc:  # network or any other error: keep going
            self._last_error = f"{type(exc).__name__}: {exc}"
