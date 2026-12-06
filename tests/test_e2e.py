"""End-to-end tests against the real P_Mail_Server_console (plan.md, step 14).

The scenario runs the genuine server as a subprocess: three open
mailboxes (errors / lazurit / stats) on free localhost ports, ten
letters sent over SMTP (errors, warnings, reports and junk; part of
them with a shifted date), then the client walks the full cycle --
fetch into the cache and the feeds, statistics, LLM classification
against the HTTP stub, an auto reply by template to the warning letter
and the cleanup by age. The mailbox contents are verified through
POP3 afterwards.

The tests carry the ``e2e`` marker and run only when a checkout of
P_Mail_Server_console is around: the ``P_MAIL_SERVER_REPO``
environment variable or a sibling ``P_Mail_Server_console`` directory
next to the client repository. Otherwise every test is skipped (the
unit suites always stay green on the stubs alone).
"""

from __future__ import annotations

import json
import os
import socket
import subprocess
import sys
import time
from datetime import datetime, timedelta, timezone
from email import policy
from email.message import EmailMessage
from pathlib import Path
from types import SimpleNamespace

import pytest

pytestmark = [
    pytest.mark.e2e,
    pytest.mark.skipif(
        not (
            os.environ.get("P_MAIL_SERVER_REPO", "").strip()
            or (Path(__file__).resolve().parents[2] / "P_Mail_Server_console" / "mail_server").is_dir()
        ),
        reason="P_Mail_Server_console checkout not found; set P_MAIL_SERVER_REPO",
    ),
]


def _server_repo() -> Path:
    """Repository of the real server (env variable or sibling checkout)."""
    env_repo = os.environ.get("P_MAIL_SERVER_REPO", "").strip()
    if env_repo:
        return Path(env_repo)
    return Path(__file__).resolve().parents[2] / "P_Mail_Server_console"


def _free_port() -> int:
    """A free localhost port chosen by the OS."""
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


@pytest.fixture(scope="module")
def server():
    """Run the genuine mail server with three open mailboxes."""
    repo = _server_repo()
    smtp_port = _free_port()
    pop3_port = _free_port()
    config = {
        "settings": {
            "smtp_host": "127.0.0.1",
            "smtp_port": smtp_port,
            "pop3_host": "127.0.0.1",
            "pop3_port": pop3_port,
            "smtp_auth_required": False,
            "pop3_auth_required": False,
            "storage_root": "e2e_storage",
        },
        "mailboxes": [
            {"login": "errors", "password": "", "domain": "local"},
            {"login": "lazurit", "password": "", "domain": "local"},
            {"login": "stats", "password": "", "domain": "local"},
        ],
        "webui": {"enabled": False, "host": "127.0.0.1", "port": 8089, "admin_password": ""},
        "database": {"enabled": False},
        "llm": {"enabled": False},
        "archive": {"root": "e2e_archives", "auto_daily_time": "03:00", "retention_days": 90},
    }
    config_path = repo / "e2e_server_config.json"
    config_path.write_text(
        json.dumps(config, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    # a leftover storage of an earlier run must not leak into this one
    storage = repo / "e2e_storage"
    if storage.is_dir():
        for item in storage.glob("**/*"):
            if item.is_file():
                item.unlink()
    process = subprocess.Popen(
        [sys.executable, "-m", "mail_server", "serve", "--config", str(config_path)],
        cwd=str(repo),
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
    )
    try:
        deadline = time.monotonic() + 15.0
        while time.monotonic() < deadline:
            if process.poll() is not None:
                output = process.stdout.read() if process.stdout else ""
                raise RuntimeError(f"server died at startup: {output[-500:]}")
            try:
                with socket.create_connection(("127.0.0.1", pop3_port), timeout=0.5):
                    break
            except OSError:
                time.sleep(0.2)
        else:
            raise RuntimeError("server did not open the POP3 port in 15 s")
        yield SimpleNamespace(
            host="127.0.0.1", smtp_port=smtp_port, pop3_port=pop3_port, repo=repo
        )
    finally:
        process.terminate()
        try:
            process.communicate(timeout=10)
        except subprocess.TimeoutExpired:
            process.kill()
            process.communicate()
        storage = repo / "e2e_storage"
        if storage.is_dir():
            for item in storage.glob("**/*"):
                if item.is_file():
                    item.unlink()
        config_path.unlink(missing_ok=True)


@pytest.fixture()
def llm_stub():
    from tests.llm_stub import LlmStub

    stub = LlmStub()
    stub.start()
    try:
        yield stub
    finally:
        stub.stop()


def _raw_letter(
    from_: str, to: str, subject: str, body: str, date: datetime | None = None
) -> bytes:
    """One raw UTF-8 letter; ``date`` overrides the Date header."""
    message = EmailMessage()
    message["From"] = from_
    message["To"] = to
    message["Subject"] = subject
    if date is not None:
        message["Date"] = date.strftime("%a, %d %b %Y %H:%M:%S +0000")
    message.set_content(body, charset="utf-8")
    return message.as_bytes(policy=policy.SMTP)


def _send_raw(server, raw: bytes, sender: str, recipient: str) -> None:
    """Submit one raw letter over SMTP of the real server."""
    import smtplib

    with smtplib.SMTP(server.host, server.smtp_port, timeout=10) as smtp:
        smtp.sendmail(sender, [recipient], raw)


def _client_send(server, from_: str, to: str, subject: str, body: str) -> None:
    """Send one letter with the SMTP client of the application."""
    from p_mail_client.net.smtp_client import send_message

    result = send_message(
        server.host,
        server.smtp_port,
        sender=from_,
        recipient=to,
        subject=subject,
        body=body,
    )
    assert result.accepted, result.detail


def _mailbox_uids(server, login: str) -> list[str]:
    """Uids of one server mailbox through the POP3 client."""
    from p_mail_client.net.pop3_client import Pop3Client

    client = Pop3Client(server.host, server.pop3_port, timeout=10)
    try:
        client.login(login, "")
        return [info.uid for info in client.list_messages()]
    finally:
        try:
            client.close()
        except Exception:
            pass


def _mailbox_letters(server, login: str) -> list:
    """All letters of one server mailbox as parsed ClientMessage objects."""
    from p_mail_client.net.pop3_client import Pop3Client

    client = Pop3Client(server.host, server.pop3_port, timeout=10)
    letters = []
    try:
        client.login(login, "")
        for info in client.list_messages():
            message = client.fetch_message(info.number)
            letters.append(message)
    finally:
        try:
            client.close()
        except Exception:
            pass
    return letters


OLD_DATE = datetime(2026, 12, 3, 12, 0, 0, tzinfo=timezone.utc)


def test_full_cycle_on_real_server(server, llm_stub, tmp_path):
    """The whole client cycle against the genuine server (step 14).

    Ten letters -> fetch into cache and feeds -> statistics -> LLM
    classification with the stub -> auto reply to the warning letter
    -> cleanup "older than 1 day" (only fresh and replied letters
    stay) -> cleanup "older than 0 days" (empty mailboxes).
    """
    from p_mail_client.config import build_config
    from p_mail_client.main import AppController
    from p_mail_client.storage import MessageStore
    from p_mail_client.ui.feeds import FeedBoard

    # -- ten letters: errors, warnings, reports, junk; part with a
    #    shifted date (two days old)
    _client_send(
        server, "monitor@local", "errors@local",
        "Ошибка насоса P-101", "Насос P-101: аварийная остановка.",
    )
    _client_send(
        server, "monitor@local", "errors@local",
        "Ошибка датчика T-2", "Датчик температуры T-2 не отвечает.",
    )
    _send_raw(
        server,
        _raw_letter(
            "monitor@local", "errors@local",
            "Ошибка пресса (старая)", "Пресс F-3: перегрев.",
            date=OLD_DATE,
        ),
        "monitor@local",
        "errors@local",
    )
    _client_send(
        server, "promo@vendor", "errors@local",
        "Скидки только сегодня", "Купите сейчас со скидкой 90%.",
    )
    _client_send(
        server, "promo@vendor", "errors@local",
        "Вы выиграли приз", "Перейдите по ссылке за призом.",
    )
    _send_raw(
        server,
        _raw_letter(
            "promo@vendor", "errors@local",
            "Розыгрыш (старый)", "Участвуйте в розыгрыше.",
            date=OLD_DATE,
        ),
        "promo@vendor",
        "errors@local",
    )
    _client_send(
        server, "stats@local", "lazurit@local",
        "Предупреждение Лазурит: узел 2", "Температура узла 2 близка к пределу.",
    )
    _send_raw(
        server,
        _raw_letter(
            "stats@local", "lazurit@local",
            "Предупреждение Лазурит: узел 5 (старое)", "Давление узла 5 у границы.",
            date=OLD_DATE,
        ),
        "stats@local",
        "lazurit@local",
    )
    _client_send(
        server, "stats@local", "stats@local",
        "Отчёт за сутки", "Писем: 12, ошибок: 3.",
    )
    _send_raw(
        server,
        _raw_letter(
            "stats@local", "stats@local",
            "Отчёт за неделю (старый)", "Писем: 70, ошибок: 9.",
            date=OLD_DATE,
        ),
        "stats@local",
        "stats@local",
    )
    assert len(_mailbox_uids(server, "errors")) == 6
    assert len(_mailbox_uids(server, "lazurit")) == 2
    assert len(_mailbox_uids(server, "stats")) == 2

    # -- the client: fetch by interval machinery, LLM analysis and
    #    auto replies against the stub endpoint
    config = build_config(
        {
            "server": {
                "pop3_host": server.host,
                "pop3_port": server.pop3_port,
                "smtp_host": server.host,
                "smtp_port": server.smtp_port,
                "timeout_seconds": 10,
            },
            "mailboxes": [
                {"login": "errors", "role": "errors", "in_feeds": True},
                {"login": "lazurit", "role": "warnings", "in_feeds": True},
                {"login": "stats", "role": "stats", "in_feeds": True},
            ],
            "llm": {
                "enabled": True,
                "base_url": llm_stub.base_url,
                "model": "stub-model",
                "auto_reply": True,
                "min_reply_interval_seconds": 0,
            },
            "templates": [
                {
                    "name": "Предупреждения Лазурит: подтверждение",
                    "roles": ["warnings"],
                    "subject_contains": "",
                    "body": (
                        "Здравствуйте, {from_}. Сообщение \"{subject}\" "
                        "получено и зарегистрировано."
                    ),
                    "use_llm": False,
                }
            ],
        }
    )
    store = MessageStore(tmp_path / "client" / "cache.db")
    controller = AppController(config, store, config_path=tmp_path / "config.json")
    try:
        # -- fetch: all ten letters land in the cache
        notice = controller.refresh_now()
        assert notice == "новых: 10", notice
        assert len(store.get_messages("errors")) == 6
        assert len(store.get_messages("lazurit")) == 2
        assert len(store.get_messages("stats")) == 2

        # -- the feeds are filled: every mailbox has its rows
        board = FeedBoard(config.mailboxes, store, slots=4)
        board.refresh_all()
        rows_by_mailbox = board.unread_by_mailbox()
        assert rows_by_mailbox == {"errors": 6, "lazurit": 2, "stats": 2}

        # -- statistics is not empty
        summary = controller.stats_summary(None, 7)
        assert summary.total_count == 10

        # -- classification with the LLM stub: every letter of the
        #    errors mailbox gets the stub category
        report = controller.analyze_mailbox("errors")
        assert report.analyzed == 6, report.status_text()
        assert all(
            row["category"] == "error" for row in store.get_messages("errors")
        )

        # -- auto replies went out during the fetch: both warning
        #    letters of the lazurit mailbox are answered by template
        time.sleep(0.3)
        stats_letters = _mailbox_letters(server, "stats")
        replies = [
            letter
            for letter in stats_letters
            if letter.subject.startswith("Re: Предупреждение Лазурит")
        ]
        assert len(replies) == 2
        for letter in replies:
            assert letter.from_ == "lazurit"
            assert "получено и зарегистрировано" in letter.body
        reply_log = store.get_reply_log("lazurit")
        assert len(reply_log) == 2
        assert all(row["ok"] for row in reply_log)

        # -- cleanup "older than 1 day": the four shifted letters go
        #    away, the fresh and the replied ones stay
        reports = controller.run_cleanup(
            ["errors", "lazurit", "stats"], 1, keep_unread=False, dry_run=False
        )
        deleted = sum(item.deleted for item in reports)
        assert deleted == 4, [item.status_text() for item in reports]
        assert len(_mailbox_uids(server, "errors")) == 4
        assert len(_mailbox_uids(server, "lazurit")) == 1
        assert len(_mailbox_uids(server, "stats")) == 3  # fresh report + 2 replies

        # -- cleanup "older than 0 days": every mailbox is empty
        reports = controller.run_cleanup(
            ["errors", "lazurit", "stats"], 0, keep_unread=False, dry_run=False
        )
        deleted = sum(item.deleted for item in reports)
        assert deleted == 8, [item.status_text() for item in reports]
        assert _mailbox_uids(server, "errors") == []
        assert _mailbox_uids(server, "lazurit") == []
        assert _mailbox_uids(server, "stats") == []
    finally:
        controller.close()
        store.close()
