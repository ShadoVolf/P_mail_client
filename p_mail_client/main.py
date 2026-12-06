"""Application wiring: controller connecting Config, MessageStore, POP3 and GUI."""

from __future__ import annotations

import threading
import time
from collections import deque
from datetime import datetime
from pathlib import Path
from typing import Any, Optional

from p_mail_client.cleaner import (
    AutoCleanupScheduler,
    CleanupReport,
    cleanup_mailboxes,
)
from p_mail_client.config import Config, ConfigError, load_config, save_config
from p_mail_client.llm.classify import ClassifyReport, classify_mailbox
from p_mail_client.llm.client import LlmClient, LlmError
from p_mail_client.llm.templates import AutoReplyReport, auto_reply_pass
from p_mail_client.net.pop3_client import Pop3Client, Pop3ClientError
from p_mail_client.scheduler import (
    FetchReport,
    FetchScheduler,
    fetch_mailboxes,
)
from p_mail_client.stats import StatsService, StatsSummary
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
        # step 9: background fetch scheduler and the report queue for the GUI
        self._fetch_guard = threading.Lock()
        self._scheduler: Optional[FetchScheduler] = None
        self._ui_reports: "deque[FetchReport]" = deque()
        # step 10: statistics over the local cache
        self._stats = StatsService(store)
        self._brief_stats_cache: tuple[float, str] = (0.0, "")
        # step 11: manual and automatic cleanup
        self._cleanup_guard = threading.Lock()
        self._auto_cleanup: Optional[AutoCleanupScheduler] = None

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
        latest: Optional[float] = None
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
        """Seconds to the next scheduled fetch (scheduler-based since step 9)."""
        if self._scheduler is not None and self._scheduler.is_running:
            return self._scheduler.seconds_until_next()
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
        # step 9: the new interval applies without restarting the scheduler
        if self._scheduler is not None and self._scheduler.is_running:
            self._scheduler.set_interval(self._fetch_interval)
        # step 11: the auto cleanup picks up the new cleanup settings
        if self._auto_cleanup is not None and self._auto_cleanup.is_running:
            self._auto_cleanup.set_interval_hours(new_config.cleanup.interval_hours)
        return self._config

    # -- step 9: background fetch by interval -----------------------------------

    def fetch_all_mailboxes(self) -> FetchReport:
        """Run the fetch procedure over all mailboxes (new messages only).

        The report is queued for the GUI (``drain_ui_reports``) as well,
        so the background scheduler can deliver its results without
        touching DearPyGui from the worker thread. With
        ``llm.auto_reply`` enabled the freshly downloaded messages are
        collected and answered right after the fetch (step 13); the
        reply pass report is queued for the GUI too.
        """
        fresh: list[tuple[str, Any]] = []
        if self._config.llm.auto_reply:
            def _collect(mailbox: str, message: Any) -> None:
                fresh.append((mailbox, message))

            report = fetch_mailboxes(
                self._config, self._store, on_new_message=_collect
            )
        else:
            report = fetch_mailboxes(self._config, self._store)
        self._last_fetch_at = report.started_at
        self._ui_reports.append(report)
        if fresh:
            reply_report = self.run_auto_replies(fresh)
            if reply_report is not None and (reply_report.sent or reply_report.errors):
                self._ui_reports.append(reply_report)
        return report

    def background_fetch(self) -> FetchReport:
        """Scheduler callback: skip the tick when the previous fetch runs."""
        if not self._fetch_guard.acquire(blocking=False):
            return FetchReport(
                started_at=time.time(), duration_s=0.0, skipped=True
            )
        try:
            return self.fetch_all_mailboxes()
        finally:
            self._fetch_guard.release()

    def start_background_fetch(self) -> None:
        """Start the fetch scheduler with the configured interval."""
        self.stop_background_fetch()
        self._scheduler = FetchScheduler(
            self._fetch_interval,
            self.background_fetch,
            fetch_on_startup=self._config.fetch.fetch_on_startup,
        )
        self._scheduler.start()

    def stop_background_fetch(self) -> None:
        """Stop the fetch scheduler (no-op when not running)."""
        if self._scheduler is not None:
            self._scheduler.stop()
            self._scheduler = None

    def drain_ui_reports(self) -> list[FetchReport]:
        """Take all fetch/cleanup reports queued for the GUI since the last call."""
        self._brief_stats_cache = (0.0, "")
        reports = list(self._ui_reports)
        self._ui_reports.clear()
        return reports

    # -- step 10: statistics -------------------------------------------------------

    def stats_summary(self, mailbox: Optional[str], days: int) -> StatsSummary:
        """One statistics summary (mailbox=None means all mailboxes)."""
        return self._stats.summary(
            [(mb.login, mb.title) for mb in self._config.mailboxes],
            mailbox=mailbox,
            days=days,
        )

    def export_stats_csv(self, path: object, mailbox: Optional[str], days: int):
        """Export the summary table of one selection to a CSV file."""
        summary = self.stats_summary(mailbox, days)
        return self._stats.export_csv(path, summary)

    def brief_stats_text(self) -> str:
        """Short status bar summary: "писем: N, за день: M" (2 s cache)."""
        now = time.time()
        cached_at, cached_text = self._brief_stats_cache
        if cached_text and now - cached_at < 2.0:
            return cached_text
        total = 0
        today = 0
        for mb in self._config.mailboxes:
            try:
                total += len(self._store.get_messages(mb.login))
                today += int(self._store.get_stats(mb.login, 1).get("total_count", 0))
            except StorageError:
                continue
        text = f"писем: {total}, за день: {today}"
        self._brief_stats_cache = (now, text)
        return text

    def refresh_now(self) -> str:
        """Manual refresh from the GUI: one guarded fetch pass right now."""
        if not self._fetch_guard.acquire(blocking=False):
            return "выборка уже выполняется — пропущено"
        try:
            return self.fetch_all_mailboxes().status_text()
        finally:
            self._fetch_guard.release()

    # -- step 11: manual and automatic cleanup ----------------------------------

    def run_cleanup(
        self,
        logins,
        older_than_days: int,
        keep_unread: bool,
        dry_run: bool,
    ) -> list[CleanupReport]:
        """Clean the given mailboxes by age (dialog «Очистка», step 11)."""
        return cleanup_mailboxes(
            self._config,
            self._store,
            logins,
            older_than_days,
            keep_unread=keep_unread,
            dry_run=dry_run,
        )

    def background_cleanup(self) -> None:
        """Auto cleanup callback: all mailboxes with the configured rules."""
        if not self._cleanup_guard.acquire(blocking=False):
            return
        try:
            cs = self._cleanup_settings
            reports = self.run_cleanup(
                [mb.login for mb in self._config.mailboxes],
                cs.older_than_days,
                cs.keep_unread,
                dry_run=False,
            )
            for report in reports:
                self._ui_reports.append(report)
        finally:
            self._cleanup_guard.release()

    def start_auto_cleanup(self) -> None:
        """Start the auto cleanup scheduler (config.cleanup.auto)."""
        self.stop_auto_cleanup()
        if not self._cleanup_settings.auto:
            return
        self._auto_cleanup = AutoCleanupScheduler(
            self._cleanup_settings.interval_hours,
            self.background_cleanup,
        )
        self._auto_cleanup.start()

    def stop_auto_cleanup(self) -> None:
        """Stop the auto cleanup scheduler (no-op when not running)."""
        if self._auto_cleanup is not None:
            self._auto_cleanup.stop()
            self._auto_cleanup = None

    # -- step 12: LLM connection, analysis, manual reclassification ---------

    def llm_client(self) -> Optional[LlmClient]:
        """Build the LLM client from the current settings (or None when off)."""
        llm = self._config.llm
        if not llm.enabled:
            return None
        return LlmClient(
            llm.base_url,
            llm.model,
            llm.api_key,
            timeout_seconds=llm.timeout_seconds,
            max_text_length=llm.max_text_length,
        )

    def llm_healthcheck(self) -> str:
        """Connection test for the LLM window; errors become readable text."""
        client = self.llm_client()
        if client is None:
            return "LLM отключён в настройках (llm.enabled=false)"
        try:
            return client.healthcheck()
        except LlmError as exc:
            return f"ошибка: {exc}"

    def analyze_mailbox(
        self,
        login: str,
        only_new: bool = True,
        on_progress=None,
    ) -> ClassifyReport:
        """Batch LLM analysis of one mailbox (menu «LLM», step 12)."""
        client = self.llm_client()
        if client is None:
            return ClassifyReport(
                mailbox=str(login).lower(), error="LLM отключён в настройках (llm.enabled=false)"
            )
        try:
            return classify_mailbox(
                self._config,
                self._store,
                login,
                only_new=only_new,
                client=client,
                on_progress=on_progress,
            )
        except (LlmError, StorageError) as exc:
            return ClassifyReport(mailbox=str(login).lower(), error=str(exc))

    def unknown_messages(self, login: str) -> list[dict]:
        """Cached messages with the category "unknown" of one mailbox."""
        try:
            return self._store.get_messages(login, category="unknown")
        except StorageError:
            return []

    def reclassify_message(self, mailbox: str, uid: str, category: str) -> str:
        """Assign a manual category to one message (reclassification)."""
        value = str(category).strip().lower()
        if value not in ("error", "warning", "report", "junk", "unknown"):
            return f"неизвестная категория: {value!r}"
        try:
            updated = self._store.set_classification(mailbox, uid, value, "")
        except StorageError as exc:
            return f"ошибка: {exc}"
        if not updated:
            return f"письмо {uid} не найдено в кэше ящика {mailbox}"
        return f"категория письма {uid}: {value}"

    # -- step 13: auto replies by templates ---------------------------------

    def run_auto_replies(
        self, fresh: list[tuple[str, Any]]
    ) -> Optional[AutoReplyReport]:
        """Answer the freshly fetched messages by the templates (step 13).

        ``fresh`` is the (login, message) list collected by the fetch
        pass. Each mailbox is answered by one ``auto_reply_pass``; the
        combined report is returned for the status bar and the GUI
        queue. Storage or configuration problems never raise: the
        pass reports them as errors.
        """
        if not fresh:
            return None
        by_mailbox: dict[str, list[Any]] = {}
        for login, message in fresh:
            by_mailbox.setdefault(str(login).lower().strip(), []).append(message)

        client = None
        if self._config.llm.enabled:
            client = self.llm_client()

        combined = AutoReplyReport(mailbox=", ".join(by_mailbox))
        for login, messages in by_mailbox.items():
            try:
                report = auto_reply_pass(
                    self._config,
                    self._store,
                    login,
                    messages,
                    llm_client=client,
                )
            except Exception as exc:  # never break the fetch by replies
                combined.error = f"{login}: {exc}"
                continue
            combined.sent += report.sent
            combined.skipped += report.skipped
            combined.errors.extend(report.errors)
            combined.outcomes.extend(report.outcomes)
            if report.error:
                combined.errors.append(f"{login}: {report.error}")
        return combined

    def reply_log(self, login: str, limit: int = 50) -> list[dict]:
        """Recent auto/manual replies of one mailbox (step 13 journal)."""
        try:
            return self._store.get_reply_log(login, limit=limit)
        except StorageError:
            return []

    def close(self) -> None:
        self.stop_background_fetch()
        self.stop_auto_cleanup()
        self._store.close()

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
