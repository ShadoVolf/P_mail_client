"""Regression tests of the v1.7.1 revision (полная проверка проекта).

Each test pins one fix found during the full project review:

- auto replies must be gated by ``llm.auto_reply`` (the builtin «Дозор»
  notifier collects the fresh letters regardless, so the flag -- not
  the collection -- decides whether replies are sent);
- changed ``mysql_log`` settings rebuild the journal writer without a
  restart (the status bar and the records stay in sync);
- the ``cleanup.auto`` toggle applies without a restart once the app
  started the background jobs;
- a manual send writes no recipient address into the ``uid`` column
  of reply_log (the "one reply per uid" set stays clean);
- the CSV export accepts the dict a DearPyGui file dialog returns;
- the top subjects respect the selected statistics window;
- extension feed names are matched like mailbox logins (lower + strip);
- a PyInstaller build finds the bundled example config (sys._MEIPASS).

All tests are self-contained: they build their own POP3/SMTP stubs and
stores, so the file does not depend on the fixtures of the other test
modules.
"""

from __future__ import annotations

import time
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from email import policy
from email.message import EmailMessage
from pathlib import Path

import pytest

from p_mail_client.config import build_config
from p_mail_client.dblog import LogRecord, check_level
from p_mail_client.main import AppController, resolve_initial_config
from p_mail_client.stats import StatsError, StatsService
from p_mail_client.storage import MessageStore
from tests.pop3_stub import Pop3Stub
from tests.smtp_stub import SmtpStub


def build_raw(
    from_: str,
    to: str,
    subject: str,
    body: str,
    date: str = "Sat, 05 Dec 2026 10:00:00 +0000",
) -> bytes:
    """One raw UTF-8 message for the POP3 stub."""
    message = EmailMessage()
    message["From"] = from_
    message["To"] = to
    message["Subject"] = subject
    message["Date"] = date
    message.set_content(body, charset="utf-8")
    return message.as_bytes(policy=policy.SMTP)


def base_config(pop3_port: int, smtp_port: int, **extra) -> dict:
    """Config dict over the standard two mailboxes; ``extra`` updates it."""
    data = {
        "server": {
            "pop3_host": "127.0.0.1",
            "pop3_port": pop3_port,
            "smtp_host": "127.0.0.1",
            "smtp_port": smtp_port,
        },
        "mailboxes": [
            {"login": "errors", "password": "", "role": "errors", "in_feeds": True},
            {"login": "lazurit", "password": "", "role": "warnings", "in_feeds": True},
        ],
    }
    data.update(extra)
    return data


def stub_config(pop3: Pop3Stub, smtp: SmtpStub, **extra) -> dict:
    """Config pointing at the live stubs (both must be started)."""
    return base_config(pop3.port, smtp.port, **extra)


def offline_config(**extra) -> dict:
    """Config with dummy addresses for tests that never connect."""
    return base_config(8110, 8025, **extra)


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

    def close(self) -> None:
        self.closed = True

    def find(self, event: str) -> list[LogRecord]:
        return [r for r in self.records if r.event == event]


@pytest.fixture()
def store(tmp_path: Path) -> MessageStore:
    s = MessageStore(tmp_path / "data" / "cache.db")
    yield s
    s.close()


# -- fix 1: auto replies are gated by llm.auto_reply -----------------------------


def test_auto_replies_disabled_send_nothing(store: MessageStore, tmp_path: Path) -> None:
    """llm.auto_reply=false -> no replies even with templates and a notifier."""
    pop3 = Pop3Stub()
    pop3.add_mailbox("errors", "")
    pop3.add_message(
        "errors", "uid-1",
        build_raw("monitor@server", "errors@server", "Ошибка насоса P-101", "Авария."),
    )
    pop3.add_mailbox("lazurit", "")
    pop3.add_message(
        "lazurit", "uid-10",
        build_raw(
            "lazurit@client", "lazurit@server",
            "Предупреждение Лазурит", "Температура узла 2 близка к пределу.",
        ),
    )
    pop3.start()
    smtp = SmtpStub(require_auth=False, user="lazurit", password="")
    smtp.start()
    try:
        config = build_config(
            stub_config(
                pop3,
                smtp,
                llm={"enabled": False, "auto_reply": False,
                     "min_reply_interval_seconds": 0},
                templates=[
                    {
                        "name": "Предупреждения Лазурит: подтверждение",
                        "roles": ["warnings"],
                        "subject_contains": "",
                        "body": "Здравствуйте, {from_}. Сообщение \"{subject}\" получено.",
                        "use_llm": False,
                    }
                ],
            )
        )
        controller = AppController(
            config, store, config_path=tmp_path / "config.json"
        )
        try:
            # the builtin «Дозор» notifier keeps the fresh letters collected
            assert controller._extensions.has_notifiers()
            assert controller.refresh_now() == "новых: 2"

            # ...but no reply was sent: llm.auto_reply is off
            assert smtp.messages == []
            assert store.get_reply_log("lazurit") == []
            assert store.replied_uids("lazurit") == set()
            texts = [r.status_text() for r in controller.drain_ui_reports()]
            assert not any("автоответы" in text for text in texts)
        finally:
            controller.close()
    finally:
        smtp.stop()
        pop3.stop()


# -- fix 2: mysql_log settings apply without a restart --------------------------


def test_apply_settings_rebuilds_dblog_writer(
    store: MessageStore, tmp_path: Path
) -> None:
    """Changed mysql_log settings switch the writer without a restart."""
    cfg = build_config(offline_config())
    journal = MemoryLogWriter()
    controller = AppController(
        cfg, store, config_path=tmp_path / "config.json", dblog=journal
    )
    try:
        # unchanged settings keep the injected writer
        controller.apply_settings(cfg)
        assert len(journal.find("настройки")) == 1
        assert controller.dblog_status_text() == "журнал MySQL: выкл"

        # a changed journal section rebuilds the writer (enabled stays
        # off, so the rebuild is a NullLogWriter -- no thread, no DB)
        edited = replace(
            cfg, mysql_log=replace(cfg.mysql_log, host="other-host")
        )
        controller.apply_settings(edited)
        # the settings event went to the new writer only
        assert len(journal.find("настройки")) == 1
        # the old writer was closed and logging still works
        assert journal.closed
        controller.log_event("info", "событие", "errors", "после смены настроек")
    finally:
        controller.close()


# -- fix 3: the cleanup.auto toggle applies without a restart --------------------


def test_apply_settings_toggles_auto_cleanup(
    store: MessageStore, tmp_path: Path
) -> None:
    """cleanup.auto starts/stops the scheduler on the fly (app startup done)."""
    pop3 = Pop3Stub()
    pop3.add_mailbox("errors", "")
    pop3.start()
    try:
        # a live POP3 stub (the started scheduler cleans at once),
        # a dummy SMTP address (the cleanup never sends mail)
        cleanup_on = {
            "cleanup": {"auto": True, "older_than_days": 30,
                         "keep_unread": False, "interval_hours": 24},
        }
        cleanup_off = {
            "cleanup": {"auto": False, "older_than_days": 30,
                         "keep_unread": False, "interval_hours": 24},
        }
        config = build_config(base_config(pop3.port, 8025, **cleanup_off))
        controller = AppController(
            config, store, config_path=tmp_path / "config.json"
        )
        try:
            # the app startup call with auto=False: wanted, but no scheduler
            controller.start_auto_cleanup()
            assert controller._auto_cleanup is None

            # enabling in the settings window starts the scheduler on the fly
            controller.apply_settings(
                build_config(base_config(pop3.port, 8025, **cleanup_on))
            )
            assert controller._auto_cleanup is not None
            assert controller._auto_cleanup.is_running

            # disabling stops it
            controller.apply_settings(
                build_config(base_config(pop3.port, 8025, **cleanup_off))
            )
            assert controller._auto_cleanup is None
        finally:
            controller.close()
    finally:
        pop3.stop()


def test_apply_settings_leaves_cleanup_alone_without_startup(
    store: MessageStore, tmp_path: Path
) -> None:
    """Without the app startup call apply_settings spawns no scheduler."""
    config = build_config(offline_config(
        cleanup={"auto": True, "older_than_days": 30,
                  "keep_unread": False, "interval_hours": 24},
    ))
    controller = AppController(config, store, config_path=tmp_path / "config.json")
    try:
        controller.apply_settings(config)
        assert controller._auto_cleanup is None  # never started -> untouched
    finally:
        controller.close()


# -- fix 4: a manual send never leaks a recipient into replied_uids --------------


def test_manual_send_reply_log_semantics(
    store: MessageStore, tmp_path: Path
) -> None:
    """send_reply writes no uid and marks the row as a manual send."""
    pop3 = Pop3Stub()
    pop3.add_mailbox("errors", "")
    pop3.start()
    smtp = SmtpStub(require_auth=False, user="errors", password="")
    smtp.start()
    try:
        config = build_config(stub_config(pop3, smtp))
        controller = AppController(
            config, store, config_path=tmp_path / "config.json"
        )
        try:
            result = controller.send_reply(
                "errors", "monitor@server", "Re: Ошибка насоса P-101", "Принято."
            )
            assert result.accepted
            assert len(smtp.messages) == 1

            log = store.get_reply_log("errors")
            assert len(log) == 1
            assert log[0]["ok"] == 1
            assert log[0]["uid"] == ""
            assert log[0]["template"] == "(ручная отправка)"
            assert "Re: Ошибка насоса P-101" in log[0]["detail"]
            assert "monitor@server" in log[0]["detail"]
            # manual recipients never enter the "one reply per uid" set
            assert store.replied_uids("errors") == set()
        finally:
            controller.close()
    finally:
        smtp.stop()
        pop3.stop()


# -- fix 5: the CSV export accepts the file_dialog dict --------------------------


def _seed_subjects(store: MessageStore) -> None:
    """Two letters of one subject: one early today, one 10 days old."""
    today = datetime.now(timezone.utc).date()
    fresh = datetime(
        today.year, today.month, today.day, 0, 5, tzinfo=timezone.utc
    ).timestamp()
    old = (datetime.now(timezone.utc) - timedelta(days=10)).timestamp()

    def row(uid: str, date_ts: float) -> dict:
        return {
            "uid": uid,
            "subject": "Ошибка насоса P-101",
            "from_": "monitor@server",
            "to_": "errors@server",
            "date_ts": date_ts,
            "size": 100,
            "body": "тело письма",
            "category": "error",
            "severity": "",
            "is_read": False,
        }

    store.upsert_messages("errors", [row("e-fresh", fresh), row("e-old", old)])


def test_top_subjects_respect_the_window(store: MessageStore) -> None:
    """The period selector applies to the subjects like to the senders."""
    _seed_subjects(store)
    service = StatsService(store)
    mailboxes = [("errors", "Общий лог ошибок")]
    full = service.summary(mailboxes, mailbox="errors", days=14)
    fresh = service.summary(mailboxes, mailbox="errors", days=1)
    full_map = {item.name: item.count for item in full.top_subjects}
    fresh_map = {item.name: item.count for item in fresh.top_subjects}
    assert full_map["Ошибка насоса P-101"] == 2
    # the old letter is outside the 1-day window: only today's one counts
    assert fresh_map["Ошибка насоса P-101"] == 1


def test_export_csv_accepts_file_dialog_dict(
    store: MessageStore, tmp_path: Path
) -> None:
    """The dpg file_dialog returns a dict (file_path), not a path."""
    _seed_subjects(store)
    service = StatsService(store)
    summary = service.summary([("errors", "Ошибки")], days=14)
    target = tmp_path / "stats"
    written = service.export_csv({"file_path": str(target)}, summary)
    assert written == target.with_suffix(".csv")
    assert written.is_file()
    # an empty selection is a readable error, not a garbage filename
    with pytest.raises(StatsError, match="путь экспорта не выбран"):
        service.export_csv({"file_path": ""}, summary)


# -- fix 6: extension feed names match mailbox logins (lower + strip) ------------


def test_extension_feed_name_is_normalized(store: MessageStore, tmp_path: Path) -> None:
    """A feed registered as "  Тест-Лента  " fills the "тест-лента" slot."""
    directory = tmp_path / "extensions"
    directory.mkdir()
    (directory / "caser.py").write_text(
        '''
def register(registry):
    registry.register_feed("  Тест-Лента  ", rows)

def rows():
    return [
        {"uid": "n1", "subject": "Строка регистра", "from_": "ext@client",
         "date_ts": 1765000000.0, "size": 10, "is_read": False,
         "category": "", "severity": ""},
    ]
''',
        encoding="utf-8",
    )
    config = build_config(offline_config(
        extensions={"directory": str(directory), "enabled": {}}
    ))
    controller = AppController(config, store, config_path=tmp_path / "config.json")
    try:
        extra = controller.extension_feed_mailboxes()
        assert [mb.login for mb in extra] == ["тест-лента"]
        proxy = controller.extension_feed_store()
        assert [r["uid"] for r in proxy.get_messages("тест-лента")] == ["n1"]
    finally:
        controller.close()


# -- fix 7: a frozen build finds the bundled example config ---------------------


def test_resolve_initial_config_finds_bundled_example(
    tmp_path: Path, monkeypatch
) -> None:
    """A PyInstaller build keeps the example config inside sys._MEIPASS."""
    meipass = tmp_path / "_internal"
    meipass.mkdir()
    bundled = meipass / "config.example.json"
    bundled.write_text(
        '{"server": {"pop3_host": "bundled"}, "mailboxes": ['
        '{"login": "only", "password": "", "role": "errors", "in_feeds": true}'
        "]}\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(
        "p_mail_client.main.sys",
        type("FakeSys", (), {"_MEIPASS": str(meipass)}),
        raising=False,
    )
    absent_example = tmp_path / "no-example-here.json"

    # no config.json around: the bundled example is picked
    cfg, target = resolve_initial_config(tmp_path / "config.json", absent_example)
    assert target == tmp_path / "config.json"
    assert [mb.login for mb in cfg.mailboxes] == ["only"]
    assert cfg.server.pop3_host == "bundled"

    # a real config.json in the working directory wins over the bundle
    own = tmp_path / "config.json"
    own.write_text('{"server": {"pop3_host": "own"}}\n', encoding="utf-8")
    cfg, target = resolve_initial_config(own, absent_example)
    assert target == own
    assert cfg.server.pop3_host == "own"
