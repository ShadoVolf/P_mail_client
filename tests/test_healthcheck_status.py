"""Connection status checks: SMTP OK/OFF, POP3 OK/OFF, LLM ON/OFF.

The new healthcheck returns structured CheckResult rows so the GUI can
render the short colored status line. These tests verify the real
network paths against the POP3/SMTP/LLM stubs and the OFF paths on
closed ports.
"""

from __future__ import annotations

import pytest

from p_mail_client.net.healthcheck import (
    CheckResult,
    connection_checks_from_dict,
    status_line,
)
from tests.llm_stub import LlmStub
from tests.pop3_stub import Pop3Stub
from tests.smtp_stub import SmtpStub


@pytest.fixture()
def pop3_stub():
    server = Pop3Stub()
    server.add_mailbox("errors", "")
    server.add_message("errors", "uid-1", b"Subject: t\r\n\r\nbody\r\n")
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
def llm_stub():
    stub = LlmStub()
    stub.start()
    try:
        yield stub
    finally:
        stub.stop()


def closed_port() -> int:
    """A port with no listener (pick a free port and release it)."""
    import socket

    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def test_status_line_format():
    results = [
        CheckResult("SMTP", True, "EHLO ok"),
        CheckResult("POP3", False, "нет связи"),
        CheckResult("LLM", True, "соединение установлено"),
    ]
    assert status_line(results) == "SMTP OK | POP3 OFF | LLM ON"


def test_state_text():
    assert CheckResult("SMTP", True).state_text == "OK"
    assert CheckResult("SMTP", False).state_text == "OFF"
    assert CheckResult("LLM", True).state_text == "ON"
    assert CheckResult("LLM", False).state_text == "OFF"


def test_checks_ok_against_stubs(pop3_stub, smtp_stub, llm_stub):
    data = {
        "smtp_host": smtp_stub.host,
        "smtp_port": smtp_stub.port,
        "pop3_host": pop3_stub.host,
        "pop3_port": pop3_stub.port,
        "timeout_seconds": 5,
        "mailboxes": [{"login": "errors", "password": ""}],
        "llm": {
            "enabled": True,
            "base_url": llm_stub.base_url,
            "model": "stub-model",
            "api_key": "",
            "timeout_seconds": 5,
        },
    }
    results = connection_checks_from_dict(data)
    assert [r.name for r in results] == ["SMTP", "POP3", "LLM"]
    assert all(r.ok for r in results)
    assert status_line(results) == "SMTP OK | POP3 OK | LLM ON"


def test_smtp_off_on_closed_port():
    port = closed_port()
    data = {
        "smtp_host": "127.0.0.1",
        "smtp_port": port,
        "pop3_host": "127.0.0.1",
        "pop3_port": port,
        "timeout_seconds": 2,
    }
    results = connection_checks_from_dict(data)
    assert results[0].name == "SMTP"
    assert results[0].ok is False
    assert results[0].detail
    assert results[1].name == "POP3"
    assert results[1].ok is False


def test_llm_probe_runs_even_when_disabled(llm_stub):
    data = {
        "llm": {
            "enabled": False,
            "base_url": llm_stub.base_url,
            "model": "stub-model",
            "api_key": "",
            "timeout_seconds": 5,
        }
    }
    result = connection_checks_from_dict(data)[-1]
    assert result.name == "LLM"
    assert result.ok is True
    assert result.disabled is True
    assert "выключен" in result.detail


def test_llm_off_reports_the_reason():
    port = closed_port()
    data = {
        "llm": {
            "enabled": True,
            "base_url": f"http://127.0.0.1:{port}/v1",
            "model": "stub-model",
            "timeout_seconds": 2,
        }
    }
    result = connection_checks_from_dict(data)[-1]
    assert result.ok is False
    assert result.state_text == "OFF"
    assert result.detail


def test_llm_off_without_settings():
    data = {"llm": {"enabled": False, "base_url": "", "model": ""}}
    result = connection_checks_from_dict(data)[-1]
    assert result.ok is False
    assert result.detail


def test_invalid_server_fields_report_off():
    data = {"smtp_host": "", "smtp_port": "not-a-number", "pop3_host": "", "pop3_port": 8110}
    results = connection_checks_from_dict(data)
    assert len(results) == 2
    assert all(not r.ok for r in results)
