"""Main DearPyGui application shell: non-overlapping sidebar, feed slots and status bar.

The interface uses a clean, pinned three-zone layout:
- Left sidebar (``MAIN_PANEL_TAG``): quick actions, slot count & assignment
  controls, and mailbox cards with unread counters and slot badges.
- Center/right workspace: non-overlapping grid of feed slots (1..12),
  each with an inline mailbox-to-slot selector, filters, and adaptive table.
- Bottom footer (``STATUS_BOX_TAG``): full-width bar showing colored
  SMTP/POP3/LLM statuses, server address, last fetch, and next-fetch timer.
"""

from __future__ import annotations

import time
from typing import Any, Optional, Protocol

import dearpygui.dearpygui as dpg

from p_mail_client.config import Config
from p_mail_client.ui import layout, theme
from p_mail_client.ui.cleanup_window import CleanupModel, CleanupWindow
from p_mail_client.ui.compose_window import (
    ComposeActions,
    ComposeDraft,
    ComposeModel,
    ComposeWindow,
)
from p_mail_client.ui.feeds import FeedBoard, FeedGrid, FeedStore, FeedsView
from p_mail_client.ui.llm_window import LlmActions, LlmModel, LlmWindow
from p_mail_client.ui.log_window import LogActions, LogModel, LogWindow
from p_mail_client.ui.message_view import MessageActions, MessageView, MessageWindow
from p_mail_client.ui.settings_window import SettingsWindow
from p_mail_client.ui.slots_window import SlotsWindow
from p_mail_client.ui.stats_window import StatsModel, StatsWindow

#: Window title and control panel caption of the client.
APP_TITLE = "Mail Morion Client"

#: Quick slot-count preset buttons of the sidebar (1..MAX_SLOT_COUNT).
SLOT_PRESETS: tuple[int, ...] = (1, 2, 3, 4, 6, 8, 9, 12)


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
    SLOT_MODE_TAG = "main_slots_mode_label"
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
        self._slots_win: SlotsWindow | None = None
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
        self._preset_btns: dict[int, int | str] = {}

    @property
    def controller(self) -> ClientController:
        return self._controller

    def build_ui(
        self,
        *,
        width: int = layout.DEFAULT_SCREEN_WIDTH,
        height: int = layout.DEFAULT_SCREEN_HEIGHT,
    ) -> layout.MainLayout:
        """Build themes, fonts, menu bar, sidebar, status bar and feed slots."""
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
        self._build_status_bar()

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
        """Create DearPyGui context & viewport, build UI and enter main loop."""
        dpg.create_context()
        try:
            theme.setup_fonts()
            dpg.create_viewport(
                title=title,
                width=width,
                height=height,
                min_width=820,
                min_height=560,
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
        conn_checks = getattr(self._controller, "start_connection_checks", None)
        if callable(conn_checks):
            conn_checks()
            self._last_conn_check = time.monotonic()

    def _stop_background_jobs(self) -> None:
        """Stop the background schedulers before shutdown."""
        for name in ("stop_background_fetch", "stop_auto_cleanup"):
            stopper = getattr(self._controller, name, None)
            if callable(stopper):
                stopper()

    def poll_background_events(self) -> None:
        """Fetch-report queue poll + 1 Hz status bar countdown refresh."""
        notices: list[str] = []
        drain_notices = getattr(self._controller, "drain_dblog_notices", None)
        if callable(drain_notices):
            notices = drain_notices()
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
            dpg.add_menu_item(label="Написать", callback=self._open_compose_new)
            with dpg.menu(label="Ящики"):
                dpg.add_menu_item(
                    label="Назначить в слоты...",
                    callback=self._open_slot_manager,
                )
                dpg.add_separator()
                dpg.add_menu_item(
                    label="Добавить ящик",
                    callback=self._on_add_mailbox_row,
                )
                dpg.add_menu_item(
                    label="Авторегистрация из БД",
                    callback=self._on_autoregister_mailboxes,
                )
                dpg.add_separator()
                dpg.add_menu_item(
                    label="Скрыть/показать панель",
                    callback=self._on_toggle_mailboxes_panel,
                )
            dpg.add_menu_item(label="Очистка", callback=self._on_open_cleanup)
            dpg.add_menu_item(label="Статистика", callback=self._on_open_stats)
            dpg.add_menu_item(label="LLM", callback=self._on_open_llm)
            dpg.add_menu_item(label="Журнал", callback=self._on_open_log)
            dpg.add_menu_item(label="Настройки", callback=self.open_settings)
            self._build_extensions_menu()

    def _build_extensions_menu(self) -> None:
        """Menu 'Расширения' from the registry entry points (step 16)."""
        provider = getattr(self._controller, "extension_menu_entries", None)
        entries = provider() if callable(provider) else []
        with dpg.menu(label="Расширения"):
            if not entries:
                dpg.add_menu_item(label="(нет расширений)", enabled=False)
                return
            for entry in entries:
                dpg.add_menu_item(
                    label=str(entry.get("label", "")),
                    callback=lambda _s, _a, *, cb=entry.get("callback"): self._on_extension_menu(cb),
                )

    def _on_extension_menu(self, callback: Any) -> None:
        try:
            if callable(callback):
                callback()
        except Exception as exc:
            self._show_notice("Расширение", f"Ошибка расширения: {exc}")

    def _rebuild_menu_bar(self) -> None:
        if dpg.does_item_exist(self.MENU_BAR_TAG):
            dpg.delete_item(self.MENU_BAR_TAG)
        self._build_menu_bar()

    def _build_panels(self) -> None:
        """Left control sidebar: actions, slot layout & assignment, mailbox cards."""
        with dpg.window(
            label="Управление и ящики",
            tag=self.MAIN_PANEL_TAG,
            no_close=True,
            no_collapse=True,
            no_resize=True,
            no_move=True,
            no_bring_to_front_on_focus=True,
        ) as panel:
            theme.bind(panel, theme.SLOT_WINDOW_THEME)

            with dpg.group(tag=self.FEEDS_TOOLBAR_TAG):
                # Row 1: Primary action buttons using table for 50/50 fit without overflow
                with dpg.table(
                    header_row=False,
                    borders_innerH=False,
                    borders_innerV=False,
                    borders_outerH=False,
                    borders_outerV=False,
                    policy=dpg.mvTable_SizingStretchSame,
                ):
                    dpg.add_table_column()
                    dpg.add_table_column()
                    with dpg.table_row():
                        with dpg.table_cell():
                            refresh_btn = dpg.add_button(
                                label="Обновить все",
                                width=-1,
                                callback=self._on_refresh_clicked,
                            )
                            theme.bind(refresh_btn, theme.USE_BUTTON_THEME)
                        with dpg.table_cell():
                            settings_btn = dpg.add_button(
                                label="Настройки",
                                width=-1,
                                callback=self.open_settings,
                            )
                            theme.bind(settings_btn, theme.NOT_USE_BUTTON_THEME)
                    with dpg.table_row():
                        with dpg.table_cell():
                            compose_btn = dpg.add_button(
                                label="Написать",
                                width=-1,
                                callback=self._open_compose_new,
                            )
                            theme.bind(compose_btn, theme.ACCENT_BUTTON_THEME)
                        with dpg.table_cell():
                            assign_btn = dpg.add_button(
                                label="Слоты...",
                                width=-1,
                                callback=self._open_slot_manager,
                            )
                            theme.bind(assign_btn, theme.NOT_USE_BUTTON_THEME)

                dpg.add_spacer(height=2)
                # Row 2: slot count input; quick presets live in their own
                # stretch table so every digit button stays visible and
                # clickable at any sidebar width (never clipped).
                with dpg.group(horizontal=True):
                    dpg.add_text("Слотов:", color=theme.MUTED)
                    dpg.add_input_int(
                        tag=self.SLOT_INPUT_TAG,
                        default_value=self._slot_count,
                        min_value=1,
                        max_value=layout.MAX_SLOT_COUNT,
                        min_clamped=True,
                        max_clamped=True,
                        width=-1,
                        callback=self._on_slot_input_changed,
                    )
                self._preset_btns: dict[int, int | str] = {}
                with dpg.table(
                    header_row=False,
                    borders_innerH=False,
                    borders_innerV=False,
                    borders_outerH=False,
                    borders_outerV=False,
                    policy=dpg.mvTable_SizingStretchSame,
                ):
                    for _ in range(4):
                        dpg.add_table_column()
                    for row_preset in (SLOT_PRESETS[0:4], SLOT_PRESETS[4:]):
                        with dpg.table_row():
                            for preset in row_preset:
                                with dpg.table_cell():
                                    btn = dpg.add_button(
                                        label=str(preset),
                                        width=-1,
                                        tag=f"{self.MAIN_PANEL_TAG}_preset_{preset}",
                                        callback=lambda _s, _a, *, c=preset: self._set_slot_count(c),
                                    )
                                    self._preset_btns[preset] = btn
                self._update_preset_theme()
                dpg.add_text(
                    self._slot_mode_text(),
                    tag=self.SLOT_MODE_TAG,
                    color=theme.MUTED,
                )
                theme.bind_font(self.SLOT_MODE_TAG, theme.SMALL_FONT_TAG)

            dpg.add_separator()
            with dpg.child_window(
                height=-1,
                border=False,
                no_scrollbar=False,
            ):
                dpg.add_spacer(height=2)
                dpg.add_group(tag=self.LEFT_LIST_TAG)

    def _build_status_bar(self) -> None:
        """Full-width non-overlapping bottom status bar window."""
        if dpg.does_item_exist(self.STATUS_BOX_TAG):
            dpg.delete_item(self.STATUS_BOX_TAG)
        with dpg.window(
            label="Строка состояния",
            tag=self.STATUS_BOX_TAG,
            no_title_bar=True,
            no_close=True,
            no_collapse=True,
            no_resize=True,
            no_move=True,
            no_scrollbar=True,
            no_bring_to_front_on_focus=True,
        ) as status_box:
            theme.bind(status_box, theme.STATUS_BAR_THEME)
            with dpg.group(horizontal=True, tag=self.STATUS_CONN_TAG):
                dpg.add_text("проверка соединений...", color=theme.MUTED)
            dpg.add_text("", tag=self.STATUS_TEXT_TAG, color=theme.TEXT, wrap=-1)

    def _slot_mode_text(self) -> str:
        appearance = getattr(self._controller.config, "appearance", None)
        custom = list(getattr(appearance, "slot_assignments", []) or [])
        if custom:
            return "Назначение: вручную"
        return "Назначение: авто"

    def _refresh_slot_mode_label(self) -> None:
        if dpg.does_item_exist(self.SLOT_MODE_TAG):
            dpg.set_value(self.SLOT_MODE_TAG, self._slot_mode_text())

    # -- Layout & Resize -------------------------------------------------------

    def apply_layout(self, width: int, height: int) -> layout.MainLayout:
        """Compute and apply non-overlapping positions & sizes for all main zones."""
        ml = layout.compute_main_layout(width, height)
        layout.apply_rect(self.STATUS_BOX_TAG, ml.status_bar)

        if self._panel_visible:
            panel_w = self._panel_width(width)
            panel_rect = layout.Rect(
                x=ml.left.x,
                y=ml.left.y,
                width=panel_w,
                height=ml.left.height,
            )
            if dpg.does_item_exist(self.MAIN_PANEL_TAG):
                dpg.configure_item(self.MAIN_PANEL_TAG, show=True)
            layout.apply_rect(self.MAIN_PANEL_TAG, panel_rect)
            slots_x = panel_rect.right + 10
            slots_area = layout.Rect(
                x=slots_x,
                y=ml.feeds_area.y,
                width=max(160, (ml.status_bar.right) - slots_x),
                height=ml.feeds_area.height,
            )
        else:
            if dpg.does_item_exist(self.MAIN_PANEL_TAG):
                dpg.configure_item(self.MAIN_PANEL_TAG, show=False)
            slots_area = layout.Rect(
                x=ml.status_bar.x,
                y=ml.feeds_area.y,
                width=ml.status_bar.width,
                height=ml.feeds_area.height,
            )
        self._layout_feeds(slots_area)
        self._last_layout = ml
        return ml

    def _panel_width(self, width: int) -> int:
        """Sidebar width: ~25% of viewport, clamped to 250..360px so buttons never clip."""
        return int(min(360, max(250, width * 0.25)))

    # -- Feeds area: pinned non-overlapping slot windows -----------------------

    def _all_feed_mailboxes(self) -> tuple[list, FeedStore | None]:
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
        return mailboxes, store

    def _layout_feeds(self, area: layout.Rect) -> None:
        if self._store is None:
            return
        self._last_slots_area = area
        rects = layout.compute_slot_rects(self._slot_count, area)
        self._slot_rects = [(r.x, r.y, r.width, r.height) for r in rects]
        if self._feeds_view is None:
            self._create_feeds_view()
        else:
            self._feeds_view.set_slot_rects(self._slot_rects)

    def _create_feeds_view(self, preserved_filters: Optional[list[dict[str, Any]]] = None) -> None:
        mailboxes, store = self._all_feed_mailboxes()
        if (
            self._last_slots_area is not None
            and len(self._slot_rects) != self._slot_count
        ):
            rects = layout.compute_slot_rects(self._slot_count, self._last_slots_area)
            self._slot_rects = [(r.x, r.y, r.width, r.height) for r in rects]

        appearance = getattr(self._controller.config, "appearance", None)
        assignments = list(getattr(appearance, "slot_assignments", []) or [])

        self._feed_board = FeedBoard(
            mailboxes,
            store,  # type: ignore[arg-type]
            slots=self._slot_count,
            assignments=assignments or None,
        )
        if preserved_filters:
            for idx, feed in enumerate(self._feed_board.feeds):
                if idx < len(preserved_filters):
                    pf = preserved_filters[idx]
                    feed.set_filter(
                        text=pf.get("text", ""),
                        period=pf.get("period"),
                        category=pf.get("category", ""),
                    )
                    if pf.get("sort_column"):
                        feed.sort_by(pf["sort_column"], pf.get("sort_desc"))

        self._feeds_view = FeedsView(
            self._feed_board,
            all_mailboxes=mailboxes,
            on_refresh=self._on_feeds_refresh_now,
            on_open=self._on_feed_message_open,
            on_delete=self._on_feed_message_delete,
            on_status=lambda text: self.refresh_status_bar(notice=text),
            on_assign_slot=self._on_assign_slot,
            on_reset_slots=self._on_reset_slots,
            on_open_slot_manager=self._open_slot_manager,
        )
        self._feeds_view.build(self.MAIN_PANEL_TAG, self._slot_rects)
        self._feeds_view.refresh()

    def _rebuild_feeds(self) -> None:
        """Recreate the feed board after slot/assignment/settings change."""
        if self._feeds_view is None or self._feed_board is None:
            return
        preserved = [
            {
                "text": feed.text_filter,
                "period": feed.period,
                "category": feed.category_filter,
                "sort_column": feed.sort_column,
                "sort_desc": feed.sort_desc,
            }
            for feed in self._feed_board.feeds
        ]
        for index in range(len(self._feed_board.feeds) + layout.MAX_SLOT_COUNT):
            tag = f"feeds_slot_{index}"
            if dpg.does_item_exist(tag):
                dpg.delete_item(tag)
        self._feeds_view = None
        self._feed_board = None
        self._create_feeds_view(preserved_filters=preserved)
        self._refresh_slot_mode_label()

    def _after_data_change(self, notice: str | None = None) -> None:
        self.refresh_mailbox_list()
        if self._feeds_view is not None:
            self._feeds_view.refresh()
        self.refresh_status_bar(notice=notice)

    # -- Slot Assignment callbacks ---------------------------------------------

    def _on_assign_slot(self, slot_index: int, logins: list[str]) -> None:
        """Assign specific mailbox login(s) to ``slot_index``."""
        assigner = getattr(self._controller, "assign_slot", None)
        if callable(assigner):
            assigner(slot_index, logins)
        else:
            appearance = getattr(self._controller.config, "appearance", None)
            if appearance is not None:
                current = list(getattr(appearance, "slot_assignments", []) or [])
                if not current:
                    current = FeedGrid.auto_assignments(
                        self._controller.config.mailboxes, self._slot_count
                    )
                while len(current) < self._slot_count:
                    current.append([])
                if 0 <= slot_index < len(current):
                    current[slot_index] = [l.lower().strip() for l in logins if l.strip()]
                appearance.slot_assignments = current
        self.refresh_mailbox_list()
        self._rebuild_feeds()
        label = ", ".join(logins) if logins else "пусто"
        self.refresh_status_bar(notice=f"Слот {slot_index + 1}: {label}")

    def _on_reset_slots(self) -> None:
        """Reset slot assignments back to automatic distribution."""
        resetter = getattr(self._controller, "reset_slot_assignments", None)
        if callable(resetter):
            resetter()
        else:
            appearance = getattr(self._controller.config, "appearance", None)
            if appearance is not None:
                appearance.slot_assignments = []
        self.refresh_mailbox_list()
        self._rebuild_feeds()
        self.refresh_status_bar(notice="Слоты: включено автораспределение")

    def _open_slot_manager(self) -> None:
        """Open the modal Slot Assignment Manager dialog."""
        mailboxes, _store = self._all_feed_mailboxes()
        appearance = getattr(self._controller.config, "appearance", None)
        assignments = list(getattr(appearance, "slot_assignments", []) or [])
        self._slots_win = SlotsWindow(
            mailboxes,
            slots=self._slot_count,
            assignments=assignments,
            on_apply=self._on_slots_manager_applied,
        )
        self._slots_win.show()

    def _on_slots_manager_applied(self, slots: int, assignments: list[list[str]]) -> None:
        new_slots = int(min(layout.MAX_SLOT_COUNT, max(1, int(slots))))
        setter = getattr(self._controller, "set_slot_assignments", None)
        if callable(setter):
            setter(assignments, slots=new_slots)
        else:
            appearance = getattr(self._controller.config, "appearance", None)
            if appearance is not None:
                appearance.slots = new_slots
                appearance.slot_assignments = [list(s) for s in assignments]
        self._slot_count = new_slots
        if dpg.does_item_exist(self.SLOT_INPUT_TAG):
            dpg.set_value(self.SLOT_INPUT_TAG, new_slots)
        self._update_preset_theme()
        self.refresh_mailbox_list()
        self._rebuild_feeds()
        w, h = layout.screen_size()
        self.apply_layout(w, h)
        notice = (
            "Слоты: автораспределение"
            if not assignments
            else f"Назначение слотов обновлено ({new_slots})"
        )
        self.refresh_status_bar(notice=notice)

    def _mailbox_slot_indices(self, login: str) -> list[int]:
        """Return 1-based slot numbers where ``login`` is currently displayed."""
        key = login.lower().strip()
        if self._feed_board is not None:
            return [
                idx + 1
                for idx, feed in enumerate(self._feed_board.feeds)
                if any(mb.login.lower().strip() == key for mb in feed.mailboxes)
            ]
        appearance = getattr(self._controller.config, "appearance", None)
        assignments = list(getattr(appearance, "slot_assignments", []) or [])
        if assignments:
            return [
                idx + 1
                for idx, slot in enumerate(assignments[: self._slot_count])
                if key in [s.lower().strip() for s in slot]
            ]
        auto = FeedGrid.auto_assignments(self._controller.config.mailboxes, self._slot_count)
        return [idx + 1 for idx, slot in enumerate(auto) if key in slot]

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
            *layout.screen_size(),
            width_ratio=0.64,
            height_ratio=0.76,
            min_w=640,
            min_h=460,
        )
        actions = MessageActions(
            mark_read=self._on_message_mark_read,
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

    def _on_message_mark_read(self, mailbox: str, uid: str, read: bool) -> None:
        self._controller.mark_read_message(mailbox, uid, read)
        self._after_data_change()

    def _on_message_deleted(self, mailbox: str, uid: str) -> None:
        notice = self._controller.delete_message_on_server(mailbox, uid)
        self._after_data_change(notice)

    def _cached_message(self, mailbox: str, uid: str) -> dict | None:
        """One cached message dict by (mailbox, uid), or None."""
        stores: list[Any] = []
        if self._store is not None:
            stores.append(self._store)
        ext_store_fn = getattr(self._controller, "extension_feed_store", None)
        if callable(ext_store_fn):
            ext_store = ext_store_fn()
            if ext_store is not None and ext_store is not self._store:
                stores.append(ext_store)
        for st in stores:
            try:
                rows = st.get_messages(mailbox)
            except Exception:
                continue
            for item in rows:
                if str(item.get("uid", "")) == str(uid):
                    return item
        return None

    def _copy_text(self, text: str) -> None:
        try:
            dpg.set_clipboard_text(text)
            self.refresh_status_bar(notice="текст письма скопирован в буфер")
        except Exception:
            pass

    # -- Compose dialog (step 8) -------------------------------------------------

    def _open_compose_new(self) -> None:
        """Open a blank compose dialog for writing a new message."""
        mailboxes = list(self._controller.config.mailboxes)
        sender = mailboxes[0].login if mailboxes else ""
        self._open_reply(ComposeDraft(sender=sender))

    def _open_compose_to(self, recipient: str) -> None:
        """Open a compose dialog addressed to ``recipient`` (Адресат).

        The sender is the first configured mailbox; the recipient field
        is prefilled and can still be changed in the dialog.
        """
        mailboxes = list(self._controller.config.mailboxes)
        sender = mailboxes[0].login if mailboxes else ""
        self._open_reply(
            ComposeDraft(sender=sender, recipient=str(recipient or ""))
        )

    def _open_reply(self, draft: Any) -> None:
        """Open the compose dialog (step 8) prefilled with a reply draft."""
        rect = layout.dialog_rect(
            *layout.screen_size(),
            width_ratio=0.58,
            height_ratio=0.68,
            min_w=560,
            min_h=420,
        )
        model = ComposeModel(ComposeActions(send=self._send_reply))
        recipients = [mb.login for mb in self._controller.config.mailboxes if mb.login]
        self._compose_window = ComposeWindow(
            model,
            senders=[mb.login for mb in self._controller.config.mailboxes],
            recipients=recipients,
            rect=(rect.x, rect.y, rect.width, rect.height),
        )
        self._compose_window.show(draft)

    def _send_reply(self, sender: str, recipient: str, subject: str, body: str):
        result = self._controller.send_reply(sender, recipient, subject, body)
        accepted = bool(getattr(result, "accepted", True))
        self.refresh_status_bar(
            notice="письмо отправлено" if accepted else "отправка не принята сервером"
        )
        return result

    def _on_open_stats(self) -> None:
        provider = getattr(self._controller, "stats_summary", None)
        if not callable(provider):
            self._show_notice("Статистика", "Статистика доступна, когда хранилище подключено.")
            return
        rect = layout.dialog_rect(
            *layout.screen_size(),
            width_ratio=0.74,
            height_ratio=0.84,
            min_w=720,
            min_h=520,
        )
        model = StatsModel(self._controller.config.mailboxes, provider)
        exporter = getattr(self._controller, "export_stats_csv", None)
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
        runner = getattr(self._controller, "run_cleanup", None)
        if not callable(runner):
            self._show_notice("Очистка", "Очистка доступна, когда хранилище подключено.")
            return
        rect = layout.dialog_rect(
            *layout.screen_size(),
            width_ratio=0.54,
            height_ratio=0.72,
            min_w=540,
            min_h=460,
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
        analyzer = getattr(self._controller, "analyze_mailbox", None)
        if not callable(analyzer):
            self._show_notice("LLM", "LLM-анализ доступен при подключённом хранилище.")
            return
        rect = layout.dialog_rect(
            *layout.screen_size(),
            width_ratio=0.56,
            height_ratio=0.72,
            min_w=560,
            min_h=460,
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
        provider = getattr(self._controller, "dblog_recent", None)
        if not callable(provider):
            self._show_notice("Журнал", "Журнал работы доступен с контроллером шага 15.")
            return
        rect = layout.dialog_rect(
            *layout.screen_size(),
            width_ratio=0.68,
            height_ratio=0.74,
            min_w=660,
            min_h=460,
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
        """Redraw the sidebar mailbox cards with unread counts and slot badges."""
        if not dpg.does_item_exist(self.LEFT_LIST_TAG):
            return
        dpg.delete_item(self.LEFT_LIST_TAG, children_only=True)

        cfg = self._controller.config
        counts = self._controller.unread_counts()

        if not cfg.mailboxes:
            theme.hint(
                "Нет настроенных ящиков. Добавьте их в «Настройки» или в меню «Ящики».",
                parent=self.LEFT_LIST_TAG,
                wrap=220,
            )
            return

        slot_choices = [f"Слот {i + 1}" for i in range(self._slot_count)]

        for mb in cfg.mailboxes:
            unread = int(counts.get(mb.login, 0))
            role_col = theme.role_color(mb.role)
            assigned_slots = self._mailbox_slot_indices(mb.login)
            if assigned_slots:
                slot_badge = "Слот: " + ", ".join(str(s) for s in assigned_slots)
                slot_col = theme.ACCENT
            else:
                slot_badge = "Не в слотах"
                slot_col = theme.MUTED

            with dpg.child_window(
                parent=self.LEFT_LIST_TAG,
                height=164,
                border=True,
                no_scrollbar=True,
            ) as card:
                theme.bind(card, theme.CARD_THEME)
                with dpg.group(horizontal=True):
                    dpg.add_text("●", color=role_col)
                    title_id = dpg.add_text(mb.title or mb.login, color=theme.TEXT)
                    theme.bind_font(title_id, theme.HEADER_FONT_TAG)
                with dpg.group(horizontal=True):
                    login_id = dpg.add_text(mb.login, color=theme.MUTED)
                    theme.bind_font(login_id, theme.SMALL_FONT_TAG)
                    role_id = dpg.add_text(f"[{theme.role_label(mb.role)}]", color=role_col)
                    theme.bind_font(role_id, theme.SMALL_FONT_TAG)
                # slot numbers on their own line: the badge is never
                # clipped by the login/role row on narrow panels
                slot_text_id = dpg.add_text(slot_badge, color=slot_col)
                theme.bind_font(slot_text_id, theme.SMALL_FONT_TAG)
                with dpg.group(horizontal=True):
                    unread_color = theme.WARN if unread > 0 else theme.MUTED
                    unread_text = (
                        f"Непрочитано: {unread}" if unread > 0 else "Все прочитаны"
                    )
                    dpg.add_text(unread_text, color=unread_color)
                    write_btn = dpg.add_button(
                        label="Письмо",
                        small=True,
                        width=72,
                        callback=lambda _s, _a, *, login=mb.login: self._open_compose_to(login),
                    )
                    theme.bind(write_btn, theme.SUBTLE_BUTTON_THEME)
                with dpg.group(horizontal=True):
                    btn_label = "В лентах" if mb.in_feeds else "Скрыт"
                    btn_id = dpg.add_button(
                        label=btn_label,
                        width=90,
                        callback=lambda _s, _a, *, login=mb.login: self._on_toggle_feed(login),
                    )
                    theme.bind(
                        btn_id,
                        theme.USE_BUTTON_THEME if mb.in_feeds else theme.NOT_USE_BUTTON_THEME,
                    )
                    current_slot_val = (
                        f"Слот {assigned_slots[0]}" if assigned_slots else "В слот..."
                    )
                    dpg.add_combo(
                        items=slot_choices,
                        default_value=current_slot_val,
                        width=-1,
                        callback=lambda _s, val, *, login=mb.login: self._on_quick_mailbox_to_slot(
                            login, str(val)
                        ),
                    )
            dpg.add_spacer(parent=self.LEFT_LIST_TAG, height=2)

    def _on_quick_mailbox_to_slot(self, login: str, slot_label: str) -> None:
        if not slot_label.startswith("Слот "):
            return
        try:
            slot_idx = int(slot_label.split()[1]) - 1
        except (IndexError, ValueError):
            return
        self._on_assign_slot(slot_idx, [login])

    def render_connection_status(self, results: Any) -> None:
        """Colored connection row in the bottom status bar."""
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
        self._panel_visible = not self._panel_visible
        w, h = layout.screen_size()
        self.apply_layout(w, h)

    def _on_add_mailbox_row(self) -> None:
        adder = getattr(self._controller, "add_mailbox_row", None)
        if not callable(adder):
            self._show_notice("Ящики", "Добавление ящиков доступно с основным контроллером.")
            return
        notice = adder()
        self._after_data_change(notice)

    def _on_autoregister_mailboxes(self) -> None:
        runner = getattr(self._controller, "autoregister_db_mailboxes", None)
        if not callable(runner):
            self._show_notice(
                "Ящики",
                "Авторегистрация доступна с основным контроллером (нужен доступ к БД).",
            )
            return
        notice = runner()
        self._after_data_change(notice)

    def _on_slot_input_changed(self, _sender: Any, _app_data: Any) -> None:
        try:
            count = int(dpg.get_value(self.SLOT_INPUT_TAG))
        except (TypeError, ValueError):
            return
        self._set_slot_count(count)

    def _update_preset_theme(self) -> None:
        """Highlight the preset button matching the active slot count."""
        for preset, btn in self._preset_btns.items():
            if not dpg.does_item_exist(btn):
                continue
            theme.bind(
                btn,
                theme.ACCENT_BUTTON_THEME
                if preset == self._slot_count
                else theme.SUBTLE_BUTTON_THEME,
            )

    def _set_slot_count(self, count: int) -> None:
        count = int(min(layout.MAX_SLOT_COUNT, max(1, int(count))))
        if count == self._slot_count:
            return
        self._slot_count = count
        if dpg.does_item_exist(self.SLOT_INPUT_TAG):
            dpg.set_value(self.SLOT_INPUT_TAG, count)
        self._update_preset_theme()
        notice: str | None = None
        saver = getattr(self._controller, "set_slot_count", None)
        if callable(saver):
            try:
                saver(count)
            except Exception as exc:
                # a failed config write must not abort the UI update:
                # the feeds are rebuilt anyway, the reason lands in the status bar
                notice = f"слоты: {count} (конфиг не сохранен: {exc})"
        self._rebuild_feeds()
        self.refresh_mailbox_list()
        w, h = layout.screen_size()
        self.apply_layout(w, h)
        if notice:
            self.refresh_status_bar(notice=notice)

    def _on_toggle_feed(self, login: str) -> None:
        self._controller.toggle_mailbox_in_feeds(login)
        self._rebuild_feeds()
        self.refresh_mailbox_list()

    def open_settings(self) -> None:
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
        appearance = getattr(new_config, "appearance", None)
        new_slots = int(getattr(appearance, "slots", self._slot_count))
        if new_slots != self._slot_count:
            self._slot_count = int(min(layout.MAX_SLOT_COUNT, max(1, new_slots)))
            if dpg.does_item_exist(self.SLOT_INPUT_TAG):
                dpg.set_value(self.SLOT_INPUT_TAG, self._slot_count)
        self._update_preset_theme()
        self._rebuild_menu_bar()
        self._rebuild_feeds()
        w, h = layout.screen_size()
        self.apply_layout(w, h)
        conn_checks = getattr(self._controller, "start_connection_checks", None)
        if callable(conn_checks):
            conn_checks()
            self._last_conn_check = time.monotonic()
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
            width=440,
            height=165,
        ):
            dpg.add_text(text, wrap=410)
            dpg.add_spacer(height=4)
            dpg.add_separator()
            close_btn = dpg.add_button(
                label="Закрыть",
                width=110,
                callback=lambda: dpg.delete_item(self.NOTICE_POPUP_TAG)
                if dpg.does_item_exist(self.NOTICE_POPUP_TAG)
                else None,
            )
            theme.bind(close_btn, theme.NOT_USE_BUTTON_THEME)
        layout.center_on_screen(self.NOTICE_POPUP_TAG, 440, 165)
