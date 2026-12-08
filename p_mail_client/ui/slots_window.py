"""Modal dialog for assigning mailboxes to feed slots (1..12)."""

from __future__ import annotations

from typing import Any, Callable, Optional, Sequence

import dearpygui.dearpygui as dpg

from p_mail_client.config import MailboxConfig
from p_mail_client.ui import layout, theme
from p_mail_client.ui.feeds import FeedGrid

SLOTS_WINDOW_TAG = "slots_manager_window"


class SlotsWindow:
    """Modal DearPyGui dialog to assign one or more mailboxes to each feed slot."""

    def __init__(
        self,
        mailboxes: Sequence[MailboxConfig],
        slots: int,
        assignments: Optional[Sequence[Sequence[str]]] = None,
        on_apply: Optional[Callable[[int, list[list[str]]], Any]] = None,
        *,
        tag: str = SLOTS_WINDOW_TAG,
    ) -> None:
        self._mailboxes = list(mailboxes)
        self._slots = int(min(layout.MAX_SLOT_COUNT, max(1, int(slots))))
        self._auto_mode = not bool(assignments)
        if assignments:
            self._assignments: list[list[str]] = [
                [str(l).lower().strip() for l in slot if str(l).strip()]
                for slot in assignments[: self._slots]
            ]
            while len(self._assignments) < self._slots:
                self._assignments.append([])
        else:
            self._assignments = FeedGrid.auto_assignments(self._mailboxes, self._slots)
        self._on_apply = on_apply
        self._tag = tag
        self._list_tag = f"{tag}_list"
        self._mode_tag = f"{tag}_mode"
        self._slots_input_tag = f"{tag}_count"
        self._checkboxes: list[dict[str, int | str]] = []
        self._summary_tags: list[int | str] = []

    def show(self) -> str:
        """Build (or rebuild) and open the slot assignment dialog."""
        if dpg.does_item_exist(self._tag):
            dpg.delete_item(self._tag)

        rect = layout.dialog_rect(
            *layout.screen_size(),
            width_ratio=0.64,
            height_ratio=0.76,
            min_w=600,
            min_h=460,
        )
        with dpg.window(
            label="Назначение ящиков в слоты",
            tag=self._tag,
            modal=True,
            no_collapse=True,
            pos=rect.as_pos(),
            width=rect.width,
            height=rect.height,
            on_close=self.close,
        ):
            theme.hint(
                "Выберите, какие почтовые ящики отображаются в каждом слоте. "
                "Можно назначить один ящик, несколько (сводная лента) или оставить слот пустым.",
                wrap=max(320, rect.width - 40),
            )
            with dpg.group(horizontal=True):
                dpg.add_text("Слотов:", color=theme.MUTED)
                dpg.add_input_int(
                    tag=self._slots_input_tag,
                    default_value=self._slots,
                    min_value=1,
                    max_value=layout.MAX_SLOT_COUNT,
                    min_clamped=True,
                    max_clamped=True,
                    width=88,
                    callback=self._on_count_changed,
                )
                auto_btn = dpg.add_button(
                    label="Автораспределение",
                    callback=self._on_auto_clicked,
                )
                theme.bind(auto_btn, theme.USE_BUTTON_THEME)
                clear_btn = dpg.add_button(
                    label="Очистить все",
                    callback=self._on_clear_all,
                )
                theme.bind(clear_btn, theme.NOT_USE_BUTTON_THEME)
                dpg.add_text(
                    self._mode_label(),
                    tag=self._mode_tag,
                    color=theme.OK if self._auto_mode else theme.ACCENT,
                )
            dpg.add_separator()
            with dpg.child_window(height=-52, border=False, tag=self._list_tag):
                self._render_slots(rect.width)
            dpg.add_separator()
            with dpg.group(horizontal=True):
                apply_btn = dpg.add_button(
                    label="Применить и сохранить",
                    width=190,
                    callback=self._on_save_clicked,
                )
                theme.bind(apply_btn, theme.ACCENT_BUTTON_THEME)
                reset_btn = dpg.add_button(
                    label="Сбросить в авто",
                    width=150,
                    callback=self._on_reset_auto_apply,
                )
                theme.bind(reset_btn, theme.USE_BUTTON_THEME)
                cancel_btn = dpg.add_button(
                    label="Отмена",
                    width=110,
                    callback=lambda: self.close(),
                )
                theme.bind(cancel_btn, theme.NOT_USE_BUTTON_THEME)
        return self._tag

    def close(self) -> None:
        if dpg.does_item_exist(self._tag):
            dpg.delete_item(self._tag)

    # -- internals --------------------------------------------------------

    def _mode_label(self) -> str:
        return "Режим: Авто" if self._auto_mode else "Режим: Вручную"

    def _sync_from_widgets(self) -> None:
        if not self._checkboxes:
            return
        updated: list[list[str]] = []
        for slot_boxes in self._checkboxes:
            selected = [
                login
                for login, cb_tag in slot_boxes.items()
                if dpg.does_item_exist(cb_tag) and bool(dpg.get_value(cb_tag))
            ]
            updated.append(selected)
        self._assignments = updated

    def _slot_summary_text(self, logins: Sequence[str]) -> tuple[str, tuple[int, int, int, int]]:
        if not logins:
            return ("пустой слот", theme.MUTED)
        if len(logins) == 1:
            mb = next((m for m in self._mailboxes if m.login == logins[0]), None)
            title = (mb.title or mb.login) if mb is not None else logins[0]
            return (f"{title} ({logins[0]})", theme.OK)
        return (f"сводная ({len(logins)}): {', '.join(logins[:4])}" + ("..." if len(logins) > 4 else ""), theme.ACCENT)

    def _render_slots(self, win_width: int = 760) -> None:
        if not dpg.does_item_exist(self._list_tag):
            return
        dpg.delete_item(self._list_tag, children_only=True)
        self._checkboxes.clear()
        self._summary_tags.clear()

        if not self._mailboxes:
            theme.hint(
                "Нет настроенных ящиков. Добавьте ящики в «Настройки -> Ящики и роли».",
                parent=self._list_tag,
                wrap=max(260, win_width - 60),
            )
            return

        cols = 3 if win_width >= 760 else 2
        rows_count = (len(self._mailboxes) + cols - 1) // cols
        card_h = max(92, 54 + rows_count * 28)

        for idx in range(self._slots):
            assigned = set(self._assignments[idx]) if idx < len(self._assignments) else set()
            with dpg.child_window(
                parent=self._list_tag,
                height=card_h,
                border=True,
                no_scrollbar=True,
            ) as card:
                theme.bind(card, theme.CARD_THEME)
                summary_text, summary_col = self._slot_summary_text(
                    self._assignments[idx] if idx < len(self._assignments) else []
                )
                with dpg.group(horizontal=True):
                    hdr = dpg.add_text(f"Слот {idx + 1}", color=theme.TEXT)
                    theme.bind_font(hdr, theme.HEADER_FONT_TAG)
                    sum_id = dpg.add_text(f"— {summary_text}", color=summary_col)
                    self._summary_tags.append(sum_id)
                    all_btn = dpg.add_button(
                        label="Все в лентах",
                        small=True,
                        callback=lambda _s, _a, i=idx: self._fill_slot_all(i),
                    )
                    theme.bind(all_btn, theme.SUBTLE_BUTTON_THEME)
                    clr_btn = dpg.add_button(
                        label="Очистить",
                        small=True,
                        callback=lambda _s, _a, i=idx: self._clear_slot(i),
                    )
                    theme.bind(clr_btn, theme.SUBTLE_BUTTON_THEME)

                slot_boxes: dict[str, int | str] = {}
                with dpg.table(
                    header_row=False,
                    borders_innerH=False,
                    borders_innerV=False,
                    borders_outerH=False,
                    borders_outerV=False,
                    policy=dpg.mvTable_SizingStretchSame,
                ):
                    for _ in range(cols):
                        dpg.add_table_column()
                    for r in range(rows_count):
                        with dpg.table_row():
                            for c in range(cols):
                                m_idx = r * cols + c
                                with dpg.table_cell():
                                    if m_idx < len(self._mailboxes):
                                        mb = self._mailboxes[m_idx]
                                        lbl = mb.title or mb.login
                                        if lbl.lower() != mb.login.lower():
                                            lbl = f"{lbl} ({mb.login})"
                                        cb = dpg.add_checkbox(
                                            label=lbl,
                                            default_value=(mb.login in assigned),
                                            callback=lambda _s, _a, i=idx: self._on_checkbox_toggled(i),
                                        )
                                        slot_boxes[mb.login] = cb
                self._checkboxes.append(slot_boxes)
            dpg.add_spacer(parent=self._list_tag, height=2)

    def _update_mode_label(self) -> None:
        if dpg.does_item_exist(self._mode_tag):
            dpg.set_value(self._mode_tag, self._mode_label())
            dpg.configure_item(
                self._mode_tag,
                color=theme.OK if self._auto_mode else theme.ACCENT,
            )

    def _on_checkbox_toggled(self, slot_index: int) -> None:
        self._auto_mode = False
        self._update_mode_label()
        self._sync_from_widgets()
        if 0 <= slot_index < len(self._summary_tags):
            text, col = self._slot_summary_text(self._assignments[slot_index])
            tag = self._summary_tags[slot_index]
            if dpg.does_item_exist(tag):
                dpg.set_value(tag, f"— {text}")
                dpg.configure_item(tag, color=col)

    def _on_count_changed(self, _sender: Any, value: Any) -> None:
        self._sync_from_widgets()
        try:
            new_count = int(value)
        except (TypeError, ValueError):
            return
        new_count = int(min(layout.MAX_SLOT_COUNT, max(1, new_count)))
        self._slots = new_count
        if self._auto_mode:
            self._assignments = FeedGrid.auto_assignments(self._mailboxes, self._slots)
        else:
            self._assignments = self._assignments[: self._slots]
            while len(self._assignments) < self._slots:
                self._assignments.append([])
        win_w = int(dpg.get_item_width(self._tag) or 760) if dpg.does_item_exist(self._tag) else 760
        self._render_slots(win_w)

    def _on_auto_clicked(self) -> None:
        self._auto_mode = True
        self._assignments = FeedGrid.auto_assignments(self._mailboxes, self._slots)
        self._update_mode_label()
        win_w = int(dpg.get_item_width(self._tag) or 760) if dpg.does_item_exist(self._tag) else 760
        self._render_slots(win_w)

    def _on_clear_all(self) -> None:
        self._auto_mode = False
        self._assignments = [[] for _ in range(self._slots)]
        self._update_mode_label()
        win_w = int(dpg.get_item_width(self._tag) or 760) if dpg.does_item_exist(self._tag) else 760
        self._render_slots(win_w)

    def _fill_slot_all(self, slot_index: int) -> None:
        self._sync_from_widgets()
        self._auto_mode = False
        self._update_mode_label()
        active = [mb.login for mb in self._mailboxes if mb.in_feeds] or [
            mb.login for mb in self._mailboxes
        ]
        if 0 <= slot_index < len(self._assignments):
            self._assignments[slot_index] = active
        win_w = int(dpg.get_item_width(self._tag) or 760) if dpg.does_item_exist(self._tag) else 760
        self._render_slots(win_w)

    def _clear_slot(self, slot_index: int) -> None:
        self._sync_from_widgets()
        self._auto_mode = False
        self._update_mode_label()
        if 0 <= slot_index < len(self._assignments):
            self._assignments[slot_index] = []
        win_w = int(dpg.get_item_width(self._tag) or 760) if dpg.does_item_exist(self._tag) else 760
        self._render_slots(win_w)

    def _on_save_clicked(self) -> None:
        self._sync_from_widgets()
        result_assignments = [] if self._auto_mode else [list(s) for s in self._assignments]
        if callable(self._on_apply):
            self._on_apply(self._slots, result_assignments)
        self.close()

    def _on_reset_auto_apply(self) -> None:
        if callable(self._on_apply):
            self._on_apply(self._slots, [])
        self.close()
