"""Application wiring: controller connecting Config, MessageStore, POP3 and GUI."""

from __future__ import annotations

import sys
import threading
import time
from collections import deque
from datetime import datetime
from pathlib import Path
from typing import Any, Optional

if __package__ in (None, ""):
    # Файл запущен напрямую (``python p_mail_client/main.py`` или запуск
    # из IDE): каталог скрипта попадает в sys.path вместо корня проекта,
    # поэтому пакетные импорты ниже не находят ``p_mail_client``. Добавляем
    # корень проекта в sys.path до пакетных импортов.
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from p_mail_client.cleaner import (
    AutoCleanupScheduler,
    CleanupReport,
    cleanup_mailboxes,
)
from p_mail_client.config import (
    Config,
    ConfigError,
    MailboxConfig,
    build_config,
    load_config,
    save_config,
)
from p_mail_client.dblog import (
    DbLogError,
    LogWriter,
    build_dblog,
    healthcheck_settings,
)
from p_mail_client.extensions.registry import (
    ClassifierEntry,
    ExtensionLoadReport,
    ExtensionRegistry,
    ExtensionsNotice,
    load_builtin_extensions,
    load_directory_extensions,
)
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


class _ExtensionFeedStore:
    """FeedStore proxy routing the extension feeds to their providers.

    The feeds area (step 7) reads every feed through ``get_messages``;
    extension feeds have no storage of their own -- their providers
    return the rows and this proxy applies the in-feed filters in
    memory. Real mailboxes are routed to the underlying storage.
    """

    def __init__(self, base_store: Any, feeds: dict[str, Any]) -> None:
        self._base = base_store
        self._feeds = dict(feeds)

    def get_messages(
        self,
        mailbox: str,
        *,
        text: str = "",
        date_from: Any = None,
        date_to: Any = None,
        category: Optional[str] = None,
        severity: Optional[str] = None,
        is_read: Optional[bool] = None,
        limit: Optional[int] = None,
        offset: int = 0,
    ) -> list[dict]:
        provider = self._feeds.get(str(mailbox).strip().lower())
        if provider is None:
            return self._base.get_messages(
                mailbox,
                text=text,
                date_from=date_from,
                date_to=date_to,
                category=category,
                severity=severity,
                is_read=is_read,
                limit=limit,
                offset=offset,
            )
        rows = _filter_rows(
            provider(),
            mailbox=str(mailbox),
            text=text,
            date_from=date_from,
            date_to=date_to,
            category=category,
            is_read=is_read,
        )
        start = max(0, int(offset))
        return rows[start:] if limit is None else rows[start : start + int(limit)]


def _role_from_db_text(func: str, description: str = "") -> str:
    """Guess a client role from a DB row func/description text."""
    text = f"{func or ''} {description or ''}".lower()
    if 'error' in text or 'ошибк' in text or 'авар' in text:
        return "errors"
    if 'warn' in text or 'предупрежд' in text or 'лазурит' in text:
        return "warnings"
    if any(
        key in text
        for key in ('report', 'отчет', 'отчёт', 'статистик', 'stat', 'log', 'журнал')
    ):
        return "stats"
    return "custom"


def _filter_rows(
    rows: Any,
    *,
    mailbox: str,
    text: str,
    date_from: Any,
    date_to: Any,
    category: Optional[str],
    is_read: Optional[bool],
) -> list[dict]:
    """Apply the in-feed filters to provider rows (in memory)."""
    needle = str(text or "").casefold()
    filtered: list[dict] = []
    for raw in list(rows or []):
        if not isinstance(raw, dict):
            continue
        row = dict(raw)
        row.setdefault("mailbox", mailbox)
        row.setdefault('uid', "")
        row.setdefault('subject', "")
        row.setdefault('from_', "")
        row.setdefault("size", 0)
        row.setdefault("is_read", 0)
        row.setdefault('category', "")
        row.setdefault('severity', "")
        row.setdefault("date_ts", 0.0)
        if needle:
            haystack = " ".join(
                str(row.get(key, "") or "") for key in ('subject', 'from_', 'body')
            ).casefold()
            if needle not in haystack:
                continue
        if category is not None and str(row.get('category', "") or "") != str(category):
            continue
        if is_read is not None and bool(row.get("is_read")) != bool(is_read):
            continue
        if date_from is not None or date_to is not None:
            ts = row.get("date_ts")
            if ts is None:
                continue
            if date_from is not None and float(ts) < float(date_from):
                continue
            if date_to is not None and float(ts) > float(date_to):
                continue
        filtered.append(row)
    filtered.sort(
        key=lambda row: (row.get('date_ts') is None, float(row['date_ts']) if row.get('date_ts') is not None else 0.0),
        reverse=True,
    )
    return filtered


class AppController:
    """Concrete controller linking GUI with Config, MessageStore and Pop3Client."""

    def __init__(
        self,
        config: Config,
        store: MessageStore,
        *,
        config_path: Path = DEFAULT_CONFIG_PATH,
        dblog: Optional[LogWriter] = None,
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
        # step 11: set once the app started the background jobs, so
        # apply_settings may reconcile the scheduler with the config
        self._auto_cleanup_wanted = False
        # step 15: journal of the program run in MySQL (queue based,
        # a DB failure surfaces through the notices deque below)
        self._dblog_notices: "deque[str]" = deque()
        self._dblog: LogWriter = (
            dblog if dblog is not None else build_dblog(
                config.mysql_log, on_error=self._queue_dblog_notice
            )
        )
        # step 16: extension registry + loading (builtin + directory)
        self._extensions = ExtensionRegistry(on_error=self._on_extension_error)
        self._extension_report = ExtensionLoadReport()
        self._load_extensions()
        # step 17: background connection status (SMTP/POP3/LLM) for the
        # main status bar; results are produced by a worker thread and
        # consumed by the GUI through drain_connection_results()
        self._conn_guard = threading.Lock()
        self._connection_results: Optional[list] = None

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
            return "-"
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
            assignments = getattr(self._config.appearance, "slot_assignments", [])
            if assignments:
                key = mb.login.lower().strip()
                if not mb.in_feeds:
                    self._config.appearance.slot_assignments = [
                        [item for item in slot if item != key] for slot in assignments
                    ]
                elif not any(key in slot for slot in assignments):
                    placed = False
                    for slot in assignments:
                        if not slot:
                            slot.append(key)
                            placed = True
                            break
                    if not placed and assignments:
                        assignments[-1].append(key)
            save_config(self._config_path, self._config)
        return self._config

    def apply_settings(self, new_config: Config) -> Config:
        save_config(self._config_path, new_config)
        # step 16: compare the extension settings before switching over
        extensions_changed = (
            self._config.extensions.directory != new_config.extensions.directory
            or self._config.extensions.enabled != new_config.extensions.enabled
        )
        # step 15: the journal settings are compared before switching over
        mysql_changed = self._config.mysql_log != new_config.mysql_log
        self._config = new_config
        self._fetch_interval = new_config.fetch.interval_seconds
        self._cleanup_settings = new_config.cleanup
        # step 15: changed journal settings rebuild the writer without a
        # restart, so the status bar and the records stay in sync
        if mysql_changed:
            old_writer = self._dblog
            self._dblog = build_dblog(new_config.mysql_log, on_error=self._queue_dblog_notice)
            old_writer.close()
        # step 15: the settings change lands in the journal
        self.log_event('info', 'настройки', detail="конфигурация сохранена и применена")
        # step 16: extensions reload when their settings changed
        if extensions_changed:
            self._load_extensions()  # reads the new config
            self.log_event('info', 'расширение', detail=self._extension_report.status_text())
            self._ui_reports.append(self._extension_report)
        # step 9: the new interval applies without restarting the scheduler
        if self._scheduler is not None and self._scheduler.is_running:
            self._scheduler.set_interval(self._fetch_interval)
        # step 11: the auto-cleanup toggle and interval apply without a
        # restart (only when the app owns the scheduler lifecycle)
        self._sync_auto_cleanup()
        return self._config

    def _sync_auto_cleanup(self) -> None:
        """Reconcile the auto-cleanup scheduler with the current config.

        Runs after ``apply_settings``: the toggle starts/stops the
        scheduler on the fly. ``_auto_cleanup_wanted`` (set by the app
        startup) keeps the settings window from spawning schedulers in
        contexts that never started the background jobs.
        """
        if not self._auto_cleanup_wanted:
            return
        if self._cleanup_settings.auto:
            if self._auto_cleanup is not None and self._auto_cleanup.is_running:
                self._auto_cleanup.set_interval_hours(
                    self._cleanup_settings.interval_hours
                )
            else:
                self.start_auto_cleanup()
        elif self._auto_cleanup is not None:
            self._auto_cleanup.stop()
            self._auto_cleanup = None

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
        # step 13 collects fresh messages for the auto replies;
        # step 16 collects them for the extension notifiers as well
        if self._config.llm.auto_reply or self._extensions.has_notifiers():
            def _collect(mailbox: str, message: Any) -> None:
                fresh.append((mailbox, message))

            report = fetch_mailboxes(
                self._config, self._store, on_new_message=_collect
            )
        else:
            report = fetch_mailboxes(self._config, self._store)
        self._last_fetch_at = report.started_at
        self._ui_reports.append(report)
        # step 15: every fetch result lands in the MySQL journal
        for result in report.results:
            if result.failed:
                self.log_event('error', 'выборка', result.mailbox, result.error)
            elif result.new_count:
                self.log_event(
                    'info', 'выборка', result.mailbox, f"новых: {result.new_count}"
                )
        # step 16: extension notifiers over the fresh messages
        if fresh and self._extensions.has_notifiers():
            for login, message in fresh:
                for text in self._extensions.collect_notifications(login, message):
                    self.log_event('info', 'расширение', login, text)
                    self._ui_reports.append(ExtensionsNotice(text))
        # step 16: post fetch handlers of the extensions
        self._extensions.dispatch_post_fetch(report)
        # step 13: the reply pass runs only when the auto replies are on:
        # the notifiers above collect the fresh letters regardless, so the
        # flag must gate the replies (not the collection)
        if fresh and self._config.llm.auto_reply:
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
        """Short status bar summary: 'писем: N, за день: M' (2 s cache)."""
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
            return "выборка уже выполняется - пропущено"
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
        """Clean the given mailboxes by age (dialog 'Очистка', step 11)."""
        reports: list[CleanupReport] = cleanup_mailboxes(
            self._config,
            self._store,
            logins,
            older_than_days,
            keep_unread=keep_unread,
            dry_run=dry_run,
        )
        # step 15: every cleanup pass lands in the MySQL journal
        for report in reports:
            if report.failed:
                self.log_event('error', 'очистка', report.mailbox, report.error)
            else:
                prefix = 'предпросмотр: ' if report.dry_run else ""
                self.log_event(
                    "info",
                    "очистка",
                    report.mailbox,
                    f"{prefix}удалено {report.deleted}, оставлено {report.kept}, "
                    f"без даты {report.no_date}",
                )
        return reports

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
        self._auto_cleanup_wanted = True
        if not self._cleanup_settings.auto:
            return
        self._auto_cleanup = AutoCleanupScheduler(
            self._cleanup_settings.interval_hours,
            self.background_cleanup,
        )
        self._auto_cleanup.start()

    def stop_auto_cleanup(self) -> None:
        """Stop the auto cleanup scheduler (no-op when not running)."""
        self._auto_cleanup_wanted = False
        if self._auto_cleanup is not None:
            self._auto_cleanup.stop()
            self._auto_cleanup = None

    # -- step 12: LLM connection, analysis, manual reclassification ---------

    def set_slot_count(self, count: int) -> Config:
        """Persist the appearance slot count and return the updated config."""
        new_count = int(min(12, max(1, int(count))))
        self._config.appearance.slots = new_count
        assignments = getattr(self._config.appearance, "slot_assignments", [])
        if assignments:
            trimmed = [list(s) for s in assignments[:new_count]]
            while len(trimmed) < new_count:
                trimmed.append([])
            self._config.appearance.slot_assignments = trimmed
        save_config(self._config_path, self._config)
        return self._config

    def set_slot_assignments(
        self, assignments: list[list[str]], slots: Optional[int] = None
    ) -> Config:
        """Persist explicit per-slot mailbox assignments (or [] for auto)."""
        if slots is not None:
            self._config.appearance.slots = int(min(12, max(1, int(slots))))
        target_slots = self._config.appearance.slots
        if not assignments:
            self._config.appearance.slot_assignments = []
        else:
            cleaned: list[list[str]] = []
            for slot in assignments[:target_slots]:
                seen: set[str] = set()
                items: list[str] = []
                for raw in slot:
                    login = str(raw).lower().strip()
                    if login and login not in seen:
                        seen.add(login)
                        items.append(login)
                cleaned.append(items)
            while len(cleaned) < target_slots:
                cleaned.append([])
            self._config.appearance.slot_assignments = cleaned
            # Keep in_feeds in sync when a mailbox is explicitly assigned
            assigned_logins = {login for slot in cleaned for login in slot}
            for mb in self._config.mailboxes:
                if mb.login in assigned_logins:
                    mb.in_feeds = True
        save_config(self._config_path, self._config)
        self.log_event("info", "настройки", detail="обновлено назначение ящиков в слоты")
        return self._config

    def assign_slot(self, slot_index: int, logins: list[str]) -> Config:
        """Assign one slot to the given mailbox logins and persist config."""
        from p_mail_client.ui.feeds import FeedGrid

        slots = int(min(12, max(1, self._config.appearance.slots)))
        if slot_index < 0 or slot_index >= slots:
            return self._config
        current = list(getattr(self._config.appearance, "slot_assignments", []) or [])
        if not current:
            current = FeedGrid.auto_assignments(self._config.mailboxes, slots)
        while len(current) < slots:
            current.append([])
        seen: set[str] = set()
        cleaned: list[str] = []
        for raw in logins:
            key = str(raw).lower().strip()
            if key and key not in seen:
                seen.add(key)
                cleaned.append(key)
        current[slot_index] = cleaned
        return self.set_slot_assignments(current, slots=slots)

    def reset_slot_assignments(self) -> Config:
        """Reset slot assignments back to automatic distribution."""
        return self.set_slot_assignments([])

    def add_mailbox_row(self) -> str:
        """Add one empty mailbox row to the config table (menu 'Ящики').

        The new row carries no content: empty password, no custom title,
        hidden from the feeds until it is configured. The config is
        saved right away so the row survives a restart.
        """
        index = len(self._config.mailboxes) + 1
        while self._config.mailbox(f"mailbox_{index}") is not None:
            index += 1
        login = f"mailbox_{index}"
        self._config.mailboxes.append(
            MailboxConfig(login=login, password="", role="inbox", title="", in_feeds=False)
        )
        try:
            save_config(self._config_path, self._config)
        except Exception as exc:
            return f"строка {login} добавлена, но конфиг не сохранен: {exc}"
        return f"добавлена строка ящика {login} (настройте его в 'Настройки -> Ящики и роли')"

    def autoregister_db_mailboxes(self) -> str:
        """Auto-register the special-function mailboxes of the server DB.

        Reads the enabled rows of ``mail_server_mailboxes`` (the same
        MySQL section as the journal), keeps only the rows with a
        special function (``func`` filled) and appends them to the
        client config with a role guessed from the function text and
        the feeds enabled. Already present logins are skipped. The
        config is saved right away; the result is a readable summary.
        """
        from p_mail_client.dblog import DbLogError, fetch_server_mailboxes

        try:
            boxes = fetch_server_mailboxes(self._config.mysql_log)
        except DbLogError as exc:
            return f"авторегистрация невозможна: {exc}"
        added: list[str] = []
        skipped: list[str] = []
        for box in boxes:
            login = str(box.get('login', "") or "").strip().lower()
            if not login:
                continue
            func = str(box.get('func', "") or "").strip()
            if not func:
                skipped.append(f"{login}: нет спец функции")
                continue
            if self._config.mailbox(login) is not None:
                skipped.append(f"{login}: уже есть")
                continue
            role = _role_from_db_text(func, str(box.get('description', "") or ""))
            title = str(box.get('description', "") or "").strip() or login
            self._config.mailboxes.append(
                MailboxConfig(
                    login=login,
                    password=str(box.get('password', "") or ""),
                    role=role,
                    title=title,
                    in_feeds=True,
                )
            )
            added.append(f"{login} ({role})")
        if not added:
            text = "авторегистрация: специальных ящиков не найдено"
        else:
            try:
                save_config(self._config_path, self._config)
            except Exception as exc:
                return f"авторегистрация: конфиг не сохранен: {exc}"
            text = f"авторегистрация: добавлено {len(added)}: " + ", ".join(added)
        if skipped:
            text += f"; пропущено {len(skipped)}: " + "; ".join(skipped[:4])
        return text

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
        """Connection test for the LLM window; errors become readable text.

        The endpoint is probed even when the LLM is disabled in the
        saved config, so the window reports the real service state
        ('LLM ON' / 'LLM OFF' with a reason) instead of only saying
        that the feature is switched off.
        """
        llm = self._config.llm
        from p_mail_client.net.healthcheck import _llm_check

        result = _llm_check(
            {
                "enabled": llm.enabled,
                "base_url": llm.base_url,
                "model": llm.model,
                "api_key": llm.api_key,
                "timeout_seconds": llm.timeout_seconds,
            }
        )
        if result.ok:
            if result.disabled:
                return f"LLM ON (сервис доступен): {result.detail}"
            return f"LLM ON: {result.detail}"
        return f"LLM OFF: {result.detail}"

    def analyze_mailbox(
        self,
        login: str,
        only_new: bool = True,
        on_progress=None,
    ) -> ClassifyReport:
        """Batch LLM analysis of one mailbox (menu 'LLM', step 12).

        When the LLM is disabled but an extension registered an
        alternative classifier (step 16), that classifier runs instead.
        """
        client = self.llm_client()
        if client is None:
            classifier = self._extensions.classifier()
            if classifier is not None:
                return self._classify_by_extension(
                    classifier, login, only_new, on_progress=on_progress
                )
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
        """Cached messages with the category 'unknown' of one mailbox."""
        try:
            return self._store.get_messages(login, category="unknown")
        except StorageError:
            return []

    def reclassify_message(self, mailbox: str, uid: str, category: str) -> str:
        """Assign a manual category to one message (reclassification)."""
        value = str(category).strip().lower()
        if value not in ('error', 'warning', 'report', 'junk', 'unknown'):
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
            # step 15: every sent reply (or its failure) lands in the journal
            for outcome in report.outcomes:
                if outcome.sent:
                    self.log_event(
                        "info",
                        "автоответ",
                        login,
                        f"шаблон '{outcome.template}', кому: {outcome.recipient}",
                    )
                elif outcome.error:
                    self.log_event(
                        'error', 'автоответ', login, f"{outcome.uid}: {outcome.error}"
                    )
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
        # step 15: the exit event is flushed by the writer's close() below
        self.log_event('info', 'выход')
        self.stop_background_fetch()
        self.stop_auto_cleanup()
        self._store.close()
        self._dblog.close()

    # -- step 15: journal of the program run in MySQL ---------------------

    def log_event(
        self, level: str, event: str, mailbox: str = "", detail: str = ""
    ) -> None:
        """Write one event to the run journal; never raises (step 15)."""
        try:
            self._dblog.log(level, event, mailbox=mailbox, detail=detail)
        except Exception:
            pass  # the journal must never break the client

    def _queue_dblog_notice(self, text: str) -> None:
        """DB failure notice from the writer thread -> GUI queue (status bar)."""
        self._dblog_notices.append(str(text))

    def drain_dblog_notices(self) -> list[str]:
        """Take the journal failure notices queued for the GUI since the last call."""
        notices = list(self._dblog_notices)
        self._dblog_notices.clear()
        return notices

    def dblog_recent(
        self,
        limit: int = 50,
        level: Optional[str] = None,
        mailbox: Optional[str] = None,
    ) -> list:
        """Recent journal records (journal window of step 15)."""
        return self._dblog.recent(limit, level=level, mailbox=mailbox)

    def dblog_status_text(self) -> str:
        """Short journal state for the status bar ('журнал MySQL: ...')."""
        m = self._config.mysql_log
        if not m.enabled:
            return "журнал MySQL: выкл"
        text = f"журнал MySQL: {m.host}:{m.port}/{m.database}"
        last_error = str(getattr(self._dblog, 'last_error', "") or "")
        if last_error:
            text += f" (последняя ошибка: {last_error})"
        return text

    def dblog_healthcheck(self) -> str:
        """Connection test of the active writer; errors become readable text."""
        try:
            return self._dblog.healthcheck()
        except DbLogError as exc:
            return f"ошибка: {exc}"

    def dblog_healthcheck_from_dict(self, data: dict) -> str:
        """Connection test from raw settings-window form values (step 15)."""
        try:
            cfg = build_config({"mysql_log": dict(data)})
        except ConfigError as exc:
            return f"ошибка настроек: {exc}"
        try:
            return healthcheck_settings(cfg.mysql_log)
        except DbLogError as exc:
            return f"ошибка: {exc}"

    def server_checks_from_dict(self, data: dict) -> list:
        """SMTP/POP3/LLM check results from settings-window form values."""
        from p_mail_client.net.healthcheck import connection_checks_from_dict as _check

        return _check(data)

    # -- step 17: background connection status of the main window ------------

    def _connection_form_data(self) -> dict:
        """Plain dict for the healthcheck built from the current config."""
        srv = self._config.server
        llm = self._config.llm
        return {
            "smtp_host": srv.smtp_host,
            "smtp_port": srv.smtp_port,
            "pop3_host": srv.pop3_host,
            "pop3_port": srv.pop3_port,
            "timeout_seconds": srv.timeout_seconds,
            "mailboxes": [
                {"login": mb.login, "password": mb.password}
                for mb in self._config.mailboxes[:1]
            ],
            "llm": {
                "enabled": llm.enabled,
                "base_url": llm.base_url,
                "model": llm.model,
                "api_key": llm.api_key,
                "timeout_seconds": llm.timeout_seconds,
            },
        }

    def start_connection_checks(self) -> None:
        """Run the SMTP/POP3/LLM checks in a background thread.

        A pass in progress is skipped (non-blocking guard). The results
        land in :attr:`_connection_results` and reach the GUI through
        :meth:`drain_connection_results` - DearPyGui is never touched
        from the worker thread.
        """
        if not self._conn_guard.acquire(blocking=False):
            return

        def _worker() -> None:
            try:
                from p_mail_client.net.healthcheck import (
                    CheckResult,
                    connection_checks_from_dict as _check,
                )

                try:
                    results: list = _check(self._connection_form_data())
                except Exception as exc:  # never break the app by a check
                    results = [
                        CheckResult("SMTP", False, f"ошибка проверки: {exc}"),
                        CheckResult("POP3", False, f"ошибка проверки: {exc}"),
                    ]
                self._connection_results = results
            finally:
                self._conn_guard.release()

        threading.Thread(target=_worker, name="conn-check", daemon=True).start()

    def drain_connection_results(self) -> Optional[list]:
        """Latest connection check results, or None when nothing new.

        The GUI reads the pending results once; they are kept out of
        the queue afterwards, so the status row updates only when a
        fresh pass finished (started or re-run by the poll timer).
        """
        results = self._connection_results
        self._connection_results = None
        return results

    def llm_checks_from_dict(self, data: dict) -> list:
        """LLM-only check results from settings-window form values.

        Works on the unsaved form (menu "Настройки", tab LLM): the
        endpoint is probed regardless of the ``enabled`` checkbox so a
        connection can be verified before saving.
        """
        from p_mail_client.net.healthcheck import _llm_check

        return [_llm_check(data)]

    def llm_healthcheck_from_dict(self, data: dict) -> str:
        """LLM connection test from raw settings-window form values (plain text).

        Kept for backwards compatibility: the settings window now uses
        the structured :meth:`llm_checks_from_dict`.
        """
        base_url = str(data.get('base_url', "") or "").strip()
        model = str(data.get('model', "") or "").strip()
        if not base_url:
            return "ошибка настроек: base_url не задан"
        if not model:
            return "ошибка настроек: model не задан"
        try:
            timeout = int(data.get("timeout_seconds", 30) or 30)
        except (TypeError, ValueError):
            timeout = 30
        try:
            client = LlmClient(
                base_url,
                model,
                str(data.get('api_key', "") or ""),
                timeout_seconds=max(1, timeout),
                max_text_length=4000,
            )
        except LlmError as exc:
            return f"ошибка настроек: {exc}"
        note = "" if bool(data.get("enabled")) else (
            " (примечание: галочка 'Включить LLM-анализ' сейчас снята - "
            "не забудьте включить её перед сохранением)"
        )
        try:
            return client.healthcheck() + note
        except LlmError as exc:
            return f"ошибка: {exc}"

    def fetch_db_mailboxes(self, data: dict) -> list[dict]:
        """Mailboxes of the server table ``mail_server_mailboxes``.

        ``data`` is the raw mysql_log section from the settings form
        (possibly unsaved); the rows become the pick list of the
        "add mailbox from DB" control. Raises DbLogError with a
        readable message when the DB is unreachable.
        """
        from p_mail_client.dblog import fetch_server_mailboxes

        cfg = build_config({"mysql_log": dict(data)})
        return fetch_server_mailboxes(cfg.mysql_log)

    # -- step 16: extension mechanism -------------------------------------

    def _on_extension_error(self, text: str) -> None:
        """Extension failure -> journal (step 15) + status bar notice."""
        self.log_event('warning', 'расширение', detail=text)
        self._dblog_notices.append(text)

    def _load_extensions(self) -> None:
        """(Re)load the builtin and directory extensions (step 16)."""
        ext = self._config.extensions
        self._extensions = ExtensionRegistry(
            enabled=dict(ext.enabled), on_error=self._on_extension_error
        )
        self._extensions.context["extensions_directory"] = str(ext.directory)
        builtin = load_builtin_extensions(self._extensions)
        loaded = load_directory_extensions(ext.directory, self._extensions)
        self._extension_report = ExtensionLoadReport(
            directory=str(ext.directory),
            loaded=builtin.loaded + loaded.loaded,
            errors=builtin.errors + loaded.errors,
            directory_found=loaded.directory_found,
        )

    @property
    def extension_report(self) -> ExtensionLoadReport:
        """Report of the last extension load (for the status bar)."""
        return self._extension_report

    def extension_names(self) -> list[str]:
        """All known extension names (settings window prefill)."""
        names = list(self._extensions.names)
        if self._extension_report.loaded:
            for name in self._extension_report.loaded:
                if name not in names:
                    names.append(name)
        return names

    def extension_menu_entries(self) -> list[dict]:
        """Menu 'Расширения' items: (label, callback) dicts for the app."""
        return [
            {"label": entry.label, 'callback': entry.callback}
            for entry in self._extensions.menu_entries()
        ]

    def extension_feed_mailboxes(self) -> list:
        """Synthetic mailbox configs of the extension feeds (step 16)."""
        from p_mail_client.config import MailboxConfig

        return [
            MailboxConfig(
                login=entry.name, role="custom",
                title=f"{entry.name} (расширение)", in_feeds=True,
            )
            for entry in self._extensions.feed_entries()
        ]

    def extension_feed_store(self) -> Optional[Any]:
        """FeedStore proxy over the storage + extension feed providers."""
        entries = self._extensions.feed_entries()
        if not entries:
            return None
        # feed mailboxes are normalized by MailboxConfig (lower + strip),
        # so the proxy keys use the same normalization
        feeds: dict[str, Any] = {}
        for entry in entries:
            feeds.setdefault(str(entry.name).strip().lower(), entry.provider)
        return _ExtensionFeedStore(self._store, feeds)

    def stats_export_formats(self) -> list[tuple[str, Any]]:
        """(format name, handler(path, mailbox, days)) for the stats window."""
        formats: list[tuple[str, Any]] = [
            ("CSV", self.export_stats_csv)
        ]
        for entry in self._extensions.stats_export_entries():
            formats.append((entry.name, entry.handler))
        return formats

    def _classify_by_extension(
        self,
        entry: ClassifierEntry,
        login: str,
        only_new: bool,
        on_progress: Any = None,
    ) -> ClassifyReport:
        """Batch classification of one mailbox by an extension (step 16)."""
        mb = str(login).lower().strip()
        report = ClassifyReport(mailbox=mb)
        try:
            messages = (
                self._store.get_messages(mb, category="")
                if only_new
                else self._store.get_messages(mb)
            )
        except StorageError as exc:
            report.error = str(exc)
            return report
        total = len(messages)
        for index, row in enumerate(messages):
            uid = str(row.get('uid', ""))
            if on_progress is not None:
                try:
                    on_progress(index, total, uid)
                except Exception:
                    pass
            try:
                result = entry.handler(row)
                category = str(
                    result.get("category") if isinstance(result, dict)
                    else getattr(result, 'category', "")
                )
                severity = str(
                    result.get("severity") if isinstance(result, dict)
                    else getattr(result, 'severity', "")
                )
            except Exception as exc:  # one message never stops the pass
                report.failed += 1
                report.errors.append(f"{uid}: {exc}")
                continue
            try:
                self._store.set_classification(mb, uid, category, severity)
            except StorageError as exc:
                report.failed += 1
                report.errors.append(f"{uid}: {exc}")
                continue
            report.analyzed += 1
        if on_progress is not None:
            try:
                on_progress(total, total, "")
            except Exception:
                pass
        return report

    # -- step 8: message window & compose actions ------------------------------

    def mark_read_message(self, mailbox: str, uid: str, read: bool) -> None:
        """Flip the read flag of one cached message (message window)."""
        try:
            self._store.mark_read(mailbox, [uid], read)
        except StorageError:
            pass
        # step 15: user action lands in the journal
        self.log_event(
            'info', 'прочитано' if read else 'непрочитано', mailbox, uid
        )

    def delete_message_on_server(self, mailbox: str, uid: str) -> str:
        """Delete one message on the POP3 server (DELE) and in the cache."""
        notice = self._delete_message_on_server(mailbox, uid)
        # step 15: user action lands in the journal
        self.log_event('info', 'удаление', mailbox, f"{uid}: {notice}")
        return notice

    def _delete_message_on_server(self, mailbox: str, uid: str) -> str:
        """The DELE pass itself (without journaling; step 8 helper)."""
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
            (item for item in rows if str(item.get('uid', "")) == str(uid)), None
        )
        if row is None:
            raise StorageError(f"message {uid!r} not found in cache of {mailbox!r}")
        msg = EmailMessage()
        msg['From'] = str(row.get('from_', "") or 'unknown@local')
        msg['To'] = str(row.get('to_', "") or 'unknown@local')
        msg['Subject'] = str(row.get('subject', "") or '(без темы)')
        date_ts = row.get("date_ts")
        if date_ts is not None:
            msg["Date"] = formatdate(float(date_ts), localtime=True)
        msg.set_content(str(row.get('body', "") or ""))
        target.parent.mkdir(parents=True, exist_ok=True)
        with open(target, "wb") as fh:
            fh.write(msg.as_bytes())

    def send_reply(self, sender: str, recipient: str, subject: str, body: str):
        """Send a reply (or a new message) over SMTP from the compose dialog."""
        from p_mail_client.net.smtp_client import send_message

        srv = self._config.server
        mb = self._config.mailbox(sender)
        try:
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
        except Exception as exc:
            # step 15: a failed send attempt lands in the journal as well
            self.log_event(
                "error",
                "отправка письма",
                sender,
                f"кому: {recipient}; тема: {subject}; ошибка: {exc}",
            )
            raise
        accepted = bool(getattr(result, "accepted", True))
        # step 15: every outgoing message lands in the journal
        self.log_event(
            'info' if accepted else 'warning',
            "отправка письма",
            sender,
            f"кому: {recipient}; тема: {subject}"
            + ("" if accepted else '; сервер не принял'),
        )
        if mb is not None:
            try:
                # the manual send is not tied to one cached message, so the
                # ``uid`` column stays empty (it must not leak recipient
                # addresses into the "one reply per uid" set) and the
                # subject goes to ``template`` for the history
                self._store.log_reply(
                    mb.login,
                    "",
                    "(ручная отправка)",
                    time.time(),
                    bool(result.accepted),
                    f"тема: {subject}; кому: {recipient}; {result.detail}",
                )
            except StorageError:
                pass
        return result


def _eml_path(path: object) -> Path:
    """Normalize the file_dialog result (str / dict) into an .eml Path."""
    raw = path
    if isinstance(raw, dict):
        raw = raw.get('file_path') or raw.get('full_path') or raw.get('file_name') or ""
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
    candidates = [Path(example_path)]
    # PyInstaller builds keep the bundled example config in _MEIPASS,
    # so the exe finds its defaults regardless of the working directory
    meipass = getattr(sys, "_MEIPASS", None)
    if meipass:
        candidates.append(Path(meipass) / EXAMPLE_CONFIG_PATH.name)
    for candidate in candidates:
        if candidate.is_file():
            return load_config(candidate), target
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
    # step 15: the startup event lands in the MySQL journal
    controller.log_event(
        'info', 'запуск', detail=f"конфигурация: {save_target}"
    )
    return MailClientApp(controller), controller


def main() -> int:
    app, controller = create_app()
    try:
        app.run()
    finally:
        controller.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
