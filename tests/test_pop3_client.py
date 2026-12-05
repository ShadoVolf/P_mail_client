"""Tests for p_mail_client.net.pop3_client against the POP3 stub."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from email import policy
from email.message import EmailMessage
import socket

import pytest

from p_mail_client.net.models import ClientMessage, MessageInfo
from p_mail_client.net.pop3_client import Pop3Client, Pop3ClientError
from tests.pop3_stub import Pop3Stub

DATE_1 = "Sat, 05 Dec 2026 10:00:00 +0000"
LAZURIT_DATE = "Sun, 06 Dec 2026 09:30:00 +0300"
TZ_MSK = timezone(timedelta(hours=3))


def build_message(
    from_: str, to: str, subject: str, body: str, date: str | None = None
) -> bytes:
    """Build one raw message (UTF-8 body, CRLF line endings, policy.SMTP)."""
    message = EmailMessage()
    message["From"] = from_
    message["To"] = to
    message["Subject"] = subject
    if date is not None:
        message["Date"] = date
    message.set_content(body, charset="utf-8")
    return message.as_bytes(policy=policy.SMTP)


ERR1 = build_message(
    "monitor@server",
    "errors@server",
    "Ошибка насоса P-101",
    "Насос P-101: аварийная остановка.\nПроверить датчик давления.",
    date=DATE_1,
)
ERR2 = build_message(
    "lazurit@server",
    "errors@server",
    "ping",
    ".точка в начале строки\nвторая строка",
)
ERR3 = build_message(
    "stats@server",
    "errors@server",
    "Отчёт за сутки",
    "Писем: 12, ошибок: 3.",
)
LAZ1 = build_message(
    "lazurit@client",
    "lazurit@server",
    "Предупреждение Лазурит",
    "Температура узла 2 близка к пределу.",
    date=LAZURIT_DATE,
)


@pytest.fixture()
def stub():
    """Started POP3 stub: open mailbox 'errors', closed mailbox 'lazurit'."""
    server = Pop3Stub()
    server.add_mailbox("errors", "")  # open mailbox: empty password
    server.add_message("errors", "uid-1", ERR1)
    server.add_message("errors", "uid-2", ERR2)
    server.add_message("errors", "uid-3", ERR3)
    server.add_mailbox("lazurit", "secret")  # closed mailbox
    server.add_message("lazurit", "uid-10", LAZ1)
    server.start()
    try:
        yield server
    finally:
        server.stop()


def make_client(server: Pop3Stub) -> Pop3Client:
    return Pop3Client(server.host, server.port, timeout=5.0)


def free_port() -> int:
    """A port number that is (most likely) not served by anyone."""
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


# -- login ------------------------------------------------------------------


def test_login_open_mailbox(stub):
    with make_client(stub) as client:
        client.login("errors", "")
        assert client.logged_in
        assert client.stat()[0] == 3


def test_login_open_mailbox_accepts_any_password(stub):
    # Rules of the server: an open mailbox (empty password) accepts any password.
    with make_client(stub) as client:
        client.login("errors", "whatever")
        assert client.stat()[0] == 3


def test_login_closed_mailbox_correct_password(stub):
    with make_client(stub) as client:
        client.login("lazurit", "secret")
        assert client.stat()[0] == 1


def test_login_wrong_password(stub):
    client = make_client(stub)
    with pytest.raises(Pop3ClientError, match="invalid password"):
        client.login("lazurit", "wrong-password")
    assert not client.logged_in


def test_login_unknown_mailbox(stub):
    client = make_client(stub)
    with pytest.raises(Pop3ClientError, match="no such mailbox"):
        client.login("nosuchuser", "")
    assert not client.logged_in


def test_password_never_in_error_message(stub):
    client = make_client(stub)
    secret = "super-secret-pw"
    with pytest.raises(Pop3ClientError) as excinfo:
        client.login("lazurit", secret)
    assert secret not in str(excinfo.value)


def test_cannot_connect():
    port = free_port()
    client = Pop3Client("127.0.0.1", port, timeout=2.0)
    with pytest.raises(Pop3ClientError, match="cannot connect"):
        client.login("errors", "")
    assert not client.logged_in


def test_not_logged_in(stub):
    client = make_client(stub)
    with pytest.raises(Pop3ClientError, match="not logged in"):
        client.stat()
    with pytest.raises(Pop3ClientError, match="not logged in"):
        client.list_messages()
    with pytest.raises(Pop3ClientError, match="not logged in"):
        client.fetch_message(1)
    with pytest.raises(Pop3ClientError, match="not logged in"):
        client.delete([1])


# -- stat / list / uidl -------------------------------------------------------


def test_stat_matches_stub_data(stub):
    with make_client(stub) as client:
        client.login("errors", "")
        count, size = client.stat()
        assert count == 3
        assert size == len(ERR1) + len(ERR2) + len(ERR3)


def test_list_messages_matches_stub_data(stub):
    with make_client(stub) as client:
        client.login("errors", "")
        infos = client.list_messages()
        assert all(isinstance(info, MessageInfo) for info in infos)
        assert [info.number for info in infos] == [1, 2, 3]
        assert [info.uid for info in infos] == ["uid-1", "uid-2", "uid-3"]
        assert [info.size for info in infos] == [len(ERR1), len(ERR2), len(ERR3)]


# -- fetch -------------------------------------------------------------------


def test_fetch_message_full(stub):
    with make_client(stub) as client:
        client.login("errors", "")
        message = client.fetch_message(1)
        assert isinstance(message, ClientMessage)
        assert message.number == 1
        assert message.uid == "uid-1"
        assert message.size == len(ERR1)
        assert message.from_ == "monitor@server"
        assert message.to == "errors@server"
        assert message.subject == "Ошибка насоса P-101"
        assert message.date == DATE_1
        assert message.date_dt == datetime(2026, 12, 5, 10, 0, tzinfo=timezone.utc)
        assert "аварийная остановка" in message.body
        assert "Проверить датчик давления." in message.body
        assert message.raw == ERR1


def test_fetch_message_cyrillic_body(stub):
    with make_client(stub) as client:
        client.login("errors", "")
        message = client.fetch_message(3)
        assert message.subject == "Отчёт за сутки"
        assert message.body == "Писем: 12, ошибок: 3.\n"


def test_fetch_message_dot_stuffing(stub):
    # A body line starting with "." must survive dot-stuffing unchanged.
    with make_client(stub) as client:
        client.login("errors", "")
        message = client.fetch_message(2)
        assert ".точка в начале строки" in message.body
        assert message.body == ".точка в начале строки\nвторая строка\n"


def test_fetch_message_without_date(stub):
    with make_client(stub) as client:
        client.login("errors", "")
        message = client.fetch_message(2)
        assert message.date == ""
        assert message.date_dt is None


def test_fetch_message_date_with_timezone(stub):
    with make_client(stub) as client:
        client.login("lazurit", "secret")
        message = client.fetch_message(1)
        assert message.date_dt == datetime(2026, 12, 6, 9, 30, tzinfo=TZ_MSK)
        assert message.date_dt.utcoffset().total_seconds() == 3 * 3600


def test_fetch_headers_without_body(stub):
    with make_client(stub) as client:
        client.login("errors", "")
        message = client.fetch_headers(1)
        assert message.number == 1
        assert message.uid == "uid-1"
        assert message.subject == "Ошибка насоса P-101"
        assert message.from_ == "monitor@server"
        assert message.body == ""
        # raw carries the headers and the separator, but no body bytes
        header_part, separator, remainder = message.raw.partition(b"\r\n\r\n")
        assert separator == b"\r\n\r\n"
        assert remainder == b""
        assert b"From: monitor@server" in header_part


def test_fetch_message_out_of_range(stub):
    with make_client(stub) as client:
        client.login("errors", "")
        with pytest.raises(Pop3ClientError, match="no such message"):
            client.fetch_message(99)


# -- fetch_all ----------------------------------------------------------------


def test_fetch_all(stub):
    with make_client(stub) as client:
        client.login("errors", "")
        messages = client.fetch_all()
        assert [m.number for m in messages] == [1, 2, 3]
        assert [m.uid for m in messages] == ["uid-1", "uid-2", "uid-3"]


def test_fetch_all_limit(stub):
    with make_client(stub) as client:
        client.login("errors", "")
        messages = client.fetch_all(limit=2)
        assert [m.number for m in messages] == [1, 2]
        assert messages[0].subject == "Ошибка насоса P-101"


def test_fetch_all_top_lines(stub):
    with make_client(stub) as client:
        client.login("errors", "")
        messages = client.fetch_all(limit=1, top_lines=1)
        assert len(messages) == 1
        assert messages[0].subject == "Ошибка насоса P-101"
        assert messages[0].body == "Насос P-101: аварийная остановка.\n"


def test_fetch_all_negative_arguments(stub):
    with make_client(stub) as client:
        client.login("errors", "")
        with pytest.raises(ValueError, match="limit"):
            client.fetch_all(limit=-1)
        with pytest.raises(ValueError, match="top_lines"):
            client.fetch_all(top_lines=-1)


# -- delete -------------------------------------------------------------------


def test_delete_only_selected_messages(stub):
    with make_client(stub) as client:
        client.login("errors", "")
        deleted = client.delete([2])
        assert deleted == [2]
    # A fresh session must see messages 1 and 3, renumbered, uids preserved.
    with make_client(stub) as client:
        client.login("errors", "")
        count, _size = client.stat()
        assert count == 2
        infos = client.list_messages()
        assert [info.number for info in infos] == [1, 2]
        assert [info.uid for info in infos] == ["uid-1", "uid-3"]


def test_delete_multiple_messages(stub):
    with make_client(stub) as client:
        client.login("errors", "")
        deleted = client.delete([1, 3])
        assert deleted == [1, 3]
    with make_client(stub) as client:
        client.login("errors", "")
        infos = client.list_messages()
        assert [info.uid for info in infos] == ["uid-2"]


def test_delete_out_of_range_marks_nothing(stub):
    with make_client(stub) as client:
        client.login("errors", "")
        with pytest.raises(Pop3ClientError, match="no such message"):
            client.delete([99])
    # DELE failed before QUIT: the mailbox stays untouched.
    with make_client(stub) as client:
        client.login("errors", "")
        assert client.stat()[0] == 3


def test_delete_empty_list(stub):
    with make_client(stub) as client:
        client.login("errors", "")
        assert client.delete([]) == []
    with make_client(stub) as client:
        client.login("errors", "")
        assert client.stat()[0] == 3


def test_session_usable_after_delete_relogin(stub):
    client = make_client(stub)
    client.login("errors", "")
    client.delete([3])
    # login() starts a new session; numbers are re-assigned by the server
    client.login("errors", "")
    infos = client.list_messages()
    assert [info.uid for info in infos] == ["uid-1", "uid-2"]
    message = client.fetch_message(1)
    assert message.uid == "uid-1"
    client.close()
