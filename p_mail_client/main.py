"""Application wiring: controller connecting Config, MessageStore, POP3 and GUI."""

from __future__ import annotations

import time
from datetime import datetime
from pathlib import Path
from typing import Optional

from p_mail_client.config import Config, ConfigError, load_config, save_config
from p_mail_client.net.pop3_client import Pop3Client, Pop3ClientError
from p_mail_client.storage import DEFAULT_DB_PATH, MessageStore, StorageError
from p_mail_client.ui.app import MailClientApp

DEFAULT_CONFIG_PATH = Path("config.json")
EXAMPLE_CONFIG_PATH = Path("config.example.json")


class AppController:
    """Concrete controller linking GUI with Config, MessageStore and Pop3Client."""

    def __init__(
        self,
        config: Config,
        store: MessageStore,
        *,
        config_path: Path = DEFAULT_CONFIG_PATH,
    ) -> None:
        self._config = config
        self._store = store
        self._config_path = Path(config_path)
        self._last_fetch_at: Optional[float] = None
        self._fetch_interval: int = config.fetch.interval_seconds
        self._cleanup_settings = config.cleanup

    @property
    def config(self) -> Config:
        return self._config

    @property
    def config_path(self) -> Path:
        return self._config_path

    @property
    def store(self) -> MessageStore:
        return self._store

    @property
    def fetch_interval_seconds(self) -> int:
        return self._fetch_interval

    @property
    def cleanup_settings(self):
        return self._cleanup_settings

    def unread_counts(self) -> dict[str, int]:
        counts: dict[str, int] = {}
        for mb in self._config.mailboxes:
            try:
                counts[mb.login] = len(self._store.get_messages(mb.login, is_read=False))
            except StorageError:
                counts[mb.login] = 0
        return counts

    def total_messages(self) -> int:
        total = 0
        for mb in self._config.mailboxes:
            try:
                total += len(self._store.get_messages(mb.login))
            except StorageError:
                pass
        return total

    def last_fetch_text(self) -> str:
        latest: Optional[float] = self._last_fetch_at
        for mb in self._config.mailboxes:
            try:
                row = self._store.last_fetch(mb.login)
                if row is not None:
                    ts = float(row["started_at"])
                    if latest is None or ts > latest:
                        latest = ts
            except StorageError:
                pass
        if latest is None:
            return "—"
        return datetime.fromtimestamp(latest).strftime("%H:%M:%S")

    def seconds_until_next_fetch(self) -> int:
        if self._last_fetch_at is None:
            return self._fetch_interval
        elapsed = max(0, int(time.time() - self._last_fetch_at))
        return max(0, self._fetch_interval - elapsed)

    def toggle_mailbox_in_feeds(self, login: str) -> Config:
        mb = self._config.mailbox(login)
        if mb is not None:
            mb.in_feeds = not mb.in_feeds
            save_config(self._config_path, self._config)
        return self._config

    def apply_settings(self, new_config: Config) -> Config:
        save_config(self._config_path, new_config)
        self._config = new_config
        self._fetch_interval = new_config.fetch.interval_seconds
        self._cleanup_settings = new_config.cleanup
        return self._config

    def refresh_now(self) -> str:
        srv = self._config.server
        fetched_total = 0
        errors: list[str] = []
        started = time.time()

        for mb in self._config.mailboxes:
            t0 = time.monotonic()
            client = Pop3Client(srv.pop3_host, srv.pop3_port, timeout=srv.timeout_seconds)
            try:
                client.login(mb.login, mb.password)
                msgs = client.fetch_all()
                self._store.upsert_messages(mb.login, msgs)
                self._store.log_fetch(mb.login, started, time.monotonic() - t0, len(msgs))
                fetched_total += len(msgs)
            except (Pop3ClientError, StorageError) as exc:
                errors.append(f"{mb.login}: {exc}")
                try:
                    self._store.log_fetch(
                        mb.login, started, time.monotonic() - t0, 0, error=str(exc)
                    )
                except StorageError:
                    pass
            finally:
                try:
                    client.close()
                except Exception:
                    pass

        self._last_fetch_at = started
        if errors:
            return f"выборка с ошибками ({len(errors)})"
        return f"обновлено писем: {fetched_total}"

    # -- step 8: message window & compose actions ------------------------------

    def mark_read_message(self, mailbox: str, uid: str, read: bool) -> None:
        """Flip the read flag of one cached message (message window)."""
        try:
            self._store.mark_read(mailbox, [uid], read)
        except StorageError:
            pass

    def delete_message_on_server(self, mailbox: str, uid: str) -> str:
        """Delete one message on the POP3 server (DELE) and in the cache."""
        mb = self._config.mailbox(mailbox)
        password = mb.password if mb is not None else ""
        srv = self._config.server
        client = Pop3Client(srv.pop3_host, srv.pop3_port, timeout=srv.timeout_seconds)
        try:
            client.login(mailbox, password)
            number: Optional[int] = None
            for info in client.list_messages():
                if info.uid == uid:
                    number = info.number
                    break
            if number is None:
                self._remove_cached(mailbox, uid)
                return "письмо не найдено на сервере, удалено из кэша"
            client.delete([number])
            self._remove_cached(mailbox, uid)
            return "письмо удалено на сервере"
        except Pop3ClientError as exc:
            return f"ошибка удаления: {exc}"
        finally:
            try:
                client.close()
            except Exception:
                pass

    def _remove_cached(self, mailbox: str, uid: str) -> None:
        try:
            self._store.remove_local(mailbox, [uid])
        except StorageError:
            pass

    def save_eml(self, mailbox: str, uid: str, path: object) -> None:
        """Save one cached message to an .eml file (message window)."""
        from email.message import EmailMessage
        from email.utils import formatdate

        target = _eml_path(path)
        rows = self._store.get_messages(mailbox)
        row = next(
            (item for item in rows if str(item.get("uid", "")) == str(uid)), None
        )
        if row is None:
            raise StorageError(f"message {uid!r} not found in cache of {mailbox!r}")
        msg = EmailMessage()
        msg["From"] = str(row.get("from_", "") or "unknown@local")
        msg["To"] = str(row.get("to_", "") or "unknown@local")
        msg["Subject"] = str(row.get("subject", "") or "(без темы)")
        date_ts = row.get("date_ts")
        if date_ts is not None:
            msg["Date"] = formatdate(float(date_ts), localtime=True)
        msg.set_content(str(row.get("body", "") or ""))
        target.parent.mkdir(parents=True, exist_ok=True)
        with open(target, "wb") as fh:
            fh.write(msg.as_bytes())

    def send_reply(self, sender: str, recipient: str, subject: str, body: str):
        """Send a reply (or a new message) over SMTP from the compose dialog."""
        from p_mail_client.net.smtp_client import send_message

        srv = self._config.server
        mb = self._config.mailbox(sender)
        result = send_message(
            srv.smtp_host,
            srv.smtp_port,
            sender=sender,
            recipient=recipient,
            subject=subject,
            body=body,
            user=sender if mb is not None else None,
            password=mb.password if mb is not None else None,
            timeout=srv.timeout_seconds,
        )
        if mb is not None:
            try:
                self._store.log_reply(
                    mb.login,
                    recipient,
                    subject,
                    time.time(),
                    bool(result.accepted),
                    result.detail,
                )
            except StorageError:
                pass
        return result

    def close(self) -> None:
        self._store.close()


def _eml_path(path: object) -> Path:
    """Normalize the file_dialog result (str / dict) into an .eml Path."""
    raw = path
    if isinstance(raw, dict):
        raw = raw.get("file_path") or raw.get("full_path") or raw.get("file_name") or ""
    text = str(raw or "").strip()
    if not text:
        raise StorageError("путь сохранения не выбран")
    target = Path(text)
    if target.suffix.lower() != ".eml":
        target = target.with_suffix(".eml")
    return target


def resolve_initial_config(
    config_path: Path = DEFAULT_CONFIG_PATH,
    example_path: Path = EXAMPLE_CONFIG_PATH,
) -> tuple[Config, Path]:
    """Load config.json if present, else fall back to config.example.json or defaults."""
    target = Path(config_path)
    if target.is_file():
        return load_config(target), target
    if Path(example_path).is_file():
        return load_config(example_path), target
    return Config(), target


def create_app(
    config_path: str | Path = DEFAULT_CONFIG_PATH,
    db_path: str | Path = DEFAULT_DB_PATH,
    example_path: str | Path = EXAMPLE_CONFIG_PATH,
) -> tuple[MailClientApp, AppController]:
    """Build AppController and MailClientApp."""
    try:
        cfg, save_target = resolve_initial_config(Path(config_path), Path(example_path))
    except ConfigError:
        cfg, save_target = Config(), Path(config_path)
    store = MessageStore(db_path)
    controller = AppController(cfg, store, config_path=save_target)
    return MailClientApp(controller), controller


def main() -> int:
    app, controller = create_app()
    try:
        app.run()
    finally:
        controller.close()
    return 0
