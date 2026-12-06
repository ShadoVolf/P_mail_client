"""Classification of messages with the LLM (plan.md, step 12).

The categories mirror the P_Mail server analytics: ``error``,
``warning``, ``report``, ``junk`` and ``unknown``. ``classify_message``
builds the prompt (subject plus body, the text truncated to
``max_text_length`` characters), asks the model to answer with one
strict JSON object and parses it into a :class:`Classification`.
A broken or non-JSON answer raises :class:`ClassificationError`;
the batch procedure ``classify_mailbox`` catches such errors, so one
bad answer never stops the analysis of the remaining messages.

``classify_mailbox`` writes the results into the local cache
(``messages.category`` / ``messages.severity``) and reports the
counts; ``only_new=True`` analyses only messages without a category
yet, ``only_new=False`` re-analyses everything.
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from typing import Any, Callable, Optional, Protocol

from p_mail_client.llm.client import LlmClient, LlmError

#: Server-side categories (plan.md, step 12); unknown answers degrade
#: to "unknown" instead of failing the whole analysis.
CATEGORIES: tuple[str, ...] = ("error", "warning", "report", "junk", "unknown")

SEVERITY_MIN = 1
SEVERITY_MAX = 5

#: Length limits for the model answer fields.
SIGNATURE_MAX_LENGTH = 200
SUMMARY_MAX_LENGTH = 500

SYSTEM_PROMPT = (
    "Ты — классификатор писем сервера P_Mail. Прочитай письмо и ответь "
    "строго одним JSON-объектом без пояснений и без блока кода, вида: "
    '{"category": "error|warning|report|junk|unknown", "severity": 1-5, '
    '"signature": "короткий код события (до 60 знаков)", '
    '"summary": "краткое содержание одним предложением"}\n'
    "Категории: error — сбой оборудования или приложения; warning — "
    "предупреждение о приближении к пределу; report — отчёт или статистика; "
    "junk — мусор или не по делу; unknown — определить невозможно.\n"
    "severity: 1 — незначимо, 5 — критично."
)

DEFAULT_CATEGORY = "unknown"
DEFAULT_SEVERITY = 3


class ClassificationError(Exception):
    """Raised when the model answer cannot be parsed as a classification."""


@dataclass(frozen=True)
class Classification:
    """The analysis result of one message."""

    category: str
    severity: int
    signature: str
    summary: str

    def __post_init__(self) -> None:
        if self.category not in CATEGORIES:
            raise ClassificationError(
                f"unknown category {self.category!r}; allowed: {', '.join(CATEGORIES)}"
            )
        if not (SEVERITY_MIN <= int(self.severity) <= SEVERITY_MAX):
            raise ClassificationError(
                f"severity must be {SEVERITY_MIN}..{SEVERITY_MAX}, got {self.severity}"
            )


def build_user_text(message: Any, max_text_length: int) -> str:
    """Subject plus body as one prompt text, truncated to the limit.

    Works with :class:`~p_mail_client.net.models.ClientMessage`
    objects and with plain dicts from the local cache. The combined
    text never exceeds ``max_text_length`` characters, so very long
    letter bodies cannot blow up the request.
    """
    if isinstance(message, dict):
        subject = str(message.get("subject", "") or "")
        body = str(message.get("body", "") or "")
    else:
        subject = str(getattr(message, "subject", "") or "")
        body = str(getattr(message, "body", "") or "")
    text = f"Тема: {subject}\n\nТекст письма:\n{body}"
    limit = int(max_text_length)
    if limit > 0 and len(text) > limit:
        text = text[:limit]
    return text


def parse_response(text: str) -> Classification:
    """Parse the strict-JSON model answer into a Classification.

    An answer that is not a JSON object, has a non-numeric severity or
    misses the fields raises :class:`ClassificationError`. An unknown
    category value degrades to ``unknown`` (the server treats every
    unclear case the same way).
    """
    try:
        data = json.loads(text)
    except (TypeError, json.JSONDecodeError) as e:
        preview = str(text)[:120].replace("\n", " ")
        raise ClassificationError(f"ответ модели не является JSON: {preview!r}") from e
    if not isinstance(data, dict):
        raise ClassificationError(
            f"ответ модели не является JSON-объектом: {str(text)[:120]!r}"
        )
    category = str(data.get("category", "") or "").strip().lower()
    if category not in CATEGORIES:
        category = DEFAULT_CATEGORY
    raw_severity = data.get("severity", DEFAULT_SEVERITY)
    try:
        severity = int(raw_severity)
    except (TypeError, ValueError) as e:
        raise ClassificationError(
            f"severity должна быть числом {SEVERITY_MIN}..{SEVERITY_MAX}, "
            f"получено {raw_severity!r}"
        ) from e
    severity = max(SEVERITY_MIN, min(SEVERITY_MAX, severity))
    signature = str(data.get("signature", "") or "").strip()[:SIGNATURE_MAX_LENGTH]
    summary = str(data.get("summary", "") or "").strip()[:SUMMARY_MAX_LENGTH]
    return Classification(
        category=category, severity=severity, signature=signature, summary=summary
    )


def classify_message(
    client: LlmClient, message: Any, *, max_text_length: Optional[int] = None
) -> Classification:
    """Classify one message with the given LLM client.

    ``max_text_length`` overrides the client limit (used by tests).
    Raises :class:`LlmError` (transport) or
    :class:`ClassificationError` (bad answer) -- the caller decides
    whether to continue with the next message.
    """
    limit = client.max_text_length if max_text_length is None else int(max_text_length)
    user_text = build_user_text(message, limit)
    answer = client.chat(
        [
            {"role": "system", "content": SYSTEM_PROMPT},
            {"role": "user", "content": user_text},
        ]
    )
    return parse_response(answer)


# -- batch analysis ----------------------------------------------------------


class _StoreLike(Protocol):
    """Structural view of MessageStore used by classify_mailbox."""

    def get_messages(self, mailbox: str, **kwargs: Any) -> list[dict]: ...

    def set_classification(
        self, mailbox: str, uid: str, category: str, severity: str = ""
    ) -> int: ...


class _ConfigLike(Protocol):
    """Structural view of Config used by classify_mailbox."""

    @property
    def llm(self) -> Any: ...


@dataclass
class ClassifyReport:
    """Outcome of one LLM analysis pass over one mailbox."""

    mailbox: str
    analyzed: int = 0
    failed: int = 0
    errors: list[str] = field(default_factory=list)
    error: str = ""

    @property
    def failed_flag(self) -> bool:
        return bool(self.error)

    def status_text(self) -> str:
        """One-line status bar text of the pass."""
        if self.error:
            return f"LLM-анализ {self.mailbox}: ошибка — {self.error}"
        text = f"LLM-анализ {self.mailbox}: проанализировано {self.analyzed}, ошибок {self.failed}"
        if self.errors:
            text += " (" + "; ".join(self.errors[:3]) + ")"
        return text


def classify_mailbox(
    config: _ConfigLike,
    store: _StoreLike,
    login: str,
    *,
    only_new: bool = True,
    client: Optional[LlmClient] = None,
    on_progress: Optional[Callable[[int, int, str], Any]] = None,
) -> ClassifyReport:
    """Analyze the messages of one mailbox and save the results in the cache.

    ``only_new=True`` analyses only messages without a category yet
    (the "only unanalyzed" mode of the LLM window), ``only_new=False``
    re-analyses every message. Every message is asked separately; a
    transport or parsing failure of one message does not stop the
    others (``report.failed`` / ``report.errors``). ``on_progress``
    receives (index, total, uid) before each request so the window can
    update its progress bar.
    """
    mb = str(login).lower().strip()
    report = ClassifyReport(mailbox=mb)
    if client is None:
        llm = getattr(config, "llm", None)
        client = LlmClient(
            llm.base_url,
            llm.model,
            llm.api_key,
            timeout_seconds=llm.timeout_seconds,
            max_text_length=llm.max_text_length,
        )
    messages = store.get_messages(mb, category="") if only_new else store.get_messages(mb)
    total = len(messages)
    for index, row in enumerate(messages):
        uid = str(row.get("uid", ""))
        if on_progress is not None:
            try:
                on_progress(index, total, uid)
            except Exception:
                pass
        try:
            result = classify_message(client, row)
        except (LlmError, ClassificationError) as e:
            report.failed += 1
            report.errors.append(f"{uid}: {e}")
            continue
        store.set_classification(mb, uid, result.category, str(result.severity))
        report.analyzed += 1
    if on_progress is not None:
        try:
            on_progress(total, total, "")
        except Exception:
            pass
    return report
