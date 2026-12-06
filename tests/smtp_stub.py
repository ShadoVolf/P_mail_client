"""A minimal asyncio SMTP server for tests (RFC 5321 subset).

Implements exactly the behaviour of the P_Mail server built on
aiosmtpd (mail_server/smtp_server.py): EHLO/HELO with an AUTH
advertisement, AUTH PLAIN (credentials in the initial response)
and AUTH LOGIN (two base64 prompts), MAIL FROM, RCPT TO, DATA,
RSET, NOOP, QUIT. The reply codes mirror the server as well:
530 when authentication is required but missing, 535 for invalid
credentials, 504 for an unsupported AUTH mechanism, 550 for an
unknown recipient. Accepted messages are stored and can be
inspected by the tests.

The stub listens on 127.0.0.1 and a free port chosen by the OS
(port 0), started in a background thread with its own asyncio
loop. It is safe to start and stop several stubs in one test run.
"""

from __future__ import annotations

import asyncio
from concurrent.futures import Future
from dataclasses import dataclass
from email import policy
from email.message import EmailMessage
from email.parser import BytesParser
import threading

_MAX_LINE_BYTES = 8192

_B64_USERNAME_PROMPT = "VXNlcm5hbWU6"  # base64("Username:")
_B64_PASSWORD_PROMPT = "UGFzc3dvcmQ6"  # base64("Password:")


@dataclass(frozen=True)
class ReceivedMessage:
    """One message accepted by the stub (the DATA payload).

    ``sender``/``recipient`` are the SMTP envelope addresses,
    ``raw`` are the submitted octets and ``message`` is the parsed
    EmailMessage (headers and decoded body).
    """

    sender: str
    recipient: str
    raw: bytes
    message: EmailMessage


def _envelope_address(prefix: str, argument: str) -> str:
    """Extract the address from "FROM:<a@b> PARAM" / "TO:<a@b>"."""
    rest = argument[len(prefix) :].lstrip()
    if rest.startswith(":"):
        rest = rest[1:].lstrip()
    return _parse_address(rest)


def _parse_address(text: str) -> str:
    """Extract one address from "<a@b> PARAM" or a bare "a@b"."""
    text = text.strip()
    if text.startswith("<"):
        end = text.find(">")
        if end != -1:
            return text[1:end]
        return text[1:]
    return text.split()[0] if text.split() else ""


def _dot_unstuff(lines: list[bytes]) -> bytes:
    """Join DATA lines back into raw message bytes (RFC 5321 4.5.2)."""
    out = bytearray()
    for line in lines:
        if line.startswith(b".."):
            line = line[1:]
        out.extend(line)
        out.extend(b"\r\n")
    return bytes(out)


class _StubSession:
    """State machine for one connected test client."""

    def __init__(
        self,
        stub: "SmtpStub",
        reader: asyncio.StreamReader,
        writer: asyncio.StreamWriter,
    ) -> None:
        self._stub = stub
        self._reader = reader
        self._writer = writer
        self._authenticated = False
        self._auth_stage: str | None = None  # None | "plain-blob" | "login-user" | "login-pass"
        self._login_candidate = ""
        self._envelope_from = ""
        self._envelope_to: list[str] = []
        self._data_lines: list[bytes] | None = None  # not None inside DATA

    async def _send_line(self, line: str) -> None:
        self._writer.write((line + "\r\n").encode("utf-8"))
        await self._writer.drain()

    async def run(self) -> None:
        """Serve commands until QUIT or disconnect."""
        try:
            await self._send_line("220 stub SMTP ready")
            while True:
                raw_line = await self._reader.readline()
                if not raw_line:
                    break
                if len(raw_line) > _MAX_LINE_BYTES:
                    await self._send_line("500 5.5.2 Line too long")
                    continue
                line = raw_line.rstrip(b"\r\n").decode("utf-8", "replace")
                if self._data_lines is not None:
                    await self._handle_data_line(line.encode("utf-8"))
                    continue
                # A pending AUTH prompt is answered by a bare base64
                # line without any command word -- an empty line is the
                # base64 of an empty password/user and must be answered
                # (a real server never stays silent on it).
                if self._auth_stage is not None:
                    await self._auth_answer(line)
                    continue
                if not line.strip():
                    # Outside the AUTH dialog an empty line is a syntax
                    # error; silently ignoring it would hang the client.
                    await self._send_line("500 5.5.2 Empty command")
                    continue
                should_quit = await self._dispatch(line)
                if should_quit:
                    break
        except (ConnectionResetError, BrokenPipeError, asyncio.IncompleteReadError):
            pass
        except asyncio.CancelledError:
            raise
        finally:
            try:
                self._writer.close()
                await self._writer.wait_closed()
            except OSError:
                pass

    # -- command dispatch --------------------------------------------------

    async def _dispatch(self, line: str) -> bool:
        """Handle one command line. Return True when the session should close."""
        parts = line.split()
        cmd = parts[0].upper()
        argument = line[len(parts[0]) :].strip()

        if cmd == "QUIT":
            await self._send_line("221 bye")
            return True
        if cmd == "NOOP":
            await self._send_line("250 OK")
            return False
        if cmd == "RSET":
            self._reset_envelope()
            await self._send_line("250 OK")
            return False
        if cmd in ("EHLO", "HELO"):
            await self._handle_ehlo(cmd, argument)
            return False
        if cmd == "AUTH":
            await self._handle_auth(argument)
            return False
        if cmd == "MAIL":
            await self._handle_mail(argument)
            return False
        if cmd == "RCPT":
            await self._handle_rcpt(argument)
            return False
        if cmd == "DATA":
            await self._handle_data()
            return False
        await self._send_line("500 5.5.2 Unknown command")
        return False

    def _reset_envelope(self) -> None:
        self._envelope_from = ""
        self._envelope_to = []
        self._auth_stage = None

    async def _handle_ehlo(self, cmd: str, argument: str) -> None:
        hostname = argument.split()[0] if argument.split() else "client"
        if cmd == "HELO":
            await self._send_line(f"250 stub greets {hostname}")
            return
        mechanisms = " ".join(self._stub.auth_mechanisms) or "LOGIN"
        await self._send_line(f"250-stub greets {hostname}")
        await self._send_line(f"250-AUTH {mechanisms}")
        await self._send_line("250 8BITMIME SMTPUTF8")

    # -- AUTH ---------------------------------------------------------------

    def _credentials_ok(self, login: str, password: str) -> bool:
        """The stub rules mirror the server: an empty configured
        password accepts any password (open mailbox)."""
        if self._stub.user != login:
            return False
        return self._stub.password == "" or self._stub.password == password

    async def _auth_answer(self, line: str) -> None:
        """Feed a bare base64 answer into the pending AUTH dialog."""
        blob = line.strip()
        if not blob:
            self._auth_stage = None
            await self._send_line("501 5.5.2 Empty authentication response")
            return
        if self._auth_stage == "plain-blob":
            await self._auth_plain_blob(blob)
        else:
            await self._auth_login_step(blob)

    async def _finish_auth(self, login: str, password: str) -> None:
        if self._credentials_ok(login, password):
            self._authenticated = True
            self._auth_stage = None
            await self._send_line("235 2.7.0 Authentication successful")
        else:
            self._auth_stage = None
            await self._send_line("535 5.7.8 Authentication credentials invalid")

    async def _handle_auth(self, argument: str) -> None:
        if self._authenticated:
            await self._send_line("503 5.5.1 Already authenticated")
            return
        parts = argument.split()
        if not parts:
            await self._send_line("501 5.5.4 AUTH requires a mechanism")
            return
        mechanism = parts[0].upper()
        initial = parts[1] if len(parts) > 1 else None

        if mechanism == "PLAIN":
            if "PLAIN" not in self._stub.auth_mechanisms:
                await self._send_line("504 5.5.4 Unrecognized authentication type")
                return
            if initial is None:
                # Two-step PLAIN: the client sends the blob on the next line.
                await self._send_line("334 ")
                self._auth_stage = "plain-blob"
                return
            await self._auth_plain_blob(initial)
            return

        if mechanism == "LOGIN":
            if "LOGIN" not in self._stub.auth_mechanisms:
                await self._send_line("504 5.5.4 Unrecognized authentication type")
                return
            if initial is not None:
                # Non-standard clients may push the login right away.
                await self._auth_login_step(initial)
                return
            await self._send_line(f"334 {_B64_USERNAME_PROMPT}")
            self._auth_stage = "login-user"
            return

        await self._send_line("504 5.5.4 Unrecognized authentication type")

    async def _auth_plain_blob(self, blob: str) -> None:
        import base64

        try:
            decoded = base64.b64decode(blob, validate=True)
            parts = decoded.split(b"\x00")
            if len(parts) != 3:
                raise ValueError("malformed PLAIN blob")
            _authzid, login, password = parts
            await self._finish_auth(
                login.decode("utf-8", "replace"), password.decode("utf-8", "replace")
            )
        except Exception:
            self._auth_stage = None
            await self._send_line("501 5.5.2 Cannot decode response")

    async def _auth_login_step(self, blob: str) -> None:
        import base64

        try:
            decoded = base64.b64decode(blob, validate=True).decode("utf-8", "replace")
        except Exception:
            self._auth_stage = None
            await self._send_line("501 5.5.2 Cannot decode response")
            return
        if self._auth_stage == "login-user":
            self._login_candidate = decoded
            self._auth_stage = "login-pass"
            await self._send_line(f"334 {_B64_PASSWORD_PROMPT}")
            return
        if self._auth_stage == "login-pass":
            await self._finish_auth(self._login_candidate, decoded)
            return
        # A LOGIN response without a preceding prompt.
        self._login_candidate = decoded
        self._auth_stage = "login-pass"
        await self._send_line(f"334 {_B64_PASSWORD_PROMPT}")

    # -- envelope -----------------------------------------------------------

    async def _handle_mail(self, argument: str) -> None:
        if not argument.upper().startswith("FROM"):
            await self._send_line("501 5.5.4 Syntax: MAIL FROM:<address>")
            return
        if self._stub.require_auth and not self._authenticated:
            await self._send_line("530 5.7.0 Authentication required")
            return
        self._envelope_from = _envelope_address("FROM", argument)
        await self._send_line("250 OK")

    async def _handle_rcpt(self, argument: str) -> None:
        if not argument.upper().startswith("TO"):
            await self._send_line("501 5.5.4 Syntax: RCPT TO:<address>")
            return
        if not self._envelope_from:
            await self._send_line("503 5.5.1 Need MAIL command first")
            return
        address = _envelope_address("TO", argument)
        if address.lower() in self._stub.reject_recipients:
            await self._send_line("550 5.1.1 No such user")
            return
        self._envelope_to.append(address)
        await self._send_line("250 OK")

    async def _handle_data(self) -> None:
        if not self._envelope_to:
            await self._send_line("503 5.5.1 Need RCPT command first")
            return
        self._data_lines = []
        await self._send_line("354 End data with <CR><LF>.<CR><LF>")

    async def _handle_data_line(self, line: bytes) -> None:
        """Consume one DATA payload line; reply 250 at the terminator."""
        assert self._data_lines is not None
        if line == b".":
            raw = _dot_unstuff(self._data_lines)
            self._data_lines = None
            for recipient in self._envelope_to:
                self._stub.store(self._envelope_from, recipient, raw)
            self._reset_envelope()
            await self._send_line("250 Message accepted for delivery")
            return
        self._data_lines.append(line)


class SmtpStub:
    """Asyncio SMTP test server on 127.0.0.1 and a free port.

    Usage::

        stub = SmtpStub(require_auth=True, user="errors", password="s")
        stub.start()
        try:
            ...  # send to stub.host:stub.port
            assert stub.messages[0].subject == "..."
        finally:
            stub.stop()

    ``require_auth`` makes the stub answer 530 to MAIL FROM until a
    successful AUTH. ``auth_mechanisms`` controls the EHLO
    advertisement; removing "PLAIN" forces the client onto the AUTH
    LOGIN fallback. ``reject_recipients`` lists envelope addresses
    that are refused with 550 (like the server's "no such user").
    """

    def __init__(
        self,
        *,
        require_auth: bool = False,
        auth_mechanisms: tuple[str, ...] = ("PLAIN", "LOGIN"),
        user: str = "errors",
        password: str = "secret",
        reject_recipients: frozenset[str] = frozenset(),
    ) -> None:
        self.require_auth = require_auth
        self.auth_mechanisms = tuple(
            mechanism.upper() for mechanism in auth_mechanisms
        )
        self.user = user
        self.password = password
        self.reject_recipients = {address.lower() for address in reject_recipients}
        self.messages: list[ReceivedMessage] = []
        self._loop: asyncio.AbstractEventLoop | None = None
        self._thread: threading.Thread | None = None
        self._server: asyncio.Server | None = None
        self._tasks: set[asyncio.Task[None]] = set()
        self._port = 0

    @property
    def host(self) -> str:
        """The host the stub listens on."""
        return "127.0.0.1"

    @property
    def port(self) -> int:
        """The port the stub listens on."""
        return self._port

    def store(self, sender: str, recipient: str, raw: bytes) -> None:
        """Store one accepted DATA payload (called by the session)."""
        message = BytesParser(policy=policy.default).parsebytes(raw)
        self.messages.append(
            ReceivedMessage(
                sender=sender, recipient=recipient, raw=raw, message=message
            )
        )

    def reset(self) -> None:
        """Drop all stored messages."""
        self.messages.clear()

    def _client_connected(
        self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter
    ) -> None:
        session = _StubSession(self, reader, writer)
        task = asyncio.create_task(session.run())
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

    def start(self) -> None:
        """Start the stub in a background asyncio thread."""
        if self._thread is not None:
            raise RuntimeError("SMTP stub is already running")

        ready: Future[int] = Future()

        def _thread_main() -> None:
            loop = asyncio.new_event_loop()
            asyncio.set_event_loop(loop)
            self._loop = loop
            try:
                server = loop.run_until_complete(
                    asyncio.start_server(
                        self._client_connected, host="127.0.0.1", port=0
                    )
                )
            except Exception as exc:
                ready.set_exception(exc)
                loop.close()
                self._loop = None
                return

            self._server = server
            bound_port = server.sockets[0].getsockname()[1] if server.sockets else 0
            ready.set_result(bound_port)

            try:
                loop.run_forever()
            finally:
                pending = list(self._tasks)
                for task in pending:
                    task.cancel()
                if pending:
                    loop.run_until_complete(
                        asyncio.gather(*pending, return_exceptions=True)
                    )
                server.close()
                loop.run_until_complete(server.wait_closed())
                loop.close()

        thread = threading.Thread(target=_thread_main, name="smtp-stub", daemon=True)
        self._thread = thread
        thread.start()
        try:
            self._port = ready.result(timeout=5.0)
        except Exception:
            self._thread = None
            thread.join(timeout=2.0)
            raise

    def stop(self) -> None:
        """Stop the stub and wait for the background loop to exit."""
        if self._thread is None:
            return
        loop = self._loop
        thread = self._thread
        if loop is not None and not loop.is_closed():
            loop.call_soon_threadsafe(loop.stop)
        thread.join(timeout=5.0)
        self._thread = None
        self._loop = None
        self._server = None
        self._tasks.clear()
