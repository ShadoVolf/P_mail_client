"""Main DearPyGui application window: right-side control panel and free
feed slot windows.

The control panel (mailboxes, feed slot count, quick actions, status
bar) is a separate window docked to the right edge of the screen.
Every feed slot is a free (movable, resizable) window placed on the
rest of the screen; their positions and sizes adapt automatically to
the slot count from the appearance settings and the current screen
size. All data operations go through the controller; the GUI never
imports poplib/smtplib/sqlite.
"""

from __future__ import annotations

import time
from typing import Any, Optional, Protocol

import dearpygui.dearpygui as dpg

from p_mail_client.config import Config
from p_mail_client.ui import layout, theme
from p_mail_client.ui.cleanup_window import CleanupModel, CleanupWindow
from p_mail_client.ui.compose_window import ComposeActions, ComposeModel, ComposeWindow
from p_mail_client.ui.feeds import FeedBoard, FeedStore, FeedsView
from p_mail_client.ui.llm_window import LlmActions, LlmModel, LlmWindow
from p_mail_client.ui.log_window import LogActions, LogModel, LogWindow
from p_mail_client.ui.message_view import MessageActions, MessageView, MessageWindow
from p_mail_client.ui.settings_window import SettingsWindow
from p_mail_client.ui.stats_window import StatsModel, StatsWindow

#: Window title and control panel caption of the client.
APP_TITLE = "Mail Morion Client"


class ClientController(Protocol):
    """Abstraction separating GUI from storage/network layers."""

    @property
    def config(self) -> Config: ...

    @property
    def store(self) -> Optional[FeedStore]:
        """Local message storage; None in lightweight test controllers."""
        ...

    def unread_counts(self) -> dict[str, int]: ...

    def total_messages(self) -> int: ...

    def last_fetch_text(self) -> str: ...

    def seconds_until_next_fetch(self) -> int: ...

    def toggle_mailbox_in_feeds(self, login: str) -> Config: ...

    def apply_settings(self, new_config: Config) -> Config: ...

    def refresh_now(self) -> str: ...

    # -- step 8: message window & compose actions --------------------------

    def mark_read_message(self, mailbox: str, uid: str, read: bool) -> None: ...

    def delete_message_on_server(self, mailbox: str, uid: str) -> str: ...

    def save_eml(self, mailbox: str, uid: str, path: Any) -> None: ...

    def send_reply(
        self, sender: str, recipient: str, subject: str, body: str
    ) -> Any: ...


class MailClientApp:
    """Main window shell for Mail Morion Client (DearPyGui)."""

    MAIN_PANEL_TAG = "main_panel_window"
    LEFT_LIST_TAG = "main_left_mailboxes_list"
    SLOT_INPUT_TAG = "main_slots_input"
    FEEDS_TOOLBAR_TAG = "main_feeds_toolbar"
    STATUS_BOX_TAG = "main_status_bar_box"
    STATUS_CONN_TAG = "main_status_conn_row"
    STATUS_TEXT_TAG = "main_status_bar_text"
    NOTICE_POPUP_TAG = "main_feature_notice_modal"
    MENU_BAR_TAG = "main_menu_bar"

    def __init__(self, controller: ClientController) -> None:
        self._controller = controller
        self._status_notice = ""
        self._panel_visible = True
        self._settings_win: SettingsWindow | None = None
        # Feeds of step 7 are bound only when the controller provides a
        # storage (the real AppController does; lightweight test
        # controllers may not).
        self._store: FeedStore | None = getattr(controller, "store", None)
        self._feed_board: FeedBoard | None = None
        self._feeds_view: FeedsView | None = None
        self._slot_count: int = 4
        self._slot_rects: list[tuple[int, int, int, int]] = []
        self._last_slots_area: layout.Rect | None = None
        self._last_layout: layout.MainLayout | None = None
        self._message_window: MessageWindow | None = None
        self._compose_window: ComposeWindow | None = None
        self._stats_window: StatsWindow | None = None
        self._cleanup_window: CleanupWindow | None = None
        self._llm_window: LlmWindow | None = None
        self._log_window: LogWindow | None = None
        self._last_status_refresh = 0.0
        self._last_conn_check = 0.0

    @property
    def controller(self) -> ClientController:
        return self._controller

    def build_ui(
        self,
        *,
        width: int = layout.DEFAULT_SCREEN_WIDTH,
        height: int = layout.DEFAULT_SCREEN_HEIGHT,
    ) -> layout.MainLayout:
        """Build themes, fonts, menu bar, panels and status bar in active dpg context."""
        if not dpg.does_item_exist(theme.DEFAULT_FONT_TAG):
            theme.setup_fonts()
        theme.setup_theme()

        appearance = getattr(self._controller.config, "appearance", None)
        if appearance is not None:
            self._slot_count = int(
                min(layout.MAX_SLOT_COUNT, max(1, int(appearance.slots)))
            )

        self._build_menu_bar()
        self._build_panels()

        main_layout = self.apply_layout(width, height)
        layout.bind_resize_handler(self._on_viewport_resize)

        self.refresh_mailbox_list()
        self.refresh_status_bar()
        return main_layout

    def run(
        self,
        *,
        title: str = APP_TITLE,
        width: int = layout.DEFAULT_SCREEN_WIDTH,
        height: int = layout.DEFAULT_SCREEN_HEIGHT,
    ) -> None:
        """Create DearPyGui context & viewport, build UI and enter main loop.

        The main loop is manual (render_dearpygui_frame) so the app can
        poll the fetch scheduler report queue every frame and refresh
        the status bar countdown without touching DearPyGui from the
        scheduler thread (plan.md, risk section).
        """
        dpg.create_context()
        try:
            theme.setup_fonts()
            dpg.create_viewport(
                title=title,
                width=width,
                height=height,
                min_width=760,
                min_height=520,
            )
            self.build_ui(width=width, height=height)
            dpg.setup_dearpygui()
            dpg.show_viewport()
            self._start_background_jobs()
            while dpg.is_dearpygui_running():
                dpg.render_dearpygui_frame()
                self.poll_background_events()
            self._stop_background_jobs()
        finally:
            dpg.destroy_context()

    # -- Background jobs of step 9 (fetch scheduler) -------------------------

    def _start_background_jobs(self) -> None:
        """Start the background fetch and auto cleanup schedulers."""
        starter = getattr(self._controller, "start_background_fetch", None)
        if callable(starter):
            starter()
        auto_cleanup = getattr(self._controller, "start_auto_cleanup", None)
        if callable(auto_cleanup):
            auto_cleanup()
        # step 17: first connection status pass for the status bar
        conn_checks = getattr(self._controller, "start_connection_checks", None)
        if callable(conn_checks):
            conn_checks()
            self._last_conn_check = time.monotonic()

    def _stop_background_jobs(self) -> None:
        """Stop the background schedulers before shutdown."""
        stoppers = (
            "stop_background_fetch",
            "stop_auto_cleanup",
        )
        for name in stoppers:
            stopper = getattr(self._controller, name, None)
            if callable(stopper):
                stopper()

    def poll_background_events(self) -> None:
        """Fetch-report queue poll + 1 Hz status bar countdown refresh.

        Called once per rendered frame from the main loop; safe to call
        directly in tests (no-op without a running scheduler). Since step
        15 the journal failure notices (MySQL writer thread) are drained
        here too: they surface in the status bar the same way.
        """
        notices: list[str] = []
        drain_notices = getattr(self._controller, "drain_dblog_notices", None)
        if callable(drain_notices):
            notices = drain_notices()
        # step 17: connection status row (SMTP OK / POP3 OK / LLM ON) -
        # results come from the background checker, re-run every 60 s
        drain_conn = getattr(self._controller, "drain_connection_results", None)
        if callable(drain_conn):
            results = drain_conn()
            if results is not None:
                self.render_connection_status(results)
            now_conn = time.monotonic()
            if now_conn - self._last_conn_check >= 60.0:
                self._last_conn_check = now_conn
                rerun = getattr(self._controller, "start_connection_checks", None)
                if callable(rerun):
                    rerun()
        drain = getattr(self._controller, "drain_ui_reports", None)
        if callable(drain):
            reports = drain()
            if reports:
                notice = reports[-1].status_text()
                if notices:
                    notice = f"{notice} | {notices[-1]}"
                self._after_data_change(notice)
                return
        if notices:
            self.refresh_status_bar(notice=notices[-1])
            return
        now = time.monotonic()
        if now - self._last_status_refresh >= 1.0:
            self._last_status_refresh = now
            self.refresh_status_bar()

    # -- UI construction -------------------------------------------------------

    def _build_menu_bar(self) -> None:
        with dpg.viewport_menu_bar(tag=self.MENU_BAR_TAG):
            dpg.add_menu_item(label="Обновить", callback=self._on_refresh_clicked)
            with dpg.menu(label="Ящики"):
                dpg.add_menu_item(
                    label="Добавить ящик (пустая строка)",
                    callback=self._on_add_mailbox_row,
                )
                dpg.add_menu_item(
                    label="Авторегистрация спец. ящиков (БД)",
                    callback=self._on_autoregister_mailboxes,
                )
                dpg.add_separator()
                dpg.add_menu_item(
                    label="Скрыть/показать панель",
                    callback=self._on_toggle_mailboxes_panel,
                )
            dpg.add_menu_item(
                label="Очистка",
                callback=self._on_open_cleanup,
            )
            dpg.add_menu_item(
                label="Статистика",
                callback=self._on_open_stats,
            )
            dpg.add_menu_item(
                label="LLM",
                callback=self._on_open_llm,
            )
            dpg.add_menu_item(
                label="Журнал",
                callback=self._on_open_log,
            )
            dpg.add_menu_item(label="Настройки", callback=self.open_settings)
            self._build_extensions_menu()

    def _build_extensions_menu(self) -> None:
        """Menu 'Расширения' from the registry entry points (step 16).

        Every enabled extension that registered a menu item appears
        here; its callback opens the extension window. Without any
        extensions the item stays disabled with a hint.
        """
        provider = getattr(self._controller, "extension_menu_entries", None)
        entries = provider() if callable(provider) else []
        with dpg.menu(label="Расширения"):
            if not entries:
                dpg.add_menu_item(label="(нет расширений)", enabled=False)
                return
            for entry in entries:
                dpg.add_menu_item(
                    label=str(entry.get('label', "")),
                    callback=lambda _s, _a, cb=entry.get("callback"): self._on_extension_menu(cb),
                )

    def _on_extension_menu(self, callback: Any) -> None:
        """Run one extension menu callback (isolated: errors do not kill the app)."""
        try:
            if callable(callback):
                callback()
        except Exception as exc:
            self._show_notice('Расширение', f"Ошибка расширения: {exc}")

    def _rebuild_menu_bar(self) -> None:
        """Rebuild the menu bar (extension reload after settings, step 16)."""
        if dpg.does_item_exist(self.MENU_BAR_TAG):
            dpg.delete_item(self.MENU_BAR_TAG)
        self._build_menu_bar()

    def _build_panels(self) -> None:
        """Right-side control panel: mailboxes, slot count, quick actions."""
        with dpg.window(
            label=APP_TITLE,
            tag=self.MAIN_PANEL_TAG,
            no_close=True,
            no_collapse=True,
            no_resize=True,
        ) as panel:
            theme.bind(panel, theme.STATUS_BAR_THEME)

            # feed slot count + quick actions
            with dpg.group(horizontal=True, tag=self.FEEDS_TOOLBAR_TAG):
                dpg.add_text("Слотов:", color=theme.MUTED)
                dpg.add_input_int(
                    tag=self.SLOT_INPUT_TAG,
                    default_value=self._slot_count,
                    min_value=1,
                    max_value=layout.MAX_SLOT_COUNT,
                    min_clamped=True,
                    max_clamped=True,
                    width=76,
                    callback=self._on_slot_input_changed,
                )
                refresh_btn = dpg.add_button(
                    label="Обновить все",
                    callback=self._on_refresh_clicked,
                )
                theme.bind(refresh_btn, theme.USE_BUTTON_THEME)
                settings_btn = dpg.add_button(
                    label="Настройки",
                    callback=self.open_settings,
                )
                theme.bind(settings_btn, theme.NOT_USE_BUTTON_THEME)
            dpg.add_separator()

            # mailbox cards fill the panel above the status box
            with dpg.child_window(
                height=-78,
                border=False,
                no_scrollbar=False,
            ):
                theme.hint("Роль, непрочитанные и видимость в лентах")
                dpg.add_separator()
                dpg.add_spacer(height=2)
                dpg.add_group(tag=self.LEFT_LIST_TAG)

            with dpg.child_window(
                tag=self.STATUS_BOX_TAG,
                height=62,
                border=True,
                no_scrollbar=True,
            ) as status_box:
                theme.bind(status_box, theme.STATUS_BAR_THEME)
                with dpg.group(horizontal=True, tag=self.STATUS_CONN_TAG):
                    dpg.add_text(
                        "проверка соединений...",
                        color=theme.MUTED,
                    )
                dpg.add_text("", tag=self.STATUS_TEXT_TAG, color=theme.TEXT, wrap=-1)

    # -- Layout & Resize -------------------------------------------------------

    def apply_layout(self, width: int, height: int) -> layout.MainLayout:
        """Compute and apply window positions and sizes for given viewport dimensions."""
        ml = layout.compute_main_layout(width, height)
        menu_h = 30
        panel_w = self._panel_width(width)
        if self._panel_visible:
            if dpg.does_item_exist(self.MAIN_PANEL_TAG):
                dpg.configure_item(self.MAIN_PANEL_TAG, show=True)
            panel_rect = layout.Rect(
                x=max(0, width - panel_w - 8),
                y=menu_h + 6,
                width=panel_w,
                height=max(320, height - menu_h - 14),
            )
            layout.apply_rect(self.MAIN_PANEL_TAG, panel_rect)
            slots_area = layout.Rect(
                x=8,
                y=menu_h + 8,
                width=max(120, panel_rect.x - 18),
                height=max(120, panel_rect.height - 8),
            )
        else:
            if dpg.does_item_exist(self.MAIN_PANEL_TAG):
                dpg.configure_item(self.MAIN_PANEL_TAG, show=False)
            slots_area = layout.Rect(
                x=8,
                y=menu_h + 8,
                width=max(120, width - 24),
                height=max(120, height - menu_h - 24),
            )
        self._layout_feeds(slots_area)
        self._last_layout = ml
        return ml

    def _panel_width(self, width: int) -> int:
        """Control panel width: a third of the screen, clamped to 300..430."""
        return int(min(430, max(300, width * 0.27)))

    # -- Feeds area (step 7): free slot windows ---------------------------------

    def _layout_feeds(self, area: layout.Rect) -> None:
        """Auto-fit the free feed slot windows over the given screen area."""
        if self._store is None:
            return
        self._last_slots_area = area
        rects = layout.compute_slot_rects(self._slot_count, area)
        self._slot_rects = [(r.x, r.y, r.width, r.height) for r in rects]
        if self._feeds_view is None:
            self._create_feeds_view()
        else:
            self._feeds_view.set_slot_rects(self._slot_rects)

    def _create_feeds_view(self) -> None:
        """Create the feed board and view bound to the main window.

        Since step 16 the extension feeds (register_feed) join the
        board as extra mailboxes served by their providers through the
        routing store of the controller.
        """
        mailboxes = list(self._controller.config.mailboxes)
        store: FeedStore | None = self._store
        extra_feed_boxes = getattr(self._controller, "extension_feed_mailboxes", None)
        if callable(extra_feed_boxes):
            extras = extra_feed_boxes()
            if extras:
                proxy = self._controller.extension_feed_store()
                if proxy is not None:
                    store = proxy
                mailboxes = list(mailboxes) + list(extras)
        # keep the rects in sync with the current slot count: after a
        # slot-count change the cached rects may describe fewer/more
        # windows than the new board owns
        if (
            self._last_slots_area is not None
            and len(self._slot_rects) != self._slot_count
        ):
            rects = layout.compute_slot_rects(self._slot_count, self._last_slots_area)
            self._slot_rects = [(r.x, r.y, r.width, r.height) for r in rects]
        self._feed_board = FeedBoard(
            mailboxes,
            store,
            slots=self._slot_count,
        )
        self._feeds_view = FeedsView(
            self._feed_board,
            on_refresh=self._on_feeds_refresh_now,
            on_open=self._on_feed_message_open,
            on_delete=self._on_feed_message_delete,
            on_status=lambda text: self.refresh_status_bar(notice=text),
        )
        self._feeds_view.build(self.MAIN_PANEL_TAG, self._slot_rects)
        self._feeds_view.refresh()

    def _rebuild_feeds(self) -> None:
        """Recreate the feed board after in_feeds, settings or slot change."""
        if self._feeds_view is None or self._feed_board is None:
            return
        for index in range(len(self._feed_board.feeds) + layout.MAX_SLOT_COUNT):
            tag = f"feeds_slot_{index}"
            if dpg.does_item_exist(tag):
                dpg.delete_item(tag)
        self._feeds_view = None
        self._feed_board = None
        self._create_feeds_view()

    def _after_data_change(self, notice: str | None = None) -> None:
        """Refresh mailbox list, feeds and status bar after a data change."""
        self.refresh_mailbox_list()
        if self._feeds_view is not None:
            self._feeds_view.refresh()
        self.refresh_status_bar(notice=notice)

    # -- Feed callbacks (step 7/8 -> controller) --------------------------------

    def _on_feeds_refresh_now(self) -> None:
        notice = self._controller.refresh_now()
        self._after_data_change(notice)

    def _on_feed_message_delete(self, row: Any) -> None:
        notice = self._controller.delete_message_on_server(row.mailbox, row.uid)
        self._after_data_change(notice)

    def _on_feed_message_open(self, row: Any) -> None:
        """Open the message window (step 8) for one feed row."""
        message = self._cached_message(row.mailbox, row.uid)
        if message is None:
            self.refresh_status_bar(notice=f"письмо {row.uid} не найдено в кэше")
            return
        rect = layout.dialog_rect(
            *layout.screen_size(), width_ratio=0.62, height_ratio=0.74, min_w=640, min_h=460
        )
        actions = MessageActions(
            mark_read=self._controller.mark_read_message,
            delete_message=self._on_message_deleted,
            save_eml=self._controller.save_eml,
            copy_text=self._copy_text,
            open_reply=self._open_reply,
        )
        self._message_window = MessageWindow(
            MessageView(actions),
            sender=row.mailbox,
            rect=(rect.x, rect.y, rect.width, rect.height),
        )
        self._message_window.show(message)
        self._after_data_change()

    def _on_message_deleted(self, mailbox: str, uid: str) -> None:
        notice = self._controller.delete_message_on_server(mailbox, uid)
        self._after_data_change(notice)

    def _cached_message(self, mailbox: str, uid: str) -> dict | None:
        """One cached message dict by (mailbox, uid), or None."""
        try:
            rows = self._store.get_messages(mailbox)  # type: ignore[union-attr]
        except Exception:
            return None
        for item in rows:
            if str(item.get('uid', "")) == str(uid):
                return item
        return None

    def _copy_text(self, text: str) -> None:
        """Copy the message text to the clipboard."""
        try:
            dpg.set_clipboard_text(text)
        except Exception:
            pass

    # -- Compose dialog (step 8) -------------------------------------------------

    def _open_reply(self, draft: Any) -> None:
        """Open the compose dialog (step 8) prefilled with a reply draft."""
        rect = layout.dialog_rect(
            *layout.screen_size(), width_ratio=0.55, height_ratio=0.62, min_w=560, min_h=380
        )
        model = ComposeModel(ComposeActions(send=self._send_reply))
        self._compose_window = ComposeWindow(
            model,
            senders=[mb.login for mb in self._controller.config.mailboxes],
            rect=(rect.x, rect.y, rect.width, rect.height),
        )
        self._compose_window.show(draft)

    def _send_reply(self, sender: str, recipient: str, subject: str, body: str):
        result = self._controller.send_reply(sender, recipient, subject, body)
        accepted = bool(getattr(result, "accepted", True))
        self.refresh_status_bar(
            notice="письмо отправлено" if accepted else 'отправка не принята сервером'
        )
        return result

    def _on_open_stats(self) -> None:
        """Open the statistics window (step 10) for one mailbox or all."""
        provider = getattr(self._controller, "stats_summary", None)
        if not callable(provider):
            self._show_notice(
                "Статистика",
                "Статистика доступна, когда хранилище подключено.",
            )
            return
        rect = layout.dialog_rect(
            *layout.screen_size(), width_ratio=0.7, height_ratio=0.82, min_w=760, min_h=560
        )
        model = StatsModel(self._controller.config.mailboxes, provider)
        exporter = getattr(self._controller, "export_stats_csv", None)
        # step 16: extension exporters join CSV in the format combo
        formats_provider = getattr(self._controller, "stats_export_formats", None)
        exporters = formats_provider() if callable(formats_provider) else None
        if not exporters:
            exporters = None
        self._stats_window = StatsWindow(
            model,
            on_export=exporter if callable(exporter) else None,
            exporters=exporters,
            rect=(rect.x, rect.y, rect.width, rect.height),
            on_status=lambda text: self.refresh_status_bar(notice=text),
        )
        self._stats_window.show()

    def _on_open_cleanup(self) -> None:
        """Open the cleanup dialog (step 11): manual and auto cleanup."""
        runner = getattr(self._controller, "run_cleanup", None)
        if not callable(runner):
            self._show_notice(
                "Очистка",
                "Очистка доступна, когда хранилище подключено.",
            )
            return
        rect = layout.dialog_rect(
            *layout.screen_size(), width_ratio=0.5, height_ratio=0.62, min_w=520, min_h=420
        )
        cleanup_cfg = getattr(self._controller, "cleanup_settings", None)
        days = getattr(cleanup_cfg, "older_than_days", 30) if cleanup_cfg is not None else 30
        keep_unread = getattr(cleanup_cfg, "keep_unread", False) if cleanup_cfg is not None else False
        model = CleanupModel(
            self._controller.config.mailboxes,
            runner,
            older_than_days=days,
            keep_unread=keep_unread,
        )
        self._cleanup_window = CleanupWindow(
            model,
            on_status=lambda text: self.refresh_status_bar(notice=text),
            rect=(rect.x, rect.y, rect.width, rect.height),
        )
        self._cleanup_window.show()

    def _on_open_llm(self) -> None:
        """Open the LLM dialog (step 12): connection, analysis, reclassification."""
        analyzer = getattr(self._controller, "analyze_mailbox", None)
        if not callable(analyzer):
            self._show_notice(
                "LLM",
                "LLM-анализ доступен при подключённом хранилище.",
            )
            return
        rect = layout.dialog_rect(
            *layout.screen_size(), width_ratio=0.52, height_ratio=0.66, min_w=560, min_h=440
        )
        actions = LlmActions(
            healthcheck=self._controller.llm_healthcheck,
            analyze=lambda login, only_new, on_progress=None: analyzer(
                login, only_new, on_progress=on_progress
            ),
            list_unknown=self._controller.unknown_messages,
            reclassify=self._controller.reclassify_message,
        )
        model = LlmModel(self._controller.config.mailboxes, actions)
        self._llm_window = LlmWindow(
            model,
            rect=(rect.x, rect.y, rect.width, rect.height),
            on_status=lambda text: self.refresh_status_bar(notice=text),
        )
        self._llm_window.show()

    def _on_open_log(self) -> None:
        """Open the journal window (step 15): recent MySQL log records."""
        provider = getattr(self._controller, "dblog_recent", None)
        if not callable(provider):
            self._show_notice(
                "Журнал",
                "Журнал работы доступен с контроллером шага 15.",
            )
            return
        rect = layout.dialog_rect(
            *layout.screen_size(), width_ratio=0.66, height_ratio=0.72, min_w=680, min_h=460
        )
        actions = LogActions(
            provider=provider,
            status=self._controller.dblog_status_text,
        )
        model = LogModel(self._controller.config.mailboxes, actions)
        self._log_window = LogWindow(
            model,
            rect=(rect.x, rect.y, rect.width, rect.height),
            on_status=lambda text: self.refresh_status_bar(notice=text),
        )
        self._log_window.show()

    def _on_viewport_resize(self, width: int, height: int) -> None:
        self.apply_layout(width, height)

    # -- Dynamic data refresh --------------------------------------------------

    def refresh_mailbox_list(self) -> None:
        """Redraw the left mailbox list from current controller config and unread counts."""
        if not dpg.does_item_exist(self.LEFT_LIST_TAG):
            return
        dpg.delete_item(self.LEFT_LIST_TAG, children_only=True)

        cfg = self._controller.config
        counts = self._controller.unread_counts()

        if not cfg.mailboxes:
            theme.hint(
                "нет настроенных ящиков. Добавьте их в меню 'Настройки' "
                "или в меню 'Ящики'.",
                parent=self.LEFT_LIST_TAG,
                wrap=240,
            )
            return

        for mb in cfg.mailboxes:
            unread = int(counts.get(mb.login, 0))
            role_col = theme.role_color(mb.role)
            with dpg.child_window(
                parent=self.LEFT_LIST_TAG,
                height=88,
                border=True,
                no_scrollbar=True,
            ) as card:
                theme.bind(card, theme.CARD_THEME)
                with dpg.group(horizontal=True):
                    title_id = dpg.add_text(mb.title or mb.login, color=role_col)
                    theme.bind_font(title_id, theme.HEADER_FONT_TAG)
                with dpg.group(horizontal=True):
                    login_id = dpg.add_text(mb.login, color=theme.MUTED)
                    theme.bind_font(login_id, theme.SMALL_FONT_TAG)
                    role_id = dpg.add_text(f"[{theme.role_label(mb.role)}]", color=role_col)
                    theme.bind_font(role_id, theme.SMALL_FONT_TAG)
                with dpg.group(horizontal=True):
                    unread_color = theme.WARN if unread > 0 else theme.MUTED
                    unread_text = (
                        f"Непрочитано: {unread}" if unread > 0 else 'Все прочитаны'
                    )
                    dpg.add_text(unread_text, color=unread_color)
                    btn_label = 'В лентах' if mb.in_feeds else 'Скрыт'
                    btn_id = dpg.add_button(
                        label=btn_label,
                        width=96,
                        callback=lambda _s, _a, login=mb.login: self._on_toggle_feed(login),
                    )
                    theme.bind(
                        btn_id,
                        theme.USE_BUTTON_THEME if mb.in_feeds else theme.NOT_USE_BUTTON_THEME,
                    )
            dpg.add_spacer(parent=self.LEFT_LIST_TAG, height=2)

    def render_connection_status(self, results: Any) -> None:
        """Colored connection row in the status bar (step 17).

        Renders 'SMTP OK', 'POP3 OK', 'LLM ON' in green (or 'OFF' in
        red / muted-ON for a service that answers but is switched off
        in the settings). ``results`` is a list of CheckResult-like
        objects produced by the background checker of the controller.
        """
        if not dpg.does_item_exist(self.STATUS_CONN_TAG):
            return
        dpg.delete_item(self.STATUS_CONN_TAG, children_only=True)
        for item in list(results or []):
            name = str(getattr(item, "name", "")).strip()
            if not name:
                continue
            state = str(getattr(item, "state_text", "OFF")).strip() or "OFF"
            ok = bool(getattr(item, "ok", False))
            disabled = bool(getattr(item, "disabled", False))
            if ok and not disabled:
                color = theme.OK
            elif ok and disabled:
                color = theme.MUTED
            else:
                color = theme.BAD
            dpg.add_text(f"{name} {state}", color=color, parent=self.STATUS_CONN_TAG)

    def refresh_status_bar(self, notice: str | None = None) -> None:
        """Update status bar text with server, last fetch, message count, countdown."""
        if notice is not None:
            self._status_notice = notice
        cfg = self._controller.config
        srv = f"SMTP {cfg.server.smtp_host}:{cfg.server.smtp_port}, POP3 {cfg.server.pop3_host}:{cfg.server.pop3_port}"
        last_fetch = self._controller.last_fetch_text()
        total = self._controller.total_messages()
        next_s = self._controller.seconds_until_next_fetch()
        parts = [
            srv,
            f"выборка {last_fetch}",
        ]
        brief = getattr(self._controller, "brief_stats_text", None)
        if callable(brief):
            parts.append(brief())
        else:
            parts.append(f"писем: {total}")
        parts.append(f"до следующей выборки {next_s} с")
        # step 15: short journal state in the status bar
        dblog_text = getattr(self._controller, "dblog_status_text", None)
        if callable(dblog_text):
            parts.append(dblog_text())
        if self._status_notice:
            parts.append(self._status_notice)
        text = "  |  ".join(parts)
        if dpg.does_item_exist(self.STATUS_TEXT_TAG):
            dpg.set_value(self.STATUS_TEXT_TAG, text)
        self._last_status_refresh = time.monotonic()

    # -- Menu & control callbacks ----------------------------------------------

    def _on_refresh_clicked(self) -> None:
        msg = self._controller.refresh_now()
        self._after_data_change(msg)

    def _on_toggle_mailboxes_panel(self) -> None:
        """Show/hide the right-side control panel."""
        self._panel_visible = not self._panel_visible
        w, h = layout.screen_size()
        self.apply_layout(w, h)

    def _on_add_mailbox_row(self) -> None:
        """Menu 'Ящики': add one empty mailbox row to the config table.

        The row carries no content (empty password, no title beyond the
        login, hidden from the feeds until configured in the settings).
        """
        adder = getattr(self._controller, "add_mailbox_row", None)
        if not callable(adder):
            self._show_notice('Ящики', 'Добавление ящиков доступно с основным контроллером.')
            return
        notice = adder()
        self._after_data_change(notice)

    def _on_autoregister_mailboxes(self) -> None:
        """Menu 'Ящики': auto-register the special-function DB mailboxes."""
        runner = getattr(self._controller, "autoregister_db_mailboxes", None)
        if not callable(runner):
            self._show_notice(
                "Ящики",
                "Авторегистрация доступна с основным контроллером (нужен доступ к БД).",
            )
            return
        notice = runner()
        self._after_data_change(notice)

    def _on_slot_input_changed(self, sender, app_data) -> None:
        """Slot count input on the panel: apply, save and re-layout."""
        try:
            count = int(dpg.get_value(self.SLOT_INPUT_TAG))
        except (TypeError, ValueError):
            return
        self._set_slot_count(count)

    def _set_slot_count(self, count: int) -> None:
        """Switch the number of visible feed slots and rebuild the feeds."""
        count = int(min(layout.MAX_SLOT_COUNT, max(1, int(count))))
        if count == self._slot_count:
            return
        self._slot_count = count
        if dpg.does_item_exist(self.SLOT_INPUT_TAG):
            dpg.set_value(self.SLOT_INPUT_TAG, count)
        saver = getattr(self._controller, "set_slot_count", None)
        if callable(saver):
            saver(count)
        self._rebuild_feeds()
        w, h = layout.screen_size()
        self.apply_layout(w, h)

    def _on_toggle_feed(self, login: str) -> None:
        self._controller.toggle_mailbox_in_feeds(login)
        self.refresh_mailbox_list()
        self._rebuild_feeds()

    def open_settings(self) -> None:
        """Open the modal Settings dialog for all configuration sections."""
        test_mysql = getattr(self._controller, "dblog_healthcheck_from_dict", None)
        test_server = getattr(self._controller, "server_checks_from_dict", None)
        test_llm = getattr(self._controller, "llm_checks_from_dict", None)
        fetch_db_boxes = getattr(self._controller, "fetch_db_mailboxes", None)
        known_extensions = getattr(self._controller, "extension_names", None)
        self._settings_win = SettingsWindow(
            self._controller.config,
            on_save=self._on_settings_saved,
            on_test_mysql=test_mysql if callable(test_mysql) else None,
            on_test_server=test_server if callable(test_server) else None,
            on_test_llm=test_llm if callable(test_llm) else None,
            on_fetch_db_mailboxes=fetch_db_boxes if callable(fetch_db_boxes) else None,
            known_extensions=known_extensions() if callable(known_extensions) else None,
        )
        self._settings_win.show()

    def _on_settings_saved(self, new_config: Config) -> None:
        self._controller.apply_settings(new_config)
        # appearance: the slot count may have changed on the appearance tab
        appearance = getattr(new_config, "appearance", None)
        new_slots = int(getattr(appearance, "slots", self._slot_count))
        if new_slots != self._slot_count:
            self._slot_count = int(min(layout.MAX_SLOT_COUNT, max(1, new_slots)))
            if dpg.does_item_exist(self.SLOT_INPUT_TAG):
                dpg.set_value(self.SLOT_INPUT_TAG, self._slot_count)
        # step 16: the extensions may have been (re)loaded -> rebuild the menu
        self._rebuild_menu_bar()
        self._rebuild_feeds()
        w, h = layout.screen_size()
        self.apply_layout(w, h)
        self._after_data_change("Настройки сохранены")

    def _show_notice(self, title: str, text: str) -> None:
        if dpg.does_item_exist(self.NOTICE_POPUP_TAG):
            dpg.delete_item(self.NOTICE_POPUP_TAG)
        with dpg.window(
            label=title,
            tag=self.NOTICE_POPUP_TAG,
            modal=True,
            no_collapse=True,
            no_resize=True,
            width=420,
            height=150,
        ):
            dpg.add_text(text, wrap=390)
            dpg.add_separator()
            close_btn = dpg.add_button(
                label="Закрыть",
                width=110,
                callback=lambda: dpg.delete_item(self.NOTICE_POPUP_TAG)
                if dpg.does_item_exist(self.NOTICE_POPUP_TAG)
                else None,
            )
            theme.bind(close_btn, theme.NOT_USE_BUTTON_THEME)
        layout.center_on_screen(self.NOTICE_POPUP_TAG, 420, 150)
