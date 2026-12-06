"""Tests for step 13: auto replies by templates (llm/templates.py).

All tests run on stubs: a fake SMTP sender (recording every call), a
fake LLM client (returning a fixed answer or raising LlmError) and a
real MessageStore in a temporary directory. The acceptance scenario --
a warning letter of the "Лазурит" mailbox gets a template reply -- is
covered by test_auto_reply_warning_letter_full_pass and by the
controller integration test against the POP3/SMTP stubs.
"""

from __future__ import annotations

from email import policy
from email.message import EmailMessage
from pathlib import Path
from types import SimpleNamespace

import pytest

from p_mail_client.config import Config, build_config
from p_mail_client.llm.client import LlmError
from p_mail_client.llm.templates import (
    AUTO_REPLY_HEADER,
    AutoReplyReport,
    auto_reply_pass,
    compose_reply,
    has_auto_reply_header,
    is_own_outgoing,
    render_placeholders,
    reply_subject,
    select_template,
    static_summary,
)
from p_mail_client.storage import MessageStore
from tests.pop3_stub import Pop3Stub
from tests.smtp_stub import SmtpStub


# -- test doubles ---------------------------------------------------------------


class FakeLlmClient:
    """Stub of LlmClient: returns a fixed answer or raises LlmError."""

    def __init__(self, answer: str = "Готовый текст ответа от модели") -> None:
        self.answer = answer
        self.error: Exception | None = None
        self.calls: list[list[dict]] = []

    def chat(self, messages, temperature: float = 0.0) -> str:
        self.calls.append([dict(m) for m in messages])
        if self.error is not None:
            raise self.error
        return self.answer


class FakeSmtpSend:
    """Stub of the SMTP sender: records calls, may fail."""

    def __init__(self, accepted: bool = True, error: Exception | None = None) -> None:
        self.accepted = accepted
        self.error = error
        self.calls: list[dict] = []

    def __call__(self, sender, recipient, subject, body, extra_headers=None):
        if self.error is not None:
            raise self.error
        self.calls.append(
            {
                "sender": sender,
                "recipient": recipient,
                "subject": subject,
                "body": body,
                "extra_headers": dict(extra_headers or {}),
            }
        )
        return SimpleNamespace(accepted=self.accepted, detail="message accepted")


def build_raw(
    from_: str,
    to: str,
    subject: str,
    body: str,
    date: str = "Sat, 05 Dec 2026 10:00:00 +0000",
    auto_reply: bool = False,
) -> bytes:
    """Build one raw UTF-8 message (with X-Auto-Reply when asked)."""
    message = EmailMessage()
    message["From"] = from_
    message["To"] = to
    message["Subject"] = subject
    message["Date"] = date
    if auto_reply:
        message["X-Auto-Reply"] = "yes"
    message.set_content(body, charset="utf-8")
    return message.as_bytes(policy=policy.SMTP)


def warn_message(uid: str = "uid-1", auto_reply: bool = False) -> dict:
    """A warning letter of the Лазурит system (role "warnings")."""
    subject = "Предупреждение Лазурит: узел 2"
    body = "Температура узла 2 близка к пределу.\nПроверьте охлаждение."
    return {
        "uid": uid,
        "from_": "sensor@lazurit-system",
        "subject": subject,
        "body": body,
        "date": "Sat, 05 Dec 2026 10:00:00 +0000",
        "raw": build_raw(
            "sensor@lazurit-system",
            "lazurit@server",
            subject,
            body,
            auto_reply=auto_reply,
        ),
    }


@pytest.fixture()
def store(tmp_path: Path) -> MessageStore:
    s = MessageStore(tmp_path / "data" / "cache.db")
    yield s
    s.close()


def make_config(**overrides) -> Config:
    """Config with two mailboxes and two reply templates."""
    data: dict = {
        "mailboxes": [
            {"login": "lazurit", "role": "warnings", "title": "Лазурит"},
            {"login": "errors", "role": "errors", "title": "Ошибки"},
            {"login": "stats", "role": "stats", "title": "Статистика"},
        ],
        "llm": {
            "enabled": False,
            "base_url": "http://127.0.0.1:1234/v1",
            "auto_reply": True,
            "min_reply_interval_seconds": 60,
        },
        "templates": [
            {
                "name": "Предупреждения Лазурит: подтверждение",
                "roles": ["warnings"],
                "subject_contains": "лазурит",
                "body": (
                    "Здравствуйте, {from_}.\n\n"
                    "Ваше сообщение \"{subject}\" от {date} получено и зарегистрировано.\n"
                    "Кратко: {summary}"
                ),
                "use_llm": False,
            },
            {
                "name": "Ошибки: принято",
                "roles": ["errors"],
                "subject_contains": "",
                "body": "Ошибка \"{subject}\" принята в обработку.",
                "use_llm": False,
            },
        ],
    }
    llm_overrides = overrides.pop("llm", {})
    data["llm"].update(llm_overrides)
    data.update(overrides)
    return build_config(data)


def make_report_reasons(report: AutoReplyReport) -> dict[str, str]:
    return {o.uid: o.reason for o in report.outcomes if o.reason}


# -- template selection -----------------------------------------------------------


def test_select_template_by_role_and_subject():
    config = make_config()
    templates = config.templates

    # role matches, subject fragment matches case-insensitively
    picked = select_template(templates, "warnings", "ПРЕДУПРЕЖДЕНИЕ ЛАЗУРИТ: узел 2")
    assert picked is not None
    assert picked.name == "Предупреждения Лазурит: подтверждение"

    # role matches but the subject fragment does not -> no template
    assert select_template(templates, "warnings", "Другое письмо") is None

    # another role picks the second template (no subject filter)
    picked = select_template(templates, "errors", "Что угодно")
    assert picked is not None
    assert picked.name == "Ошибки: принято"

    # role without any template -> None (no reply at all)
    assert select_template(templates, "stats", "Отчёт") is None


def test_select_template_empty_roles_matches_every_role():
    config = make_config()
    templates = list(config.templates)
    templates.append(
        type(templates[0])(
            name="Любая роль",
            roles=[],
            subject_contains="",
            body="Принято.",
            use_llm=False,
        )
    )
    # an empty roles list matches every role: "stats" has no role-bound
    # template, but the catch-all one applies
    picked = select_template(templates, "stats", "Отчёт")
    assert picked is not None
    assert picked.name == "Любая роль"
    # a role-bound template that comes first in the order still wins
    picked = select_template(templates, "errors", "Что угодно")
    assert picked.name == "Ошибки: принято"


# -- reply composition -------------------------------------------------------------


def test_render_placeholders_substitutes_all_fields():
    message = {
        "from_": "sensor@lazurit-system",
        "subject": "Предупреждение",
        "date": "Sat, 05 Dec 2026 10:00:00 +0000",
        "body": "Температура узла 2 близка к пределу.\nПроверьте охлаждение.",
    }
    body = render_placeholders(
        "От: {from_}; тема: {subject}; дата: {date}; кратко: {summary}; {custom}",
        message,
    )
    assert "От: sensor@lazurit-system" in body
    assert "тема: Предупреждение" in body
    assert "дата: Sat, 05 Dec 2026 10:00:00 +0000" in body
    assert "кратко: Температура узла 2 близка к пределу." in body
    assert "{custom}" in body  # unknown placeholders stay as text


def test_static_summary_first_body_line_capped():
    message = {"body": "\n\nПервая строка письма. Вторая часть.\nЕщё строка."}
    assert static_summary(message) == "Первая строка письма. Вторая часть."
    long_body = {"body": "А" * 300}
    assert len(static_summary(long_body)) == 100
    assert static_summary(long_body).endswith("...")


def test_compose_reply_static_body():
    config = make_config()
    template = select_template(config.templates, "warnings", "Предупреждение Лазурит: узел 2")
    assert template is not None
    body = compose_reply(template, warn_message())
    assert body.startswith("Здравствуйте, sensor@lazurit-system.")
    assert "Ваше сообщение \"Предупреждение Лазурит: узел 2\"" in body
    assert "Кратко: Температура узла 2 близка к пределу." in body


def test_compose_reply_with_llm_fills_by_instruction():
    config = make_config()
    templates = list(config.templates)
    templates[0].use_llm = True
    llm = FakeLlmClient(answer="Готовый ответ модели")
    body = compose_reply(templates[0], warn_message(), llm)
    assert body == "Готовый ответ модели"
    assert len(llm.calls) == 1
    user_text = llm.calls[0][1]["content"]
    assert "Шаблон ответа" in user_text
    assert "{from_}" in user_text


def test_compose_reply_llm_error_degrades_to_static():
    config = make_config()
    templates = list(config.templates)
    templates[0].use_llm = True
    llm = FakeLlmClient()
    llm.error = LlmError("LLM http://127.0.0.1:1234/v1: HTTP 500 'err'")
    body = compose_reply(templates[0], warn_message(), llm)
    assert body.startswith("Здравствуйте, sensor@lazurit-system.")


def test_reply_subject_single_re():
    assert reply_subject("Тема письма") == "Re: Тема письма"
    assert reply_subject("Re: Тема письма") == "Re: Тема письма"
    assert reply_subject("RE: тема") == "RE: тема"
    assert reply_subject("") == "Re: (без темы)"


# -- loop protection helpers -------------------------------------------------------


def test_has_auto_reply_header():
    assert has_auto_reply_header(warn_message(auto_reply=True)) is True
    assert has_auto_reply_header(warn_message()) is False
    # no raw bytes -> cannot prove the header, treat as a normal letter
    assert has_auto_reply_header({"uid": "u", "from_": "a@b"}) is False


def test_is_own_outgoing():
    message = {"from_": "lazurit"}
    assert is_own_outgoing(message, ["lazurit", "errors"]) is True
    message = {"from_": "LAZURIT"}
    assert is_own_outgoing(message, ["lazurit"]) is True
    # an external sender sharing the local part is not our own outgoing
    message = {"from_": "lazurit@client"}
    assert is_own_outgoing(message, ["lazurit", "errors"]) is False
    message = {"from_": "sensor@lazurit-system"}
    assert is_own_outgoing(message, ["lazurit", "errors"]) is False


# -- the reply pass -----------------------------------------------------------------


def test_auto_reply_warning_letter_full_pass(store):
    """Acceptance: a warning letter of Лазурит gets the template reply."""
    config = make_config()
    sender = FakeSmtpSend()
    report = auto_reply_pass(
        config, store, "lazurit", [warn_message()], smtp_send=sender
    )

    assert report.sent == 1
    assert report.skipped == 0
    assert report.errors == []
    assert len(sender.calls) == 1
    call = sender.calls[0]
    assert call["sender"] == "lazurit"
    assert call["recipient"] == "sensor@lazurit-system"
    assert call["subject"] == "Re: Предупреждение Лазурит: узел 2"
    assert call["body"].startswith("Здравствуйте, sensor@lazurit-system.")
    assert call["extra_headers"] == {AUTO_REPLY_HEADER: "yes"}

    log = store.get_reply_log("lazurit")
    assert len(log) == 1
    assert log[0]["ok"] is True
    assert log[0]["template"] == "Предупреждения Лазурит: подтверждение"
    assert "отправлено 1" in report.status_text()


def test_auto_reply_skips_incoming_auto_reply(store):
    """No reply to a letter that itself carries X-Auto-Reply."""
    config = make_config()
    sender = FakeSmtpSend()
    report = auto_reply_pass(
        config,
        store,
        "lazurit",
        [warn_message(uid="uid-loop", auto_reply=True)],
        smtp_send=sender,
    )
    assert report.sent == 0
    assert report.skipped == 1
    assert sender.calls == []
    reasons = make_report_reasons(report)
    assert "X-Auto-Reply" in reasons["uid-loop"]


def test_auto_reply_skips_own_outgoing(store):
    config = make_config()
    sender = FakeSmtpSend()
    letter = warn_message()
    letter["from_"] = "lazurit"
    report = auto_reply_pass(
        config, store, "lazurit", [letter], smtp_send=sender
    )
    assert report.sent == 0
    assert sender.calls == []
    reasons = make_report_reasons(report)
    assert "исходящее" in reasons["uid-1"]


def test_auto_reply_interval_pauses_second_letter(store):
    """The second letter inside min_reply_interval_seconds is skipped."""
    config = make_config()
    sender = FakeSmtpSend()
    clock = {"now": 1_000_000.0}
    report = auto_reply_pass(
        config,
        store,
        "lazurit",
        [warn_message(uid="uid-1"), warn_message(uid="uid-2")],
        smtp_send=sender,
        now=lambda: clock["now"],
    )
    assert report.sent == 1
    assert report.skipped == 1
    assert [call["recipient"] for call in sender.calls] == ["sensor@lazurit-system"]
    reasons = make_report_reasons(report)
    assert "пауза" in reasons["uid-2"]

    # after the pause the same letter can be answered on a later pass
    clock["now"] += 61.0
    second = auto_reply_pass(
        config,
        store,
        "lazurit",
        [warn_message(uid="uid-2")],
        smtp_send=sender,
        now=lambda: clock["now"],
    )
    assert second.sent == 1
    assert len(sender.calls) == 2


def test_auto_reply_interval_zero_answers_all(store):
    config = make_config(llm={"min_reply_interval_seconds": 0})
    sender = FakeSmtpSend()
    report = auto_reply_pass(
        config,
        store,
        "lazurit",
        [warn_message(uid="uid-1"), warn_message(uid="uid-2")],
        smtp_send=sender,
    )
    assert report.sent == 2


def test_auto_reply_once_per_uid(store):
    """A repeated pass over the same uid never sends a second reply."""
    config = make_config()
    sender = FakeSmtpSend()
    first = auto_reply_pass(
        config, store, "lazurit", [warn_message()], smtp_send=sender
    )
    assert first.sent == 1

    second = auto_reply_pass(
        config, store, "lazurit", [warn_message()], smtp_send=sender
    )
    assert second.sent == 0
    assert second.skipped == 1
    assert len(sender.calls) == 1
    assert store.replied_uids("lazurit") == {"uid-1"}
    reasons = make_report_reasons(second)
    assert "уже отвечено" in reasons["uid-1"]


def test_auto_reply_no_template_no_send(store):
    """A mailbox role without a matching template gets no reply."""
    config = make_config()
    sender = FakeSmtpSend()
    letter = warn_message()
    letter["subject"] = "Отчёт за сутки"
    report = auto_reply_pass(
        config, store, "stats", [letter], smtp_send=sender
    )
    assert report.sent == 0
    assert report.skipped == 1
    assert sender.calls == []
    reasons = make_report_reasons(report)
    assert "шаблона" in reasons["uid-1"]


def test_auto_reply_smtp_error_logged_not_raised(store):
    """An SMTP failure lands in the report and reply_log, never outside."""
    config = make_config()
    sender = FakeSmtpSend(error=RuntimeError("SMTP недоступен"))
    report = auto_reply_pass(
        config, store, "lazurit", [warn_message()], smtp_send=sender
    )
    assert report.sent == 0
    assert report.errors and "SMTP недоступен" in report.errors[0]
    log = store.get_reply_log("lazurit")
    assert len(log) == 1
    assert log[0]["ok"] is False
    assert "SMTP недоступен" in log[0]["detail"]
    # a failed reply is retried on the next pass (not remembered as sent)
    assert store.replied_uids("lazurit") == set()


def test_auto_reply_smtp_refusal_logged(store):
    config = make_config()
    sender = FakeSmtpSend(accepted=False)
    report = auto_reply_pass(
        config, store, "lazurit", [warn_message()], smtp_send=sender
    )
    assert report.sent == 0
    assert report.errors
    assert store.get_reply_log("lazurit")[0]["ok"] is False


def test_auto_reply_uses_llm_body(store):
    """use_llm templates send the model answer as the reply body."""
    config = make_config()
    config.templates[0].use_llm = True
    llm = FakeLlmClient(answer="Ответ составлен моделью")
    sender = FakeSmtpSend()
    report = auto_reply_pass(
        config,
        store,
        "lazurit",
        [warn_message()],
        smtp_send=sender,
        llm_client=llm,
    )
    assert report.sent == 1
    assert sender.calls[0]["body"] == "Ответ составлен моделью"
    assert len(llm.calls) == 1


def test_storage_replied_uids_and_last_reply_at(store):
    assert store.replied_uids("lazurit") == set()
    assert store.last_reply_at("lazurit") is None
    store.log_reply("lazurit", "uid-1", "Шаблон", 1000.0, True, "ok")
    store.log_reply("lazurit", "uid-2", "Шаблон", 2000.0, False, "fail")
    assert store.replied_uids("lazurit") == {"uid-1"}  # only successful
    assert store.last_reply_at("lazurit") == 2000.0
    assert store.replied_uids("errors") == set()


# -- controller integration: auto reply after a real fetch --------------------------


@pytest.fixture()
def pop3_stub():
    """POP3 stub: errors (2 letters) and lazurit (1 warning letter)."""
    server = Pop3Stub()
    server.add_mailbox("errors", "")
    server.add_message(
        "errors",
        "uid-1",
        build_raw(
            "monitor@server",
            "errors@server",
            "Ошибка насоса P-101",
            "Насос P-101: аварийная остановка.",
        ),
    )
    server.add_message(
        "errors",
        "uid-2",
        build_raw(
            "stats@server",
            "errors@server",
            "Отчёт за сутки",
            "Писем: 12, ошибок: 3.",
        ),
    )
    server.add_mailbox("lazurit", "")
    server.add_message(
        "lazurit",
        "uid-10",
        build_raw(
            "lazurit@client",
            "lazurit@server",
            "Предупреждение Лазурит",
            "Температура узла 2 близка к пределу.",
        ),
    )
    server.start()
    try:
        yield server
    finally:
        server.stop()


@pytest.fixture()
def smtp_stub():
    server = SmtpStub(require_auth=False, user="lazurit", password="")
    server.start()
    try:
        yield server
    finally:
        server.stop()


def test_controller_auto_reply_after_fetch(pop3_stub, smtp_stub, store):
    from p_mail_client.main import AppController

    config = build_config(
        {
            "server": {
                "pop3_host": pop3_stub.host,
                "pop3_port": pop3_stub.port,
                "smtp_host": smtp_stub.host,
                "smtp_port": smtp_stub.port,
            },
            "mailboxes": [
                {"login": "errors", "role": "errors", "in_feeds": True},
                {"login": "lazurit", "role": "warnings", "in_feeds": True},
            ],
            "llm": {
                "enabled": False,
                "auto_reply": True,
                "min_reply_interval_seconds": 0,
            },
            "templates": [
                {
                    "name": "Предупреждения Лазурит: подтверждение",
                    "roles": ["warnings"],
                    "subject_contains": "",
                    "body": "Здравствуйте, {from_}. Сообщение \"{subject}\" получено.",
                    "use_llm": False,
                }
            ],
        }
    )
    controller = AppController(config, store)
    try:
        notice = controller.refresh_now()
        assert notice == "новых: 3"  # ERR_1, ERR_2 and WARN_1 from the stub

        # exactly the warning letter of the "lazurit" mailbox got a reply
        assert len(smtp_stub.messages) == 1
        received = smtp_stub.messages[0]
        assert received.sender == "lazurit"
        assert received.recipient == "lazurit@client"
        assert received.message["Subject"] == "Re: Предупреждение Лазурит"
        assert "Здравствуйте, lazurit@client." in received.message.get_content()
        assert received.message["X-Auto-Reply"] == "yes"

        # the reply is written to the reply journal
        log = store.get_reply_log("lazurit")
        assert len(log) == 1
        assert log[0]["ok"] is True
        assert log[0]["template"] == "Предупреждения Лазурит: подтверждение"

        # the auto reply report is queued for the GUI status bar
        reports = controller.drain_ui_reports()
        texts = [r.status_text() for r in reports]
        assert any("автоответы" in text and "отправлено 1" in text for text in texts)

        # a repeated fetch sends nothing new: one reply per uid
        assert controller.refresh_now() == "новых: 0"
        assert len(smtp_stub.messages) == 1
    finally:
        controller.close()
