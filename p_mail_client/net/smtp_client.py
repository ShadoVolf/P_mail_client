"""SMTP client: sending messages (RFC 5321) to the P_Mail server.

The protocol follows the P_Mail server (mail_server/clients.py and
mail_server/smtp_server.py): EHLO, then AUTH PLAIN with the
credentials in the initial response and, when the server refuses
PLAIN, AUTH LOGIN with two base64 prompts (code 235 on success).
Code 530 means "authentication required", 535 means "invalid
credentials"; both are reported as SmtpClientError with a readable
message. The message itself is built with
email.message.EmailMessage (From, To, Subject, Date headers and a
UTF-8 text body) and submitted with smtplib.sendmail. Extra headers
(for example "X-Auto-Reply: yes" to protect against reply loops,
step 13) are added to the built message.

All failures are reported as SmtpClientError with a readable
message; the mailbox password never appears in exceptions.
"""

from __future__ import annotations

import base64
import smtplib
from dataclasses import dataclass
from email import policy
from email.message import EmailMessage
from email.utils import formatdate

_TIMEOUT = 10.0


class SmtpClientError(Exception):
    """Raised when the SMTP server is unreachable or refuses an operation.

    The message is readable and never contains the mailbox password.
    Authentication problems carry the SMTP reply code (530, 535).
    """


@dataclass(frozen=True)
class SendResult:
    """The outcome of one send_message() call.

    ``accepted`` is True when the server took the message for
    delivery. ``code``/``detail`` carry the SMTP reply of the final
    recipient (250 on success, the refusal code otherwise).
    ``mechanism`` is the AUTH mechanism that succeeded ("PLAIN" or
    "LOGIN"; "" when no AUTH was attempted). ``size`` is the number of
    submitted octets.
    """

    accepted: bool
    recipient: str
    code: int
    detail: str
    mechanism: str = ""
    size: int = 0


def _reply_text(value: object) -> str:
    """Turn an smtplib reply (bytes or str) into printable text."""
    if isinstance(value, bytes):
        return value.decode("utf-8", "replace")
    return str(value)


def _check_extra_headers(extra_headers: dict[str, str] | None) -> dict[str, str]:
    """Validate extra headers against header injection.

    Names must be non-empty tokens without colons, values must not
    contain line breaks (CRLF/LF injection into the SMTP stream).
    """
    if extra_headers is None:
        return {}
    checked: dict[str, str] = {}
    for name, value in extra_headers.items():
        if not name or not name.strip():
            raise ValueError("extra header name must not be empty")
        if ":" in name or any(ch.isspace() for ch in name):
            raise ValueError(f"invalid extra header name: {name!r}")
        text = str(value)
        if "\r" in text or "\n" in text:
            raise ValueError(f"extra header {name!r} must not contain line breaks")
        checked[name] = text
    return checked


def _build_message(
    sender: str,
    recipient: str,
    subject: str,
    body: str,
    extra_headers: dict[str, str] | None = None,
) -> EmailMessage:
    """Build the outgoing message (From/To/Subject/Date, UTF-8 body)."""
    message = EmailMessage()
    message["From"] = sender
    message["To"] = recipient
    message["Subject"] = subject
    # usegmt=True formats the zone as "GMT" (RFC 5322) so the Date
    # header always parses back into an aware datetime; the plain
    # localtime=False variant emits "-0000" (zone unknown), which
    # parses as a naive datetime and breaks age comparisons (step 14).
    message["Date"] = formatdate(usegmt=True)
    for name, value in _check_extra_headers(extra_headers).items():
        message[name] = value
    message.set_content(body, charset="utf-8")
    return message


def _auth_plain(smtp: smtplib.SMTP, login: str, password: str) -> tuple[int, bytes]:
    """AUTH PLAIN with the credentials in the initial response."""
    blob = base64.b64encode(
        b"\x00" + login.encode("utf-8") + b"\x00" + password.encode("utf-8")
    ).decode("ascii")
    return smtp.docmd("AUTH", f"PLAIN {blob}")


def _auth_login(smtp: smtplib.SMTP, login: str, password: str) -> tuple[int, bytes]:
    """AUTH LOGIN: two base64 prompts, login first, then password."""
    code, response = smtp.docmd("AUTH", "LOGIN")
    if code == 334:
        code, response = smtp.docmd(
            base64.b64encode(login.encode("utf-8")).decode("ascii")
        )
    if code == 334:
        code, response = smtp.docmd(
            base64.b64encode(password.encode("utf-8")).decode("ascii")
        )
    return code, response


def _authenticate(smtp: smtplib.SMTP, login: str, password: str) -> str:
    """AUTH PLAIN first; when the server refuses it, AUTH LOGIN.

    Returns the mechanism that succeeded ("PLAIN" or "LOGIN").
    Raises SmtpClientError when both mechanisms are refused (535
    for bad credentials, 504 for an unsupported mechanism); the
    password is never part of the raised message.
    """
    code, response = _auth_plain(smtp, login, password)
    mechanism = "PLAIN"
    if code != 235:
        code, response = _auth_login(smtp, login, password)
        mechanism = "LOGIN"
    if code != 235:
        raise SmtpClientError(
            f"SMTP AUTH failed for user={login}: "
            f"{code} {_reply_text(response).strip()}"
        )
    return mechanism


def send_message(
    host: str,
    port: int,
    sender: str,
    recipient: str,
    subject: str,
    body: str,
    user: str | None = None,
    password: str | None = None,
    extra_headers: dict[str, str] | None = None,
    timeout: float = _TIMEOUT,
) -> SendResult:
    """Send one message over SMTP and report the outcome.

    Without ``user`` no AUTH is attempted (open server / open
    mailbox); with ``user`` AUTH PLAIN is tried first and, when the
    server refuses it, AUTH LOGIN - exactly like mail_server
    clients.py. ``extra_headers`` are added to the built message
    (for example "X-Auto-Reply": "yes").

    Returns a SendResult (accepted=True with code 250, or
    accepted=False with the refusal code of the recipient). Raises
    SmtpClientError when the server is unreachable, greets badly,
    requires authentication (530) or refuses the credentials (535).
    The password is never part of a raised message.
    """
    message = _build_message(sender, recipient, subject, body, extra_headers)
    raw = message.as_bytes(policy=policy.SMTP)

    try:
        smtp = smtplib.SMTP(host, port, timeout=timeout)
    except OSError as e:
        raise SmtpClientError(f"cannot connect to {host}:{port}: {e}") from e
    try:
        try:
            code, _text = smtp.ehlo()
        except smtplib.SMTPHeloError as e:
            raise SmtpClientError(f"SMTP EHLO failed on {host}:{port}: {e}") from e
        if code != 250:
            raise SmtpClientError(
                f"SMTP EHLO failed on {host}:{port}: {code} {_reply_text(_text).strip()}"
            )

        mechanism = ""
        if user is not None:
            mechanism = _authenticate(smtp, user, password or "")

        try:
            refused = smtp.sendmail(sender, [recipient], raw)
        except smtplib.SMTPRecipientsRefused as exc:
            # sendmail raises when every recipient is refused; a
            # single-recipient client needs the codes instead.
            refused = exc.recipients
        except smtplib.SMTPSenderRefused as exc:
            # MAIL FROM was refused; 530 means "authentication required".
            raise SmtpClientError(
                f"SMTP sender {sender} refused: "
                f"{exc.smtp_code} {exc.smtp_error.decode('utf-8', 'replace').strip()}"
            ) from exc
        except smtplib.SMTPDataError as exc:
            return SendResult(
                accepted=False,
                recipient=recipient,
                code=exc.smtp_code,
                detail=exc.smtp_error.decode("utf-8", "replace").strip(),
                mechanism=mechanism,
                size=len(raw),
            )
    except smtplib.SMTPException as e:
        raise SmtpClientError(f"SMTP send failed on {host}:{port}: {e}") from e
    finally:
        try:
            smtp.quit()
        except (smtplib.SMTPException, OSError):
            try:
                smtp.close()
            except OSError:
                pass

    if recipient in refused:
        rcode, rtext = refused[recipient]
        rcode = int(rcode)
        detail = _reply_text(rtext).strip()
        if rcode == 530:
            raise SmtpClientError(
                f"SMTP server requires authentication (code 530): {detail}"
            )
        return SendResult(
            accepted=False,
            recipient=recipient,
            code=rcode,
            detail=detail,
            mechanism=mechanism,
            size=len(raw),
        )
    return SendResult(
        accepted=True,
        recipient=recipient,
        code=250,
        detail="message accepted for delivery",
        mechanism=mechanism,
        size=len(raw),
    )
