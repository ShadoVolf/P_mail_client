"""OpenAI-compatible LLM client over requests (plan.md, step 12).

The client talks to the same kind of endpoint as the ``llm`` section
of the P_Mail server configuration: ``base_url`` points at the
OpenAI-compatible API root (for example ``http://127.0.0.1:1234/v1``),
``model`` names the chat model, ``api_key`` is sent as a bearer token
when set. ``healthcheck`` asks ``GET /models`` for a cheap connection
test; ``chat`` submits a chat-completions request and returns the
content of the first choice.

Every failure is reported as :class:`LlmError` with a readable
message: non-200 answers (with the HTTP code), timeouts, network
problems and broken JSON. The API key never appears in a raised
message.
"""

from __future__ import annotations

from typing import Any, Optional, Sequence

import requests

DEFAULT_TIMEOUT_SECONDS = 30
DEFAULT_MAX_TEXT_LENGTH = 4000


class LlmError(Exception):
    """Raised when the LLM endpoint is unreachable or answers badly.

    The message is readable (HTTP code, timeout, JSON problem) and
    never contains the API key.
    """


class LlmClient:
    """A small chat-completions client for one OpenAI-compatible endpoint.

    Typical use::

        client = LlmClient("http://127.0.0.1:1234/v1", "local-model")
        client.healthcheck()                      # raises LlmError on failure
        answer = client.chat([{"role": "user", "content": "ping"}])
    """

    def __init__(
        self,
        base_url: str,
        model: str,
        api_key: str = "",
        timeout_seconds: int | float = DEFAULT_TIMEOUT_SECONDS,
        max_text_length: int = DEFAULT_MAX_TEXT_LENGTH,
    ) -> None:
        base = str(base_url or "").strip().rstrip("/")
        if not base:
            raise LlmError("base_url must not be empty")
        self._base_url = base
        self._model = str(model or "").strip()
        if not self._model:
            raise LlmError("model must not be empty")
        self._api_key = str(api_key or "")
        self._timeout = float(timeout_seconds)
        if self._timeout <= 0:
            raise LlmError(f"timeout_seconds must be > 0, got {timeout_seconds}")
        self._max_text_length = int(max_text_length)

    # -- introspection ----------------------------------------------

    @property
    def base_url(self) -> str:
        """API root, without a trailing slash."""
        return self._base_url

    @property
    def model(self) -> str:
        """Configured chat model."""
        return self._model

    @property
    def timeout_seconds(self) -> float:
        """Request timeout in seconds."""
        return self._timeout

    @property
    def max_text_length(self) -> int:
        """Text length limit used by the classification prompt."""
        return self._max_text_length

    # -- internals ---------------------------------------------------

    def _headers(self) -> dict[str, str]:
        headers = {"Content-Type": "application/json"}
        if self._api_key:
            headers["Authorization"] = f"Bearer {self._api_key}"
        return headers

    def _request(
        self, method: str, path: str, *, payload: Optional[dict] = None
    ) -> Any:
        """One HTTP request; raises LlmError on every known failure."""
        url = f"{self._base_url}{path}"
        try:
            response = requests.request(
                method,
                url,
                json=payload,
                headers=self._headers(),
                timeout=self._timeout,
            )
        except requests.Timeout as e:
            raise LlmError(
                f"LLM {url}: превышено время ожидания ({self._timeout:g} с)"
            ) from e
        except requests.RequestException as e:
            raise LlmError(f"LLM {url}: {type(e).__name__}: {e}") from e
        if response.status_code != 200:
            raise LlmError(
                f"LLM {url}: HTTP {response.status_code} {response.text[:120].strip()!r}"
            )
        try:
            return response.json()
        except ValueError as e:
            raise LlmError(f"LLM {url}: ответ не является корректным JSON") from e

    # -- public API ---------------------------------------------------

    def healthcheck(self) -> str:
        """Test the connection (``GET /models``).

        Returns a readable success text and raises :class:`LlmError`
        when the endpoint is unreachable, answers with a non-200 code
        or returns broken JSON.
        """
        data = self._request("GET", "/models")
        if not isinstance(data, dict):
            raise LlmError("LLM /models: ответ не является объектом JSON")
        models = data.get("data")
        count = len(models) if isinstance(models, list) else 0
        names = ", ".join(
            str(item.get("id"))
            for item in models[:5]
            if isinstance(item, dict) and item.get("id")
        ) if count else ""
        text = f"соединение установлено (моделей: {count}"
        if names:
            text += f": {names}"
        return text + ")"

    def chat(
        self, messages: Sequence[dict], *, temperature: float = 0.0
    ) -> str:
        """Send one chat-completions request; return the assistant text.

        ``messages`` is the OpenAI message list (role/content dicts).
        Raises :class:`LlmError` when the request fails, the answer is
        not 200 / not JSON or contains no choice with content.
        """
        payload: dict[str, Any] = {
            "model": self._model,
            "messages": [dict(m) for m in messages],
            "temperature": float(temperature),
        }
        data = self._request("POST", "/chat/completions", payload=payload)
        if not isinstance(data, dict):
            raise LlmError("LLM /chat/completions: ответ не является объектом JSON")
        choices = data.get("choices")
        if not isinstance(choices, list) or not choices:
            raise LlmError("LLM /chat/completions: ответ без choices")
        message = choices[0].get("message") if isinstance(choices[0], dict) else None
        content = message.get("content") if isinstance(message, dict) else None
        if not isinstance(content, str):
            raise LlmError("LLM /chat/completions: ответ без текста сообщения")
        return content
