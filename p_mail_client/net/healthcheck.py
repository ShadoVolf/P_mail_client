"""Connection checks (SMTP / POP3 / LLM) for the settings and LLM windows.

Every check returns a structured result instead of a plain text line, so
the GUI can render the short colored status ("SMTP OK" / "SMTP OFF",
"POP3 OK" / "POP3 OFF", "LLM ON" / "LLM OFF") plus a readable detail
line under it. All texts are ASCII + Cyrillic only: no typographic
dashes, bullets or quotes that may render as "?" with limited fonts.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

import poplib
import smtplib

#: Short state labels shown next to the service name.
STATE_OK = "OK"
STATE_OFF = "OFF"
STATE_ON = "ON"

#: Detail text for a service that is switched off in the settings.
DETAIL_DISABLED = "выключено в настройках"


@dataclass(frozen=True)
class CheckResult:
    """One service check result: name, success flag, readable detail.

    ``state_text`` is the short label ("OK"/"OFF"/"ON"); ``ok`` drives
    the color in the GUI (green for OK/ON, red/grey for OFF).
    """

    name: str
    ok: bool
    detail: str = ""
    disabled: bool = False

    @property
    def state_text(self) -> str:
        return STATE_OFF if not self.ok else (STATE_ON if self.name == "LLM" else STATE_OK)


def _smtp_check(host: str, port: int, timeout: float) -> CheckResult:
    """TCP connect + EHLO against the SMTP server."""
    detail = ""
    try:
        smtp = smtplib.SMTP(host, port, timeout=timeout)
        try:
            code, text = smtp.ehlo()
            if code == 250:
                return CheckResult("SMTP", True, "EHLO ok")
            detail = f"EHLO ответ {code}"
        finally:
            try:
                smtp.quit()
            except Exception:
                try:
                    smtp.close()
                except Exception:
                    pass
    except OSError as exc:
        detail = f"нет связи: {exc}"
    except Exception as exc:
        detail = f"ошибка: {exc}"
    return CheckResult("SMTP", False, detail)


def _pop3_check(
    host: str,
    port: int,
    timeout: float,
    login: str = "",
    password: str = "",
) -> CheckResult:
    """TCP connect + greeting (POP3), optional login/STAT."""
    try:
        if login:
            from p_mail_client.net.pop3_client import Pop3Client, Pop3ClientError

            try:
                with Pop3Client(host, port, timeout=timeout) as client:
                    client.login(login, password)
                    count, size = client.stat()
                    return CheckResult("POP3", True, f"вход {login}, писем: {count}")
            except Pop3ClientError as exc:
                return CheckResult("POP3", False, f"ошибка входа: {exc}")
        pop = poplib.POP3(host, port, timeout=timeout)
        try:
            welcome = getattr(pop, "welcome", b"")
            if isinstance(welcome, (bytes, bytearray)):
                text = welcome.decode("ascii", "replace").strip()
            else:
                text = str(welcome).strip()
            return CheckResult("POP3", True, text.split(" ", 1)[-1][:40] or "ok")
        finally:
            try:
                pop.quit()
            except Exception:
                try:
                    pop.close()
                except Exception:
                    pass
    except OSError as exc:
        return CheckResult("POP3", False, f"нет связи: {exc}")
    except Exception as exc:
        return CheckResult("POP3", False, f"ошибка: {exc}")


def _llm_check(data: dict[str, Any]) -> CheckResult:
    """GET /models probe of the OpenAI-compatible endpoint.

    The check runs even when the ``enabled`` checkbox is off, so the
    user sees whether the service itself is reachable. ``disabled`` is
    set when the checkbox is off and the service answered.
    """
    from p_mail_client.llm.client import LlmClient, LlmError

    enabled = bool(data.get("enabled"))
    base_url = str(data.get("base_url", "") or "").strip()
    model = str(data.get("model", "") or "").strip()
    if not base_url:
        return CheckResult("LLM", False, "не задан base_url", disabled=not enabled)
    if not model:
        return CheckResult("LLM", False, "не задана модель", disabled=not enabled)
    try:
        timeout = int(data.get("timeout_seconds", 30) or 30)
    except (TypeError, ValueError):
        timeout = 30
    try:
        client = LlmClient(
            base_url,
            model,
            str(data.get("api_key", "") or ""),
            timeout_seconds=max(1, timeout),
            max_text_length=4000,
        )
        client.healthcheck()
    except LlmError as exc:
        return CheckResult("LLM", False, str(exc))
    if enabled:
        return CheckResult("LLM", True, "соединение установлено")
    return CheckResult("LLM", True, "доступен, но выключен в настройках", disabled=True)


def connection_checks_from_dict(data: dict[str, Any]) -> list[CheckResult]:
    """SMTP + POP3 + LLM checks from the settings-window form values.

    ``data`` holds the raw ``server`` section (smtp_host, smtp_port,
    pop3_host, pop3_port, timeout_seconds), an optional ``mailboxes``
    list (the first row authenticates POP3) and an optional ``llm``
    section (enabled, base_url, model, api_key, timeout_seconds).
    """
    try:
        smtp_host = str(data.get("smtp_host", "") or "").strip() or "127.0.0.1"
        smtp_port = int(data.get("smtp_port", 8025))
        pop3_host = str(data.get("pop3_host", "") or "").strip() or "127.0.0.1"
        pop3_port = int(data.get("pop3_port", 8110))
        timeout = float(data.get("timeout_seconds", 10) or 10)
        if timeout < 1:
            timeout = 1.0
    except (TypeError, ValueError) as exc:
        detail = f"некорректные поля сервера: {exc}"
        return [
            CheckResult("SMTP", False, detail),
            CheckResult("POP3", False, detail),
        ]

    login = ""
    password = ""
    mailboxes = data.get("mailboxes") or []
    if isinstance(mailboxes, list) and mailboxes:
        first = mailboxes[0]
        if isinstance(first, dict):
            login = str(first.get("login", "") or "").strip()
            password = str(first.get("password", "") or "")

    results: list[CheckResult] = [
        _smtp_check(smtp_host, smtp_port, timeout),
        _pop3_check(pop3_host, pop3_port, timeout, login, password),
    ]
    llm_section = data.get("llm")
    if isinstance(llm_section, dict):
        results.append(_llm_check(llm_section))
    return results


def status_line(results: list[CheckResult]) -> str:
    """Plain status line: "SMTP OK | POP3 OFF | LLM ON"."""
    return " | ".join(f"{r.name} {r.state_text}" for r in results)


def server_healthcheck_from_dict(data: dict[str, Any]) -> str:
    """Backwards-compatible plain-text check (POP3/SMTP only).

    Checks TCP reachability and basic protocol handshake. When the form
    contains at least one mailbox, POP3 additionally authenticates with
    the first mailbox (the password never appears in the result text).
    """
    try:
        smtp_host = str(data.get("smtp_host", "") or "").strip() or "127.0.0.1"
        smtp_port = int(data.get("smtp_port", 8025))
        pop3_host = str(data.get("pop3_host", "") or "").strip() or "127.0.0.1"
        pop3_port = int(data.get("pop3_port", 8110))
        timeout = float(data.get("timeout_seconds", 10) or 10)
        if timeout < 1:
            timeout = 1.0
    except (TypeError, ValueError) as exc:
        return f"ошибка настроек: некорректные поля сервера ({exc})"

    smtp = _smtp_check(smtp_host, smtp_port, timeout)
    mailboxes = data.get("mailboxes") or []
    login = ""
    password = ""
    if isinstance(mailboxes, list) and mailboxes:
        first = mailboxes[0]
        if isinstance(first, dict):
            login = str(first.get("login", "") or "").strip()
            password = str(first.get("password", "") or "")
    pop3 = _pop3_check(pop3_host, pop3_port, timeout, login, password)

    parts: list[str] = []
    if smtp.ok:
        parts.append(f"SMTP {smtp_host}:{smtp_port} - доступен ({smtp.detail})")
    else:
        parts.append(f"SMTP {smtp_host}:{smtp_port} - {smtp.detail}")
    if pop3.ok:
        parts.append(f"POP3 {pop3_host}:{pop3_port} - доступен ({pop3.detail})")
    else:
        parts.append(f"POP3 {pop3_host}:{pop3_port} - {pop3.detail}")
    return " | ".join(parts)
