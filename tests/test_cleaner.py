"""Cleanup tests (plan.md, step 11).

``cleanup_mailbox`` runs against the POP3 stub with messages of
different ages: only messages older than N days are deleted, fresh
ones stay, a message without a parsable date is never deleted,
``keep_unread`` spares old unread messages, ``dry_run`` changes
nothing. The deleted messages disappear from the local cache, every
pass is written into ``cleanup_log`` and the auto cleanup scheduler
fires periodically through the controller.

The dialog model (ui/cleanup_window.py CleanupModel) formats the
reports without DearPyGui; the full dialog builds in a headless dpg
context.
"""

from __future__ import annotations

import time
from datetime import datetime, timedelta, timezone
from email import policy
from email.message import EmailMessage
from pathlib import Path

import dearpygui.dearpygui as dpg
import pytest

from p_mail_client.cleaner import (
    AutoCleanupScheduler,
    CleanupError,
    cleanup_mailbox,
    cleanup_mailboxes,
    reports_status_text,
)
from p_mail_client.config import build_config
from p_mail_client.main import AppController
from p_mail_client.storage import MessageStore
from p_mail_client.ui.app import MailClientApp
from p_mail_client.ui.cleanup_window import CleanupModel
from tests.pop3_stub import Pop3Stub


NOW = datetime.now(timezone.utc)


def rfc_date(days_ago: float) -> str:
    """RFC 2822 date of a message N days back (strictly in the past)."""
    moment = NOW - timedelta(days=days_ago)
    if moment >= NOW:
        moment -= timedelta(days=1)
    return moment.strftime("%a, %d %b %Y %H:%M:%S +0000")


def build_message(from_: str, subject: str, body: str, date: str | None) -> bytes:
    message = EmailMessage()
    message["From"] = from_
    message["To"] = "errors@server"
    message["Subject"] = subject
    if date is not None:
        message["Date"] = date
    message.set_content(body, charset="utf-8")
    return message.as_bytes(policy=policy.SMTP)


@pytest.fixture()
def dpg_context():
    dpg.create_context()
    try:
        yield
    finally:
        dpg.destroy_context()


@pytest.fixture()
def store(tmp_path: Path) -> MessageStore:
    ms = MessageStore(tmp_path / "cache.db")
    try:
        yield ms
    finally:
        ms.close()


@pytest.fixture()
def stub() -> Pop3Stub:
    pop3 = Pop3Stub()
    pop3.add_mailbox("errors", "")
    # old (40 days), old unread-candidate, fresh (today), no date
    pop3.add_message(
        "errors", "uid-old-1", build_message("m@s", "Старая ошибка", "тело", rfc_date(40)),
    )
    pop3.add_message(
        "errors", "uid-old-2", build_message("m@s", "Старое предупреждение", "тело", rfc_date(35)),
    )
    pop3.add_message(
        "errors", "uid-fresh", build_message("m@s", "Свежая ошибка", "тело", rfc_date(0.2)),
    )
    pop3.add_message(
        "errors", "uid-nodate", build_message("m@s", "Без даты", "тело", None),
    )
    pop3.start()
    try:
        yield pop3
    finally:
        pop3.stop()


def make_config(pop3=None, *, mailboxes=None, **cleanup: object) -> object:
    if pop3 is not None:
        server = {
            "pop3_host": pop3.host,
            "pop3_port": pop3.port,
            "smtp_host": "127.0.0.1",
            "smtp_port": 9,
        }
    else:
        server = {"pop3_host": "127.0.0.1", "pop3_port": 1, "smtp_host": "127.0.0.1", "smtp_port": 9}
    if mailboxes is None:
        mailboxes = [
            {"login": "errors", "password": "", "role": "errors", "in_feeds": True}
        ]
    data: dict = {"server": server, "mailboxes": mailboxes}
    if cleanup:
        data["cleanup"] = cleanup
    return build_config(data)


def fetch_into_store(config, store: MessageStore) -> None:
    from p_mail_client.scheduler import fetch_mailboxes

    fetch_mailboxes(config, store)


# -- cleanup_mailbox -------------------------------------------------------------


def test_deletes_only_older_than_days(stub: Pop3Stub, store: MessageStore) -> None:
    config = make_config(stub)
    fetch_into_store(config, store)
    assert len(store.get_messages("errors")) == 4

    report = cleanup_mailbox(config, store, "errors", 30)
    assert report.dry_run is False
    assert report.scanned == 4
    assert report.deleted == 2
    assert report.kept == 1
    assert report.no_date == 1
    assert sorted(report.deleted_uids) == ["uid-old-1", "uid-old-2"]
    assert not report.error
    assert "удалено 2" in report.status_text()

    # the stub keeps only the fresh message and the undated one
    assert pop3_uids(stub, "errors") == {"uid-fresh", "uid-nodate"}
    # the local cache lost the deleted messages too
    assert {row["uid"] for row in store.get_messages("errors")} == {
        "uid-fresh",
        "uid-nodate",
    }
    # the pass is in the cleanup log
    log = store.get_cleanup_log("errors")
    assert len(log) == 1
    assert log[0]["deleted"] == 2 and log[0]["dry_run"] is False


def pop3_uids(pop3: Pop3Stub, login: str) -> set[str]:
    from p_mail_client.net.pop3_client import Pop3Client

    client = Pop3Client(pop3.host, pop3.port)
    try:
        client.login(login, "")
        return {info.uid for info in client.list_messages()}
    finally:
        try:
            client.close()
        except Exception:
            pass


def test_keep_unread_spares_old_unread(stub: Pop3Stub, store: MessageStore) -> None:
    config = make_config(stub)
    fetch_into_store(config, store)
    store.mark_read("errors", ["uid-old-1"], True)

    report = cleanup_mailbox(config, store, "errors", 30, keep_unread=True)
    assert report.kept_unread == 1
    assert report.deleted == 1
    assert pop3_uids(stub, "errors") == {"uid-old-2", "uid-fresh", "uid-nodate"}


def test_unknown_uid_counts_as_unread(stub: Pop3Stub, store: MessageStore) -> None:
    config = make_config(stub)
    # nothing fetched: every uid is unknown -> treated as unread
    report = cleanup_mailbox(config, store, "errors", 30, keep_unread=True)
    assert report.kept_unread == 2
    assert pop3_uids(stub, "errors") == {
        "uid-old-1", "uid-old-2", "uid-fresh", "uid-nodate"
    }


def test_message_without_date_is_never_deleted(stub: Pop3Stub, store: MessageStore) -> None:
    config = make_config(stub)
    fetch_into_store(config, store)
    report = cleanup_mailbox(config, store, "errors", 0)
    assert report.no_date == 1
    assert "uid-nodate" in pop3_uids(stub, "errors")


def test_naive_date_is_treated_as_utc(stub: Pop3Stub, store: MessageStore) -> None:
    """A "-0000" Date (zone unknown) parses as a naive datetime.

    The real server letters can carry it (found by the step 14 e2e
    run); the cleanup must not crash mixing naive and aware datetimes
    and reads such a date as UTC.
    """
    naive_old = (NOW - timedelta(days=40)).strftime("%a, %d %b %Y %H:%M:%S -0000")
    naive_fresh = (NOW - timedelta(hours=1)).strftime("%a, %d %b %Y %H:%M:%S -0000")
    stub.add_message(
        "errors", "uid-naive-old", build_message("m@s", "Наивная старая", "т", naive_old)
    )
    stub.add_message(
        "errors", "uid-naive-fresh", build_message("m@s", "Наивная свежая", "т", naive_fresh)
    )
    config = make_config(stub)
    fetch_into_store(config, store)

    report = cleanup_mailbox(config, store, "errors", 30)
    assert not report.error
    assert report.deleted == 3  # the two dated old ones + the naive old one
    uids = pop3_uids(stub, "errors")
    assert "uid-naive-old" not in uids
    assert "uid-naive-fresh" in uids


def test_dry_run_changes_nothing(stub: Pop3Stub, store: MessageStore) -> None:
    config = make_config(stub)
    fetch_into_store(config, store)
    before = pop3_uids(stub, "errors")
    cache_before = {row["uid"] for row in store.get_messages("errors")}

    report = cleanup_mailbox(config, store, "errors", 30, dry_run=True)
    assert report.dry_run is True
    assert report.deleted == 2
    assert "предпросмотр" in report.status_text()
    assert pop3_uids(stub, "errors") == before
    assert {row["uid"] for row in store.get_messages("errors")} == cache_before
    log = store.get_cleanup_log("errors")
    assert len(log) == 1 and log[0]["dry_run"] is True


def test_unreachable_server_is_reported(store: MessageStore) -> None:
    config = make_config(None)
    report = cleanup_mailbox(config, store, "errors", 30)
    assert report.failed
    assert "ошибка" in report.status_text()
    log = store.get_cleanup_log("errors")
    assert log and log[0]["error"]


def test_invalid_days_rejected(stub: Pop3Stub, store: MessageStore) -> None:
    config = make_config(stub)
    with pytest.raises(CleanupError):
        cleanup_mailbox(config, store, "errors", -1)


def test_cleanup_mailboxes_reports_all(stub: Pop3Stub, store: MessageStore) -> None:
    stub.add_mailbox("lazurit", "secret")
    stub.add_message(
        "lazurit", "uid-l-old", build_message("l@s", "Старое", "тело", rfc_date(50)),
    )
    config = make_config(
        stub,
        mailboxes=[
            {"login": "errors", "password": "", "role": "errors"},
            {"login": "lazurit", "password": "secret", "role": "warnings"},
        ],
    )
    reports = cleanup_mailboxes(config, store, ["errors", "lazurit", "missing"], 30)
    assert [r.mailbox for r in reports] == ["errors", "lazurit", "missing"]
    assert reports[0].deleted == 2
    assert reports[1].deleted == 1
    assert reports[2].failed  # unknown mailbox -> error report
    text = reports_status_text(reports)
    assert "удалено 3" in text and "ошибки" in text


# -- auto cleanup --------------------------------------------------------------


def test_auto_cleanup_scheduler_fires_and_logs(stub: Pop3Stub, store: MessageStore, tmp_path: Path) -> None:
    config = make_config(
        stub, auto=True, older_than_days=30, keep_unread=False, interval_hours=24
    )
    controller = AppController(config, store, config_path=tmp_path / "config.json")
    try:
        fetch_into_store(config, store)
        assert len(store.get_messages("errors")) == 4

        scheduler = AutoCleanupScheduler(0.2 / 3600, controller.background_cleanup)
        scheduler.start()
        deadline = time.monotonic() + 3.0
        logged = 0
        while time.monotonic() < deadline:
            time.sleep(0.05)
            logged = len(store.get_cleanup_log("errors"))
            if logged >= 2:
                break
        scheduler.stop()
        assert logged >= 2  # startup pass + periodic passes -> журнал пишется

        # the reports reached the UI queue and the stub lost the old mail
        reports = controller.drain_ui_reports()
        cleanup_reports = [r for r in reports if getattr(r, "mailbox", "")]
        assert cleanup_reports
        assert pop3_uids(stub, "errors") == {"uid-fresh", "uid-nodate"}
    finally:
        controller.close()


def test_controller_start_auto_cleanup_disabled(stub: Pop3Stub, store: MessageStore, tmp_path: Path) -> None:
    config = make_config(stub, auto=False)
    controller = AppController(config, store, config_path=tmp_path / "config.json")
    try:
        controller.start_auto_cleanup()
        assert controller._auto_cleanup is None  # auto=False -> no scheduler
    finally:
        controller.close()


# -- dialog model --------------------------------------------------------------


def test_cleanup_model_selection_and_reports(stub: Pop3Stub, store: MessageStore) -> None:
    from p_mail_client.config import MailboxConfig

    config = make_config(stub)
    fetch_into_store(config, store)
    calls: list[tuple] = []

    def runner(logins, older_than_days, keep_unread, dry_run):
        calls.append((list(logins), older_than_days, keep_unread, dry_run))
        report = cleanup_mailbox(config, store, logins[0], older_than_days,
                                 keep_unread=keep_unread, dry_run=dry_run)
        return [report]

    mbs = [MailboxConfig(login="errors", role="errors", title="Ошибки")]
    model = CleanupModel(mbs, runner, older_than_days=30)
    assert model.is_selected("errors")

    model.toggle("errors")
    assert model.selected_logins == []
    model.toggle("errors")
    assert model.selected_logins == ["errors"]

    model.set_days(7)
    assert model.older_than_days == 7
    with pytest.raises(ValueError):
        model.set_days(-1)

    model.keep_unread = True
    model.run(dry_run=True)
    assert calls == [(["errors"], 7, True, True)]
    assert model.last_dry_run is True
    lines = model.result_lines()
    assert lines[0].startswith("Ящик errors")
    assert "предпросмотр" in lines[0]
    # keep_unread spares the old unread messages
    assert "удалено 0" in model.status_text()

    model.keep_unread = False
    model.run(dry_run=True)
    assert "удалено 2" in model.status_text()


def test_cleanup_window_builds(dpg_context, stub: Pop3Stub, store: MessageStore) -> None:
    from p_mail_client.config import MailboxConfig
    from p_mail_client.ui.cleanup_window import CleanupWindow

    def runner(logins, older_than_days, keep_unread, dry_run):
        return []

    model = CleanupModel(
        [MailboxConfig(login="errors", role="errors", title="Ошибки")], runner
    )
    window = CleanupWindow(model, rect=(60, 60, 560, 460))
    window.show()
    assert dpg.does_item_exist("cleanup_dialog_window")
    assert dpg.does_item_exist("cleanup_result_text")


# -- main window integration ---------------------------------------------------


def test_app_cleanup_menu_uses_controller(dpg_context, stub: Pop3Stub, store: MessageStore, tmp_path: Path) -> None:
    config = make_config(stub, auto=False)
    controller = AppController(config, store, config_path=tmp_path / "config.json")
    try:
        app = MailClientApp(controller)
        app.build_ui(width=1280, height=800)
        app._on_open_cleanup()
        assert dpg.does_item_exist("cleanup_dialog_window")

        # preview through the dialog buttons' handler -> controller -> stub
        window = app._cleanup_window
        window._on_preview()
        assert pop3_uids(stub, "errors") == {
            "uid-old-1", "uid-old-2", "uid-fresh", "uid-nodate"
        }

        window._on_confirmed()
        assert pop3_uids(stub, "errors") == {"uid-fresh", "uid-nodate"}
        # the status bar notice came through on_status
        assert "очистка" in dpg.get_value(MailClientApp.STATUS_TEXT_TAG)
    finally:
        controller.close()
