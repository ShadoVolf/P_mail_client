"""Auto replies by templates (plan.md, step 13).

The reply procedure works in three stages:

1. ``select_template`` picks the template for a message: the role of
   its mailbox must be listed in ``template.roles`` (an empty list
   matches every role) and ``subject_contains`` must occur in the
   message subject (case-insensitive). When no template matches there
   is no reply at all.
2. ``compose_reply`` builds the reply body: the static ``body`` with
   the placeholders ``{from_}``, ``{subject}``, ``{date}`` and
   ``{summary}`` substituted (an unknown placeholder stays as text).
   With ``use_llm=True`` the model fills the placeholders by a
   template instruction; a broken LLM endpoint degrades to the static
   rendering so a reply never depends on the LLM being reachable.
3. ``auto_reply_pass`` runs the procedure over fresh messages of one
   mailbox: every reply is sent over SMTP from the mailbox address
   with the ``X-Auto-Reply`` header and written to ``reply_log``.

Loop protection (plan.md, risk section): messages with an
``X-Auto-Reply`` header are never answered, own outgoing messages
(sender equals one of the client mailboxes) are skipped, replies keep
``min_reply_interval_seconds`` apart and every uid is answered at
most once (the successful replies are remembered in ``reply_log``).
"""

from __future__ import annotations

import time
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Callable, Iterable, Optional, Protocol

from p_mail_client.llm.client import LlmError

#: Header marking automatic replies; also honoured on incoming mail
#: (a message with this header is never answered -- loop protection).
AUTO_REPLY_HEADER = "X-Auto-Reply"

#: Default cap of the {summary} placeholder text.
SUMMARY_LIMIT = 100

REPLY_SYSTEM_PROMPT = (
    "Ты — автоответчик почтового клиента P_Mail. Составь текст ответа "
    "по шаблону, подставив значения плейсхолдеров {from_}, {subject}, "
    "{date}, {summary} по содержимому письма. Верни только готовый "
    "текст ответа без пояснений."
)


class TemplateError(Exception):
    """Raised when the reply procedure is misconfigured."""


# -- data ---------------------------------------------------------------------


@dataclass(frozen=True)
class ReplyDraft:
    """One composed reply ready for sending."""

    recipient: str
    subject: str
    body: str
    template: str


@dataclass
class AutoReplyOutcome:
    """What happened to one message of the pass."""

    uid: str
    sent: bool = False
    reason: str = ""
    error: str = ""
    #: Template name and recipient of the reply (empty on skips);
    #: filled for the run journal of step 15.
    template: str = ""
    recipient: str = ""


@dataclass
class AutoReplyReport:
    """Outcome of one auto reply pass over one mailbox."""

    mailbox: str
    sent: int = 0
    skipped: int = 0
    errors: list[str] = field(default_factory=list)
    error: str = ""
    outcomes: list[AutoReplyOutcome] = field(default_factory=list)

    @property
    def failed_flag(self) -> bool:
        return bool(self.error)

    def status_text(self) -> str:
        """One-line status bar text of the pass."""
        if self.error:
            return f"автоответы {self.mailbox}: ошибка — {self.error}"
        text = (
            f"автоответы {self.mailbox}: "
            f"отправлено {self.sent}, пропущено {self.skipped}"
        )
        if self.errors:
            text += " (" + "; ".join(self.errors[:3]) + ")"
        return text


# -- message field access (ClientMessage or cache dict) ------------------------


def _field(message: Any, key: str, default: str = "") -> str:
    """Read one string field of a ClientMessage or a cache dict."""
    if isinstance(message, dict):
        value = message.get(key, default)
    else:
        value = getattr(message, key, default)
    return str(value) if value is not None else str(default)


def _date_text(message: Any) -> str:
    """Date of the message as text for the {date} placeholder."""
    raw = _field(message, "date")
    if raw:
        return raw
    parsed = None
    if isinstance(message, dict):
        parsed = message.get("date_dt")
    else:
        parsed = getattr(message, "date_dt", None)
    if parsed is None and isinstance(message, dict):
        ts = message.get("date_ts")
        if ts is not None:
            try:
                parsed = datetime.fromtimestamp(float(ts))
            except (TypeError, ValueError):
                parsed = None
    if isinstance(parsed, datetime):
        return parsed.strftime("%d.%m.%Y %H:%M")
    return ""


# -- template selection -------------------------------------------------------


def _template_roles(template: Any) -> list[str]:
    roles: list[str] = []
    if isinstance(template, dict):
        raw = template.get("roles", []) or []
    else:
        raw = getattr(template, "roles", []) or []
    for item in raw:
        roles.append(str(item).strip().lower())
    return roles


def _template_field(template: Any, key: str) -> str:
    if isinstance(template, dict):
        return str(template.get(key, "") or "")
    return str(getattr(template, key, "") or "")


def select_template(
    templates: Iterable[Any], role: str, subject: str
) -> Optional[Any]:
    """Pick the first template matching the mailbox role and the subject.

    A template matches when its ``roles`` list is empty (any role) or
    contains the role of the mailbox, and its ``subject_contains``
    fragment (when set) occurs inside the subject, case-insensitive.
    Returns the first matching template in the configuration order or
    None when nothing matches -- in that case there is no reply.
    """
    role_key = str(role or "").strip().lower()
    subject_key = str(subject or "").casefold()
    for template in templates:
        roles = _template_roles(template)
        if roles and role_key not in roles:
            continue
        fragment = _template_field(template, "subject_contains").strip()
        if fragment and fragment.casefold() not in subject_key:
            continue
        return template
    return None


# -- reply composition --------------------------------------------------------


class _SafeDict(dict):
    """format_map mapping that keeps unknown placeholders as text."""

    def __missing__(self, key: str) -> str:
        return "{" + key + "}"


def static_summary(message: Any, limit: int = SUMMARY_LIMIT) -> str:
    """Short summary of the message: its first non-empty body line."""
    body = _field(message, "body")
    for line in body.splitlines():
        text = line.strip()
        if text:
            if len(text) > limit:
                return text[: limit - 3] + "..."
            return text
    return ""


def render_placeholders(body: str, message: Any, summary: str = "") -> str:
    """Substitute {from_}, {subject}, {date}, {summary} in the body.

    Unknown placeholders stay untouched; a missing summary falls back
    to the first body line.
    """
    values = {
        "from_": _field(message, "from_"),
        "subject": _field(message, "subject"),
        "date": _date_text(message),
        "summary": summary if summary else static_summary(message),
    }
    return str(body).format_map(_SafeDict(values))


def reply_subject(subject: str) -> str:
    """Reply subject with exactly one "Re:" prefix."""
    text = str(subject or "").strip() or "(без темы)"
    if text[:3].lower() == "re:" or text[:4].lower() == "re: ":
        return text
    return f"Re: {text}"


def compose_reply(template: Any, message: Any, llm_client: Any = None) -> str:
    """Build the reply body for one message with the given template.

    With ``use_llm=True`` and a client, the model fills the
    placeholders by a template instruction; when the endpoint fails
    (LlmError) the static rendering is used so the reply does not
    depend on the LLM being reachable.
    """
    summary = static_summary(message)
    use_llm = bool(_template_field(template, "use_llm"))
    if use_llm and llm_client is not None:
        user_text = (
            f"Тема письма: {_field(message, 'subject')}\n\n"
            f"Текст письма:\n{_field(message, 'body')}\n\n"
            f"Шаблон ответа:\n{_template_field(template, 'body')}\n\n"
            "Заполни плейсхолдеры шаблона ({from_}, {subject}, {date}, "
            "{summary}) по письму и верни только готовый текст ответа."
        )
        try:
            answer = llm_client.chat(
                [
                    {"role": "system", "content": REPLY_SYSTEM_PROMPT},
                    {"role": "user", "content": user_text},
                ]
            )
            return str(answer).strip()
        except LlmError:
            pass  # degrade to the static rendering below
    return render_placeholders(_template_field(template, "body"), message, summary)


# -- loop protection -----------------------------------------------------------


def has_auto_reply_header(message: Any) -> bool:
    """True when the raw message carries the X-Auto-Reply header."""
    raw = None
    if isinstance(message, dict):
        raw = message.get("raw")
    else:
        raw = getattr(message, "raw", None)
    if not raw:
        return False
    if isinstance(raw, (bytes, bytearray)):
        data = bytes(raw)
    else:
        data = str(raw).encode("utf-8", "replace")
    return b"x-auto-reply" in data.lower()


def is_own_outgoing(message: Any, own_addresses: Iterable[str]) -> bool:
    """True when the sender is one of the client mailboxes."""
    from_ = _field(message, "from_").strip().lower()
    if not from_:
        return False
    for address in own_addresses:
        key = str(address).strip().lower()
        if key and key == from_:
            return True
    return False


# -- the reply pass -------------------------------------------------------------


class _StoreLike(Protocol):
    """Structural view of MessageStore used by auto_reply_pass."""

    def log_reply(
        self,
        mailbox: str,
        uid: str,
        template: str,
        sent_at: Any,
        ok: bool,
        detail: str = "",
    ) -> int: ...

    def replied_uids(self, mailbox: str) -> set[str]: ...

    def last_reply_at(self, mailbox: str) -> Optional[float]: ...


class _ConfigLike(Protocol):
    """Structural view of Config used by auto_reply_pass."""

    @property
    def llm(self) -> Any: ...

    @property
    def mailboxes(self) -> list[Any]: ...

    @property
    def server(self) -> Any: ...

    @property
    def templates(self) -> list[Any]: ...

    def mailbox(self, login: str) -> Optional[Any]: ...


#: Signature of the SMTP send callable: (sender, recipient, subject,
#: body, extra_headers) -> object with an ``accepted`` flag.
SmtpSend = Callable[..., Any]


def _default_smtp_send(config: _ConfigLike, login: str, password: str) -> SmtpSend:
    """SMTP sender from the config: AUTH as the mailbox, X-Auto-Reply."""
    from p_mail_client.net.smtp_client import send_message

    srv = config.server

    def _send(
        sender: str,
        recipient: str,
        subject: str,
        body: str,
        extra_headers: Optional[dict[str, str]] = None,
    ) -> Any:
        return send_message(
            srv.smtp_host,
            srv.smtp_port,
            sender=sender,
            recipient=recipient,
            subject=subject,
            body=body,
            user=sender,
            password=password,
            extra_headers=extra_headers,
            timeout=srv.timeout_seconds,
        )

    return _send


def auto_reply_pass(
    config: _ConfigLike,
    store: _StoreLike,
    login: str,
    messages: Iterable[Any],
    *,
    smtp_send: Optional[SmtpSend] = None,
    llm_client: Any = None,
    now: Optional[Callable[[], float]] = None,
) -> AutoReplyReport:
    """Answer the fresh messages of one mailbox by the templates.

    Every message goes through the loop protection first: already
    answered uids (``reply_log``), incoming auto replies
    (``X-Auto-Reply`` header), own outgoing mail and the
    ``min_reply_interval_seconds`` pause are skipped with a readable
    reason. The remaining messages are answered by the first matching
    template (no template -- no reply) and every attempt is written
    to ``reply_log``. An SMTP failure is logged and never propagates
    outside the pass.
    """
    mb = str(login).lower().strip()
    report = AutoReplyReport(mailbox=mb)
    llm = getattr(config, "llm", None)
    min_interval = int(getattr(llm, "min_reply_interval_seconds", 60) or 0)

    mb_cfg = config.mailbox(mb)
    role = str(getattr(mb_cfg, "role", "") or "inbox") if mb_cfg is not None else "inbox"
    password = str(getattr(mb_cfg, "password", "") or "") if mb_cfg is not None else ""
    own_addresses = [str(getattr(m, "login", "")) for m in config.mailboxes]

    send = smtp_send or _default_smtp_send(config, mb, password)

    try:
        replied = store.replied_uids(mb)
        last_sent = store.last_reply_at(mb)
    except Exception as exc:  # storage failure must not break the fetch
        report.error = str(exc)
        return report

    now_ts = now() if callable(now) else time.time()
    for message in messages:
        uid = _field(message, "uid").strip()
        subject = _field(message, "subject")
        from_ = _field(message, "from_").strip()
        outcome = AutoReplyOutcome(uid=uid, recipient=from_)

        if uid and uid in replied:
            outcome.reason = "уже отвечено"
        elif has_auto_reply_header(message):
            outcome.reason = "входящий автоответ (X-Auto-Reply)"
        elif is_own_outgoing(message, own_addresses):
            outcome.reason = "исходящее своего ящика"
        elif (
            last_sent is not None
            and min_interval > 0
            and now_ts - float(last_sent) < min_interval
        ):
            outcome.reason = (
                f"пауза {min_interval} с между ответами ещё не истекла"
            )
        else:
            template = select_template(config.templates, role, subject)
            if template is None:
                outcome.reason = "нет подходящего шаблона"
            elif not from_:
                outcome.reason = "у письма нет отправителя"
            else:
                outcome.template = _template_field(template, "name")
                body = compose_reply(template, message, llm_client)
                try:
                    result = send(
                        mb,
                        from_,
                        reply_subject(subject),
                        body,
                        extra_headers={AUTO_REPLY_HEADER: "yes"},
                    )
                    accepted = bool(getattr(result, "accepted", False))
                    detail = str(getattr(result, "detail", "") or "")
                except Exception as exc:  # SMTP problems never leave the pass
                    accepted = False
                    detail = f"{type(exc).__name__}: {exc}"
                try:
                    store.log_reply(
                        mb, uid, _template_field(template, "name"),
                        now_ts, accepted, detail,
                    )
                except Exception:
                    pass  # the log write must not raise into the fetch
                if accepted:
                    outcome.sent = True
                    report.sent += 1
                    last_sent = now_ts
                    if uid:
                        replied.add(uid)
                else:
                    outcome.error = detail or "сервер не принял письмо"
                    report.errors.append(f"{uid}: {outcome.error}")
                report.outcomes.append(outcome)
                continue

        report.skipped += 1
        report.outcomes.append(outcome)

    return report
