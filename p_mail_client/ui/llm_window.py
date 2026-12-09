"""LLM window: connection test, mailbox analysis, manual reclassification
(plan.md, step 12).

The model part (:class:`LlmModel`) is free of DearPyGui and routes
every operation through the :class:`LlmActions` controller callbacks:
``healthcheck`` (connection test), ``analyze`` (batch classification
of one mailbox with a progress callback), ``list_unknown`` (messages
with the category ``unknown`` of one mailbox) and ``reclassify``
(manual category assignment). The GUI layer never talks to the HTTP
endpoint itself -- the application controller of main.py implements
the callbacks on top of llm/client.py and llm/classify.py.

The thin :class:`LlmWindow` rendering class imports dearpygui lazily
and is bound to the main window (menu "LLM") by step 12 integration
in ui/app.py.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Callable, Mapping, Optional, Sequence

#: Category choices of the manual reclassification (server categories).
CATEGORY_CHOICES: tuple[str, ...] = ("error", "warning", "report", "junk", "unknown")

#: Analysis modes offered by the window.
MODE_ONLY_NEW_LABEL = "только неанализированные"
MODE_ALL_LABEL = "все письма"


@dataclass(frozen=True)
class LlmActions:
    """Controller callbacks of the LLM window (step 12).

    ``healthcheck`` returns a readable success text and raises on
    connection problems. ``analyze(login, only_new, on_progress)``
    returns a report object with a ``status_text()`` method.
    ``list_unknown(login)`` returns the cached messages of the mailbox
    with the category ``unknown`` (dicts with at least uid and
    subject). ``reclassify(mailbox, uid, category)`` assigns a manual
    category and returns a readable result text.
    """

    healthcheck: Callable[[], str]
    analyze: Callable[[str, bool, Optional[Callable[[int, int, str], Any]]], Any]
    list_unknown: Callable[[str], list[dict]]
    reclassify: Callable[[str, str, str], str]


class LlmModel:
    """Model of the LLM window: pure logic over the controller actions."""

    def __init__(self, mailboxes: Sequence[Any], actions: LlmActions) -> None:
        self._mailboxes = list(mailboxes)
        self._actions = actions

    # -- introspection ----------------------------------------------

    @property
    def mailboxes(self) -> list[Any]:
        """Configured mailboxes (login choices of the window)."""
        return list(self._mailboxes)

    @property
    def login_options(self) -> list[str]:
        """Login list for the combo boxes."""
        return [str(getattr(mb, "login", str(mb))) for mb in self._mailboxes]

    # -- operations ---------------------------------------------------

    def healthcheck_text(self) -> str:
        """Run the connection test; errors come back as readable text."""
        try:
            return str(self._actions.healthcheck())
        except Exception as e:  # transport failures must not raise into dpg
            return f"ошибка: {e}"

    def analyze_text(
        self,
        login: str,
        only_new: bool = True,
        on_progress: Optional[Callable[[int, int, str], Any]] = None,
    ) -> str:
        """Analyze one mailbox; returns the status text of the pass."""
        try:
            report = self._actions.analyze(login, only_new, on_progress)
        except Exception as e:
            return f"ошибка: {e}"
        status = getattr(report, "status_text", None)
        return status() if callable(status) else str(report)

    def unknown_rows(self, login: str) -> list[dict]:
        """Cached messages with the category ``unknown`` of one mailbox."""
        try:
            return list(self._actions.list_unknown(login))
        except Exception:
            return []

    @staticmethod
    def unknown_label(row: Mapping[str, Any]) -> str:
        """One row of the unknown list as a combo label (uid plus subject)."""
        uid = str(row.get("uid", ""))
        subject = str(row.get("subject", "") or "(без темы)")
        return f"{uid} - {subject}"

    def reclassify_text(self, login: str, label: str, category: str) -> str:
        """Assign a manual category to one message chosen by its label."""
        uid = label.split(" - ")[0].strip() if " - " in label else label.strip()
        if not uid:
            return "выберите письмо с категорией unknown"
        if category not in CATEGORY_CHOICES:
            return f"неизвестная категория: {category!r}"
        try:
            return str(self._actions.reclassify(login, uid, category))
        except Exception as e:
            return f"ошибка: {e}"


# -- rendering (DearPyGui, lazy import; bound by step 12) --------------------


class LlmWindow:
    """Modal dialog: connection test, mailbox analysis, reclassification."""

    def __init__(
        self,
        model: LlmModel,
        *,
        rect: Optional[tuple[int, int, int, int]] = None,
        on_status: Optional[Callable[[str], Any]] = None,
    ) -> None:
        self._model = model
        self._rect = rect
        self._on_status = on_status
        self._tag = "llm_window"

    # -- widget tags ---------------------------------------------------

    def _tag_of(self, suffix: str) -> str:
        return f"{self._tag}_{suffix}"

    # -- dialog ----------------------------------------------------------

    def _resolved_rect(self):
        from p_mail_client.ui import layout

        if self._rect is not None:
            return layout.clamp_rect(layout.Rect(*self._rect))
        return layout.dialog_rect(
            *layout.screen_size(),
            width_ratio=0.58,
            height_ratio=0.72,
            min_w=540,
            min_h=480,
        )

    def show(self) -> None:
        """Open (or rebuild) the LLM dialog."""
        import dearpygui.dearpygui as dpg  # lazy: the model works without dpg
        from p_mail_client.ui import theme

        if dpg.does_item_exist(self._tag):
            dpg.delete_item(self._tag)
        logins = self._model.login_options
        rect = self._resolved_rect()
        x, y, w, h = rect.x, rect.y, rect.width, rect.height
        combo_half_w = max(140, (w - 220) // 2)
        with dpg.window(
            tag=self._tag,
            label="LLM: подключение и анализ",
            modal=True,
            pos=(x, y),
            width=w,
            height=h,
        ):
            with dpg.child_window(height=-48, border=False):
                # -- connection test (healthcheck): colored LLM ON/OFF status
                theme.section("Подключение к LLM")
                with dpg.group(horizontal=True):
                    hc_btn = dpg.add_button(
                        label="Проверить соединение",
                        callback=lambda: self._on_healthcheck(),
                    )
                    theme.bind(hc_btn, theme.USE_BUTTON_THEME)
                    dpg.add_text("", tag=self._tag_of("health"), color=theme.TEXT, wrap=max(160, w - 240))

                dpg.add_spacer(height=4)

                # -- mailbox analysis with progress
                theme.section("Анализ писем")
                if logins:
                    with dpg.group(horizontal=True):
                        dpg.add_combo(
                            label="Ящик",
                            items=logins,
                            default_value=logins[0],
                            tag=self._tag_of("analyze_mailbox"),
                            width=combo_half_w,
                        )
                        dpg.add_combo(
                            label="Режим",
                            items=[MODE_ONLY_NEW_LABEL, MODE_ALL_LABEL],
                            default_value=MODE_ONLY_NEW_LABEL,
                            tag=self._tag_of("analyze_mode"),
                            width=combo_half_w + 20,
                        )
                    analyze_btn = dpg.add_button(
                        label="Проанализировать ящик",
                        callback=lambda: self._on_analyze(),
                    )
                    theme.bind(analyze_btn, theme.ACCENT_BUTTON_THEME)
                    dpg.add_progress_bar(
                        tag=self._tag_of("progress"), default_value=0.0, width=-1
                    )
                    dpg.add_text("", tag=self._tag_of("analyze_result"), wrap=max(200, w - 56))
                else:
                    theme.hint("Нет настроенных ящиков.", wrap=max(200, w - 56))

                dpg.add_spacer(height=4)

                # -- manual reclassification of unknown messages
                theme.section("Реклассификация unknown")
                if logins:
                    theme.field(
                        "Ящик",
                        lambda _row: dpg.add_combo(
                            items=logins,
                            default_value=logins[0],
                            tag=self._tag_of("unknown_mailbox"),
                            width=min(240, max(150, w - 160)),
                            callback=lambda _s, _a: self._refresh_unknown(),
                        ),
                        label_width=100,
                    )
                    theme.field(
                        "Письмо",
                        lambda _row: dpg.add_combo(
                            items=[],
                            tag=self._tag_of("unknown_message"),
                            width=-1,
                        ),
                        label_width=100,
                    )
                    theme.field(
                        "Категория",
                        lambda _row: dpg.add_combo(
                            items=list(CATEGORY_CHOICES),
                            default_value="error",
                            tag=self._tag_of("unknown_category"),
                            width=min(200, max(140, w - 160)),
                        ),
                        label_width=100,
                    )
                    with dpg.group(horizontal=True):
                        reclass_btn = dpg.add_button(
                            label="Присвоить категорию",
                            callback=lambda: self._on_reclassify(),
                        )
                        theme.bind(reclass_btn, theme.ACCENT_BUTTON_THEME)
                        ref_btn = dpg.add_button(
                            label="Обновить список",
                            callback=lambda: self._refresh_unknown(),
                        )
                        theme.bind(ref_btn, theme.NOT_USE_BUTTON_THEME)
                    dpg.add_text("", tag=self._tag_of("unknown_result"), wrap=max(200, w - 56))
            dpg.add_separator()
            close_btn = dpg.add_button(
                label="Закрыть",
                width=110,
                callback=lambda: self._close(),
            )
            theme.bind(close_btn, theme.NOT_USE_BUTTON_THEME)

        self._refresh_unknown()

    def _heading_color(self, dpg, fallback=(200, 200, 205, 255)):
        """Muted heading color from the theme palette when available."""
        from p_mail_client.ui import theme

        return getattr(theme, "MUTED", fallback)

    def _close(self) -> None:
        import dearpygui.dearpygui as dpg  # lazy

        if dpg.does_item_exist(self._tag):
            dpg.configure_item(self._tag, show=False)

    def _notify(self, text: str) -> None:
        if self._on_status is not None:
            self._on_status(text)

    # -- callbacks -------------------------------------------------------

    def _on_healthcheck(self) -> None:
        import dearpygui.dearpygui as dpg  # lazy

        text = self._model.healthcheck_text()
        if dpg.does_item_exist(self._tag_of("health")):
            color = self._status_color(text)
            dpg.set_value(self._tag_of("health"), text)
            dpg.configure_item(self._tag_of("health"), color=color)
        self._notify(text)

    @staticmethod
    def _status_color(text: str):
        """Color of the LLM ON/OFF status text (green / red / muted)."""
        from p_mail_client.ui import theme

        plain = str(text or "")
        if plain.startswith("LLM ON"):
            return theme.OK
        if plain.startswith("LLM OFF"):
            return theme.BAD
        return theme.MUTED

    def _selected(self, suffix: str) -> str:
        import dearpygui.dearpygui as dpg  # lazy

        tag = self._tag_of(suffix)
        if not dpg.does_item_exist(tag):
            return ""
        return str(dpg.get_value(tag) or "")

    def _on_analyze(self) -> None:
        import dearpygui.dearpygui as dpg  # lazy

        login = self._selected("analyze_mailbox")
        if not login:
            return
        only_new = self._selected("analyze_mode") != MODE_ALL_LABEL

        progress_tag = self._tag_of("progress")

        def _progress(index: int, total: int, _uid: str) -> None:
            if dpg.does_item_exist(progress_tag) and total > 0:
                dpg.set_value(progress_tag, min(1.0, index / total))

        if dpg.does_item_exist(progress_tag):
            dpg.set_value(progress_tag, 0.0)
        text = self._model.analyze_text(login, only_new, _progress)
        if dpg.does_item_exist(progress_tag):
            dpg.set_value(progress_tag, 1.0)
        if dpg.does_item_exist(self._tag_of("analyze_result")):
            dpg.set_value(self._tag_of("analyze_result"), text)
        self._notify(text)

    def _refresh_unknown(self) -> None:
        import dearpygui.dearpygui as dpg  # lazy

        tag = self._tag_of("unknown_message")
        if not dpg.does_item_exist(tag):
            return
        login = self._selected("unknown_mailbox")
        labels = [
            self._model.unknown_label(row) for row in self._model.unknown_rows(login)
        ]
        dpg.configure_item(tag, items=labels, default_value=labels[0] if labels else "")

    def _on_reclassify(self) -> None:
        import dearpygui.dearpygui as dpg  # lazy

        login = self._selected("unknown_mailbox")
        label = self._selected("unknown_message")
        category = self._selected("unknown_category")
        text = self._model.reclassify_text(login, label, category)
        if dpg.does_item_exist(self._tag_of("unknown_result")):
            dpg.set_value(self._tag_of("unknown_result"), text)
        self._notify(text)
        self._refresh_unknown()
