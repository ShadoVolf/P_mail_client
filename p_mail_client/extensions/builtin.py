"""Built-in sample extension «Дозор» (plan.md, step 16; idea 10.17).

The built-in extension demonstrates every part of the extension
mechanism on one small feature: watching for incoming mail from a
given sender / with a given subject and raising a notification when
such a letter arrives (the notification lands in the status bar and
in the journal of step 15).

The watch rules live in ``dozor_rules.json`` inside the extensions
directory (created by the window of the extension itself). Every rule
is ``{"from_contains": str, "subject_contains": str}"` -- an empty
field matches anything, matching is case-insensitive substring.

This module is the reference for writing your own extensions: copy
the structure (``EXTENSION_NAME``, ``register(registry)``, the entry
point registrations, the lazy-imported window) -- no core changes
required.
"""

from __future__ import annotations

import json
from collections import deque
from pathlib import Path
from typing import Any, Optional

EXTENSION_NAME = "dozor"

#: File with the watch rules (inside the extensions directory).
RULES_FILE_NAME = "dozor_rules.json"

#: Rules applied when the file does not exist: watch nothing.
DEFAULT_RULES: list[dict[str, str]] = []

#: How many alerts are kept in the window list.
MAX_ALERTS = 50

# -- module state (the window and the notifier share it) -------------------------

RULES: list[dict[str, str]] = []
ALERTS: deque[str] = deque(maxlen=MAX_ALERTS)
RULES_PATH: Optional[Path] = None


def _field(message: Any, key: str, default: str = "") -> str:
    """Read one string field of a ClientMessage or a cache dict."""
    if isinstance(message, dict):
        value = message.get(key, default)
    else:
        value = getattr(message, key, default)
    return str(value) if value is not None else str(default)


def check_message(mailbox: str, message: Any) -> Optional[str]:
    """Return the notification text when a rule matches the message."""
    from_ = _field(message, "from_")
    subject = _field(message, "subject")
    for rule in RULES:
        if _matches(rule.get("from_contains", ""), from_) and _matches(
            rule.get("subject_contains", ""), subject
        ):
            text = (
                f"Дозор: письмо от {from_ or 'неизвестного'} "
                f"— «{subject or '(без темы)'}» (ящик {mailbox})"
            )
            ALERTS.append(text)
            return text
    return None


def _matches(needle: str, haystack: str) -> bool:
    """Case-insensitive substring match; an empty needle matches all."""
    needle = str(needle or "").strip().casefold()
    if not needle:
        return True
    return needle in str(haystack or "").casefold()


# -- rules file -------------------------------------------------------------------


def _sanitize_rule(rule: Any) -> Optional[dict[str, str]]:
    """Validate one raw rule from the JSON file (or None when invalid)."""
    if not isinstance(rule, dict):
        return None
    from_contains = str(rule.get("from_contains", "") or "")
    subject_contains = str(rule.get("subject_contains", "") or "")
    return {"from_contains": from_contains, "subject_contains": subject_contains}


def load_rules(path: Path) -> list[dict[str, str]]:
    """Read the rules file; a missing or broken file yields no rules."""
    if not path.is_file():
        return []
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return []
    if not isinstance(raw, list):
        return []
    rules = []
    for item in raw:
        rule = _sanitize_rule(item)
        if rule is not None:
            rules.append(rule)
    return rules


def save_rules(path: Path, rules: IterableRules) -> list[dict[str, str]]:
    """Sanitize and write the rules file; returns the sanitized rules."""
    sanitized = []
    for item in rules:
        rule = _sanitize_rule(item)
        if rule is not None:
            sanitized.append(rule)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        json.dumps(sanitized, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )
    return sanitized


IterableRules = Any  # list[dict[str, str]] (typing nicety for save_rules)


# -- the window (DearPyGui, lazy import) --------------------------------------------

WINDOW_TAG = "dozor_window"


def open_window() -> None:
    """Open the «Дозор» window: rules, alerts, add/remove, save."""
    import dearpygui.dearpygui as dpg  # lazy: the module works without dpg

    from p_mail_client.ui import layout, theme

    if dpg.does_item_exist(WINDOW_TAG):
        dpg.delete_item(WINDOW_TAG)

    rect = layout.dialog_rect(
        width_ratio=0.58,
        height_ratio=0.72,
        min_w=540,
        min_h=480,
    )
    with dpg.window(
        tag=WINDOW_TAG,
        label="Дозор: правила и уведомления",
        width=rect.width,
        height=rect.height,
        no_collapse=True,
        pos=rect.as_pos(),
    ):
        theme.section("Правила наблюдения")
        theme.hint(
            "Пустое поле — подходит всё. Совпадение без учёта регистра "
            "(часть адреса отправителя / темы письма).",
            wrap=max(220, rect.width - 56),
        )
        theme.field(
            "Отправитель содержит",
            lambda _row: dpg.add_input_text(
                tag=f"{WINDOW_TAG}_from",
                width=-1,
            ),
            label_width=165,
        )
        theme.field(
            "Тема содержит",
            lambda _row: dpg.add_input_text(
                tag=f"{WINDOW_TAG}_subject",
                width=-1,
            ),
            label_width=165,
        )
        with dpg.group(horizontal=True):
            add_btn = dpg.add_button(label="Добавить правило", callback=_on_add_rule)
            theme.bind(add_btn, theme.USE_BUTTON_THEME)
            save_btn = dpg.add_button(label="Сохранить правила", callback=_on_save_rules)
            theme.bind(save_btn, theme.ACCENT_BUTTON_THEME)
        dpg.add_separator()

        theme.section("Правила (действующие)")
        with dpg.child_window(height=145, border=True) as rules_box:
            theme.bind(rules_box, theme.CARD_THEME)
            with dpg.table(
                tag=f"{WINDOW_TAG}_rules",
                header_row=True,
                policy=dpg.mvTable_SizingStretchProp,
                resizable=True,
                borders_innerH=True,
                scrollY=True,
            ):
                dpg.add_table_column(label="Отправитель содержит", init_width_or_weight=0.45)
                dpg.add_table_column(label="Тема содержит", init_width_or_weight=0.45)
                dpg.add_table_column(label="", width_fixed=True, init_width_or_weight=84)
            _rebuild_rules_table(dpg)

        dpg.add_separator()
        theme.section("Последние уведомления")
        with dpg.child_window(tag=f"{WINDOW_TAG}_alerts", height=-48, border=True) as alerts_box:
            theme.bind(alerts_box, theme.CARD_THEME)
            if not ALERTS:
                theme.hint("уведомлений пока нет", wrap=max(220, rect.width - 80))
            for text in list(ALERTS):
                dpg.add_text(text, wrap=max(220, rect.width - 80))
        dpg.add_spacer(height=4)
        close_btn = dpg.add_button(
            label="Закрыть",
            width=110,
            callback=lambda _row: dpg.delete_item(WINDOW_TAG)
            if dpg.does_item_exist(WINDOW_TAG)
            else None,
        )
        theme.bind(close_btn, theme.NOT_USE_BUTTON_THEME)


def _rebuild_rules_table(dpg) -> None:
    tag = f"{WINDOW_TAG}_rules"
    if not dpg.does_item_exist(tag):
        return
    for row in dpg.get_item_children(tag, 1):
        dpg.delete_item(row)
    for index, rule in enumerate(RULES):
        with dpg.table_row(parent=tag):
            dpg.add_text(rule.get("from_contains", "") or "(любой)")
            dpg.add_text(rule.get("subject_contains", "") or "(любая)")
            dpg.add_button(
                label="Удалить",
                small=True,
                callback=lambda _s, _a, *, i=index: _on_remove_rule(i),
            )


def _on_add_rule() -> None:
    import dearpygui.dearpygui as dpg  # lazy

    from_ = str(dpg.get_value(f"{WINDOW_TAG}_from") or "").strip()
    subject = str(dpg.get_value(f"{WINDOW_TAG}_subject") or "").strip()
    if not from_ and not subject:
        return  # a rule matching everything would be noise
    RULES.append({"from_contains": from_, "subject_contains": subject})
    _rebuild_rules_table(dpg)


def _on_remove_rule(index: int) -> None:
    import dearpygui.dearpygui as dpg  # lazy

    if 0 <= index < len(RULES):
        RULES.pop(index)
    _rebuild_rules_table(dpg)


def _on_save_rules() -> None:
    if RULES_PATH is not None:
        save_rules(RULES_PATH, RULES)


# -- registration ---------------------------------------------------------------


def register(registry: Any) -> None:
    """Register the entry points of «Дозор» on the app registry."""
    global RULES, RULES_PATH

    directory = str(registry.context.get("extensions_directory", "extensions") or ".")
    RULES_PATH = Path(directory) / RULES_FILE_NAME
    RULES = load_rules(RULES_PATH)

    registry.register_notifier(check_message)
    registry.register_menu_item("Дозор: правила и уведомления", open_window)
