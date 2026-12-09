"""Journal window: recent records of the MySQL log (plan.md, step 15).

The model part (:class:`LogModel`) is free of DearPyGui and routes
every read through the :class:`LogActions` controller callbacks:
``provider`` reads the recent records (``dblog_recent`` of main.py)
and ``status`` returns the one-line journal state for the heading
(``dblog_status_text``). The thin :class:`LogWindow` rendering class
imports dearpygui lazily and shows the records as a table with the
filters by level and mailbox required by the plan.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Callable, Optional, Protocol, Sequence

from p_mail_client.dblog import LEVELS, LogRecord

LOG_WINDOW_TAG = "log_dialog_window"

#: Selection value meaning "all levels" / "all mailboxes".
ALL_LABEL = "все"

#: Column headers of the records table.
TABLE_HEADERS: tuple[str, ...] = ("Время", "Уровень", "Событие", "Ящик", "Описание")

#: Level -> RGBA color of the "Уровень" cell.
LEVEL_COLORS: dict[str, tuple[int, int, int, int]] = {
    "error": (224, 82, 82, 255),
    "warning": (235, 185, 55, 255),
    "info": (146, 155, 170, 255),
}


class LogProvider(Protocol):
    """Controller callback reading the recent journal records (main.py)."""

    def __call__(
        self,
        limit: int = 50,
        level: Optional[str] = None,
        mailbox: Optional[str] = None,
    ) -> list[LogRecord]: ...


@dataclass(frozen=True)
class LogActions:
    """Controller callbacks of the journal window (step 15)."""

    provider: LogProvider
    status: Callable[[], str]


class LogModel:
    """Model of the journal window: filters + formatted rows, no dpg."""

    def __init__(
        self,
        mailboxes: Sequence[Any],
        actions: LogActions,
        *,
        limit: int = 50,
    ) -> None:
        self._mailboxes = list(mailboxes)
        self._actions = actions
        self.limit = max(1, min(int(limit), 1000))
        self.level: Optional[str] = None  # None = "все"
        self.mailbox: Optional[str] = None  # None = "все"
        self.records: list[LogRecord] = []
        self.error = ""

    # -- filter options --------------------------------------------

    @property
    def level_options(self) -> list[str]:
        """Level filter choices: "все" + the journal levels."""
        return [ALL_LABEL] + list(LEVELS)

    @property
    def mailbox_options(self) -> list[str]:
        """Mailbox filter choices: "все" + the configured logins."""
        return [ALL_LABEL] + [
            str(getattr(mb, "login", str(mb))) for mb in self._mailboxes
        ]

    @property
    def level_label(self) -> str:
        return self.level or ALL_LABEL

    @property
    def mailbox_label(self) -> str:
        return self.mailbox or ALL_LABEL

    # -- selection ----------------------------------------------------

    def select(self, level: Optional[str], mailbox: Optional[str]) -> None:
        """Change the filters; ``refresh()`` reloads the data."""
        value = str(level or ALL_LABEL).strip().lower()
        self.level = None if value == ALL_LABEL else value
        box = str(mailbox or ALL_LABEL).strip()
        self.mailbox = None if box == ALL_LABEL else box

    # -- data -----------------------------------------------------------

    def refresh(self) -> list[LogRecord]:
        """Load the recent records for the current filters."""
        try:
            records = self._actions.provider(
                self.limit, level=self.level, mailbox=self.mailbox
            )
            self.error = ""
        except Exception as exc:  # unreachable DB: readable error, no raise
            records = []
            self.error = f"ошибка чтения журнала: {exc}"
        self.records = list(records)
        return self.records

    def rows(self) -> list[list[str]]:
        """The records as cell rows of the window table."""
        return [
            [
                _time_text(record),
                record.level,
                record.event,
                record.mailbox,
                record.detail,
            ]
            for record in self.records
        ]

    def heading_text(self) -> str:
        """One-line heading: journal state (+ read error when present)."""
        parts = [self._actions.status()]
        if self.error:
            parts.append(self.error)
        parts.append(f"записей: {len(self.records)}")
        return " | ".join(parts)


def _time_text(record: LogRecord) -> str:
    """Local time of one record as dd.mm.yyyy hh:mm:ss."""
    from datetime import datetime

    try:
        return datetime.fromtimestamp(record.ts).strftime("%d.%m.%Y %H:%M:%S")
    except (OverflowError, OSError, ValueError):
        return "?"


# -- rendering (DearPyGui, lazy import; bound by step 15) -----------------------


class LogWindow:
    """Modal dialog rendering one LogModel: filters, table, refresh."""

    def __init__(
        self,
        model: LogModel,
        *,
        rect: Optional[tuple[int, int, int, int]] = None,
        on_status: Optional[Callable[[str], Any]] = None,
        tag: str = LOG_WINDOW_TAG,
    ) -> None:
        self._model = model
        self._rect = rect
        self._on_status = on_status
        self._tag = tag

    def _tag_of(self, suffix: str) -> str:
        return f"{self._tag}_{suffix}"

    def _resolved_rect(self):
        from p_mail_client.ui import layout

        if self._rect is not None:
            return layout.clamp_rect(layout.Rect(*self._rect))
        return layout.dialog_rect(
            *layout.screen_size(),
            width_ratio=0.68,
            height_ratio=0.76,
            min_w=600,
            min_h=460,
        )

    def show(self) -> None:
        """Open (or rebuild) the journal dialog with fresh data."""
        import dearpygui.dearpygui as dpg  # lazy: the model works without dpg

        if dpg.does_item_exist(self._tag):
            dpg.delete_item(self._tag)
        rect = self._resolved_rect()
        x, y, w, h = rect.x, rect.y, rect.width, rect.height
        self._model.refresh()
        with dpg.window(
            tag=self._tag,
            label="Журнал работы",
            modal=True,
            pos=(x, y),
            width=w,
            height=h,
        ):
            from p_mail_client.ui import theme

            theme.section("Последние записи журнала MySQL")
            self._build_filters(dpg, w)
            theme.hint(self._model.heading_text(), tag=self._tag_of("heading"), wrap=max(200, w - 60))
            dpg.add_separator()
            with dpg.child_window(height=-48, border=False):
                self._build_table(dpg)
            dpg.add_spacer(height=4)
            close_btn = dpg.add_button(label="Закрыть", width=110, callback=lambda: self._close())
            theme.bind(close_btn, theme.NOT_USE_BUTTON_THEME)

    def _build_filters(self, dpg, width: int = 760) -> None:
        """Level/mailbox filter combos + the refresh button."""
        from p_mail_client.ui import theme

        lvl_w = min(140, max(100, (width - 280) // 3))
        mb_w = min(220, max(130, (width - 260) // 2))
        with dpg.group(horizontal=True):
            dpg.add_text("Уровень:", color=theme.MUTED)
            dpg.add_combo(
                items=self._model.level_options,
                default_value=self._model.level_label,
                tag=self._tag_of("level"),
                width=lvl_w,
                callback=lambda _s, _a: self._on_filters_changed(),
            )
            dpg.add_text("Ящик:", color=theme.MUTED)
            dpg.add_combo(
                items=self._model.mailbox_options,
                default_value=self._model.mailbox_label,
                tag=self._tag_of("mailbox"),
                width=mb_w,
                callback=lambda _s, _a: self._on_filters_changed(),
            )
            refresh_btn = dpg.add_button(label="Обновить", callback=lambda: self.show())
            theme.bind(refresh_btn, theme.USE_BUTTON_THEME)

    def _on_filters_changed(self) -> None:
        import dearpygui.dearpygui as dpg  # lazy

        level = ""
        mailbox = ""
        if dpg.does_item_exist(self._tag_of("level")):
            level = str(dpg.get_value(self._tag_of("level")) or "")
        if dpg.does_item_exist(self._tag_of("mailbox")):
            mailbox = str(dpg.get_value(self._tag_of("mailbox")) or "")
        self._model.select(level, mailbox)
        self.show()

    def _build_table(self, dpg) -> None:
        """The records table (levels are color coded)."""
        table = self._tag_of("table")
        if dpg.does_item_exist(table):
            dpg.delete_item(table)
        with dpg.table(
            tag=table,
            header_row=True,
            row_background=True,
            borders_innerH=True,
            policy=dpg.mvTable_SizingStretchProp,
            resizable=True,
            borders_outerH=True,
            scrollY=True,
        ):
            for header in TABLE_HEADERS:
                if header == "Время":
                    dpg.add_table_column(label=header, width_fixed=True, init_width_or_weight=142)
                elif header == "Уровень":
                    dpg.add_table_column(label=header, width_fixed=True, init_width_or_weight=72)
                elif header in ("Событие", "Ящик"):
                    dpg.add_table_column(label=header, init_width_or_weight=0.22)
                else:
                    dpg.add_table_column(label=header, init_width_or_weight=0.56)
            for row in self._model.rows():
                with dpg.table_row():
                    for index, cell in enumerate(row):
                        color = (
                            LEVEL_COLORS.get(str(row[1]))
                            if index == 1
                            else None
                        )
                        if color is not None:
                            dpg.add_text(cell, color=color)
                        else:
                            dpg.add_text(cell)

    def _close(self) -> None:
        import dearpygui.dearpygui as dpg  # lazy

        if dpg.does_item_exist(self._tag):
            dpg.delete_item(self._tag)

    def _notify(self, text: str) -> None:
        if self._on_status is not None:
            self._on_status(text)
