"""Tests for the message view and compose models (plan.md, step 8).

The tests work on the model level: header/body formatting and the
controller callbacks invoked by the actions (a recording stub stands
in for the application controller; no GUI and no POP3/SMTP server
are needed).
"""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Any

import pytest

from p_mail_client.ui.compose_window import (
    ComposeDraft,
    reply_draft,
    reply_subject,
    sender_options,
    validate_draft,
)
from p_mail_client.ui.message_view import (
    MessageView,
    MessageActions,
    display_lines,
    format_headers,
    format_size,
    plain_text,
    wrap_text,
)

D2 = datetime(2026, 12, 4, 15, 30, tzinfo=timezone.utc)


def message(**overrides: Any) -> dict:
    base: dict[str, Any] = {
        "mailbox": "errors",
        "uid": "u1",
        "subject": "Ошибка принтера",
        "from_": "printer@local",
        "to_": "errors@local",
        "date": "Fri, 04 Dec 2026 15:30:00 +0000",
        "date_ts": D2.timestamp(),
        "size": 1536,
        "body": "Тонер закончился.",
        "category": "error",
        "severity": "3",
        "is_read": False,
    }
    base.update(overrides)
    return base


# -- formatting -----------------------------------------------------------


def test_format_headers_full():
    rows = format_headers(message())
    assert rows == [
        ("От", "printer@local"),
        ("Кому", "errors@local"),
        ("Тема", "Ошибка принтера"),
        ("Дата", "04.12.2026 15:30"),
        ("uid", "u1"),
        ("Размер", "1.5 КБ"),
        ("Категория", "error"),
        ("Критичность", "3"),
    ]


def test_format_headers_without_analysis():
    rows = format_headers(message(category="", severity=""))
    labels = [label for label, _ in rows]
    assert labels == ["От", "Кому", "Тема", "Дата", "uid", "Размер"]
    # missing fields degrade to readable placeholders
    rows = format_headers(message(from_="", to_="", subject="", date="", date_ts=None))
    values = dict(rows)
    assert values["От"] == "-"
    assert values["Кому"] == "-"
    assert values["Тема"] == "(без темы)"


def test_format_size():
    assert format_size(0) == "0 Б"
    assert format_size(512) == "512 Б"
    assert format_size(1536) == "1.5 КБ"
    assert format_size(2 * 1024 * 1024) == "2.0 МБ"


def test_wrap_text_word_wrap_and_blank_lines():
    body = (
        "Проверка температуры показала выход за пределы допуска "
        "и требует немедленного вмешательства оператора линии."
    )
    lines = wrap_text(body, width=40)
    assert lines
    assert all(len(line) <= 40 for line in lines)
    assert " ".join(lines) == body  # no words lost

    # blank lines are kept, CRLF is normalized
    mixed = "первая строка\r\n\r\nвторая строка"
    assert wrap_text(mixed) == ["первая строка", "", "вторая строка"]

    # an unbreakable long token is not split in the middle
    assert wrap_text("длинныйннннннннннннннннннннннннннннннннннннннннннннннннн", width=10) == [
        "длинныйннннннннннннннннннннннннннннннннннннннннннннннннн"
    ]

    with pytest.raises(ValueError, match="width"):
        wrap_text("текст", width=0)


def test_display_lines_and_plain_text():
    msg = message(body="Короткое тело письма.")
    lines = display_lines(msg, width=40)
    assert lines[0] == "От: printer@local"
    assert "Кому: errors@local" in lines
    assert "Короткое тело письма." in lines
    # an empty body adds no blank trailing block
    assert display_lines(message(body=""))[-1].startswith("Критичность")

    text = plain_text(msg)
    assert "Тема: Ошибка принтера" in text
    assert "Короткое тело письма." in text


# -- actions through the controller ----------------------------------------


class Recorder:
    """Stub controller: writes down every call of the message actions."""

    def __init__(self) -> None:
        self.calls: list[tuple] = []

    def mark_read(self, mailbox: str, uid: str, read: bool) -> None:
        self.calls.append(("mark_read", mailbox, uid, read))

    def delete_message(self, mailbox: str, uid: str) -> None:
        self.calls.append(("delete_message", mailbox, uid))

    def save_eml(self, mailbox: str, uid: str, path) -> None:
        self.calls.append(("save_eml", mailbox, uid, path))

    def copy_text(self, text: str) -> None:
        self.calls.append(("copy_text", text))

    def open_reply(self, draft: ComposeDraft) -> None:
        self.calls.append(("open_reply", draft))


def make_view() -> tuple[MessageView, Recorder]:
    rec = Recorder()
    actions = MessageActions(
        mark_read=rec.mark_read,
        delete_message=rec.delete_message,
        save_eml=rec.save_eml,
        copy_text=rec.copy_text,
        open_reply=rec.open_reply,
    )
    return MessageView(actions), rec


def test_delete_action_calls_controller():
    view, rec = make_view()
    view.delete(message())
    assert rec.calls == [("delete_message", "errors", "u1")]


def test_toggle_read_action_calls_controller():
    view, rec = make_view()
    msg = message(is_read=False)
    assert view.toggle_read(msg) is True
    assert rec.calls == [("mark_read", "errors", "u1", True)]

    rec.calls.clear()
    msg = message(is_read=True)
    assert view.toggle_read(msg) is False
    assert rec.calls == [("mark_read", "errors", "u1", False)]


def test_save_and_copy_actions_call_controller():
    view, rec = make_view()
    view.save(message(), "/tmp/letter.eml")
    assert rec.calls[-1] == ("save_eml", "errors", "u1", "/tmp/letter.eml")

    view.copy(message())
    assert rec.calls[-1][0] == "copy_text"
    copied = rec.calls[-1][1]
    assert "Ошибка принтера" in copied
    assert "Тонер закончился." in copied


def test_reply_action_prefills_draft():
    view, rec = make_view()
    draft = view.reply(message(), sender="errors")
    assert rec.calls == [("open_reply", draft)]
    assert draft.sender == "errors"
    assert draft.recipient == "printer@local"
    assert draft.subject == "Re: Ошибка принтера"


# -- compose drafts ---------------------------------------------------------


def test_reply_subject_single_prefix():
    assert reply_subject("тема письма") == "Re: тема письма"
    assert reply_subject("Re: тема письма") == "Re: тема письма"
    assert reply_subject("RE: тема письма") == "RE: тема письма"
    assert reply_subject("re: тема письма") == "re: тема письма"
    assert reply_subject("  тема  ") == "Re: тема"
    assert reply_subject("") == "Re:"
    assert reply_subject("   ") == "Re:"


def test_reply_draft_fields_from_message():
    draft = reply_draft(message(), sender="errors")
    assert draft == ComposeDraft(
        sender="errors",
        recipient="printer@local",
        subject="Re: Ошибка принтера",
        body="",
    )

    # a reply to a reply does not pile up prefixes
    incoming = message(subject="Re: Ошибка принтера", from_="operator@local")
    draft = reply_draft(incoming, sender="errors")
    assert draft.subject == "Re: Ошибка принтера"
    assert draft.recipient == "operator@local"


def test_validate_draft_and_sender_options():
    assert validate_draft(ComposeDraft(sender="errors", recipient="a@local")) == []
    assert validate_draft(ComposeDraft()) == [
        "не указан отправитель (ящик)",
        "не указан получатель",
    ]
    assert validate_draft(ComposeDraft(sender="errors")) == ["не указан получатель"]

    class Mb:
        login = "lazurit"

    assert sender_options([Mb(), "errors"]) == ["lazurit", "errors"]
