"""A minimal HTTP stub of an OpenAI-compatible LLM endpoint for tests.

Answers the two requests the client of step 12 makes:

- ``GET /models`` -- the connection test (healthcheck);
- ``POST /chat/completions`` -- one chat-completions answer.

The stub listens on 127.0.0.1 and a free port chosen by the OS and
serves in a background thread (``ThreadingHTTPServer``). The test
controls the behaviour through public attributes:

- ``mode``: ``"ok"`` (default), ``"http-error"`` (HTTP 500 on every
  request), ``"bad-json"`` (HTTP 200 with a non-JSON body) or
  ``"slow"`` (sleeps ``delay`` seconds before answering -- for
  timeout tests);
- ``chat_content``: the ``content`` of the chat answer (a strict-JSON
  classification by default);
- ``chat_responses``: optional list used one by one and then repeated
  (``chat_content`` is used when empty);
- ``chat_requests`` / ``models_requests``: every received request is
  logged here (method, path and the parsed JSON body), so tests can
  count requests and inspect the prompt text.
"""

from __future__ import annotations

import json
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any, Optional

DEFAULT_CLASSIFICATION = {
    "category": "error",
    "severity": 3,
    "signature": "PUMP-P101",
    "summary": "Аварийная остановка насоса P-101",
}


class _Handler(BaseHTTPRequestHandler):
    """Serves /models and /chat/completions from the owning stub."""

    server_version = "LlmStub/1.0"

    # no test logging output
    def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
        pass

    @property
    def stub(self) -> "LlmStub":
        return self.server.stub  # type: ignore[attr-defined]

    def _apply_mode(self) -> bool:
        """Shared failure modes; True when the request was answered."""
        if self.stub.mode == "slow" and self.stub.delay > 0:
            time.sleep(self.stub.delay)
        if self.stub.mode == "http-error":
            self._send(500, b'{"error": "stub failure"}')
            return True
        if self.stub.mode == "bad-json":
            self._send(200, "это не JSON {".encode("utf-8"))
            return True
        return False

    def _send(self, code: int, body: bytes) -> None:
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _read_body(self) -> dict:
        length = int(self.headers.get("Content-Length") or 0)
        raw = self.rfile.read(length) if length else b""
        try:
            data = json.loads(raw.decode("utf-8"))
        except ValueError:
            data = {}
        return data if isinstance(data, dict) else {}

    def do_GET(self) -> None:  # noqa: N802 - http.server API
        if self.stub._is_models_path(self.path):
            self.stub.models_requests.append({"path": self.path})
            if self._apply_mode():
                return
            body = {"object": "list", "data": [{"id": "stub-model"}]}
            self._send(200, json.dumps(body).encode("utf-8"))
            return
        self._send(404, b'{"error": "not found"}')

    def do_POST(self) -> None:  # noqa: N802 - http.server API
        if not self.stub._is_chat_path(self.path):
            self._send(404, b'{"error": "not found"}')
            return
        data = self._read_body()
        self.stub.chat_requests.append({"path": self.path, "body": data})
        if self._apply_mode():
            return
        content = self.stub._next_chat_content()
        answer = {
            "id": "chatcmpl-stub",
            "object": "chat.completion",
            "model": "stub-model",
            "choices": [
                {
                    "index": 0,
                    "message": {"role": "assistant", "content": content},
                    "finish_reason": "stop",
                }
            ],
        }
        self._send(200, json.dumps(answer, ensure_ascii=False).encode("utf-8"))


class LlmStub:
    """HTTP stub of an OpenAI-compatible endpoint on 127.0.0.1 and a free port.

    Usage::

        stub = LlmStub()
        stub.start()
        try:
            client = LlmClient(stub.base_url, "stub-model", timeout_seconds=5)
            client.healthcheck()
        finally:
            stub.stop()
    """

    def __init__(self) -> None:
        self.mode = "ok"
        self.delay = 0.0
        self.chat_content = json.dumps(DEFAULT_CLASSIFICATION, ensure_ascii=False)
        self.chat_responses: list[str] = []
        self.chat_requests: list[dict] = []
        self.models_requests: list[dict] = []
        self._server: Optional[ThreadingHTTPServer] = None
        self._thread: Optional[threading.Thread] = None
        self._port = 0

    # -- lifecycle -----------------------------------------------------

    @property
    def host(self) -> str:
        return "127.0.0.1"

    @property
    def port(self) -> int:
        return self._port

    @property
    def base_url(self) -> str:
        """OpenAI-compatible API root (ends with /v1)."""
        return f"http://{self.host}:{self._port}/v1"

    def start(self) -> None:
        """Start the stub in a background thread."""
        if self._thread is not None:
            raise RuntimeError("LLM stub is already running")
        server = ThreadingHTTPServer((self.host, 0), _Handler)
        server.daemon_threads = True
        server.stub = self  # type: ignore[attr-defined]
        self._server = server
        self._port = server.server_address[1]
        thread = threading.Thread(target=server.serve_forever, name="llm-stub", daemon=True)
        thread.start()
        self._thread = thread

    def stop(self) -> None:
        """Stop the stub (hanging slow requests are dropped)."""
        server = self._server
        thread = self._thread
        if server is not None:
            server.shutdown()
            server.server_close()
        if thread is not None:
            thread.join(timeout=5.0)
        self._server = None
        self._thread = None

    # -- internals ------------------------------------------------------

    def _is_models_path(self, path: str) -> bool:
        return path.split("?")[0].rstrip("/").endswith("/models")

    def _is_chat_path(self, path: str) -> bool:
        return path.split("?")[0].rstrip("/").endswith("/chat/completions")

    def _next_chat_content(self) -> str:
        if self.chat_responses:
            content = self.chat_responses[len(self.chat_requests) - 1]
            return content if isinstance(content, str) else json.dumps(content)
        return self.chat_content

    # -- helpers for tests ----------------------------------------------

    def user_texts(self) -> list[str]:
        """The "user" message texts of all chat requests."""
        texts: list[str] = []
        for request in self.chat_requests:
            for message in request["body"].get("messages", []):
                if isinstance(message, dict) and message.get("role") == "user":
                    texts.append(str(message.get("content", "")))
        return texts
