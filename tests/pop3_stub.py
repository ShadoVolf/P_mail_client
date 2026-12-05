"""A minimal asyncio POP3 server for tests (RFC 1939 subset).

Implements exactly the command set of the P_Mail server
(mail_server/pop3_server.py): USER, PASS, STAT, LIST, UIDL, RETR,
TOP, DELE, RSET, NOOP, QUIT and CAPA. The access rules mirror the
server as well: USER must address an existing mailbox; PASS must
match the mailbox password, except that an open mailbox (empty
password) accepts any password. Deletions are committed on QUIT
(UPDATE state) only; a dropped connection leaves the mailbox
untouched.

The stub listens on 127.0.0.1 and a free port chosen by the OS
(port 0), started in a background thread with its own asyncio
loop. It is safe to start and stop several stubs in one test run.
"""

from __future__ import annotations

import asyncio
from concurrent.futures import Future
from dataclasses import dataclass, field
import threading

_MAX_LINE_BYTES = 8192


def _byte_stuff(lines: list[bytes]) -> bytes:
    """Encode message lines with RFC 1939 dot-stuffing and terminator."""
    out = bytearray()
    for line in lines:
        if line.startswith(b"."):
            out.extend(b".")
        out.extend(line)
        out.extend(b"\r\n")
    out.extend(b".\r\n")
    return bytes(out)


def _split_message_lines(raw: bytes) -> list[bytes]:
    """Split raw message bytes into lines without trailing CRLF/LF."""
    if not raw:
        return []
    normalized = raw.replace(b"\r\n", b"\n")
    lines = normalized.split(b"\n")
    if lines and lines[-1] == b"":
        lines.pop()
    return lines


def _extract_top_lines(raw: bytes, body_limit: int) -> list[bytes]:
    """Return headers, the separator line and up to ``body_limit`` body lines."""
    lines = _split_message_lines(raw)
    try:
        sep_index = lines.index(b"")
    except ValueError:
        return lines
    headers = lines[:sep_index]
    body = lines[sep_index + 1 : sep_index + 1 + body_limit]
    return headers + [b""] + body


def _parse_int(text: str) -> int | None:
    """Parse a non-negative base-10 integer, or return None."""
    if not text or not text.isdigit():
        return None
    return int(text)


@dataclass
class StubMailbox:
    """One stub mailbox: login, password and messages (uid, raw bytes)."""

    login: str
    password: str = ""
    messages: list[tuple[str, bytes]] = field(default_factory=list)

    def add(self, uid: str, raw: bytes) -> None:
        """Append one message to the mailbox."""
        self.messages.append((uid, raw))


class _StubSession:
    """State machine for one connected test client (RFC 1939)."""

    def __init__(
        self,
        stub: "Pop3Stub",
        reader: asyncio.StreamReader,
        writer: asyncio.StreamWriter,
    ) -> None:
        self._stub = stub
        self._reader = reader
        self._writer = writer
        self._state = "AUTHORIZATION"
        self._pending: StubMailbox | None = None
        self._mailbox: StubMailbox | None = None
        self._entries: list[tuple[str, int]] = []
        self._deleted: set[int] = set()

    async def _send_line(self, line: str) -> None:
        self._writer.write((line + "\r\n").encode("ascii"))
        await self._writer.drain()

    async def _send_ok(self, text: str = "") -> None:
        await self._send_line(f"+OK {text}" if text else "+OK")

    async def _send_err(self, text: str) -> None:
        await self._send_line(f"-ERR {text}")

    async def _send_multiline(self, header: str, lines: list[bytes]) -> None:
        self._writer.write((header + "\r\n").encode("ascii"))
        self._writer.write(_byte_stuff(lines))
        await self._writer.drain()

    def _active_entries(self) -> list[tuple[int, str, int]]:
        """[(msg_num, uid, size)] excluding messages marked deleted."""
        return [
            (index, uid, size)
            for index, (uid, size) in enumerate(self._entries, start=1)
            if index not in self._deleted
        ]

    def _resolve_msg(self, arg: str) -> tuple[int, str, int] | None:
        """(msg_num, uid, size) if valid and not deleted, else None."""
        num = _parse_int(arg)
        if num is None or num < 1 or num > len(self._entries):
            return None
        if num in self._deleted:
            return None
        uid, size = self._entries[num - 1]
        return num, uid, size

    async def run(self) -> None:
        """Serve commands until QUIT or disconnect."""
        try:
            await self._send_ok("POP3 stub ready")
            while True:
                raw_line = await self._reader.readline()
                if not raw_line:
                    break
                if len(raw_line) > _MAX_LINE_BYTES:
                    await self._send_err("line too long")
                    continue
                line = raw_line.rstrip(b"\r\n").decode("utf-8", "replace")
                if not line.strip():
                    await self._send_err("empty command")
                    continue
                parts = line.split()
                cmd = parts[0].upper()
                should_quit = await self._dispatch(cmd, line, parts[1:])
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

    async def _dispatch(self, cmd: str, raw_line: str, args: list[str]) -> bool:
        """Handle one POP3 command. Return True when the session should close."""
        if cmd == "CAPA":
            await self._send_multiline(
                "+OK capability list follows", [b"USER", b"TOP", b"UIDL"]
            )
            return False

        if cmd == "QUIT":
            await self._handle_quit()
            return True

        if self._state == "AUTHORIZATION":
            if cmd == "USER":
                await self._handle_user(args)
            elif cmd == "PASS":
                await self._handle_pass(raw_line)
            else:
                await self._send_err(f"command {cmd} not valid in AUTHORIZATION state")
            return False

        # TRANSACTION state
        if cmd == "STAT":
            await self._handle_stat(args)
        elif cmd == "LIST":
            await self._handle_list(args)
        elif cmd == "UIDL":
            await self._handle_uidl(args)
        elif cmd == "RETR":
            await self._handle_retr(args)
        elif cmd == "TOP":
            await self._handle_top(args)
        elif cmd == "DELE":
            await self._handle_dele(args)
        elif cmd == "RSET":
            await self._handle_rset(args)
        elif cmd == "NOOP":
            await self._send_ok()
        else:
            await self._send_err(f"unknown or invalid command {cmd}")
        return False

    async def _handle_user(self, args: list[str]) -> None:
        if len(args) != 1 or not args[0]:
            self._pending = None
            await self._send_err("usage: USER <login>")
            return
        mailbox = self._stub.mailboxes.get(args[0].lower())
        if mailbox is None:
            self._pending = None
            await self._send_err("no such mailbox")
            return
        self._pending = mailbox
        await self._send_ok(f"user {mailbox.login} accepted")

    async def _handle_pass(self, raw_line: str) -> None:
        mailbox = self._pending
        if mailbox is None:
            await self._send_err("send USER first")
            return
        # Extract everything after "PASS " verbatim so passwords with spaces work.
        if len(raw_line) >= 5 and raw_line[4] == " ":
            password = raw_line[5:]
        else:
            password = ""
        # An open mailbox (empty password) accepts any password.
        if mailbox.password != "" and password != mailbox.password:
            self._pending = None
            await self._send_err("invalid password")
            return
        self._mailbox = mailbox
        self._entries = [(uid, len(raw)) for uid, raw in mailbox.messages]
        self._deleted = set()
        self._state = "TRANSACTION"
        await self._send_ok(f"logged in ({len(self._entries)} messages)")

    async def _handle_stat(self, args: list[str]) -> None:
        if args:
            await self._send_err("STAT takes no arguments")
            return
        active = self._active_entries()
        total_size = sum(size for _, _, size in active)
        await self._send_ok(f"{len(active)} {total_size}")

    async def _handle_list(self, args: list[str]) -> None:
        if not args:
            active = self._active_entries()
            total_size = sum(size for _, _, size in active)
            lines = [f"{num} {size}".encode("ascii") for num, _, size in active]
            await self._send_multiline(
                f"+OK {len(active)} messages ({total_size} octets)", lines
            )
            return
        if len(args) != 1:
            await self._send_err("usage: LIST [msg]")
            return
        resolved = self._resolve_msg(args[0])
        if resolved is None:
            await self._send_err("no such message")
            return
        num, _, size = resolved
        await self._send_ok(f"{num} {size}")

    async def _handle_uidl(self, args: list[str]) -> None:
        if not args:
            lines = [f"{num} {uid}".encode("ascii") for num, uid, _ in self._active_entries()]
            await self._send_multiline("+OK", lines)
            return
        if len(args) != 1:
            await self._send_err("usage: UIDL [msg]")
            return
        resolved = self._resolve_msg(args[0])
        if resolved is None:
            await self._send_err("no such message")
            return
        num, uid, _ = resolved
        await self._send_ok(f"{num} {uid}")

    async def _handle_retr(self, args: list[str]) -> None:
        if len(args) != 1:
            await self._send_err("usage: RETR <msg>")
            return
        resolved = self._resolve_msg(args[0])
        if resolved is None or self._mailbox is None:
            await self._send_err("no such message")
            return
        _, uid, _ = resolved
        raw = self._stub.message(self._mailbox.login, uid)
        if raw is None:
            await self._send_err("message not found")
            return
        await self._send_multiline(f"+OK {len(raw)} octets", _split_message_lines(raw))

    async def _handle_top(self, args: list[str]) -> None:
        if len(args) != 2:
            await self._send_err("usage: TOP <msg> <lines>")
            return
        resolved = self._resolve_msg(args[0])
        if resolved is None or self._mailbox is None:
            await self._send_err("no such message")
            return
        body_limit = _parse_int(args[1])
        if body_limit is None:
            await self._send_err("invalid line count")
            return
        _, uid, _ = resolved
        raw = self._stub.message(self._mailbox.login, uid)
        if raw is None:
            await self._send_err("message not found")
            return
        await self._send_multiline(
            "+OK top of message follows", _extract_top_lines(raw, body_limit)
        )

    async def _handle_dele(self, args: list[str]) -> None:
        if len(args) != 1:
            await self._send_err("usage: DELE <msg>")
            return
        num = _parse_int(args[0])
        if num is None or num < 1 or num > len(self._entries):
            await self._send_err("no such message")
            return
        if num in self._deleted:
            await self._send_err(f"message {num} already deleted")
            return
        self._deleted.add(num)
        await self._send_ok(f"message {num} deleted")

    async def _handle_rset(self, args: list[str]) -> None:
        if args:
            await self._send_err("RSET takes no arguments")
            return
        self._deleted.clear()
        total_size = sum(size for _, size in self._entries)
        await self._send_ok(
            f"maildrop has {len(self._entries)} messages ({total_size} octets)"
        )

    async def _handle_quit(self) -> None:
        if self._state == "TRANSACTION" and self._mailbox is not None:
            if self._deleted:
                uids = [self._entries[num - 1][0] for num in sorted(self._deleted)]
                self._stub.delete_messages(self._mailbox.login, uids)
        await self._send_ok("bye")


class Pop3Stub:
    """Asyncio POP3 test server on 127.0.0.1 and a free port.

    Usage::

        stub = Pop3Stub()
        stub.add_mailbox("errors", "")            # open mailbox
        stub.add_mailbox("lazurit", "secret")     # closed mailbox
        stub.add_message("errors", "uid-1", raw)
        stub.start()
        try:
            ...                                   # talk to stub.host:stub.port
        finally:
            stub.stop()
    """

    def __init__(self) -> None:
        self.mailboxes: dict[str, StubMailbox] = {}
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

    def add_mailbox(self, login: str, password: str = "") -> StubMailbox:
        """Create a mailbox; an empty password means an open mailbox."""
        mailbox = StubMailbox(login=login.lower(), password=password)
        self.mailboxes[mailbox.login] = mailbox
        return mailbox

    def add_message(self, login: str, uid: str, raw: bytes) -> None:
        """Append one message (uid, raw bytes) to the mailbox."""
        self.mailboxes[login.lower()].add(uid, raw)

    def message(self, login: str, uid: str) -> bytes | None:
        """Raw bytes of one message by uid, or None."""
        for msg_uid, raw in self.mailboxes[login.lower()].messages:
            if msg_uid == uid:
                return raw
        return None

    def delete_messages(self, login: str, uids: list[str]) -> list[str]:
        """Physically remove the messages with the given uids (QUIT)."""
        mailbox = self.mailboxes[login.lower()]
        wanted = set(uids)
        removed = [uid for uid, _ in mailbox.messages if uid in wanted]
        mailbox.messages[:] = [
            (uid, raw) for uid, raw in mailbox.messages if uid not in wanted
        ]
        return removed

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
            raise RuntimeError("POP3 stub is already running")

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

        thread = threading.Thread(target=_thread_main, name="pop3-stub", daemon=True)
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
