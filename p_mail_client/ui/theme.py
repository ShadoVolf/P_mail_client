"""Dark theme, Cyrillic font loading and UI helpers (ported from _theme.py)."""

from __future__ import annotations

import importlib.metadata
from pathlib import Path
from typing import Any, Callable, Iterable, Optional

import dearpygui.dearpygui as dpg

RGBA = tuple[int, int, int, int]

# -- Dark palette (Temperature_Measure style) ----------------------------------

BG: RGBA = (20, 23, 28, 255)
BG_CHILD: RGBA = (28, 32, 40, 255)
BG_POPUP: RGBA = (32, 37, 46, 255)
BG_INPUT: RGBA = (38, 44, 55, 255)
BG_HEADER: RGBA = (44, 52, 66, 255)
BORDER: RGBA = (58, 66, 82, 255)

ACCENT: RGBA = (64, 150, 255, 255)
ACCENT_HOVER: RGBA = (86, 166, 255, 255)
ACCENT_ACTIVE: RGBA = (46, 126, 230, 255)

TEXT: RGBA = (232, 236, 242, 255)
MUTED: RGBA = (146, 155, 170, 255)

OK: RGBA = (72, 196, 120, 255)
WARN: RGBA = (235, 185, 55, 255)
BAD: RGBA = (224, 82, 82, 255)

ROW_UNREAD: RGBA = (42, 54, 74, 255)
ROW_ALT: RGBA = (24, 28, 35, 255)

USE_BTN_BG: RGBA = (42, 122, 82, 255)
USE_BTN_HOVER: RGBA = (52, 146, 98, 255)
USE_BTN_ACTIVE: RGBA = (34, 102, 68, 255)

NOT_USE_BTN_BG: RGBA = (58, 64, 76, 255)
NOT_USE_BTN_HOVER: RGBA = (74, 82, 96, 255)
NOT_USE_BTN_ACTIVE: RGBA = (46, 52, 62, 255)

DANGER_BTN_BG: RGBA = (158, 52, 52, 255)
DANGER_BTN_HOVER: RGBA = (188, 64, 64, 255)
DANGER_BTN_ACTIVE: RGBA = (132, 42, 42, 255)

PALETTE: dict[str, RGBA] = {
    "BG": BG,
    "BG_CHILD": BG_CHILD,
    "BG_POPUP": BG_POPUP,
    "BG_INPUT": BG_INPUT,
    "BG_HEADER": BG_HEADER,
    "BORDER": BORDER,
    "ACCENT": ACCENT,
    "ACCENT_HOVER": ACCENT_HOVER,
    "ACCENT_ACTIVE": ACCENT_ACTIVE,
    "TEXT": TEXT,
    "MUTED": MUTED,
    "OK": OK,
    "WARN": WARN,
    "BAD": BAD,
    "ROW_UNREAD": ROW_UNREAD,
    "ROW_ALT": ROW_ALT,
    "USE_BTN_BG": USE_BTN_BG,
    "USE_BTN_HOVER": USE_BTN_HOVER,
    "USE_BTN_ACTIVE": USE_BTN_ACTIVE,
    "NOT_USE_BTN_BG": NOT_USE_BTN_BG,
    "NOT_USE_BTN_HOVER": NOT_USE_BTN_HOVER,
    "NOT_USE_BTN_ACTIVE": NOT_USE_BTN_ACTIVE,
    "DANGER_BTN_BG": DANGER_BTN_BG,
    "DANGER_BTN_HOVER": DANGER_BTN_HOVER,
    "DANGER_BTN_ACTIVE": DANGER_BTN_ACTIVE,
}

ROLE_COLORS: dict[str, RGBA] = {
    "errors": BAD,
    "warnings": WARN,
    "stats": MUTED,
    "inbox": TEXT,
    "custom": ACCENT,
}

# -- Theme tags ----------------------------------------------------------------

GLOBAL_THEME = "Global_dark_theme"
USE_BUTTON_THEME = "Use_button_theme"
NOT_USE_BUTTON_THEME = "Not_Use_button_theme"
ACCENT_BUTTON_THEME = "Accent_button_theme"
DANGER_BUTTON_THEME = "Danger_button_theme"
CHILD_WINDOW_THEME = "Child_window_theme"

THEME_TAGS: tuple[str, ...] = (
    GLOBAL_THEME,
    USE_BUTTON_THEME,
    NOT_USE_BUTTON_THEME,
    ACCENT_BUTTON_THEME,
    DANGER_BUTTON_THEME,
    CHILD_WINDOW_THEME,
)

FONT_REGISTRY_TAG = "cyrillic_font_registry"
DEFAULT_FONT_TAG = "cyrillic_default_font"

_FONT_CANDIDATES: tuple[str, ...] = (
    # Windows Cyrillic fonts
    "C:/Windows/Fonts/segoeui.ttf",
    "C:/Windows/Fonts/arial.ttf",
    "C:/Windows/Fonts/tahoma.ttf",
    # Linux Cyrillic fonts
    "/usr/share/fonts/truetype/liberation/LiberationSans-Regular.ttf",
    "/usr/share/fonts/truetype/liberation2/LiberationSans-Regular.ttf",
    "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf",
    "/usr/share/fonts/truetype/noto/NotoSans-Regular.ttf",
    "/usr/share/fonts/truetype/ubuntu/Ubuntu-R.ttf",
    "/usr/share/fonts/TTF/LiberationSans-Regular.ttf",
    "/usr/share/fonts/TTF/DejaVuSans.ttf",
)


def role_color(role: str) -> RGBA:
    """Return RGBA badge/highlight color for a mailbox role."""
    return ROLE_COLORS.get(str(role).lower().strip(), TEXT)


def find_cyrillic_font(candidates: Iterable[str] = _FONT_CANDIDATES) -> Optional[Path]:
    """Return the first existing TTF font file that supports Cyrillic."""
    for path_str in candidates:
        p = Path(path_str)
        if p.is_file():
            return p
    return None


def _dpg_major_version() -> int:
    try:
        ver = importlib.metadata.version("dearpygui")
        return int(ver.split(".")[0])
    except Exception:
        return 2


def setup_fonts(size: int = 16, *, candidates: Iterable[str] = _FONT_CANDIDATES) -> Optional[str]:
    """Register and bind a Cyrillic font if one is available on the system."""
    font_path = find_cyrillic_font(candidates)
    if font_path is None:
        return None
    if dpg.does_item_exist(FONT_REGISTRY_TAG):
        dpg.delete_item(FONT_REGISTRY_TAG)
    with dpg.font_registry(tag=FONT_REGISTRY_TAG):
        if _dpg_major_version() < 2:
            with dpg.font(str(font_path), size, tag=DEFAULT_FONT_TAG):
                dpg.add_font_range_hint(dpg.mvFontRangeHint_Default)
                dpg.add_font_range_hint(dpg.mvFontRangeHint_Cyrillic)
        else:
            dpg.add_font(str(font_path), size, tag=DEFAULT_FONT_TAG)
    dpg.bind_font(DEFAULT_FONT_TAG)
    return DEFAULT_FONT_TAG


def _reset_theme(tag: str) -> None:
    if dpg.does_item_exist(tag):
        dpg.delete_item(tag)


def _create_button_theme(tag: str, bg: RGBA, hover: RGBA, active: RGBA, text: RGBA = TEXT) -> None:
    _reset_theme(tag)
    with dpg.theme(tag=tag):
        with dpg.theme_component(dpg.mvButton):
            dpg.add_theme_color(dpg.mvThemeCol_Button, bg)
            dpg.add_theme_color(dpg.mvThemeCol_ButtonHovered, hover)
            dpg.add_theme_color(dpg.mvThemeCol_ButtonActive, active)
            dpg.add_theme_color(dpg.mvThemeCol_Text, text)
            dpg.add_theme_style(dpg.mvStyleVar_FrameRounding, 5)
            dpg.add_theme_style(dpg.mvStyleVar_FramePadding, 8, 4)


def setup_theme() -> tuple[str, ...]:
    """Create global dark theme and named button/child themes in current dpg context."""
    _reset_theme(GLOBAL_THEME)
    with dpg.theme(tag=GLOBAL_THEME):
        with dpg.theme_component(dpg.mvAll):
            dpg.add_theme_color(dpg.mvThemeCol_WindowBg, BG)
            dpg.add_theme_color(dpg.mvThemeCol_ChildBg, BG_CHILD)
            dpg.add_theme_color(dpg.mvThemeCol_PopupBg, BG_POPUP)
            dpg.add_theme_color(dpg.mvThemeCol_MenuBarBg, BG_CHILD)
            dpg.add_theme_color(dpg.mvThemeCol_TitleBg, BG_CHILD)
            dpg.add_theme_color(dpg.mvThemeCol_TitleBgActive, BG_HEADER)
            dpg.add_theme_color(dpg.mvThemeCol_TitleBgCollapsed, BG)
            dpg.add_theme_color(dpg.mvThemeCol_FrameBg, BG_INPUT)
            dpg.add_theme_color(dpg.mvThemeCol_FrameBgHovered, BG_HEADER)
            dpg.add_theme_color(dpg.mvThemeCol_FrameBgActive, BG_HEADER)
            dpg.add_theme_color(dpg.mvThemeCol_Border, BORDER)
            dpg.add_theme_color(dpg.mvThemeCol_Text, TEXT)
            dpg.add_theme_color(dpg.mvThemeCol_TextDisabled, MUTED)
            dpg.add_theme_color(dpg.mvThemeCol_Button, NOT_USE_BTN_BG)
            dpg.add_theme_color(dpg.mvThemeCol_ButtonHovered, NOT_USE_BTN_HOVER)
            dpg.add_theme_color(dpg.mvThemeCol_ButtonActive, NOT_USE_BTN_ACTIVE)
            dpg.add_theme_color(dpg.mvThemeCol_Header, BG_HEADER)
            dpg.add_theme_color(dpg.mvThemeCol_HeaderHovered, ACCENT_ACTIVE)
            dpg.add_theme_color(dpg.mvThemeCol_HeaderActive, ACCENT)
            dpg.add_theme_color(dpg.mvThemeCol_Tab, BG_CHILD)
            dpg.add_theme_color(dpg.mvThemeCol_TabHovered, ACCENT_HOVER)
            dpg.add_theme_color(dpg.mvThemeCol_TabActive, ACCENT_ACTIVE)
            dpg.add_theme_color(dpg.mvThemeCol_CheckMark, ACCENT)
            dpg.add_theme_color(dpg.mvThemeCol_Separator, BORDER)
            dpg.add_theme_color(dpg.mvThemeCol_ScrollbarBg, BG)
            dpg.add_theme_color(dpg.mvThemeCol_ScrollbarGrab, BORDER)
            dpg.add_theme_color(dpg.mvThemeCol_ScrollbarGrabHovered, MUTED)
            dpg.add_theme_color(dpg.mvThemeCol_TableHeaderBg, BG_HEADER)
            dpg.add_theme_color(dpg.mvThemeCol_TableBorderStrong, BORDER)
            dpg.add_theme_color(dpg.mvThemeCol_TableBorderLight, (42, 48, 60, 255))
            dpg.add_theme_color(dpg.mvThemeCol_TableRowBg, BG_CHILD)
            dpg.add_theme_color(dpg.mvThemeCol_TableRowBgAlt, ROW_ALT)

            dpg.add_theme_style(dpg.mvStyleVar_WindowRounding, 6)
            dpg.add_theme_style(dpg.mvStyleVar_ChildRounding, 6)
            dpg.add_theme_style(dpg.mvStyleVar_FrameRounding, 5)
            dpg.add_theme_style(dpg.mvStyleVar_PopupRounding, 6)
            dpg.add_theme_style(dpg.mvStyleVar_TabRounding, 5)
            dpg.add_theme_style(dpg.mvStyleVar_WindowPadding, 10, 8)
            dpg.add_theme_style(dpg.mvStyleVar_FramePadding, 8, 4)
            dpg.add_theme_style(dpg.mvStyleVar_ItemSpacing, 8, 6)
            dpg.add_theme_style(dpg.mvStyleVar_WindowBorderSize, 1)
            dpg.add_theme_style(dpg.mvStyleVar_ChildBorderSize, 1)

    _create_button_theme(USE_BUTTON_THEME, USE_BTN_BG, USE_BTN_HOVER, USE_BTN_ACTIVE)
    _create_button_theme(NOT_USE_BUTTON_THEME, NOT_USE_BTN_BG, NOT_USE_BTN_HOVER, NOT_USE_BTN_ACTIVE, MUTED)
    _create_button_theme(ACCENT_BUTTON_THEME, ACCENT, ACCENT_HOVER, ACCENT_ACTIVE)
    _create_button_theme(DANGER_BUTTON_THEME, DANGER_BTN_BG, DANGER_BTN_HOVER, DANGER_BTN_ACTIVE)

    _reset_theme(CHILD_WINDOW_THEME)
    with dpg.theme(tag=CHILD_WINDOW_THEME):
        with dpg.theme_component(dpg.mvChildWindow):
            dpg.add_theme_color(dpg.mvThemeCol_ChildBg, BG_CHILD)
            dpg.add_theme_color(dpg.mvThemeCol_Border, BORDER)
            dpg.add_theme_style(dpg.mvStyleVar_ChildRounding, 6)
            dpg.add_theme_style(dpg.mvStyleVar_ChildBorderSize, 1)

    dpg.bind_theme(GLOBAL_THEME)
    return THEME_TAGS


def bind(item: int | str, theme_tag: int | str) -> None:
    """Bind a theme tag to a DearPyGui item."""
    if dpg.does_item_exist(item) and dpg.does_item_exist(theme_tag):
        dpg.bind_item_theme(item, theme_tag)


def section(title: str, *, parent: int | str | None = None) -> int | str:
    """Add an accent-colored section header and separator."""
    kwargs: dict[str, Any] = {"color": ACCENT}
    if parent is not None:
        kwargs["parent"] = parent
    label_id = dpg.add_text(title, **kwargs)
    sep_kwargs: dict[str, Any] = {}
    if parent is not None:
        sep_kwargs["parent"] = parent
    dpg.add_separator(**sep_kwargs)
    return label_id


def hint(
    text: str,
    *,
    parent: int | str | None = None,
    wrap: int = 0,
    tag: Optional[int | str] = None,
) -> int | str:
    """Add muted secondary helper text."""
    kwargs: dict[str, Any] = {"color": MUTED, "wrap": wrap}
    if tag is not None:
        kwargs["tag"] = tag
    if parent is not None:
        kwargs["parent"] = parent
    return dpg.add_text(text, **kwargs)


def field(
    label: str,
    widget_factory: Callable[[int | str], int | str],
    *,
    label_width: int = 230,
    parent: int | str | None = None,
) -> int | str:
    """Render an aligned 'Label: [widget]' row and return the created widget id."""
    group_kwargs: dict[str, Any] = {"horizontal": True}
    if parent is not None:
        group_kwargs["parent"] = parent
    with dpg.group(**group_kwargs) as row:
        text_id = dpg.add_text(label)
        # Keep label compact; DearPyGui aligns sibling items nicely with indent/width.
        _ = text_id
        with dpg.group(indent=label_width):
            widget_id = widget_factory(row)
    return widget_id
