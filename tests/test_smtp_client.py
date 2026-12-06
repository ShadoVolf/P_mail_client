"""Tests for p_mail_client.net.smtp_client against the SMTP stub."""

from __future__ import annotations

from email import policy
from email.parser import BytesParser
import socket

import pytest

from p_mail_client.net.smtp_client import SendResult, SmtpClientError, send_message
from tests.smtp_stub import SmtpStub

SUBJECT = "Предупреждение Лазурит: подтверждение"
BODY = (
    "Здравствуйте, monitor@server.\n\n"
    "Ваше сообщение \"Температура узла 2\" от 06.12.2026 получено.\n\n"
    "Автоответ службы P_Mail_Client."
)


@pytest.fixture()
def open_stub():
    """Started SMTP stub without authentication (open server)."""
    server = SmtpStub(require_auth=False)
    server.start()
    try:
        yield server
    finally:
        server.stop()


@pytest.fixture()
def closed_stub():
    """Started SMTP stub that requires AUTH (PLAIN + LOGIN)."""
    server = SmtpStub(
        require_auth=True,
        auth_mechanisms=("PLAIN", "LOGIN"),
        user="errors",
        password="secret",
    )
    server.start()
    try:
        yield server
    finally:
        server.stop()


@pytest.fixture()
def login_only_stub():
    """Started SMTP stub that refuses AUTH PLAIN (LOGIN only)."""
    server = SmtpStub(
        require_auth=True,
        auth_mechanisms=("LOGIN",),
        user="errors",
        password="secret",
    )
    server.start()
    try:
        yield server
    finally:
        server.stop()


def free_port() -> int:
    """A port number that is (most likely) not served by anyone."""
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


# -- sending without AUTH -----------------------------------------------------


def test_send_without_auth_on_open_server(open_stub):
    result = send_message(
        open_stub.host,
        open_stub.port,
        "errors@server",
        "lazurit@server",
        SUBJECT,
        BODY,
    )
    assert isinstance(result, SendResult)
    assert result.accepted
    assert result.recipient == "lazurit@server"
    assert result.code == 250
    assert result.mechanism == ""
    assert result.size > 0
    # The stub stored exactly one message with the envelope intact.
    assert len(open_stub.messages) == 1
    received = open_stub.messages[0]
    assert received.sender == "errors@server"
    assert received.recipient == "lazurit@server"
    assert received.message["From"] == "errors@server"
    assert received.message["To"] == "lazurit@server"
    assert received.message["Date"]


def test_send_body_and_headers_match(open_stub):
    send_message(
        open_stub.host,
        open_stub.port,
        "errors@server",
        "lazurit@server",
        SUBJECT,
        BODY,
    )
    received = open_stub.messages[0].message
    body = received.get_body(preferencelist=("plain",))
    text = body.get_payload(decode=True).decode("utf-8")
    assert "Здравствуйте, monitor@server." in text
    assert "Автоответ службы P_Mail_Client." in text


# -- AUTH ----------------------------------------------------------------------


def test_send_with_auth_plain(closed_stub):
    result = send_message(
        closed_stub.host,
        closed_stub.port,
        "errors@server",
        "lazurit@server",
        SUBJECT,
        BODY,
        user="errors",
        password="secret",
    )
    assert result.accepted
    assert result.mechanism == "PLAIN"
    assert len(closed_stub.messages) == 1


def test_send_with_auth_login_fallback(login_only_stub):
    # The stub advertises LOGIN only: AUTH PLAIN gets 504, the
    # client must retry with AUTH LOGIN.
    result = send_message(
        login_only_stub.host,
        login_only_stub.port,
        "errors@server",
        "lazurit@server",
        SUBJECT,
        BODY,
        user="errors",
        password="secret",
    )
    assert result.accepted
    assert result.mechanism == "LOGIN"
    assert len(login_only_stub.messages) == 1


def test_wrong_password_raises_535(closed_stub):
    with pytest.raises(SmtpClientError, match="535"):
        send_message(
            closed_stub.host,
            closed_stub.port,
            "errors@server",
            "lazurit@server",
            SUBJECT,
            BODY,
            user="errors",
            password="wrong-password",
        )
    assert closed_stub.messages == []


def test_unknown_user_raises_535(closed_stub):
    with pytest.raises(SmtpClientError, match="535"):
        send_message(
            closed_stub.host,
            closed_stub.port,
            "errors@server",
            "lazurit@server",
            SUBJECT,
            BODY,
            user="nosuchuser",
            password="secret",
        )


def test_auth_required_raises_530(closed_stub):
    # The server requires authentication but no user was given.
    with pytest.raises(SmtpClientError, match="530"):
        send_message(
            closed_stub.host,
            closed_stub.port,
            "errors@server",
            "lazurit@server",
            SUBJECT,
            BODY,
        )


def test_password_never_in_error_message(closed_stub):
    secret = "super-secret-pw"
    with pytest.raises(SmtpClientError) as excinfo:
        send_message(
            closed_stub.host,
            closed_stub.port,
            "errors@server",
            "lazurit@server",
            SUBJECT,
            BODY,
            user="errors",
            password=secret,
        )
    assert secret not in str(excinfo.value)


# -- extra headers ---------------------------------------------------------------


def test_extra_headers_reach_the_server(open_stub):
    result = send_message(
        open_stub.host,
        open_stub.port,
        "errors@server",
        "lazurit@server",
        SUBJECT,
        BODY,
        extra_headers={"X-Auto-Reply": "yes", "X-P-Mail-Client": "step-4"},
    )
    assert result.accepted
    received = open_stub.messages[0].message
    assert received["X-Auto-Reply"] == "yes"
    assert received["X-P-Mail-Client"] == "step-4"


def test_extra_headers_reject_line_breaks():
    with pytest.raises(ValueError, match="line breaks"):
        send_message(
            "127.0.0.1",
            1,
            "errors@server",
            "lazurit@server",
            SUBJECT,
            BODY,
            extra_headers={"X-Auto-Reply": "yes\r\nBcc: attacker@nowhere"},
        )


def test_extra_headers_reject_bad_names():
    with pytest.raises(ValueError, match="invalid extra header name"):
        send_message(
            "127.0.0.1",
            1,
            "errors@server",
            "lazurit@server",
            SUBJECT,
            BODY,
            extra_headers={"Bad Header": "yes"},
        )


# -- cyrillic content --------------------------------------------------------------


def test_cyrillic_subject_survives(open_stub):
    send_message(
        open_stub.host,
        open_stub.port,
        "errors@server",
        "lazurit@server",
        SUBJECT,
        BODY,
    )
    received = open_stub.messages[0].message
    assert received["Subject"] == SUBJECT


def test_cyrillic_body_survives(open_stub):
    send_message(
        open_stub.host,
        open_stub.port,
        "errors@server",
        "lazurit@server",
        SUBJECT,
        BODY,
    )
    raw = open_stub.messages[0].raw
    # The submitted octets re-parse into the same UTF-8 body.
    message = BytesParser(policy=policy.default).parsebytes(raw)
    body = message.get_body(preferencelist=("plain",))
    text = body.get_payload(decode=True).decode("utf-8")
    assert text == BODY + "\n"


def test_date_header_parses_as_aware(open_stub):
    """The Date header must parse back into an aware datetime.

    The plain ``formatdate(localtime=False)`` emits the "-0000" zone
    (unknown), which parses as a naive datetime and later breaks the
    age comparisons of the cleanup (found by the step 14 e2e run).
    """
    from email.utils import parsedate_to_datetime

    send_message(
        open_stub.host,
        open_stub.port,
        "errors@server",
        "lazurit@server",
        SUBJECT,
        BODY,
    )
    received = open_stub.messages[0].message
    date_dt = parsedate_to_datetime(received["Date"])
    assert date_dt.tzinfo is not None


# -- transport errors ---------------------------------------------------------------


def test_cannot_connect():
    port = free_port()
    with pytest.raises(SmtpClientError, match="cannot connect"):
        send_message(
            "127.0.0.1",
            port,
            "errors@server",
            "lazurit@server",
            SUBJECT,
            BODY,
            timeout=2.0,
        )


def test_recipient_refusal_reported_in_result():
    server = SmtpStub(
        require_auth=False,
        reject_recipients=frozenset({"nosuchmailbox@server"}),
    )
    server.start()
    try:
        result = send_message(
            server.host,
            server.port,
            "errors@server",
            "nosuchmailbox@server",
            SUBJECT,
            BODY,
        )
    finally:
        server.stop()
    assert not result.accepted
    assert result.recipient == "nosuchmailbox@server"
    assert result.code == 550
    assert "No such user" in result.detail
