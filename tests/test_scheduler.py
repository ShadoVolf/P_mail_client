"""Scheduler tests (plan.md, step 9).

Two levels:

- ``FetchScheduler`` itself: the callback fires by interval, stop()
  joins the thread, a long callback never runs in parallel with
  itself, an exception inside the callback does not kill the thread,
  the interval changes live without a restart.

- ``fetch_mailboxes`` (the fetch procedure) against the POP3 stub and
  a real MessageStore: only messages with unknown uids are fetched,
  the second pass reports zero new messages and creates no duplicates;
  a failed mailbox lands in the report and in fetch_log; the
  AppController integration starts/stops the scheduler and delivers
  reports through the UI queue.
"""

from __future__ import annotations
import threading
import time
from email import policy
from email.message import EmailMessage
from pathlib import Path

import pytest

from p_mail_client.config import build_config
from p_mail_client.main import AppController
from p_mail_client.scheduler import (
    FetchScheduler,
    SchedulerError,
    fetch_mailboxes,
)
from p_mail_client.storage import MessageStore
from tests.pop3_stub import Pop3Stub

DATE_OLD = "Sat, 05 Dec 2026 10:00:00 +0000"


def build_message(from_: str, to: str, subject: str, body: str, date: str) -> bytes:
    message = EmailMessage()
    message["From"] = from_
    message["To"] = to
    message["Subject"] = subject
    message["Date"] = date
    message.set_content(body, charset="utf-8")
    return message.as_bytes(policy=policy.SMTP)


class CallbackCounter:
    """Thread-safe callback recorder for scheduler tests."""

    def __init__(self, *, sleep: float = 0.0, raise_after: int | None = None) -> None:
        self._lock = threading.Lock()
        self._calls = 0
        self._concurrent = 0
        self._max_concurrent = 0
        self._sleep = sleep
        self._raise_after = raise_after

    def __call__(self) -> None:
        with self._lock:
            self._calls += 1
            self._concurrent += 1
            self._max_concurrent = max(self._max_concurrent, self._concurrent)
            call_no = self._calls
        if self._sleep:
            time.sleep(self._sleep)
        if self._raise_after is not None and call_no >= self._raise_after:
            raise RuntimeError("boom from callback")
        with self._lock:
            self._concurrent -= 1

    @property
    def calls(self) -> int:
        with self._lock:
            return self._calls

    @property
    def max_concurrent(self) -> int:
        with self._lock:
            return self._max_concurrent


@pytest.fixture()
def stub() -> Pop3Stub:
    pop3 = Pop3Stub()
    pop3.add_mailbox("errors", "")
    pop3.add_mailbox("lazurit", "secret")
    pop3.add_message(
        "errors",
        "uid-err-1",
        build_message("monitor@server", "errors@server", "Ошибка P-101", "стоп", DATE_OLD),
    )
    pop3.add_message(
        "errors",
        "uid-err-2",
        build_message("monitor@server", "errors@server", "Отчёт", "числа", DATE_OLD),
    )
    pop3.add_message(
        "lazurit",
        "uid-laz-1",
        build_message("lazurit@client", "lazurit@server", "Предупреждение", "текст", DATE_OLD),
    )
    pop3.start()
    try:
        yield pop3
    finally:
        pop3.stop()


@pytest.fixture()
def store(tmp_path: Path) -> MessageStore:
    ms = MessageStore(tmp_path / "cache.db")
    try:
        yield ms
    finally:
        ms.close()


def make_config(pop3: Pop3Stub, *, interval: int = 30) -> object:
    return build_config(
        {
            "server": {
                "pop3_host": pop3.host,
                "pop3_port": pop3.port,
                "smtp_host": "127.0.0.1",
                "smtp_port": 9,
            },
            "mailboxes": [
                {"login": "errors", "password": "", "role": "errors", "in_feeds": True},
                {
                    "login": "lazurit",
                    "password": "secret",
                    "role": "warnings",
                    "in_feeds": True,
                },
            ],
            "fetch": {"interval_seconds": interval},
        }
    )


# -- FetchScheduler ---------------------------------------------------------------


def test_scheduler_fires_by_interval() -> None:
    counter = CallbackCounter()
    scheduler = FetchScheduler(0.2, counter)
    scheduler.start()
    try:
        deadline = time.monotonic() + 2.0
        while counter.calls < 2 and time.monotonic() < deadline:
            time.sleep(0.02)
        assert counter.calls >= 2
        assert scheduler.is_running
        assert scheduler.tick_count >= 2
    finally:
        scheduler.stop()
    assert not scheduler.is_running


def test_scheduler_stop_joins_thread() -> None:
    counter = CallbackCounter()
    scheduler = FetchScheduler(0.2, counter)
    scheduler.start()
    time.sleep(0.45)
    calls_at_stop = counter.calls
    scheduler.stop(timeout=5.0)
    assert not scheduler.is_running
    time.sleep(0.6)
    assert counter.calls == calls_at_stop


def test_scheduler_next_fetch_timestamp_and_countdown() -> None:
    counter = CallbackCounter()
    scheduler = FetchScheduler(30, counter)
    scheduler.start()
    try:
        deadline = time.monotonic() + 2.0
        while scheduler.next_fetch_at is None and time.monotonic() < deadline:
            time.sleep(0.02)
        assert scheduler.next_fetch_at is not None
        remaining = scheduler.seconds_until_next()
        assert 0 <= remaining <= 30
    finally:
        scheduler.stop()
    assert scheduler.next_fetch_at is None


def test_long_callback_never_runs_in_parallel() -> None:
    # callback (0.4 s) is longer than the interval (0.15 s): ticks are
    # not queued and never overlap.
    counter = CallbackCounter(sleep=0.4)
    scheduler = FetchScheduler(0.15, counter)
    scheduler.start()
    try:
        time.sleep(1.4)
        assert counter.max_concurrent == 1
        assert counter.calls >= 2
    finally:
        scheduler.stop()


def test_callback_exception_does_not_stop_scheduler() -> None:
    counter = CallbackCounter(raise_after=1)
    scheduler = FetchScheduler(0.15, counter)
    scheduler.start()
    try:
        deadline = time.monotonic() + 2.0
        while counter.calls < 3 and time.monotonic() < deadline:
            time.sleep(0.02)
        assert counter.calls >= 3
        assert scheduler.is_running
        assert "boom" in scheduler.last_error
    finally:
        scheduler.stop()


def test_set_interval_applies_without_restart() -> None:
    counter = CallbackCounter()
    scheduler = FetchScheduler(0.2, counter)
    scheduler.start()
    try:
        time.sleep(0.7)
        assert counter.calls >= 2
        scheduler.set_interval(1.5)
        assert scheduler.interval == 1.5
        calls_after_change = counter.calls
        time.sleep(0.5)
        # half a second is below the new interval: at most one tick
        assert counter.calls - calls_after_change <= 1
    finally:
        scheduler.stop()


def test_interval_lower_bound_is_validated() -> None:
    with pytest.raises(SchedulerError):
        FetchScheduler(0.001, lambda: None)
    scheduler = FetchScheduler(0.2, lambda: None)
    try:
        with pytest.raises(SchedulerError):
            scheduler.set_interval(0.001)
    finally:
        scheduler.stop()


# -- fetch procedure ---------------------------------------------------------------


def test_fetch_only_new_messages_and_no_duplicates(stub: Pop3Stub, store: MessageStore) -> None:
    config = make_config(stub)

    first = fetch_mailboxes(config, store)
    by_mailbox = {r.mailbox: r for r in first.results}
    assert by_mailbox["errors"].new_count == 2
    assert by_mailbox["lazurit"].new_count == 1
    assert first.new_total == 3
    assert not first.has_errors
    assert first.status_text() == "новых: 3"

    # nothing changed on the server: the second pass is empty and
    # creates no duplicates in the cache.
    second = fetch_mailboxes(config, store)
    assert second.new_total == 0
    assert len(store.get_messages("errors")) == 2
    assert len(store.get_messages("lazurit")) == 1

    # every pass is logged
    assert len(store.get_fetch_log("errors")) == 2
    assert len(store.get_fetch_log("lazurit")) == 2


def test_fetch_report_after_new_message(stub: Pop3Stub, store: MessageStore) -> None:
    config = make_config(stub)
    fetch_mailboxes(config, store)
    stub.add_message(
        "errors",
        "uid-err-3",
        build_message("monitor@server", "errors@server", "Новая ошибка", "тело", DATE_OLD),
    )
    report = fetch_mailboxes(config, store)
    by_mailbox = {r.mailbox: r for r in report.results}
    assert by_mailbox["errors"].new_count == 1
    assert by_mailbox["errors"].total == 3
    assert len(store.get_messages("errors")) == 3


def test_fetch_reports_unreachable_server(store: MessageStore) -> None:
    # no stub started: connection refused for both mailboxes
    config = build_config(
        {
            "server": {"pop3_host": "127.0.0.1", "pop3_port": 1, "smtp_port": 9},
            "mailboxes": [
                {"login": "errors", "password": ""},
                {"login": "lazurit", "password": "secret"},
            ],
        }
    )
    report = fetch_mailboxes(config, store)
    assert report.has_errors
    assert len(report.errors) == 2
    assert report.new_total == 0
    assert "ошибки:" in report.status_text()
    for row in store.get_fetch_log("errors"):
        assert row["error"]
    # the error text must not leak the mailbox password
    assert "secret" not in report.status_text()


def test_skipped_report_status_text() -> None:
    from p_mail_client.scheduler import FetchReport

    report = FetchReport(started_at=1.0, skipped=True)
    assert report.status_text() == "выборка пропущена: предыдущая ещё выполняется"


# -- AppController integration ----------------------------------------------------


def test_controller_background_fetch_and_ui_queue(
    stub: Pop3Stub, store: MessageStore, tmp_path: Path
) -> None:
    config = make_config(stub, interval=5)
    config.fetch.interval_seconds = 5
    controller = AppController(config, store, config_path=tmp_path / "config.json")
    try:
        assert controller.drain_ui_reports() == []

        controller.start_background_fetch()
        deadline = time.monotonic() + 3.0
        reports = []
        while not reports and time.monotonic() < deadline:
            time.sleep(0.05)
            reports = controller.drain_ui_reports()
        assert len(reports) == 1  # fetch_on_startup fired the first pass
        assert reports[0].new_total == 3
        assert 0 <= controller.seconds_until_next_fetch() <= 5

        controller.stop_background_fetch()
        assert controller.drain_ui_reports() == []
        assert len(store.get_messages("errors")) == 2
    finally:
        controller.close()


def test_controller_apply_settings_updates_interval_live(
    stub: Pop3Stub, store: MessageStore, tmp_path: Path
) -> None:
    config = make_config(stub, interval=5)
    controller = AppController(config, store, config_path=tmp_path / "config.json")
    try:
        controller.start_background_fetch()
        new_config = make_config(stub, interval=17)
        controller.apply_settings(new_config)
        assert controller.fetch_interval_seconds == 17
        assert controller.seconds_until_next_fetch() <= 17
    finally:
        controller.close()


def test_controller_refresh_now_returns_report_text(
    stub: Pop3Stub, store: MessageStore, tmp_path: Path
) -> None:
    config = make_config(stub)
    controller = AppController(config, store, config_path=tmp_path / "config.json")
    try:
        notice = controller.refresh_now()
        assert notice == "новых: 3"
        # the manual pass is delivered to the UI queue as well
        reports = controller.drain_ui_reports()
        assert len(reports) == 1 and reports[0].new_total == 3
        assert controller.refresh_now() == "новых: 0"
    finally:
        controller.close()
