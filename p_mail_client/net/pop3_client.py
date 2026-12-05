"""POP3 client: mailbox overview, downloading and deletion (RFC 1939).

The protocol follows the P_Mail server (mail_server/clients.py and
mail_server/pop3_server.py): USER/PASS login (an empty password
matches open mailboxes), STAT/LIST/UIDL for the mailbox overview,
RETR and TOP for downloading, DELE + QUIT for deletion. Messages
are parsed with the email package using the default policy, the
same way the server does it.

All failures are reported as Pop3ClientError with a readable
message; the mailbox password never appears in exceptions.
"""

from __future__ import annotations

import poplib
from datetime import datetime
from email import policy
from email.parser import BytesParser
from email.utils import parsedate_to_datetime

from p_mail_client.net.models import ClientMessage, MessageInfo


class Pop3ClientError(Exception):
    """Raised when the POP3 server is unreachable or refuses an operation.

    The message is readable and never contains the mailbox password.
    """


def _rebuild_message(lines: list[bytes]) -> bytes:
    """Join POP3 response lines back into raw message bytes."""
    if not lines:
        return b""
    return b"\r\n".join(lines) + b"\r\n"


def _header(message, name: str) -> str:
    """One header as a plain string; "" when the header is missing."""
    value = message.get(name)
    if value is None:
        return ""
    return str(value)


def _parse_date(value: str) -> datetime | None:
    """RFC 2822 date string -> datetime; None when missing or malformed."""
    if not value.strip():
        return None
    try:
        parsed = parsedate_to_datetime(value)
    except (TypeError, ValueError):
        return None
    if parsed is None:  # pragma: no cover - old email versions
        return None
    return parsed


def _decode_body(message) -> str:
    """Decode the first text/plain body; CRLF is normalized to LF."""
    part = message.get_body(preferencelist=("plain",))
    if part is None:
        return ""
    raw = part.get_payload(decode=True)
    if raw is None:
        payload = part.get_payload()
        if not isinstance(payload, str):
            return ""
        return payload.replace("\r\n", "\n")
    charset = part.get_content_charset() or "utf-8"
    try:
        text = raw.decode(charset)
    except (LookupError, UnicodeDecodeError):
        text = raw.decode("utf-8", "backslashreplace")
    return text.replace("\r\n", "\n")


def _parse_message(number: int, uid: str, raw: bytes) -> ClientMessage:
    """Parse raw message bytes into a ClientMessage."""
    message = BytesParser(policy=policy.default).parsebytes(raw)
    date = _header(message, "Date")
    return ClientMessage(
        number=number,
        uid=uid,
        size=len(raw),
        from_=_header(message, "From"),
        to=_header(message, "To"),
        subject=_header(message, "Subject"),
        date=date,
        date_dt=_parse_date(date),
        body=_decode_body(message),
        raw=raw,
    )


class Pop3Client:
    """A POP3 session with one mailbox of the P_Mail server.

    Typical use::

        with Pop3Client(host, port, timeout) as client:
            client.login("errors", "")
            overview = client.list_messages()
            message = client.fetch_message(overview[0].number)

    The session ends with ``delete()`` (DELE + QUIT: the deletions
    are committed) or with ``close()`` (QUIT without pending DELE
    marks, nothing is deleted).
    """

    def __init__(self, host: str, port: int, timeout: float = 10.0) -> None:
        self._host = host
        self._port = port
        self._timeout = timeout
        self._pop: poplib.POP3 | None = None

    def __enter__(self) -> Pop3Client:
        return self

    def __exit__(self, exc_type, exc, tb) -> None:
        self.close()

    @property
    def logged_in(self) -> bool:
        """True while a POP3 session is established."""
        return self._pop is not None

    # -- session management -----------------------------------------

    def _session(self) -> poplib.POP3:
        if self._pop is None:
            raise Pop3ClientError(
                f"not logged in: call login() first (server {self._host}:{self._port})"
            )
        return self._pop

    def _run(self, operation: str, func):
        """Call func() and translate poplib/OS errors into Pop3ClientError."""
        try:
            return func()
        except poplib.error_proto as e:
            detail = e.args[0] if e.args else ""
            if isinstance(detail, bytes):
                detail = detail.decode("ascii", "replace")
            raise Pop3ClientError(f"POP3 {operation} failed: {detail}") from e
        except OSError as e:
            raise Pop3ClientError(
                f"POP3 {operation} failed on {self._host}:{self._port}: {e}"
            ) from e

    def _disconnect(self) -> None:
        """Drop the connection without QUIT (pending DELE is discarded)."""
        if self._pop is not None:
            try:
                self._pop.close()
            except OSError:
                pass
            self._pop = None

    def login(self, user: str, password: str = "") -> None:
        """Connect to the server and authenticate with USER/PASS.

        An empty ``password`` matches open mailboxes. Raises
        Pop3ClientError when the server is unreachable, the mailbox
        is unknown or the password is wrong; the password is never
        part of the raised message.
        """
        self.close()
        try:
            pop = poplib.POP3(self._host, self._port, timeout=self._timeout)
        except OSError as e:
            raise Pop3ClientError(
                f"cannot connect to {self._host}:{self._port}: {e}"
            ) from e
        self._pop = pop
        try:
            self._run("USER", lambda: pop.user(user))
            self._run("PASS", lambda: pop.pass_(password))
        except Pop3ClientError:
            self._disconnect()
            raise

    def close(self) -> None:
        """Send QUIT and close the session.

        QUIT commits pending DELE marks, if any; without them the
        mailbox is left untouched.
        """
        if self._pop is not None:
            pop = self._pop
            self._pop = None
            try:
                pop.quit()
            except (poplib.error_proto, OSError):
                try:
                    pop.close()
                except OSError:
                    pass

    # -- mailbox operations -----------------------------------------

    def stat(self) -> tuple[int, int]:
        """STAT: (message count, total mailbox size in octets)."""
        pop = self._session()
        return self._run("STAT", pop.stat)

    def _uid_map(self, pop: poplib.POP3) -> dict[int, str]:
        """UIDL without arguments as {message number: unique id}."""
        _resp, uid_lines, _octets = pop.uidl()
        uids: dict[int, str] = {}
        for line in uid_lines:
            parts = line.decode("ascii", "replace").split()
            if len(parts) < 2:
                continue
            try:
                uids[int(parts[0])] = parts[1]
            except ValueError:
                continue
        return uids

    def list_messages(self) -> list[MessageInfo]:
        """LIST + UIDL: the mailbox overview without downloading bodies.

        Returns MessageInfo items ordered by POP3 message number.
        """
        pop = self._session()

        def _listing() -> list[MessageInfo]:
            _resp, entries, _octets = pop.list()
            uids = self._uid_map(pop)
            infos: list[MessageInfo] = []
            for line in entries:
                parts = line.decode("ascii", "replace").split()
                if len(parts) < 2:
                    continue
                try:
                    number = int(parts[0])
                    size = int(parts[1])
                except ValueError:
                    continue
                infos.append(
                    MessageInfo(number=number, uid=uids.get(number, ""), size=size)
                )
            infos.sort(key=lambda info: info.number)
            return infos

        return self._run("LIST/UIDL", _listing)

    def fetch_message(self, number: int) -> ClientMessage:
        """RETR: download one message by its POP3 number and parse it."""
        pop = self._session()

        def _fetch() -> ClientMessage:
            _resp, lines, _octets = pop.retr(number)
            uid = self._uid_map(pop).get(number, "")
            return _parse_message(number, uid, _rebuild_message(lines))

        return self._run("RETR", _fetch)

    def _fetch_top(self, number: int, body_lines: int) -> ClientMessage:
        """TOP n <body_lines>: headers plus the first body lines."""
        pop = self._session()

        def _fetch() -> ClientMessage:
            _resp, lines, _octets = pop.top(number, body_lines)
            uid = self._uid_map(pop).get(number, "")
            return _parse_message(number, uid, _rebuild_message(lines))

        return self._run("TOP", _fetch)

    def fetch_headers(self, number: int) -> ClientMessage:
        """TOP n 0: the message headers without the body.

        The returned ClientMessage has an empty ``body``; ``raw``
        contains only the header lines plus the separator line.
        """
        return self._fetch_top(number, 0)

    def fetch_all(
        self, limit: int | None = None, top_lines: int | None = None
    ) -> list[ClientMessage]:
        """Download the mailbox content ordered by message number.

        ``limit`` downloads only the first ``limit`` messages (None
        means all of them). ``top_lines`` uses TOP and returns the
        headers plus the first ``top_lines`` body lines (None means
        RETR with full bodies).
        """
        if limit is not None and limit < 0:
            raise ValueError("limit must not be negative")
        if top_lines is not None and top_lines < 0:
            raise ValueError("top_lines must not be negative")
        count, _size = self.stat()
        numbers = list(range(1, count + 1))
        if limit is not None:
            numbers = numbers[:limit]
        messages: list[ClientMessage] = []
        for number in numbers:
            if top_lines is None:
                messages.append(self.fetch_message(number))
            else:
                messages.append(self._fetch_top(number, top_lines))
        return messages

    def delete(self, numbers: list[int]) -> list[int]:
        """DELE the given message numbers, then QUIT.

        QUIT makes the server physically remove the marked messages
        (RFC 1939 UPDATE state). Returns the sorted list of deleted
        numbers. When one DELE fails the connection is dropped
        without QUIT, so nothing is deleted at all. The session is
        closed after this call in any case.
        """
        pop = self._session()
        targets = sorted({int(number) for number in numbers})

        def _mark() -> None:
            for number in targets:
                pop.dele(number)

        try:
            self._run("DELE", _mark)
        except Pop3ClientError:
            # QUIT would commit the partial deletions: drop the
            # connection instead, the mailbox stays untouched.
            self._disconnect()
            raise
        self.close()  # QUIT commits the deletions
        return targets
