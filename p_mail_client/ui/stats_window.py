"""Statistics window (plan.md, step 10): summary table, plots, tops.

The model part (StatsModel) is free of DearPyGui and testable without
a GUI: it pulls one StatsSummary through the controller's provider
(``stats_summary``), formats the table rows and manages the selection
(mailbox or "Все", day preset). The window part renders the model in
a modal DearPyGui dialog: summary table, two plots (letters per day
as a bar chart, bytes per day as a line) and the top tables, plus
CSV export through a file dialog.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Callable, Optional, Protocol, Sequence

import dearpygui.dearpygui as dpg

from p_mail_client.config import MailboxConfig
from p_mail_client.stats import DAY_PRESETS, StatsSummary
from p_mail_client.ui import layout, theme

STATS_WINDOW_TAG = "stats_dialog_window"

#: Selection value meaning "Все ящики".
ALL_MAILBOXES = ""


class StatsProvider(Protocol):
    """Controller callback computing one summary (main.py AppController)."""

    def __call__(self, mailbox: Optional[str], days: int) -> StatsSummary: ...


class StatsExport(Protocol):
    """Controller callback exporting the current summary to a CSV path."""

    def __call__(self, path: Any, mailbox: Optional[str], days: int) -> Any: ...


@dataclass
class StatsModel:
    """Selection state + formatted rows of the statistics window."""

    mailboxes: list[MailboxConfig]
    provider: StatsProvider
    days: int = 14
    mailbox: Optional[str] = None  # None = "Все"
    last: Optional[StatsSummary] = None

    # -- selection ------------------------------------------------------

    @property
    def mailbox_options(self) -> list[tuple[str, str]]:
        """(value, label) options for the mailbox combo."""
        options = [(ALL_MAILBOXES, "Все")]
        options.extend((mb.login, mb.title or mb.login) for mb in self.mailboxes)
        return options

    @property
    def day_options(self) -> list[int]:
        return list(DAY_PRESETS)

    @property
    def mailbox_label(self) -> str:
        """Label of the current selection."""
        for value, label in self.mailbox_options:
            if value == (self.mailbox or ALL_MAILBOXES):
                return label
        return "Все"

    def select(self, mailbox: Optional[str], days: int) -> None:
        """Change the selection; ``refresh()`` reloads the data."""
        self.mailbox = None if mailbox in (None, ALL_MAILBOXES) else mailbox
        if days not in DAY_PRESETS:
            raise ValueError(f"days must be one of {DAY_PRESETS}, got {days}")
        self.days = int(days)

    # -- data -----------------------------------------------------------

    def refresh(self) -> StatsSummary:
        """Load the summary for the current selection."""
        summary = self.provider(self.mailbox, self.days)
        self.last = summary
        return summary

    # -- formatted view data --------------------------------------------

    def summary_rows(self) -> list[list[str]]:
        """The summary table as human-readable cell rows."""
        summary = self.last
        if summary is None:
            return []
        rows = []
        for row in summary.rows:
            rows.append(
                [
                    row.title or row.mailbox,
                    str(row.count),
                    _bytes_text(row.bytes),
                    str(row.unread),
                    _avg_text(row.avg_per_day_count),
                ]
            )
        rows.append(
            [
                "Итого",
                str(summary.total_count),
                _bytes_text(summary.total_bytes),
                str(summary.unread),
                _avg_text(summary.avg_per_day_count),
            ]
        )
        return rows

    def totals_text(self) -> str:
        """One-line totals for the window heading."""
        summary = self.last
        if summary is None:
            return "—"
        return (
            f"писем: {summary.total_count}, байт: {_bytes_text(summary.total_bytes)}, "
            f"непрочитанных: {summary.unread}, "
            f"среднее в день: {_avg_text(summary.avg_per_day_count)}"
        )

    def plot_series(self) -> tuple[list[float], list[float], list[float]]:
        """(x, counts, bytes) series of the per-day plots."""
        summary = self.last
        if summary is None:
            return [], [], []
        xs = [float(item["index"]) for item in summary.by_day]
        counts = [float(item["count"]) for item in summary.by_day]
        sizes = [float(item["bytes"]) for item in summary.by_day]
        return xs, counts, sizes

    def top_senders_rows(self) -> list[list[str]]:
        return _top_rows(self.last.top_senders if self.last else [])

    def top_subjects_rows(self) -> list[list[str]]:
        return _top_rows(self.last.top_subjects if self.last else [])

    def categories_rows(self) -> list[list[str]]:
        summary = self.last
        if summary is None:
            return []
        return [
            [str(cat["category"] or "—"), str(cat["count"]),
             f"{cat['share'] * 100:.1f}%".replace(".", ",")]
            for cat in summary.categories
        ]


def _top_rows(items: Sequence[Any]) -> list[list[str]]:
    rows = []
    for item in items:
        share = f"{item.share * 100:.1f}%".replace(".", ",")
        rows.append([item.name, str(item.count), share])
    return rows


def _bytes_text(value: int) -> str:
    value = int(value)
    if value >= 1024 * 1024:
        return f"{value / (1024 * 1024):.1f} МБ".replace(".", ",")
    if value >= 1024:
        return f"{value / 1024:.1f} КБ".replace(".", ",")
    return f"{value} Б"


def _avg_text(value: float) -> str:
    return f"{float(value):.1f}".replace(".", ",")


class StatsWindow:
    """Modal DearPyGui dialog rendering one StatsModel.

    Since step 16 the window accepts ``exporters`` -- a list of
    ``(format name, handler(path, mailbox, days))`` pairs. The first
    one (CSV of the controller) is the default export format; every
    extension exporter registered through the extension registry
    joins it in the format combo.
    """

    def __init__(
        self,
        model: StatsModel,
        *,
        on_export: Optional[StatsExport] = None,
        exporters: Optional[Sequence[tuple[str, StatsExport]]] = None,
        rect: Optional[tuple[int, int, int, int]] = None,
        tag: str = STATS_WINDOW_TAG,
        on_status: Optional[Callable[[str], Any]] = None,
    ) -> None:
        self._model = model
        self._on_export = on_export
        self._exporters = list(exporters) if exporters else []
        self._on_status = on_status
        self._tag = tag
        self._rect = rect
        self._export_dialog_tag = f"{tag}_file_dialog"
        self._export_format_tag = f"{tag}_export_format"

    def show(self) -> None:
        """Build the window with fresh data and open it (modal)."""
        summary = self._model.refresh()
        if dpg.does_item_exist(self._tag):
            dpg.delete_item(self._tag)
        rect = self._resolved_rect()
        width, height = rect.width, rect.height
        with dpg.window(
            label="Статистика по ящикам",
            tag=self._tag,
            modal=True,
            no_resize=False,
            width=width,
            height=height,
            pos=rect.as_pos(),
        ):
            self._build_controls()
            dpg.add_spacer(height=2)
            self._build_kpi_cards(summary, width)
            theme.hint(self._model.totals_text(), wrap=max(200, width - 60))
            dpg.add_separator()
            with dpg.child_window(height=-52, border=False):
                self._build_summary_table(summary)
                dpg.add_spacer(height=6)
                self._build_plots(summary, width)
                dpg.add_spacer(height=6)
                self._build_tops(summary, width)
            dpg.add_separator()
            self._build_buttons()

    # -- internals --------------------------------------------------------

    def _resolved_rect(self) -> layout.Rect:
        if self._rect is not None:
            return layout.clamp_rect(layout.Rect(*self._rect))
        return layout.dialog_rect(
            *layout.screen_size(),
            width_ratio=0.72,
            height_ratio=0.84,
            min_w=640,
            min_h=500,
        )

    def _window_size(self) -> tuple[int, int]:
        rect = self._resolved_rect()
        return rect.width, rect.height

    def _window_pos(self, width: int, height: int) -> tuple[int, int]:
        return self._resolved_rect().as_pos()

    def _build_kpi_cards(self, summary: StatsSummary, width: int) -> None:
        card_w = max(130, (width - 76) // 4)
        cards = [
            ("Всего писем", str(summary.total_count), theme.ACCENT),
            ("Непрочитанных", str(summary.unread), theme.WARN if summary.unread else theme.OK),
            ("Общий объём", _bytes_text(summary.total_bytes), theme.TEXT),
            ("В среднем / день", f"{summary.avg_per_day_count:.1f}", theme.TEXT),
        ]
        with dpg.group(horizontal=True):
            for label, value, color in cards:
                with dpg.child_window(
                    width=card_w,
                    height=60,
                    border=True,
                    no_scrollbar=True,
                ) as card:
                    theme.bind(card, theme.CARD_THEME)
                    lbl_id = dpg.add_text(label, color=theme.MUTED)
                    theme.bind_font(lbl_id, theme.SMALL_FONT_TAG)
                    val_id = dpg.add_text(value, color=color)
                    theme.bind_font(val_id, theme.HEADER_FONT_TAG)

    def _build_controls(self) -> None:
        with dpg.group(horizontal=True):
            dpg.add_text("Ящик:", color=theme.MUTED)
            values = [label for _value, label in self._model.mailbox_options]
            current = self._model.mailbox_label
            dpg.add_combo(
                items=values,
                default_value=current,
                width=220,
                callback=lambda _s, value: self._on_selection(value),
            )
            dpg.add_text("Период:", color=theme.MUTED)
            day_labels = [f"{d} дней" for d in self._model.day_options]
            dpg.add_combo(
                items=day_labels,
                default_value=f"{self._model.days} дней",
                width=110,
                callback=lambda _s, value: self._on_selection(days=int(str(value).split()[0])),
            )
            btn = dpg.add_button(label="Обновить", callback=lambda: self.show())
            theme.bind(btn, theme.USE_BUTTON_THEME)

    def _on_selection(self, value: Any = None, days: Any = None) -> None:
        mailbox = self._model.mailbox
        if value is not None:
            value = str(value)
            mailbox = next(
                (v for v, l in self._model.mailbox_options if l == value), ALL_MAILBOXES
            )
            mailbox = None if mailbox == ALL_MAILBOXES else mailbox
        days_val = days if days is not None else self._model.days
        self._model.select(mailbox, days_val)
        self.show()

    def _build_summary_table(self, summary: StatsSummary) -> None:
        theme.section("Сводная таблица")
        headers = ["Ящик", "Писем", "Байт", "Непрочитанных", "Среднее в день"]
        with dpg.table(
            header_row=True,
            policy=dpg.mvTable_SizingStretchProp,
            resizable=True,
            borders_outerH=True,
        ):
            for header in headers:
                dpg.add_table_column(label=header)
            for row in self._model.summary_rows():
                with dpg.table_row():
                    for cell in row:
                        dpg.add_text(cell)

    def _build_plots(self, summary: StatsSummary, width: int = 760) -> None:
        theme.section("Динамика")
        xs, counts, sizes = self._model.plot_series()
        plot_w = max(220, (width - 72) // 2)
        with dpg.group(horizontal=True):
            with dpg.plot(
                label="Писем в день",
                width=plot_w,
                height=190,
                no_title=False,
                tag=f"{self._tag}_plot_counts",
            ):
                dpg.add_plot_legend()
                dpg.add_plot_axis(dpg.mvXAxis, label="дни (от старых к новым)")
                y_axis = dpg.add_plot_axis(dpg.mvYAxis, label="писем")
                if xs:
                    dpg.add_bar_series(
                        list(xs), list(counts), label="писем", parent=y_axis
                    )
            with dpg.plot(
                label="Байт в день",
                width=plot_w,
                height=190,
                tag=f"{self._tag}_plot_bytes",
            ):
                dpg.add_plot_legend()
                dpg.add_plot_axis(dpg.mvXAxis, label="дни (от старых к новым)")
                y_axis = dpg.add_plot_axis(dpg.mvYAxis, label="байт")
                if xs:
                    dpg.add_line_series(
                        list(xs), list(sizes), label="байт", parent=y_axis
                    )
        theme.hint(
            "Серия по %d дням: слева количество писем, справа объём в байтах."
            % summary.days,
            wrap=max(240, width - 64),
        )

    def _build_tops(self, summary: StatsSummary, width: int = 760) -> None:
        half_w = max(240, (width - 72) // 2)
        with dpg.group(horizontal=True):
            with dpg.child_window(
                width=half_w,
                height=210,
                border=True,
                tag=f"{self._tag}_top_senders_box",
            ) as left_box:
                theme.bind(left_box, theme.CARD_THEME)
                theme.section("Топ отправителей")
                self._top_table("Отправитель", self._model.top_senders_rows())
            with dpg.child_window(
                width=half_w,
                height=210,
                border=True,
                tag=f"{self._tag}_top_subjects_box",
            ) as right_box:
                theme.bind(right_box, theme.CARD_THEME)
                theme.section("Топ тем")
                self._top_table("Тема", self._model.top_subjects_rows())
        dpg.add_spacer(height=4)
        theme.section("Доли по категориям")
        with dpg.table(
            header_row=True,
            policy=dpg.mvTable_SizingStretchProp,
            borders_innerH=True,
            borders_outerH=True,
        ):
            dpg.add_table_column(label="Категория", init_width_or_weight=0.56)
            dpg.add_table_column(label="Писем", init_width_or_weight=0.22)
            dpg.add_table_column(label="Доля", init_width_or_weight=0.22)
            for row in self._model.categories_rows():
                with dpg.table_row():
                    for cell in row:
                        dpg.add_text(cell)

    def _top_table(self, first_header: str, rows: list[list[str]]) -> None:
        with dpg.table(
            header_row=True,
            policy=dpg.mvTable_SizingStretchProp,
            borders_innerH=True,
            row_background=True,
        ):
            dpg.add_table_column(label=first_header, init_width_or_weight=0.60)
            dpg.add_table_column(label="Писем", init_width_or_weight=0.20)
            dpg.add_table_column(label="Доля", init_width_or_weight=0.20)
            for row in rows:
                with dpg.table_row():
                    for cell in row:
                        dpg.add_text(cell)

    def _build_buttons(self) -> None:
        with dpg.group(horizontal=True):
            if self._exporters:
                dpg.add_text("Формат:", color=theme.MUTED)
                dpg.add_combo(
                    items=[name for name, _handler in self._exporters],
                    default_value=self._exporters[0][0],
                    tag=self._export_format_tag,
                    width=170,
                )
            export_btn = dpg.add_button(label="Экспорт CSV", callback=self._on_export_clicked)
            theme.bind(export_btn, theme.USE_BUTTON_THEME)
            close_btn = dpg.add_button(
                label="Закрыть",
                callback=lambda: dpg.delete_item(self._tag)
                if dpg.does_item_exist(self._tag)
                else None,
            )
            theme.bind(close_btn, theme.NOT_USE_BUTTON_THEME)

    def _current_export_handler(self) -> Optional[StatsExport]:
        """Export handler of the selected format (step 16) or the CSV one."""
        if not self._exporters:
            return self._on_export
        name = ""
        if dpg.does_item_exist(self._export_format_tag):
            name = str(dpg.get_value(self._export_format_tag) or "")
        for format_name, handler in self._exporters:
            if format_name == name:
                return handler
        return self._exporters[0][1]

    def _on_export_clicked(self) -> None:
        handler = self._current_export_handler()
        if handler is None:
            if self._on_status is not None:
                self._on_status("экспорт недоступен")
            return
        if dpg.does_item_exist(self._export_dialog_tag):
            dpg.delete_item(self._export_dialog_tag)
        dlg_rect = layout.dialog_rect(
            width_ratio=0.62, height_ratio=0.64, min_w=460, min_h=340, max_w=720, max_h=460
        )
        with dpg.file_dialog(
            directory_selector=True,
            show=True,
            tag=self._export_dialog_tag,
            callback=lambda sender, app_data: self._on_export_path(sender, app_data, handler),
            width=dlg_rect.width,
            height=dlg_rect.height,
        ):
            dpg.add_file_extension(".csv", label="Файлы экспорта")

    def _on_export_path(self, sender: Any, app_data: Any, handler: StatsExport) -> None:
        try:
            result = handler(app_data, self._model.mailbox, self._model.days)
            notice = "статистика выгружена"
            if result is not None:
                notice = f"выгрузка сохранена: {result}"
        except Exception as exc:
            notice = f"ошибка экспорта: {exc}"
        if self._on_status is not None:
            self._on_status(notice)
