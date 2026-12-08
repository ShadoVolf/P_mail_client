"""Message view: full message window and message actions (plan.md, step 8).

The model part formats one cached message for display (readable
headers, byte sizes, word-wrapped body) and routes the user actions
through the ``MessageActions`` controller callbacks: toggle read,
delete on the server, save to .eml, copy text, reply. The GUI layer
never calls poplib/sqlite/smtplib directly -- the application
controller (step 6/9) implements the callbacks.

The thin ``MessageWindow`` rendering class imports dearpygui lazily
and is bound to the main window by step 6.
"""

from __future__ import annotations

import textwrap
from dataclasses import dataclass
from typing import Any, Callable, Mapping

from p_mail_client.ui.compose_window import ComposeDraft, reply_draft

DEFAULT_WRAP_WIDTH = 80


def format_size(size: int) -> str:
    """Human-readable byte size: Б / КБ / МБ."""
    size = int(size)
    if size < 1024:
        return f"{size} Б"
    if size < 1024 * 1024:
        return f"{size / 1024:.1f} КБ"
    return f"{size / (1024 * 1024):.1f} МБ"


def format_date(message: Mapping[str, Any]) -> str:
    """The message date: local d.m.Y H:M when parsable, else the raw header."""
    date_ts = message.get("date_ts")
    if date_ts is not None:
        from datetime import datetime

        return datetime.fromtimestamp(float(date_ts)).astimezone().strftime(
            "%d.%m.%Y %H:%M"
        )
    return str(message.get("date", "") or "-")


def format_headers(message: Mapping[str, Any]) -> list[tuple[str, str]]:
    """(label, value) rows of the message header block.

    Category and severity are appended only when the message has been
    analyzed (LLM classification of step 12 or manual
    reclassification); the core rows are always present.
    """
    rows: list[tuple[str, str]] = [
        ("От", str(message.get("from_", "") or "-")),
        ("Кому", str(message.get("to_", "") or "-")),
        ("Тема", str(message.get("subject", "") or "(без темы)")),
        ("Дата", format_date(message)),
        ("uid", str(message.get("uid", ""))),
        ("Размер", format_size(int(message.get("size", 0) or 0))),
    ]
    category = str(message.get("category", "") or "")
    severity = str(message.get("severity", "") or "")
    if category:
        rows.append(("Категория", category))
    if severity:
        rows.append(("Критичность", severity))
    return rows


def wrap_text(text: str, width: int = DEFAULT_WRAP_WIDTH) -> list[str]:
    """Word-wrap ``text`` into display lines; blank lines are kept.

    CRLF is normalized to LF, words are never split in the middle
    (long unbreakable tokens overflow the width), each blank source
    line stays a single blank output line.
    """
    if width < 1:
        raise ValueError(f"wrap width must be >= 1, got {width}")
    lines: list[str] = []
    for paragraph in text.replace("\r\n", "\n").split("\n"):
        if not paragraph.strip():
            lines.append("")
            continue
        wrapped = textwrap.wrap(
            paragraph,
            width=width,
            break_long_words=False,
            break_on_hyphens=False,
            replace_whitespace=False,
        )
        lines.extend(wrapped or [""])
    return lines


def plain_text(message: Mapping[str, Any]) -> str:
    """The full message as plain text (for "Copy text")."""
    header_lines = [f"{label}: {value}" for label, value in format_headers(message)]
    body = str(message.get("body", "") or "")
    return "\n".join(header_lines + ["", body])


def display_lines(message: Mapping[str, Any], width: int = DEFAULT_WRAP_WIDTH) -> list[str]:
    """Headers plus the word-wrapped body, ready for the message window."""
    header_lines = [f"{label}: {value}" for label, value in format_headers(message)]
    body = str(message.get("body", "") or "")
    if body.strip():
        return header_lines + [""] + wrap_text(body, width=width)
    return header_lines


@dataclass(frozen=True)
class MessageActions:
    """Controller callbacks of the message window.

    All callbacks take the mailbox login and the message uid;
    ``save_eml`` additionally takes the chosen target path,
    ``mark_read`` the new read state, ``open_reply`` receives the
    prefilled ComposeDraft and shows the compose dialog.
    """

    mark_read: Callable[[str, str, bool], Any]
    delete_message: Callable[[str, str], Any]
    save_eml: Callable[[str, str, Any], Any]
    copy_text: Callable[[str], Any]
    open_reply: Callable[[ComposeDraft], Any]


class MessageView:
    """Routes the message actions through the controller callbacks."""

    def __init__(self, actions: MessageActions) -> None:
        self._actions = actions

    def toggle_read(self, message: Mapping[str, Any]) -> bool:
        """Flip the read flag; returns the new state."""
        mailbox = str(message.get("mailbox", ""))
        uid = str(message.get("uid", ""))
        read = not bool(message.get("is_read", False))
        self._actions.mark_read(mailbox, uid, read)
        return read

    def delete(self, message: Mapping[str, Any]) -> None:
        """Delete the message on the server (DELE) and in the cache."""
        self._actions.delete_message(str(message.get("mailbox", "")), str(message.get("uid", "")))

    def save(self, message: Mapping[str, Any], path: Any) -> None:
        """Save the message to an .eml file."""
        self._actions.save_eml(
            str(message.get("mailbox", "")), str(message.get("uid", "")), path
        )

    def copy(self, message: Mapping[str, Any]) -> None:
        """Copy the full message text to the clipboard."""
        self._actions.copy_text(plain_text(message))

    def reply(self, message: Mapping[str, Any], sender: str) -> ComposeDraft:
        """Prefill the reply draft and open the compose dialog."""
        draft = reply_draft(message, sender)
        self._actions.open_reply(draft)
        return draft


# -- rendering (DearPyGui, lazy import; bound by step 6) -------------------


class MessageWindow:
    """Modal window with the full message and its actions (thin layer).

    ``rect`` is the dialog rectangle; step 6 computes it via
    ui/layout.py dialog_rect() and passes it in.
    """

    def __init__(
        self,
        view: MessageView,
        *,
        sender: str = "",
        rect: tuple[int, int, int, int] = (0, 0, 700, 520),
    ) -> None:
        self._view = view
        self._sender = sender
        self._rect = rect
        self._tag = "message_window"

    def show(self, message: Mapping[str, Any]) -> None:
        """Open the window for one cached message."""
        import dearpygui.dearpygui as dpg  # lazy: the model works without dpg
        from p_mail_client.ui import layout, theme

        self._message = dict(message)
        if dpg.does_item_exist(self._tag):
            dpg.delete_item(self._tag)
        clamped = layout.clamp_rect(layout.Rect(*self._rect))
        x, y, w, h = clamped.x, clamped.y, clamped.width, clamped.height
        with dpg.window(
            tag=self._tag,
            label=str(self._message.get("subject", "") or "(без темы)"),
            modal=True,
            no_collapse=True,
            pos=(x, y),
            width=w,
            height=h,
        ):
            # Keep header texts as direct children of message_window for layout & tests
            for label, value in format_headers(self._message):
                if label == "Тема":
                    subj_id = dpg.add_text(f"{label}: {value}", color=theme.TEXT, wrap=max(200, w - 40))
                    theme.bind_font(subj_id, theme.HEADER_FONT_TAG)
                else:
                    dpg.add_text(f"{label}: {value}", color=theme.MUTED, wrap=max(200, w - 40))
            dpg.add_spacer(height=4)
            with dpg.child_window(height=-52, border=True) as body_box:
                theme.bind(body_box, theme.CARD_THEME)
                body_text = str(self._message.get("body", "") or "")
                dpg.add_text(body_text or "(пустое письмо)", color=theme.TEXT, wrap=max(220, w - 60))
            dpg.add_spacer(height=4)
            read_label = (
                "Непрочитано" if self._message.get("is_read") else "Прочитано"
            )
            with dpg.group(horizontal=True):
                reply_btn = dpg.add_button(
                    label="Ответить",
                    callback=lambda: self._view.reply(self._message, self._sender),
                )
                theme.bind(reply_btn, theme.ACCENT_BUTTON_THEME)
                self._toggle_btn = dpg.add_button(
                    label=read_label,
                    callback=lambda: self._on_toggle_read(dpg),
                )
                theme.bind(self._toggle_btn, theme.NOT_USE_BUTTON_THEME)
                copy_btn = dpg.add_button(
                    label="Копировать",
                    callback=lambda: self._view.copy(self._message),
                )
                theme.bind(copy_btn, theme.NOT_USE_BUTTON_THEME)
                save_btn = dpg.add_button(
                    label="В .eml",
                    callback=lambda: self._save_dialog(dpg),
                )
                theme.bind(save_btn, theme.NOT_USE_BUTTON_THEME)
                del_btn = dpg.add_button(
                    label="Удалить",
                    callback=lambda: self._confirm_delete(dpg),
                )
                theme.bind(del_btn, theme.DANGER_BUTTON_THEME)
                close_btn = dpg.add_button(
                    label="Закрыть",
                    callback=lambda: dpg.configure_item(self._tag, show=False),
                )
                theme.bind(close_btn, theme.SUBTLE_BUTTON_THEME)

    def _on_toggle_read(self, dpg) -> None:
        new_state = self._view.toggle_read(self._message)
        if isinstance(self._message, dict):
            self._message["is_read"] = new_state
        if hasattr(self, "_toggle_btn") and dpg.does_item_exist(self._toggle_btn):
            dpg.configure_item(
                self._toggle_btn,
                label="Непрочитано" if new_state else "Прочитано",
            )

    def _confirm_delete(self, dpg) -> None:
        """Ask for a confirmation before DELE; the view does the rest."""
        from p_mail_client.ui import layout, theme

        subject = str(self._message.get("subject", "") or "(без темы)")
        tag = f"{self._tag}_confirm"
        if dpg.does_item_exist(tag):
            dpg.delete_item(tag)
        pos_rect = layout.center_on_screen(tag, 440, 165) if False else layout.clamp_rect(
            layout.Rect(self._rect[0] + 60, self._rect[1] + 60, 440, 165)
        )
        with dpg.window(
            tag=tag,
            label="Подтверждение удаления",
            modal=True,
            no_resize=True,
            pos=pos_rect.as_pos(),
            width=pos_rect.width,
            height=pos_rect.height,
        ):
            dpg.add_text(f"Удалить письмо \"{subject}\" на сервере?", wrap=405)
            dpg.add_spacer(height=4)
            dpg.add_separator()
            with dpg.group(horizontal=True):
                yes_btn = dpg.add_button(
                    label="Удалить",
                    width=110,
                    callback=lambda: self._delete_confirmed(dpg, tag),
                )
                theme.bind(yes_btn, theme.DANGER_BUTTON_THEME)
                no_btn = dpg.add_button(
                    label="Отмена",
                    width=110,
                    callback=lambda: dpg.configure_item(tag, show=False),
                )
                theme.bind(no_btn, theme.NOT_USE_BUTTON_THEME)

    def _delete_confirmed(self, dpg, tag: str) -> None:
        self._view.delete(self._message)
        dpg.configure_item(tag, show=False)
        dpg.configure_item(self._tag, show=False)

    def _save_dialog(self, dpg) -> None:
        """Pick an .eml target and let the controller save the message."""
        with dpg.file_dialog(
            callback=self._on_save_path,
            show=True,
            modal=True,
            width=640,
            height=400,
        ):
            dpg.add_file_extension(".eml", label="EML (*.eml)")

    def _on_save_path(self, _sender: Any, path: Any) -> None:
        self._view.save(self._message, path)
