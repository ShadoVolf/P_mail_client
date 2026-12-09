"""Journal tests (plan.md, step 15).

``MemoryLogWriter`` below is the in-memory stub with the same interface
as ``DbLogWriter`` (log / recent / healthcheck / close) -- it doubles
as the contract of the journal interface. The real writer is exercised
against a fake mysql connector (queue behavior, failures, recent filters);
the controller part verifies that every key event (fetch, cleanup, auto
reply, send, user actions, settings) lands in the journal and that a
broken database never breaks the client. The journal window (model and
headless dpg rendering) is covered too.

The mysql-marked test at the bottom runs against a real enterprise
database when one is reachable (P_MAIL_MYSQL_* env vars or the MES1
defaults) and is skipped otherwise.
"""

from __future__ import annotations

import os
import re
import time
from email import policy
from email.message import EmailMessage
from pathlib import Path

import dearpygui.dearpygui as dpg
import pytest

from p_mail_client.config import Config, MySQLLogSettings, build_config
from p_mail_client.dblog import (
    DbLogError,
    DbLogWriter,
    LEVELS,
    LogRecord,
    NullLogWriter,
    build_dblog,
    check_level,
    format_record,
    healthcheck_settings,
)
from p_mail_client.main import AppController
from p_mail_client.storage import MessageStore
from p_mail_client.ui.app import MailClientApp
from p_mail_client.ui.log_window import LogActions, LogModel, LogWindow
from tests.pop3_stub import Pop3Stub
from tests.smtp_stub import SmtpStub

DATE_1 = "Sat, 05 Dec 2026 10:00:00 +0000"


# -- MemoryLogWriter: the stub with the same interface ---------------------------


class MemoryLogWriter:
    """In-memory journal with the DbLogWriter interface (test stub)."""

    def __init__(self) -> None:
        self.records: list[LogRecord] = []
        self.closed = False

    def log(self, level: str, event: str, mailbox: str = "", detail: str = "") -> None:
        self.records.append(
            LogRecord(
                ts=time.time(),
                level=check_level(level),
                event=str(event),
                mailbox=str(mailbox),
                detail=str(detail),
            )
        )

    def recent(
        self,
        limit: int = 50,
        level: str | None = None,
        mailbox: str | None = None,
    ) -> list[LogRecord]:
        rows = [
            r
            for r in self.records
            if (level is None or r.level == level)
            and (mailbox is None or r.mailbox == mailbox)
        ]
        return list(reversed(rows[-max(1, int(limit)) :]))

    def healthcheck(self) -> str:
        return "журнал: заглушка (память)"

    def close(self) -> None:
        self.closed = True

    def find(self, event: str) -> list[LogRecord]:
        return [r for r in self.records if r.event == event]


# -- fake MySQL connector --------------------------------------------------------


class FakeCursor:
    """Cursor of the fake database: CREATE/INSERT/SELECT of the writer."""

    def __init__(self, db: "FakeDatabase", fail_execute: bool = False) -> None:
        self._db = db
        self._fail = fail_execute
        self._result: list[tuple] = []

    def execute(self, sql: str, params: tuple = ()) -> None:
        if self._fail:
            raise RuntimeError("INSERT failed: disk full")
        if sql.startswith("CREATE TABLE"):
            self._result = []
        elif sql.startswith("INSERT INTO"):
            self._db.rows.append(tuple(params))
        elif sql.startswith("SELECT"):
            rows = list(self._db.rows)  # insertion order == id order
            rest = list(params)
            if "level = %s" in sql:
                level = rest.pop(0)
                rows = [r for r in rows if r[1] == level]
            if "mailbox = %s" in sql:
                mailbox = rest.pop(0)
                rows = [r for r in rows if r[3] == mailbox]
            rows.reverse()  # ORDER BY id DESC -> newest first
            limit = re.search(r"LIMIT (\d+)\s*$", sql)
            if limit:
                rows = rows[: int(limit.group(1))]
            self._result = [
                (index, r[0], r[1], r[2], r[3], r[4]) for index, r in enumerate(rows)
            ]
        else:
            self._result = []

    def fetchall(self):
        return list(self._result)

    def close(self) -> None:
        pass


class FakeConnection:
    def __init__(self, db: "FakeDatabase", fail_execute: bool = False) -> None:
        self._db = db
        self._fail_execute = fail_execute
        self.closed = False

    def cursor(self) -> FakeCursor:
        return FakeCursor(self._db, fail_execute=self._fail_execute)

    def close(self) -> None:
        self.closed = True


class FakeDatabase:
    """mysql.connector.connect factory for the tests."""

    def __init__(self, *, fail_connect: bool = False, fail_execute: bool = False,
                 slow_execute: float = 0.0) -> None:
        self.rows: list[tuple] = []
        self.fail_connect = fail_connect
        self.fail_execute = fail_execute
        self.slow_execute = slow_execute
        self.connections: list[FakeConnection] = []
        self.connect_kwargs: list[dict] = []

    def connect(self, **kwargs):
        self.connect_kwargs.append(kwargs)
        if self.fail_connect:
            # the password sneaks into connector errors -- must be masked
            raise RuntimeError(
                f"access denied for '{kwargs.get('user')}' "
                f"(password: {kwargs.get('password')})"
            )
        connection = FakeConnection(self, fail_execute=self.fail_execute)
        self.connections.append(connection)
        return connection


@pytest.fixture()
def settings() -> MySQLLogSettings:
    return MySQLLogSettings(
        enabled=True,
        host="MES1",
        port=3306,
        database="coordinator",
        user="xampp",
        password="s3cret-pw",
        table="p_mail_client_log",
        connect_timeout_seconds=1,
    )


# -- record formatting ------------------------------------------------------------


def test_check_level() -> None:
    assert check_level("INFO") == "info"
    assert check_level(" error ") == "error"
    assert LEVELS == ("info", "warning", "error")
    with pytest.raises(ValueError):
        check_level("verbose")


def test_format_record_contains_level_event_mailbox_detail() -> None:
    record = LogRecord(
        ts=1765006831.0, level="error", event="выборка",
        mailbox="errors", detail="соединение отклонено",
    )
    text = format_record(record)
    assert text == record.text()
    assert "[error]" in text
    assert "выборка" in text
    assert "(errors)" in text
    assert "- соединение отклонено" in text
    assert re.search(r"\d{2}\.\d{2}\.\d{4} \d{2}:\d{2}:\d{2}", text)


def test_format_record_without_mailbox_and_detail() -> None:
    text = format_record(LogRecord(ts=1.0, level="info", event="запуск"))
    assert "[info] запуск" in text
    assert "(" not in text and "-" not in text


# -- MemoryLogWriter (interface contract) ------------------------------------------


def test_memory_writer_recent_newest_first_with_filters() -> None:
    writer = MemoryLogWriter()
    writer.log("info", "выборка", "errors", "новых: 1")
    writer.log("error", "выборка", "lazurit", "timeout")
    writer.log("info", "очистка", "errors", "удалено 5")
    time.sleep(0.01)
    writer.log("warning", "выборка", "errors", "медленно")

    recent = writer.recent(10)
    assert [r.event for r in recent] == ["выборка", "очистка", "выборка", "выборка"]
    assert recent[0].level == "warning"  # newest first
    assert recent[0].ts >= recent[-1].ts

    only_errors = writer.recent(10, level="error")
    assert [(r.level, r.mailbox) for r in only_errors] == [("error", "lazurit")]
    only_lazurit = writer.recent(10, mailbox="lazurit")
    assert [r.detail for r in only_lazurit] == ["timeout"]
    limited = writer.recent(2)
    assert [r.event for r in limited] == ["выборка", "очистка"]


def test_memory_writer_healthcheck_and_close() -> None:
    writer = MemoryLogWriter()
    assert "заглушка" in writer.healthcheck()
    writer.close()
    assert writer.closed is True


# -- DbLogWriter on the fake connector --------------------------------------------


def test_writer_logs_in_background_without_blocking(settings: MySQLLogSettings) -> None:
    db = FakeDatabase(slow_execute=0.25)
    writer = DbLogWriter(settings, connector=db.connect)
    try:
        started = time.monotonic()
        for i in range(5):
            writer.log("info", "выборка", "errors", f"новых: {i}")
        enqueue_time = time.monotonic() - started
        # log() only enqueues: 5 records far faster than 5 slow inserts
        assert enqueue_time < 0.1
        assert writer.wait_idle(timeout=10.0) is True
        assert writer.written_count == 5
        assert writer.failed_count == 0
        assert writer.last_error == ""
    finally:
        writer.close()


def test_writer_recent_newest_first_with_filters(settings: MySQLLogSettings) -> None:
    db = FakeDatabase()
    writer = DbLogWriter(settings, connector=db.connect)
    try:
        writer.log("info", "выборка", "errors", "новых: 1")
        writer.log("error", "выборка", "lazurit", "соединение отклонено")
        writer.log("info", "очистка", "errors", "удалено 5")
        writer.wait_idle(timeout=5.0)

        recent = writer.recent(10)
        assert [r.event for r in recent] == ["очистка", "выборка", "выборка"]
        assert recent[0].ts >= recent[-1].ts

        assert [r.mailbox for r in writer.recent(10, level="error")] == ["lazurit"]
        assert [r.detail for r in writer.recent(10, mailbox="lazurit")] == [
            "соединение отклонено"
        ]
        assert len(writer.recent(2)) == 2
        assert len(writer.recent(1)) == 1
        # the connection survives between calls (one connection object)
        assert len(db.connections) == 1
    finally:
        writer.close()


def test_writer_connect_failure_does_not_raise_and_masks_password(
    settings: MySQLLogSettings,
) -> None:
    db = FakeDatabase(fail_connect=True)
    notices: list[str] = []
    writer = DbLogWriter(settings, connector=db.connect, on_error=notices.append)
    try:
        # the caller is never blocked and never sees an exception
        writer.log("info", "запуск")
        writer.log("error", "выборка", "errors", "timeout")
        assert writer.wait_idle(timeout=5.0) is True
        assert writer.written_count == 0
        assert writer.failed_count == 2
        assert writer.last_error.startswith("журнал MySQL: запись не удалась")
        # the DB password is masked everywhere
        assert "s3cret-pw" not in writer.last_error
        assert notices and all("s3cret-pw" not in n for n in notices)
        assert "***" in notices[-1]
        # recent() raises a readable DbLogError (no password either)
        with pytest.raises(DbLogError) as err:
            writer.recent(10)
        assert "s3cret-pw" not in str(err.value)
    finally:
        writer.close()


def test_writer_retries_after_connection_recovers(settings: MySQLLogSettings) -> None:
    db = FakeDatabase(fail_connect=True)
    writer = DbLogWriter(settings, connector=db.connect)
    try:
        writer.log("info", "запуск")  # dropped: no connection yet
        writer.wait_idle(timeout=5.0)
        assert writer.written_count == 0

        db.fail_connect = False  # the DB comes back
        writer.log("info", "выборка", "errors", "новых: 2")
        writer.wait_idle(timeout=5.0)
        assert writer.written_count == 1
        recent = writer.recent(10)
        assert [r.event for r in recent] == ["выборка"]  # the first record is lost
    finally:
        writer.close()


def test_writer_insert_failure_reports_but_continues(
    settings: MySQLLogSettings,
) -> None:
    db = FakeDatabase(fail_execute=True)
    notices: list[str] = []
    writer = DbLogWriter(settings, connector=db.connect, on_error=notices.append)
    try:
        writer.log("info", "запуск")
        writer.wait_idle(timeout=5.0)
        assert writer.written_count == 0
        assert writer.failed_count == 1
        assert "INSERT failed" in writer.last_error
        assert notices
    finally:
        writer.close()


def test_writer_healthcheck_ok_and_failed(settings: MySQLLogSettings) -> None:
    db = FakeDatabase()
    writer = DbLogWriter(settings, connector=db.connect)
    try:
        text = writer.healthcheck()
        assert "MES1:3306/coordinator" in text
        assert "p_mail_client_log" in text
    finally:
        writer.close()

    broken = FakeDatabase(fail_connect=True)
    failing = DbLogWriter(settings, connector=broken.connect)
    try:
        with pytest.raises(DbLogError):
            failing.healthcheck()
    finally:
        failing.close()


def test_null_writer_and_build_dblog_disabled() -> None:
    null = build_dblog(MySQLLogSettings(enabled=False))
    assert isinstance(null, NullLogWriter)
    null.log("info", "запуск")  # no-op, no error
    assert null.recent(10) == []
    assert "отключён" in null.healthcheck()
    null.close()

    with pytest.raises(ValueError):
        null.log("verbose", "событие")


def test_healthcheck_settings_masks_password(settings: MySQLLogSettings) -> None:
    broken = MySQLLogSettings(
        enabled=True, host="127.0.0.1", port=1, database="coordinator",
        user="xampp", password="s3cret-pw", table="p_mail_client_log",
        connect_timeout_seconds=1,
    )
    with pytest.raises(DbLogError) as err:
        healthcheck_settings(broken)
    assert "s3cret-pw" not in str(err.value)
    assert "127.0.0.1:1" in str(err.value)


# -- controller events (against POP3/SMTP stubs) ----------------------------------


def build_message(from_: str, to: str, subject: str, body: str,
                  date: str | None = None) -> bytes:
    message = EmailMessage()
    message["From"] = from_
    message["To"] = to
    message["Subject"] = subject
    if date is not None:
        message["Date"] = date
    message.set_content(body, charset="utf-8")
    return message.as_bytes(policy=policy.SMTP)


ERR_1 = build_message(
    "monitor@server", "errors@server", "Ошибка насоса P-101",
    "Насос P-101: аварийная остановка.", date=DATE_1,
)
WARN_1 = build_message(
    "lazurit@client", "lazurit@server", "Предупреждение Лазурит",
    "Температура узла 2 близка к пределу.", date=DATE_1,
)


@pytest.fixture()
def pop3_stub():
    server = Pop3Stub()
    server.add_mailbox("errors", "")
    server.add_message("errors", "uid-1", ERR_1)
    server.add_message("errors", "uid-2", ERR_1)
    server.add_mailbox("lazurit", "secret")
    server.add_message("lazurit", "uid-10", WARN_1)
    server.start()
    try:
        yield server
    finally:
        server.stop()


@pytest.fixture()
def smtp_stub():
    server = SmtpStub(require_auth=False, user="errors", password="")
    server.start()
    try:
        yield server
    finally:
        server.stop()


@pytest.fixture()
def store(tmp_path: Path) -> MessageStore:
    ms = MessageStore(tmp_path / "data" / "cache.db")
    try:
        yield ms
    finally:
        ms.close()


def stubbed_config(pop3_stub, smtp_stub, **extra) -> Config:
    data = {
        "server": {
            "pop3_host": pop3_stub.host,
            "pop3_port": pop3_stub.port,
            "smtp_host": smtp_stub.host,
            "smtp_port": smtp_stub.port,
        },
        "mailboxes": [
            {"login": "errors", "password": "", "role": "errors", "in_feeds": True},
            {"login": "lazurit", "password": "secret", "role": "warnings", "in_feeds": True},
        ],
    }
    data.update(extra)
    return build_config(data)


def test_controller_writes_fetch_events(pop3_stub, smtp_stub, store, tmp_path):
    cfg = stubbed_config(pop3_stub, smtp_stub)
    journal = MemoryLogWriter()
    controller = AppController(
        cfg, store, config_path=tmp_path / "config.json", dblog=journal
    )
    try:
        assert controller.refresh_now() == "новых: 3"
        fetch_events = journal.find("выборка")
        assert [(e.level, e.mailbox, e.detail) for e in fetch_events] == [
            ("info", "errors", "новых: 2"),
            ("info", "lazurit", "новых: 1"),
        ]
        # a repeated fetch without new mail writes nothing new
        controller.refresh_now()
        assert len(journal.find("выборка")) == 2
    finally:
        controller.close()
    assert journal.closed is True


def test_controller_writes_fetch_error_without_password(
    pop3_stub, smtp_stub, store, tmp_path
):
    # wrong password for lazurit -> a fetch error lands in the journal
    data = {
        "server": {
            "pop3_host": pop3_stub.host,
            "pop3_port": pop3_stub.port,
            "smtp_host": smtp_stub.host,
            "smtp_port": smtp_stub.port,
        },
        "mailboxes": [
            {"login": "errors", "password": "", "role": "errors"},
            {"login": "lazurit", "password": "wrong-password", "role": "warnings"},
        ],
    }
    cfg = build_config(data)
    journal = MemoryLogWriter()
    controller = AppController(
        cfg, store, config_path=tmp_path / "config.json", dblog=journal
    )
    try:
        controller.refresh_now()
        errors = [e for e in journal.find("выборка") if e.level == "error"]
        assert len(errors) == 1
        assert errors[0].mailbox == "lazurit"
        assert "wrong-password" not in errors[0].detail
        assert errors[0].detail  # a readable error text is present
    finally:
        controller.close()


def test_controller_writes_cleanup_events(pop3_stub, smtp_stub, store, tmp_path):
    cfg = stubbed_config(pop3_stub, smtp_stub)
    journal = MemoryLogWriter()
    controller = AppController(
        cfg, store, config_path=tmp_path / "config.json", dblog=journal
    )
    try:
        reports = controller.run_cleanup(["errors"], 30, keep_unread=False, dry_run=True)
        assert not reports[0].failed
        events = journal.find("очистка")
        assert len(events) == 1
        assert events[0].level == "info"
        assert events[0].mailbox == "errors"
        assert events[0].detail.startswith("предпросмотр: удалено")
    finally:
        controller.close()


def test_controller_writes_auto_reply_events_with_template_and_recipient(
    pop3_stub, store, tmp_path
):
    # the auto reply is sent by the "lazurit" mailbox: the SMTP stub
    # must accept its credentials (open or matching AUTH)
    smtp = SmtpStub(require_auth=False, user="lazurit", password="secret")
    smtp.start()
    try:
        cfg = stubbed_config(
            pop3_stub,
            smtp,
            llm={"enabled": False, "auto_reply": True, "min_reply_interval_seconds": 0},
            templates=[
                {
                    "name": "Подтверждение Лазурит",
                    "roles": ["warnings"],
                    "subject_contains": "",
                    "body": "Получено: {subject}",
                    "use_llm": False,
                }
            ],
        )
        journal = MemoryLogWriter()
        controller = AppController(
            cfg, store, config_path=tmp_path / "config.json", dblog=journal
        )
        try:
            controller.refresh_now()  # fetch + auto reply pass
            replies = journal.find("автоответ")
            assert len(replies) == 1
            assert replies[0].level == "info"
            assert replies[0].mailbox == "lazurit"
            assert "'Подтверждение Лазурит'" in replies[0].detail
            assert "кому: lazurit@client" in replies[0].detail
            # the auto reply really went out over SMTP
            assert any("Re: Предупреждение Лазурит" in str(m.message["Subject"])
                       for m in smtp.messages)
        finally:
            controller.close()
    finally:
        smtp.stop()


def test_controller_writes_send_and_user_action_events(
    pop3_stub, smtp_stub, store, tmp_path
):
    cfg = stubbed_config(pop3_stub, smtp_stub)
    journal = MemoryLogWriter()
    controller = AppController(
        cfg, store, config_path=tmp_path / "config.json", dblog=journal
    )
    try:
        controller.send_reply("errors", "monitor@server", "Re: отчёт", "Принято.")
        sends = journal.find("отправка письма")
        assert len(sends) == 1
        assert sends[0].level == "info"
        assert "кому: monitor@server" in sends[0].detail
        assert "Re: отчёт" in sends[0].detail

        controller.mark_read_message("errors", "uid-1", True)
        read = journal.find("прочитано")
        assert len(read) == 1 and read[0].mailbox == "errors" and read[0].detail == "uid-1"

        controller.delete_message_on_server("errors", "uid-1")
        deletions = journal.find("удаление")
        assert len(deletions) == 1
        assert "uid-1" in deletions[0].detail

        controller.apply_settings(cfg)
        assert len(journal.find("настройки")) == 1
    finally:
        controller.close()
    assert journal.find("выход")  # the exit event is written on close


def test_controller_dblog_query_and_status_texts(pop3_stub, smtp_stub, store, tmp_path):
    cfg = stubbed_config(
        pop3_stub, smtp_stub,
        mysql_log={"enabled": True, "host": "MES1", "password": "db-pass"},
    )
    journal = MemoryLogWriter()
    controller = AppController(
        cfg, store, config_path=tmp_path / "config.json", dblog=journal
    )
    try:
        controller.log_event("warning", "событие", "errors", "детали")
        controller.log_event("info", "событие", "lazurit", "другие детали")
        recent = controller.dblog_recent(10)
        assert [r.mailbox for r in recent] == ["lazurit", "errors"]  # newest first
        only = controller.dblog_recent(10, level="warning")
        assert [r.mailbox for r in only] == ["errors"]

        status = controller.dblog_status_text()
        assert "журнал MySQL: MES1:3306/coordinator" in status
        assert "db-pass" not in status

        # healthcheck of the injected stub
        assert "заглушка" in controller.dblog_healthcheck()
    finally:
        controller.close()


def test_controller_with_disabled_journal_uses_null_writer(store, tmp_path):
    controller = AppController(Config(), store, config_path=tmp_path / "config.json")
    try:
        assert controller.dblog_recent(10) == []
        assert "журнал MySQL: выкл" in controller.dblog_status_text()
        assert "отключён" in controller.dblog_healthcheck()
    finally:
        controller.close()


def test_controller_dblog_healthcheck_from_dict(store, tmp_path):
    controller = AppController(Config(), store, config_path=tmp_path / "config.json")
    try:
        # invalid values produce a readable settings error
        bad = controller.dblog_healthcheck_from_dict({"table": "bad table name!"})
        assert bad.startswith("ошибка настроек")

        # valid values but an unreachable server: readable DbLogError text
        data = {
            "enabled": True, "host": "127.0.0.1", "port": 1,
            "database": "coordinator", "user": "xampp", "password": "pw",
            "table": "p_mail_client_log", "connect_timeout_seconds": 1,
        }
        result = controller.dblog_healthcheck_from_dict(data)
        assert result.startswith("ошибка: ")
        assert "pw" not in result
    finally:
        controller.close()


def test_controller_survives_unreachable_mysql(pop3_stub, smtp_stub, store, tmp_path):
    """enabled=true but no MySQL: the app keeps working, notice drains."""
    cfg = build_config(
        {
            "server": {
                "pop3_host": pop3_stub.host,
                "pop3_port": pop3_stub.port,
                "smtp_host": smtp_stub.host,
                "smtp_port": smtp_stub.port,
            },
            "mailboxes": [{"login": "errors", "password": "", "role": "errors"}],
            "mysql_log": {
                "enabled": True,
                "host": "127.0.0.1",
                "port": 1,
                "connect_timeout_seconds": 1,
                "password": "db-pw",
            },
        }
    )
    controller = AppController(cfg, store, config_path=tmp_path / "config.json")
    try:
        # the fetch works even though the journal cannot connect
        notice = controller.refresh_now()
        assert notice == "новых: 2"
        deadline = time.monotonic() + 5.0
        notices: list[str] = []
        while time.monotonic() < deadline:
            notices = controller.drain_dblog_notices()
            if notices:
                break
            time.sleep(0.05)
        assert notices, "the writer failure must surface through the notices"
        assert "db-pw" not in notices[-1]
        status = controller.dblog_status_text()
        assert "журнал MySQL: 127.0.0.1:1/coordinator" in status
    finally:
        controller.close()


# -- journal window (model + headless dpg) ----------------------------------------


@pytest.fixture()
def dpg_context():
    dpg.create_context()
    try:
        yield
    finally:
        dpg.destroy_context()


def journal_controller(store, tmp_path) -> tuple[AppController, MemoryLogWriter]:
    cfg = build_config(
        {
            "mailboxes": [
                {"login": "errors", "role": "errors", "in_feeds": True},
                {"login": "lazurit", "role": "warnings", "in_feeds": True},
            ],
            "mysql_log": {"enabled": True},
        }
    )
    journal = MemoryLogWriter()
    controller = AppController(
        cfg, store, config_path=tmp_path / "config.json", dblog=journal
    )
    return controller, journal


def test_log_model_filters_and_rows(store, tmp_path):
    controller, journal = journal_controller(store, tmp_path)
    try:
        journal.log("info", "выборка", "errors", "новых: 3")
        journal.log("error", "выборка", "lazurit", "timeout")
        journal.log("warning", "очистка", "errors", "удалено 1")

        model = LogModel(
            controller.config.mailboxes,
            LogActions(provider=controller.dblog_recent, status=controller.dblog_status_text),
        )
        assert model.level_options[0] == "все"
        assert "errors" in model.mailbox_options and "lazurit" in model.mailbox_options

        records = model.refresh()
        assert [r.event for r in records] == ["очистка", "выборка", "выборка"]
        rows = model.rows()
        assert rows[0][1] == "warning" and rows[0][3] == "errors"
        assert "журнал MySQL: MES1:3306/coordinator" in model.heading_text()
        assert "записей: 3" in model.heading_text()

        model.select("error", "все")
        assert model.refresh()[0].mailbox == "lazurit"
        model.select("все", "errors")
        assert {r.mailbox for r in model.refresh()} == {"errors"}
    finally:
        controller.close()


def test_log_model_shows_readable_error_when_db_down(store, tmp_path):
    controller, journal = journal_controller(store, tmp_path)
    controller.close()

    class FailingProvider:
        def __call__(self, *args, **kwargs):
            raise DbLogError("нет соединения с MES1:3306/coordinator")

    model = LogModel(
        controller.config.mailboxes,
        LogActions(provider=FailingProvider(), status=controller.dblog_status_text),
    )
    assert model.refresh() == []
    assert "ошибка чтения журнала" in model.heading_text()


def test_log_window_builds_with_filters(store, tmp_path, dpg_context):
    controller, journal = journal_controller(store, tmp_path)
    try:
        journal.log("info", "выборка", "errors", "новых: 3")
        journal.log("error", "выборка", "lazurit", "timeout")

        model = LogModel(
            controller.config.mailboxes,
            LogActions(provider=controller.dblog_recent, status=controller.dblog_status_text),
        )
        window = LogWindow(model, rect=(40, 40, 760, 520))
        window.show()

        assert dpg.does_item_exist("log_dialog_window")
        assert dpg.does_item_exist("log_dialog_window_table")
        assert len(dpg.get_item_children("log_dialog_window_table", 1)) == 2

        # filter by level via the combo: the table is rebuilt with one row
        dpg.set_value("log_dialog_window_level", "error")
        window._on_filters_changed()
        assert len(dpg.get_item_children("log_dialog_window_table", 1)) == 1
        assert model.level == "error"

        dpg.set_value("log_dialog_window_mailbox", "errors")
        window._on_filters_changed()
        assert model.mailbox == "errors"
        assert model.refresh() == []
    finally:
        controller.close()


def test_app_menu_opens_journal_window_and_status_shows_dblog(
    store, tmp_path, dpg_context
):
    controller, journal = journal_controller(store, tmp_path)
    try:
        journal.log("info", "выборка", "errors", "новых: 3")
        app = MailClientApp(controller)
        app.build_ui(width=1280, height=800)

        # status bar carries the journal state (step 15)
        status = dpg.get_value(MailClientApp.STATUS_TEXT_TAG)
        assert "журнал MySQL: MES1:3306/coordinator" in status

        app._on_open_log()
        assert dpg.does_item_exist("log_dialog_window")
        assert len(dpg.get_item_children("log_dialog_window_table", 1)) == 1

        # a writer failure notice surfaces in the status bar
        controller._queue_dblog_notice("журнал MySQL: запись не удалась - тест")
        app.poll_background_events()
        assert "запись не удалась" in dpg.get_value(MailClientApp.STATUS_TEXT_TAG)
        assert controller.drain_dblog_notices() == []
    finally:
        controller.close()


def test_settings_window_mysql_test_button(store, tmp_path, dpg_context):
    from p_mail_client.ui.settings_window import SettingsWindow

    controller, journal = journal_controller(store, tmp_path)
    try:
        win = SettingsWindow(
            controller.config,
            on_save=lambda cfg: None,
            on_test_mysql=controller.dblog_healthcheck_from_dict,
        )
        win.show()
        # point the form at a closed local port and run the test
        dpg.set_value(win._mysql_fields["host"], "127.0.0.1")
        dpg.set_value(win._mysql_fields["port"], 1)
        win._on_test_mysql_clicked()
        result = dpg.get_value(win._mysql_test_tag)
        assert result.startswith("ошибка: ")
    finally:
        controller.close()


# -- real MySQL (marker mysql; skipped without a reachable database) ---------------


@pytest.mark.mysql
def test_real_mysql_create_insert_read() -> None:
    """CREATE TABLE + insert + read on the real enterprise database."""
    settings = MySQLLogSettings(
        enabled=True,
        host=os.environ.get("P_MAIL_MYSQL_HOST", "MES1"),
        port=int(os.environ.get("P_MAIL_MYSQL_PORT", "3306")),
        database=os.environ.get("P_MAIL_MYSQL_DATABASE", "coordinator"),
        user=os.environ.get("P_MAIL_MYSQL_USER", "xampp"),
        password=os.environ.get("P_MAIL_MYSQL_PASSWORD", ""),
        table=os.environ.get("P_MAIL_MYSQL_TABLE", "p_mail_client_log_test"),
        connect_timeout_seconds=3,
    )
    try:
        healthcheck_settings(settings)
    except DbLogError as exc:
        pytest.skip(f"enterprise MySQL is not reachable: {exc}")

    writer = DbLogWriter(settings)
    try:
        marker = f"pytest-{time.time()}"
        writer.log("info", "запуск", detail=marker)
        assert writer.wait_idle(timeout=10.0)
        recent = writer.recent(50, level="info")
        assert any(r.detail == marker for r in recent)
    finally:
        writer.close()
