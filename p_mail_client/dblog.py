"""Journal of the program run in the enterprise MySQL database (plan.md, step 15).

The client writes its own events -- fetch results, cleanup passes, auto
replies, outgoing mail and user actions -- into the shared enterprise
database (the same server as DashBoard_New/Options.py: host ``MES1``,
port 3306, database ``coordinator``, user ``xampp``) into its own table
``p_mail_client_log`` that no other application of the database uses.
The table is created on demand with ``CREATE TABLE IF NOT EXISTS``.

The journal must never block and never break the client (risk section
of plan.md):

- :meth:`DbLogWriter.log` only puts the record on a queue and returns
  immediately; a daemon thread performs the inserts;
- a connection failure is remembered in ``last_error`` and reported
  through the ``on_error`` callback (the status bar of the main
  window); the next event retries the connection -- the application
  itself keeps running;
- the DB password is masked in every error text and never lands in
  the journal records themselves.

``NullLogWriter`` is the disabled journal (``mysql_log.enabled=false``)
with the same interface, so the controller code stays uniform. The
tests use ``MemoryLogWriter`` with the same interface (tests/test_dblog.py);
the :class:`LogWriter` protocol below is the contract all three share.
"""

from __future__ import annotations

import queue
import threading
import time
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Callable, Optional, Protocol, Sequence

from p_mail_client.config import MySQLLogSettings

#: Journal levels (the "level" column of the table).
LEVEL_INFO = "info"
LEVEL_WARNING = "warning"
LEVEL_ERROR = "error"
LEVELS: tuple[str, ...] = (LEVEL_INFO, LEVEL_WARNING, LEVEL_ERROR)

#: How long close() waits for the writer thread before giving up.
CLOSE_TIMEOUT_SECONDS = 5.0

MASK = "***"


class DbLogError(Exception):
    """Raised when the journal database is unreachable or fails."""


def check_level(level: str) -> str:
    """Validate and normalize one journal level."""
    value = str(level).strip().lower()
    if value not in LEVELS:
        raise ValueError(
            f"unknown journal level {level!r}; allowed: {', '.join(LEVELS)}"
        )
    return value


def _sanitize(text: str, secret: str) -> str:
    """Mask the DB password inside an error/exception text."""
    value = str(text)
    secret = str(secret or "")
    if secret and secret in value:
        value = value.replace(secret, MASK)
    return value


# -- record --------------------------------------------------------------------


@dataclass(frozen=True)
class LogRecord:
    """One journal event as it is written to and read from MySQL."""

    ts: float
    level: str
    event: str
    mailbox: str = ""
    detail: str = ""

    def text(self) -> str:
        """One-line human readable form of the record."""
        return format_record(self)


def format_record(record: LogRecord) -> str:
    """Format one record: time, level, event, mailbox and detail."""
    try:
        time_text = datetime.fromtimestamp(record.ts).strftime("%d.%m.%Y %H:%M:%S")
    except (OverflowError, OSError, ValueError):
        time_text = "?"
    parts = [time_text, f"[{record.level}]", record.event]
    if record.mailbox:
        parts.append(f"({record.mailbox})")
    if record.detail:
        parts.append(f"- {record.detail}")
    return " ".join(parts)


def _to_timestamp(value: Any) -> float:
    """DATETIME/str value from the DB -> unix timestamp."""
    if isinstance(value, datetime):
        return value.timestamp()
    text = str(value or "")
    for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M:%S.%f", "%Y-%m-%d"):
        try:
            return datetime.strptime(text, fmt).timestamp()
        except ValueError:
            continue
    raise DbLogError(f"cannot parse journal timestamp {value!r}")


# -- MySQL plumbing ------------------------------------------------------------

_TABLE_NAME_RE_OK = str.isidentifier  # table names are [A-Za-z0-9_] per config


def _table_name(settings: MySQLLogSettings) -> str:
    """Validate the table name (it is formatted into SQL, never a param)."""
    name = str(settings.table or "").strip()
    if not name or not all(ch.isalnum() or ch == "_" for ch in name):
        raise DbLogError(f"invalid journal table name {name!r}")
    return name


def _create_table_sql(table: str) -> str:
    return (
        f"CREATE TABLE IF NOT EXISTS `{table}` ("
        "`id` BIGINT UNSIGNED NOT NULL AUTO_INCREMENT PRIMARY KEY, "
        "`ts` DATETIME NOT NULL, "
        "`level` VARCHAR(16) NOT NULL, "
        "`event` VARCHAR(64) NOT NULL, "
        "`mailbox` VARCHAR(190) NOT NULL DEFAULT '', "
        "`detail` TEXT NOT NULL, "
        f"KEY `{table}_ts` (`ts`)"
        ") ENGINE=InnoDB DEFAULT CHARSET=utf8mb4"
    )


def _load_connector() -> Any:
    """Import mysql-connector-python lazily with a readable error."""
    try:
        import mysql.connector  # noqa: PLC0415 (lazy on purpose)
    except ImportError as exc:  # pragma: no cover - depends on the env
        raise DbLogError(
            "пакет mysql-connector-python не установлен "
            "(pip install mysql-connector-python)"
        ) from exc
    return mysql.connector


def _connect(
    settings: MySQLLogSettings,
    *,
    connector: Optional[Any] = None,
) -> Any:
    """Open one MySQL connection or raise a sanitized DbLogError."""
    factory = connector if connector is not None else _load_connector().connect
    try:
        return factory(
            host=settings.host,
            port=int(settings.port),
            user=settings.user,
            password=settings.password,
            database=settings.database,
            connection_timeout=max(1, int(settings.connect_timeout_seconds)),
            autocommit=True,
        )
    except DbLogError:
        raise
    except Exception as exc:
        raise DbLogError(
            _sanitize(
                f"нет соединения с {settings.host}:{settings.port}/{settings.database}: {exc}",
                settings.password,
            )
        ) from exc


def _execute(cursor: Any, sql: str, params: Sequence[Any] = ()) -> None:
    """Run one statement (CREATE TABLE / INSERT)."""
    try:
        cursor.execute(sql, tuple(params))
    except Exception as exc:
        raise DbLogError(_sanitize(str(exc), "")) from exc


def healthcheck_settings(settings: MySQLLogSettings) -> str:
    """Open a connection, ensure the table and return a readable result.

    Raises :class:`DbLogError` (without the password) when the database
    is unreachable or the rights are insufficient -- the settings window
    of step 15 turns that into readable text.
    """
    table = _table_name(settings)
    connection = _connect(settings)
    try:
        try:
            cursor = connection.cursor()
            try:
                _execute(cursor, _create_table_sql(table))
            finally:
                close = getattr(cursor, "close", None)
                if callable(close):
                    close()
        except Exception as exc:
            raise DbLogError(
                _sanitize(
                    f"нет прав на таблицу {table} в {settings.database}: {exc}",
                    settings.password,
                )
            ) from exc
    finally:
        close = getattr(connection, "close", None)
        if callable(close):
            try:
                close()
            except Exception:
                pass
    return (
        f"соединение установлено: {settings.host}:{settings.port}/{settings.database}, "
        f"таблица {table} готова"
    )


#: Dedicated table of the mail server (P_Mail_Server_console) that keeps
#: the mailbox registry: login / func / domain / password / description.
SERVER_MAILBOXES_TABLE = "mail_server_mailboxes"

#: Columns read from the server mailboxes table (table name is validated
#: as an identifier and formatted into SQL, values always go as params).
_SERVER_MAILBOXES_COLUMNS = ("login", "domain", "password", "func", "description", "email")


def fetch_server_mailboxes(
    settings: MySQLLogSettings,
    *,
    table: str = SERVER_MAILBOXES_TABLE,
) -> list[dict]:
    """Read the mail server mailbox registry from the shared MySQL DB.

    Uses the same connection settings as the journal (mysql_log section:
    host / port / database / user / password) and returns one dict per
    enabled row of ``mail_server_mailboxes``: login, domain, password,
    func, description, email. Raises :class:`DbLogError` with a readable
    (password-free) message when the DB is unreachable or the table is
    missing -- the settings window shows that text next to the picker.
    """
    name = str(table or "").strip()
    if not name or not all(ch.isalnum() or ch == "_" for ch in name):
        raise DbLogError(f"invalid server mailboxes table name {name!r}")
    connection = _connect(settings)
    try:
        cursor = connection.cursor()
        try:
            cursor.execute(
                f"SELECT {', '.join(_SERVER_MAILBOXES_COLUMNS)} FROM `{name}` "
                "WHERE enabled IS NULL OR enabled <> 0 ORDER BY login"
            )
            rows = list(cursor.fetchall() or [])
        except Exception as exc:
            raise DbLogError(
                _sanitize(
                    f"не удалось прочитать таблицу {name} в {settings.database}: {exc}",
                    settings.password,
                )
            ) from exc
        finally:
            close = getattr(cursor, "close", None)
            if callable(close):
                close()
    finally:
        close = getattr(connection, "close", None)
        if callable(close):
            try:
                close()
            except Exception:
                pass
    boxes: list[dict] = []
    seen: set[str] = set()
    for row in rows:
        login = str(row[0] or "").strip().lower()
        if not login or login in seen:
            continue
        seen.add(login)
        boxes.append(
            {
                "login": login,
                "domain": str(row[1] or "").strip(),
                "password": str(row[2] or "").strip(),
                "func": str(row[3] or "").strip(),
                "description": str(row[4] or "").strip(),
                "email": str(row[5] or "").strip(),
            }
        )
    return boxes


# -- writer contract -------------------------------------------------------------


class LogWriter(Protocol):
    """Structural journal interface shared by the writer implementations."""

    def log(self, level: str, event: str, mailbox: str = "", detail: str = "") -> None: ...

    def recent(
        self,
        limit: int = 50,
        level: Optional[str] = None,
        mailbox: Optional[str] = None,
    ) -> list[LogRecord]: ...

    def healthcheck(self) -> str: ...

    def close(self) -> None: ...


class NullLogWriter:
    """The disabled journal: same interface, no effect at all."""

    def log(self, level: str, event: str, mailbox: str = "", detail: str = "") -> None:
        check_level(level)  # keep the interface contract of DbLogWriter.log

    def recent(
        self,
        limit: int = 50,
        level: Optional[str] = None,
        mailbox: Optional[str] = None,
    ) -> list[LogRecord]:
        return []

    def healthcheck(self) -> str:
        return "журнал MySQL отключён в настройках (mysql_log.enabled=false)"

    def close(self) -> None:
        return None


def build_dblog(
    settings: MySQLLogSettings,
    *,
    on_error: Optional[Callable[[str], None]] = None,
) -> LogWriter:
    """Create the journal writer for the given settings."""
    if settings.enabled:
        return DbLogWriter(settings, on_error=on_error)
    return NullLogWriter()


# -- the real writer --------------------------------------------------------------


class DbLogWriter:
    """Asynchronous journal writer: a queue plus one daemon thread.

    ``log()`` never blocks and never raises DB errors; the records are
    inserted by the background thread. After a failure the connection
    is dropped and the next event retries it. ``on_error(text)`` is
    called from the writer thread with a readable (password-free) text
    for the status bar.
    """

    def __init__(
        self,
        settings: MySQLLogSettings,
        *,
        connector: Optional[Any] = None,
        on_error: Optional[Callable[[str], None]] = None,
    ) -> None:
        self._settings = settings
        self._connector = connector  # test factory; real one is lazy
        self._on_error = on_error
        self._table = _table_name(settings)
        self._queue: "queue.Queue[LogRecord]" = queue.Queue()
        self._stop = threading.Event()
        self._lock = threading.Lock()  # guards connection + counters
        self._connection: Optional[Any] = None
        self._table_ready = False
        self._last_error = ""
        self._failed = 0
        self._written = 0
        self._in_flight = 0
        self._thread = threading.Thread(
            target=self._run, name="dblog-writer", daemon=True
        )
        self._thread.start()

    # -- introspection -----------------------------------------------

    @property
    def last_error(self) -> str:
        """Text of the last write failure ("" when none)."""
        return self._last_error

    @property
    def failed_count(self) -> int:
        """How many records were lost to DB failures so far."""
        return self._failed

    @property
    def written_count(self) -> int:
        """How many records were inserted successfully so far."""
        return self._written

    # -- public API ---------------------------------------------------

    def log(self, level: str, event: str, mailbox: str = "", detail: str = "") -> None:
        """Enqueue one event; never blocks, never raises DB errors."""
        record = LogRecord(
            ts=time.time(),
            level=check_level(level),
            event=str(event or "")[:64],
            mailbox=str(mailbox or "")[:190],
            detail=str(detail or ""),
        )
        self._queue.put(record)

    def recent(
        self,
        limit: int = 50,
        level: Optional[str] = None,
        mailbox: Optional[str] = None,
    ) -> list[LogRecord]:
        """Read the newest records (newest first) with optional filters.

        Raises :class:`DbLogError` when the database is unreachable;
        the journal window shows that as a readable error instead.
        """
        safe_limit = max(1, min(int(limit), 1000))
        conditions: list[str] = []
        params: list[Any] = []
        if level:
            params.append(check_level(level))
            conditions.append("level = %s")
        if mailbox:
            params.append(str(mailbox))
            conditions.append("mailbox = %s")
        where = (" WHERE " + " AND ".join(conditions)) if conditions else ""
        sql = (
            f"SELECT id, ts, level, event, mailbox, detail FROM `{self._table}`"
            f"{where} ORDER BY id DESC LIMIT {safe_limit}"
        )
        with self._lock:
            temporary = self._connection is None
            connection = self._connection or self._connect()
            try:
                self._ensure_table(connection)
                cursor = connection.cursor()
                try:
                    try:
                        cursor.execute(sql, tuple(params))
                    except Exception as exc:
                        raise DbLogError(
                            _sanitize(f"не удалось прочитать журнал: {exc}", "")
                        ) from exc
                    rows = list(cursor.fetchall() or [])
                finally:
                    close = getattr(cursor, "close", None)
                    if callable(close):
                        close()
            finally:
                if temporary:
                    self._close_quietly(connection)
        return [
            LogRecord(
                ts=_to_timestamp(row[1]),
                level=str(row[2]),
                event=str(row[3]),
                mailbox=str(row[4] or ""),
                detail=str(row[5] or ""),
            )
            for row in rows
        ]

    def healthcheck(self) -> str:
        """Connection + table check on the live writer (settings window)."""
        with self._lock:
            if self._connection is None:
                self._connection = self._connect()
            try:
                self._ensure_table(self._connection)
            except Exception:
                # the connection is unusable: drop it, keep the error
                self._close_quietly(self._connection)
                self._connection = None
                raise
        return (
            f"соединение установлено: {self._settings.host}:{self._settings.port}"
            f"/{self._settings.database}, таблица {self._table} готова"
        )

    def close(self, timeout: float = CLOSE_TIMEOUT_SECONDS) -> None:
        """Stop the writer thread and flush what is still queued."""
        self._stop.set()
        self._thread.join(timeout=timeout)
        # best-effort flush of the records queued during the join
        while True:
            try:
                record = self._queue.get_nowait()
            except queue.Empty:
                break
            try:
                self._write(record)
            except Exception:
                break  # a dead DB does not prevent the shutdown
        with self._lock:
            if self._connection is not None:
                self._close_quietly(self._connection)
                self._connection = None

    def wait_idle(self, timeout: float = 5.0) -> bool:
        """Wait until the queue is drained (tests and graceful checks)."""
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if self._queue.empty() and self._in_flight == 0:
                return True
            time.sleep(0.01)
        return self._queue.empty() and self._in_flight == 0

    # -- background thread ---------------------------------------------

    def _run(self) -> None:
        while not self._stop.is_set():
            try:
                record = self._queue.get(timeout=0.1)
            except queue.Empty:
                continue
            self._in_flight += 1
            try:
                self._write(record)
            except Exception as exc:
                self._record_failure(exc)
            finally:
                self._in_flight -= 1

    def _connect(self) -> Any:
        """Open the writer connection (the caller holds the lock)."""
        connection = _connect(self._settings, connector=self._connector_factory())
        self._table_ready = False
        return connection

    def _connector_factory(self) -> Any:
        if self._connector is not None:
            return self._connector
        return _load_connector().connect

    def _ensure_table(self, connection: Any) -> None:
        """CREATE TABLE IF NOT EXISTS once per connection."""
        if self._table_ready:
            return
        cursor = connection.cursor()
        try:
            _execute(cursor, _create_table_sql(self._table))
        finally:
            close = getattr(cursor, "close", None)
            if callable(close):
                close()
        self._table_ready = True

    def _write(self, record: LogRecord) -> None:
        """Insert one record; raises on DB failure (the thread reports it)."""
        with self._lock:
            if self._connection is None:
                self._connection = self._connect()
            self._ensure_table(self._connection)
            cursor = self._connection.cursor()
            try:
                try:
                    cursor.execute(
                        f"INSERT INTO `{self._table}` "
                        "(ts, level, event, mailbox, detail) VALUES (%s, %s, %s, %s, %s)",
                        (
                            datetime.fromtimestamp(record.ts),
                            record.level,
                            record.event,
                            record.mailbox,
                            record.detail,
                        ),
                    )
                except Exception as exc:
                    raise DbLogError(_sanitize(str(exc), "")) from exc
            finally:
                close = getattr(cursor, "close", None)
                if callable(close):
                    try:
                        close()
                    except Exception:
                        pass
            self._written += 1

    def _record_failure(self, exc: Exception) -> None:
        """Drop the connection, remember the failure, notify the GUI."""
        with self._lock:
            if self._connection is not None:
                self._close_quietly(self._connection)
                self._connection = None
            self._failed += 1
            text = _sanitize(
                f"журнал MySQL: запись не удалась - {exc}", self._settings.password
            )
            self._last_error = text
        if self._on_error is not None:
            try:
                self._on_error(text)
            except Exception:
                pass  # the GUI callback must never break the writer

    @staticmethod
    def _close_quietly(connection: Any) -> None:
        close = getattr(connection, "close", None)
        if callable(close):
            try:
                close()
            except Exception:
                pass
