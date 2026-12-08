"""Cleanup dialog (plan.md, step 11): manual and preview cleanup.

The model part (CleanupModel) is free of DearPyGui: it holds the
mailbox checkboxes state, the "older than N days" threshold and the
keep_unread flag, runs the preview/cleanup through the controller
callback and formats the reports. The window part renders the model
in a modal DearPyGui dialog with checkboxes per mailbox, an integer
input for the threshold, the keep-unread switch and two buttons:
"Предпросмотр" (dry run) and "Очистить" (with a confirmation popup).
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Callable, Optional, Protocol, Sequence

import dearpygui.dearpygui as dpg

from p_mail_client.cleaner import CleanupReport, reports_status_text
from p_mail_client.config import MailboxConfig
from p_mail_client.ui import layout, theme

CLEANUP_WINDOW_TAG = "cleanup_dialog_window"
CLEANUP_CONFIRM_TAG = "cleanup_confirm_modal"


class CleanupRunner(Protocol):
    """Controller callback executing one cleanup pass (main.py)."""

    def __call__(
        self,
        logins: Sequence[str],
        older_than_days: int,
        keep_unread: bool,
        dry_run: bool,
    ) -> list[CleanupReport]: ...


@dataclass
class CleanupModel:
    """Selection state of the cleanup dialog and its report formatting."""

    mailboxes: list[MailboxConfig]
    runner: CleanupRunner
    older_than_days: int = 30
    keep_unread: bool = False
    selected: set[str] = field(default_factory=set)
    last_reports: list[CleanupReport] = field(default_factory=list)
    last_dry_run: bool = False

    def __post_init__(self) -> None:
        if not self.selected:
            self.selected = {mb.login for mb in self.mailboxes}

    # -- selection ------------------------------------------------------

    def is_selected(self, login: str) -> bool:
        return login in self.selected

    def toggle(self, login: str) -> None:
        if login in self.selected:
            self.selected.discard(login)
        else:
            self.selected.add(login)

    @property
    def selected_logins(self) -> list[str]:
        return [mb.login for mb in self.mailboxes if mb.login in self.selected]

    def set_days(self, days: int) -> None:
        if days < 0:
            raise ValueError(f"older_than_days must be >= 0, got {days}")
        self.older_than_days = int(days)

    # -- actions ----------------------------------------------------------

    def run(self, *, dry_run: bool) -> list[CleanupReport]:
        """Run the cleanup (or preview) over the selected mailboxes."""
        reports = self.runner(
            self.selected_logins,
            self.older_than_days,
            self.keep_unread,
            dry_run,
        )
        self.last_reports = list(reports)
        self.last_dry_run = bool(dry_run)
        return self.last_reports

    # -- formatting ------------------------------------------------------

    def result_lines(self) -> list[str]:
        """One text line per report for the results area."""
        lines = []
        for report in self.last_reports:
            lines.append(
                f"Ящик {report.mailbox}: "
                f"просмотрено {report.scanned}, удалено {report.deleted}, "
                f"оставлено {report.kept}, без даты {report.no_date}"
                + (" (предпросмотр)" if report.dry_run else "")
                + (f" — ошибка: {report.error}" if report.error else "")
            )
        if not lines:
            lines.append("Ящики не выбраны.")
        return lines

    def status_text(self) -> str:
        return reports_status_text(self.last_reports)


class CleanupWindow:
    """Modal DearPyGui dialog rendering one CleanupModel."""

    RESULT_TAG = "cleanup_result_text"

    def __init__(
        self,
        model: CleanupModel,
        *,
        on_status: Optional[Callable[[str], Any]] = None,
        rect: Optional[tuple[int, int, int, int]] = None,
        tag: str = CLEANUP_WINDOW_TAG,
    ) -> None:
        self._model = model
        self._on_status = on_status
        self._tag = tag
        self._rect = rect
        self._checkbox_tags: dict[str, str] = {}

    def show(self) -> None:
        """Build and open the cleanup dialog."""
        if dpg.does_item_exist(self._tag):
            dpg.delete_item(self._tag)
        self._checkbox_tags.clear()
        rect = self._resolved_rect()
        width, height = rect.width, rect.height
        with dpg.window(
            label="Очистка ящиков",
            tag=self._tag,
            modal=True,
            width=width,
            height=height,
            pos=rect.as_pos(),
        ):
            theme.hint(
                "Удаление писем старше N дней. «Предпросмотр» показывает "
                "результат без удаления; письма без даты не удаляются.",
                wrap=max(220, width - 56),
            )
            dpg.add_separator()
            with dpg.group(horizontal=True):
                theme.section("Ящики")
                dpg.add_spacer(width=10)
                all_btn = dpg.add_button(
                    label="Выбрать все",
                    small=True,
                    callback=lambda: self._set_all_mailboxes(True),
                )
                theme.bind(all_btn, theme.SUBTLE_BUTTON_THEME)
                none_btn = dpg.add_button(
                    label="Снять все",
                    small=True,
                    callback=lambda: self._set_all_mailboxes(False),
                )
                theme.bind(none_btn, theme.SUBTLE_BUTTON_THEME)
            box_h = min(145, max(72, len(self._model.mailboxes) * 28 + 16))
            with dpg.child_window(height=box_h, border=True) as mb_box:
                theme.bind(mb_box, theme.CARD_THEME)
                if not self._model.mailboxes:
                    theme.hint("Нет настроенных ящиков.", wrap=max(200, width - 80))
                for idx, mb in enumerate(self._model.mailboxes):
                    cb_tag = f"{self._tag}_mb_{idx}"
                    self._checkbox_tags[mb.login] = cb_tag
                    dpg.add_checkbox(
                        label=(mb.title or mb.login) + f" ({mb.role})",
                        tag=cb_tag,
                        default_value=self._model.is_selected(mb.login),
                        callback=lambda _s, val, login=mb.login: self._on_toggle_mb(login, bool(val)),
                    )
            dpg.add_separator()
            theme.section("Условие")
            with dpg.group(horizontal=True):
                dpg.add_text("Удалять старше, дней:", color=theme.MUTED)
                dpg.add_input_int(
                    default_value=self._model.older_than_days,
                    min_value=0,
                    min_clamped=True,
                    width=120,
                    callback=lambda _s, value: self._on_days(value),
                )
            dpg.add_checkbox(
                label="Сохранять непрочитанные",
                default_value=self._model.keep_unread,
                callback=lambda _s, value: setattr(self._model, "keep_unread", bool(value)),
            )
            dpg.add_separator()
            theme.section("Действия")
            with dpg.group(horizontal=True):
                preview_btn = dpg.add_button(
                    label="Предпросмотр", callback=self._on_preview
                )
                theme.bind(preview_btn, theme.ACCENT_BUTTON_THEME)
                run_btn = dpg.add_button(
                    label="Очистить", callback=self._ask_confirmation
                )
                theme.bind(run_btn, theme.DANGER_BUTTON_THEME)
                close_btn = dpg.add_button(
                    label="Закрыть",
                    callback=lambda: self._close(),
                )
                theme.bind(close_btn, theme.NOT_USE_BUTTON_THEME)
            dpg.add_separator()
            with dpg.child_window(height=-4, border=True) as res_box:
                theme.bind(res_box, theme.CARD_THEME)
                dpg.add_text(
                    "Результаты появятся здесь после запуска.",
                    tag=self.RESULT_TAG,
                    color=theme.TEXT,
                    wrap=max(220, width - 68),
                )

    # -- internals --------------------------------------------------------

    def _on_toggle_mb(self, login: str, value: bool) -> None:
        if value:
            self._model.selected.add(login)
        else:
            self._model.selected.discard(login)

    def _set_all_mailboxes(self, selected: bool) -> None:
        if selected:
            self._model.selected = {mb.login for mb in self._model.mailboxes}
        else:
            self._model.selected.clear()
        for login, cb_tag in self._checkbox_tags.items():
            if dpg.does_item_exist(cb_tag):
                dpg.set_value(cb_tag, selected)

    def _close(self) -> None:
        if dpg.does_item_exist(self._tag):
            dpg.delete_item(self._tag)

    def _resolved_rect(self) -> layout.Rect:
        if self._rect is not None:
            return layout.clamp_rect(layout.Rect(*self._rect))
        return layout.dialog_rect(
            *layout.screen_size(),
            width_ratio=0.52,
            height_ratio=0.70,
            min_w=520,
            min_h=450,
        )

    def _window_size(self) -> tuple[int, int]:
        rect = self._resolved_rect()
        return rect.width, rect.height

    def _window_pos(self, width: int, height: int) -> tuple[int, int]:
        return self._resolved_rect().as_pos()

    def _on_days(self, value: Any) -> None:
        try:
            self._model.set_days(int(value))
        except (TypeError, ValueError):
            pass

    def _on_preview(self) -> None:
        reports = self._model.run(dry_run=True)
        self._show_results(reports)
        if self._on_status is not None:
            self._on_status(self._model.status_text())

    def _ask_confirmation(self) -> None:
        if not self._model.selected_logins:
            self._set_result_text(["Ящики не выбраны."])
            return
        if dpg.does_item_exist(CLEANUP_CONFIRM_TAG):
            dpg.delete_item(CLEANUP_CONFIRM_TAG)
        with dpg.window(
            label="Подтверждение",
            tag=CLEANUP_CONFIRM_TAG,
            modal=True,
            no_resize=True,
            width=420,
            height=180,
        ):
            dpg.add_text(
                f"Удалить на сервере письма старше {self._model.older_than_days} дн. "
                f"из ящиков: {', '.join(self._model.selected_logins)}?",
                wrap=390,
            )
            dpg.add_separator()
            with dpg.group(horizontal=True):
                yes_btn = dpg.add_button(
                    label="Да, удалить", callback=self._on_confirmed
                )
                theme.bind(yes_btn, theme.DANGER_BUTTON_THEME)
                no_btn = dpg.add_button(
                    label="Отмена",
                    callback=lambda: dpg.delete_item(CLEANUP_CONFIRM_TAG)
                    if dpg.does_item_exist(CLEANUP_CONFIRM_TAG)
                    else None,
                )
                theme.bind(no_btn, theme.NOT_USE_BUTTON_THEME)
        layout.center_on_screen(CLEANUP_CONFIRM_TAG, 420, 180)

    def _on_confirmed(self) -> None:
        if dpg.does_item_exist(CLEANUP_CONFIRM_TAG):
            dpg.delete_item(CLEANUP_CONFIRM_TAG)
        reports = self._model.run(dry_run=False)
        self._show_results(reports)
        if self._on_status is not None:
            self._on_status(self._model.status_text())

    def _show_results(self, reports: list[CleanupReport]) -> None:
        self._set_result_text(self._model.result_lines())

    def _set_result_text(self, lines: list[str]) -> None:
        if dpg.does_item_exist(self.RESULT_TAG):
            dpg.set_value(self.RESULT_TAG, "\n".join(lines))
