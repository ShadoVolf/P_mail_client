"""Mail server availability checks (SMTP / POP3) for the settings dialog."""

from __future__ import annotations

import poplib
import smtplib
from typing import Any


def server_healthcheck_from_dict(data: dict[str, Any]) -> str:
    """Availability test for POP3/SMTP from raw settings-window form values.

    Checks TCP reachability and basic protocol handshake. When the form
    contains at least one mailbox, POP3 additionally authenticates with
    the first mailbox (password is never included in the result text).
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

    parts: list[str] = []

    # -- SMTP: connect + EHLO -----------------------------------------------
    try:
        smtp = smtplib.SMTP(smtp_host, smtp_port, timeout=timeout)
        try:
            code, text = smtp.ehlo()
            detail = (
                text.decode("utf-8", "replace").strip()
                if isinstance(text, (bytes, bytearray))
                else str(text).strip()
            )
            if code == 250:
                parts.append(f"SMTP {smtp_host}:{smtp_port} — доступен (EHLO ok)")
            else:
                parts.append(
                    f"SMTP {smtp_host}:{smtp_port} — ответ EHLO {code}: {detail}"
                )
        finally:
            try:
                smtp.quit()
            except Exception:
                try:
                    smtp.close()
                except Exception:
                    pass
    except OSError as exc:
        parts.append(f"SMTP {smtp_host}:{smtp_port} — недоступен: {exc}")
    except Exception as exc:
        parts.append(f"SMTP {smtp_host}:{smtp_port} — ошибка: {exc}")

    # -- POP3: connect + optional login/STAT --------------------------------
    mailboxes = data.get("mailboxes") or []
    login = ""
    password = ""
    if isinstance(mailboxes, list) and mailboxes:
        first = mailboxes[0]
        if isinstance(first, dict):
            login = str(first.get("login", "") or "").strip()
            password = str(first.get("password", "") or "")

    try:
        if login:
            from p_mail_client.net.pop3_client import Pop3Client, Pop3ClientError

            try:
                with Pop3Client(pop3_host, pop3_port, timeout=timeout) as client:
                    client.login(login, password)
                    count, size = client.stat()
                    parts.append(
                        f"POP3 {pop3_host}:{pop3_port} — доступен "
                        f"(вход {login}, писем: {count}, размер: {size})"
                    )
            except Pop3ClientError as exc:
                parts.append(f"POP3 {pop3_host}:{pop3_port} — ошибка: {exc}")
        else:
            pop = poplib.POP3(pop3_host, pop3_port, timeout=timeout)
            try:
                welcome = getattr(pop, "welcome", b"")
                if isinstance(welcome, (bytes, bytearray)):
                    welcome_text = welcome.decode("ascii", "replace").strip()
                else:
                    welcome_text = str(welcome).strip()
                parts.append(
                    f"POP3 {pop3_host}:{pop3_port} — доступен "
                    f"(приветствие: {welcome_text or 'ok'})"
                )
            finally:
                try:
                    pop.quit()
                except Exception:
                    try:
                        pop.close()
                    except Exception:
                        pass
    except OSError as exc:
        parts.append(f"POP3 {pop3_host}:{pop3_port} — недоступен: {exc}")
    except Exception as exc:
        parts.append(f"POP3 {pop3_host}:{pop3_port} — ошибка: {exc}")

    return " | ".join(parts) if parts else "проверка не выполнена"
