"""Modern dark theme, Cyrillic font hierarchy and UI helpers."""

from __future__ import annotations

import importlib.metadata
import os
import re
import shutil
import sys
import tempfile
import zlib
from pathlib import Path
from typing import Any, Callable, Iterable, Optional

import dearpygui.dearpygui as dpg

RGBA = tuple[int, int, int, int]

# -- Modern Obsidian / Slate Dark Palette --------------------------------------

BG: RGBA = (11, 14, 20, 255)
BG_CHILD: RGBA = (17, 22, 31, 255)
BG_CARD: RGBA = (23, 29, 41, 255)
BG_POPUP: RGBA = (20, 26, 37, 255)
BG_INPUT: RGBA = (14, 19, 28, 255)
BG_HEADER: RGBA = (30, 39, 54, 255)
BORDER: RGBA = (44, 55, 75, 255)

ACCENT: RGBA = (56, 139, 253, 255)
ACCENT_HOVER: RGBA = (88, 166, 255, 255)
ACCENT_ACTIVE: RGBA = (31, 111, 235, 255)

TEXT: RGBA = (240, 244, 250, 255)
MUTED: RGBA = (139, 152, 175, 255)
OK: RGBA = (46, 204, 143, 255)
WARN: RGBA = (245, 185, 56, 255)
BAD: RGBA = (244, 96, 108, 255)

ROW_UNREAD: RGBA = (28, 46, 74, 255)
ROW_ALT: RGBA = (15, 19, 27, 255)

USE_BTN_BG: RGBA = (20, 124, 86, 255)
USE_BTN_HOVER: RGBA = (26, 150, 104, 255)
USE_BTN_ACTIVE: RGBA = (16, 102, 70, 255)

NOT_USE_BTN_BG: RGBA = (36, 44, 60, 255)
NOT_USE_BTN_HOVER: RGBA = (49, 60, 82, 255)
NOT_USE_BTN_ACTIVE: RGBA = (28, 35, 48, 255)

DANGER_BTN_BG: RGBA = (168, 44, 54, 255)
DANGER_BTN_HOVER: RGBA = (198, 56, 68, 255)
DANGER_BTN_ACTIVE: RGBA = (138, 34, 42, 255)

PALETTE: dict[str, RGBA] = {
    "BG": BG,
    "BG_CHILD": BG_CHILD,
    "BG_CARD": BG_CARD,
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

ROLE_LABELS_RU: dict[str, str] = {
    "errors": "ошибки",
    "warnings": "предупреждения",
    "stats": "статистика",
    "inbox": "входящие",
    "custom": "свой",
}

# -- Theme tags ----------------------------------------------------------------

GLOBAL_THEME = "Global_dark_theme"
USE_BUTTON_THEME = "Use_button_theme"
NOT_USE_BUTTON_THEME = "Not_Use_button_theme"
ACCENT_BUTTON_THEME = "Accent_button_theme"
DANGER_BUTTON_THEME = "Danger_button_theme"
CHILD_WINDOW_THEME = "Child_window_theme"
CARD_THEME = "Card_container_theme"
STATUS_BAR_THEME = "Status_bar_theme"
SLOT_WINDOW_THEME = "Slot_window_theme"
SUBTLE_BUTTON_THEME = "Subtle_button_theme"

THEME_TAGS: tuple[str, ...] = (
    GLOBAL_THEME,
    USE_BUTTON_THEME,
    NOT_USE_BUTTON_THEME,
    ACCENT_BUTTON_THEME,
    DANGER_BUTTON_THEME,
    CHILD_WINDOW_THEME,
    CARD_THEME,
    STATUS_BAR_THEME,
    SLOT_WINDOW_THEME,
    SUBTLE_BUTTON_THEME,
)

FONT_REGISTRY_TAG = "cyrillic_font_registry"
DEFAULT_FONT_TAG = "cyrillic_default_font"
HEADER_FONT_TAG = "cyrillic_header_font"
SMALL_FONT_TAG = "cyrillic_small_font"

_BUNDLED_FONT_FILES: tuple[str, ...] = (
    "Roboto-Regular.ttf",
    "Roboto/Roboto-Regular.ttf",
    "ArialRegular.ttf",
    "MonoCondensed.otf",
)

_BUNDLED_BOLD_FONT_FILES: tuple[str, ...] = (
    "Roboto/Roboto-Bold.ttf",
    "Roboto-Regular.ttf",
    "ArialRegular.ttf",
    "MonoCondensed.otf",
)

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


def role_label(role: str) -> str:
    """Return localized display label for a mailbox role."""
    key = str(role).lower().strip()
    return ROLE_LABELS_RU.get(key, key or "ящик")


def _bundled_font_candidates(
    files: tuple[str, ...] = _BUNDLED_FONT_FILES,
) -> list[str]:
    """Return bundled font paths in fonts/ (repo root, cwd and PyInstaller _MEIPASS)."""
    dirs: list[Path] = []
    meipass = getattr(sys, "_MEIPASS", None)
    if meipass:
        dirs.append(Path(meipass) / "fonts")
    dirs.append(Path(__file__).resolve().parents[2] / "fonts")
    dirs.append(Path.cwd() / "fonts")
    result: list[str] = []
    for base in dirs:
        for name in files:
            result.append(str(base / name))
    return result


def find_cyrillic_font(candidates: Optional[Iterable[str]] = None) -> Optional[Path]:
    """Return the first existing font file that supports Cyrillic."""
    search_list = (
        list(candidates)
        if candidates is not None
        else [*_bundled_font_candidates(), *_FONT_CANDIDATES]
    )
    for path_str in search_list:
        p = Path(path_str)
        if p.is_file():
            return p
    return None


def _parse_version_tuple(raw: str) -> Optional[tuple[int, int]]:
    match = re.match(r"^\s*(\d+)(?:\.(\d+))?", str(raw or ""))
    if not match:
        return None
    major = int(match.group(1))
    minor = int(match.group(2) or 0)
    return (major, minor)


def _dpg_version_tuple() -> tuple[int, int]:
    try:
        parsed = _parse_version_tuple(importlib.metadata.version("dearpygui"))
        if parsed is not None:
            return parsed
    except Exception:
        pass
    try:
        parsed = _parse_version_tuple(str(dpg.get_dearpygui_version()))
        if parsed is not None:
            return parsed
    except Exception:
        pass
    return (1, 0)


def _dpg_major_version() -> int:
    return _dpg_version_tuple()[0]


def _dpg_needs_explicit_ranges() -> bool:
    """True for DearPyGui 1.x and 2.0.x (automatic font ranges arrived in 2.1.0)."""
    return _dpg_version_tuple() < (2, 1)


def _windows_short_path(path: Path) -> Optional[str]:
    if sys.platform != "win32":
        return None
    try:
        import ctypes

        buf = ctypes.create_unicode_buffer(1024)
        res = ctypes.windll.kernel32.GetShortPathNameW(str(path), buf, len(buf))
        if res and buf.value and buf.value.isascii():
            return buf.value
    except Exception:
        pass
    return None


def _ascii_font_cache_dir() -> Path:
    candidates: list[Path] = []
    tmp = tempfile.gettempdir()
    if tmp.isascii():
        candidates.append(Path(tmp) / "p_mail_client_fonts")
    if sys.platform == "win32":
        sys_drive = os.environ.get("SystemDrive", "C:")
        candidates.append(Path(f"{sys_drive}\\Temp") / "p_mail_client_fonts")
        candidates.append(Path(f"{sys_drive}\\p_mail_client_fonts"))
    else:
        candidates.append(Path("/tmp/p_mail_client_fonts"))
    for candidate in candidates:
        if str(candidate).isascii():
            return candidate
    return Path("/tmp/p_mail_client_fonts")


def _ascii_safe_font_path(font_path: Path) -> str:
    """Return an ASCII-only path for C++ ImGui fopen() on Windows."""
    try:
        rel = os.path.relpath(font_path, Path.cwd())
        if (
            rel
            and not rel.startswith("..")
            and rel.isascii()
            and Path(rel).is_file()
        ):
            return rel.replace("\\", "/")
    except ValueError:
        pass

    raw = str(font_path)
    if raw.isascii():
        return raw

    short = _windows_short_path(font_path)
    if short is not None:
        return short

    cache_dir = _ascii_font_cache_dir()
    cache_dir.mkdir(parents=True, exist_ok=True)
    name = font_path.name
    if not name.isascii():
        digest = zlib.crc32(raw.encode("utf-8")) & 0xFFFFFFFF
        suffix = font_path.suffix if font_path.suffix.isascii() else ".ttf"
        name = f"font_{digest:08x}{suffix}"
    dest = cache_dir / name
    try:
        src_stat = font_path.stat()
        needs_copy = (
            not dest.is_file()
            or dest.stat().st_size != src_stat.st_size
        )
        if needs_copy:
            shutil.copy2(font_path, dest)
        return str(dest)
    except OSError:
        return raw


def _apply_cyrillic_remap_dpg1() -> None:
    """Register Cyrillic ranges and cp1251 remap for DearPyGui < 2.1 (as in fonts/Font.py)."""
    big_let_start = 0x00C0
    big_let_end = 0x00DF
    remap_big_let = 0x0410
    alph_len = big_let_end - big_let_start + 1

    dpg.add_font_range_hint(dpg.mvFontRangeHint_Default)
    dpg.add_font_range_hint(dpg.mvFontRangeHint_Cyrillic)
    dpg.add_font_range(0x0400, 0x04FF)
    # general punctuation (dashes, bullets, quotes) and box drawing:
    # letters of real mail often contain these, keep them renderable
    dpg.add_font_range(0x2010, 0x2027)
    dpg.add_font_range(0x2030, 0x203A)
    dpg.add_font_range(0x2500, 0x257F)

    biglet = remap_big_let
    for code in range(big_let_start, big_let_end + 1):
        dpg.add_char_remap(code, biglet)
        dpg.add_char_remap(code + alph_len, biglet + alph_len)
        biglet += 1
    dpg.add_char_remap(0x00A8, 0x0401)
    dpg.add_char_remap(0x00B8, 0x0451)


def _register_font(safe_path: str, size: int, tag: str, needs_ranges: bool) -> Any:
    with dpg.font(safe_path, size, tag=tag) as font_handle:
        if needs_ranges:
            _apply_cyrillic_remap_dpg1()
    return font_handle


def setup_fonts(size: int = 16, *, candidates: Optional[Iterable[str]] = None) -> Optional[str]:
    """Register and bind primary, heading and compact Cyrillic fonts."""
    font_path = find_cyrillic_font(candidates)
    if font_path is None:
        return None
    safe_path = _ascii_safe_font_path(font_path)
    bold_path = (
        find_cyrillic_font([*_bundled_font_candidates(_BUNDLED_BOLD_FONT_FILES)])
        if candidates is None
        else font_path
    )
    safe_bold_path = _ascii_safe_font_path(bold_path) if bold_path is not None else safe_path

    for tag in (FONT_REGISTRY_TAG, DEFAULT_FONT_TAG, HEADER_FONT_TAG, SMALL_FONT_TAG):
        if dpg.does_item_exist(tag):
            dpg.delete_item(tag)

    needs_ranges = _dpg_needs_explicit_ranges()
    with dpg.font_registry(tag=FONT_REGISTRY_TAG):
        font_handle = _register_font(safe_path, size, DEFAULT_FONT_TAG, needs_ranges)
        _register_font(safe_bold_path, size + 3, HEADER_FONT_TAG, needs_ranges)
        _register_font(safe_path, max(12, size - 2), SMALL_FONT_TAG, needs_ranges)
        font_id = (
            dpg.get_alias_id(DEFAULT_FONT_TAG)
            if hasattr(dpg, "get_alias_id")
            else 0
        )
        dpg.bind_font(font_id or font_handle or DEFAULT_FONT_TAG)
    return DEFAULT_FONT_TAG


def bind_font(item: int | str, font_tag: str = HEADER_FONT_TAG) -> None:
    """Bind a registered font (heading/small) to an item when present."""
    if dpg.does_item_exist(item) and dpg.does_item_exist(font_tag):
        dpg.bind_item_font(item, font_tag)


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
            dpg.add_theme_style(dpg.mvStyleVar_FrameRounding, 6)
            dpg.add_theme_style(dpg.mvStyleVar_FramePadding, 10, 5)


def setup_theme() -> tuple[str, ...]:
    """Create global dark theme and named button/card themes in current dpg context."""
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
            dpg.add_theme_color(dpg.mvThemeCol_FrameBgActive, (42, 54, 76, 255))
            dpg.add_theme_color(dpg.mvThemeCol_Border, BORDER)
            dpg.add_theme_color(dpg.mvThemeCol_Text, TEXT)
            dpg.add_theme_color(dpg.mvThemeCol_TextDisabled, MUTED)
            dpg.add_theme_color(dpg.mvThemeCol_Button, NOT_USE_BTN_BG)
            dpg.add_theme_color(dpg.mvThemeCol_ButtonHovered, NOT_USE_BTN_HOVER)
            dpg.add_theme_color(dpg.mvThemeCol_ButtonActive, NOT_USE_BTN_ACTIVE)
            dpg.add_theme_color(dpg.mvThemeCol_Header, BG_HEADER)
            dpg.add_theme_color(dpg.mvThemeCol_HeaderHovered, (45, 72, 118, 255))
            dpg.add_theme_color(dpg.mvThemeCol_HeaderActive, ACCENT_ACTIVE)
            dpg.add_theme_color(dpg.mvThemeCol_Tab, BG_CARD)
            dpg.add_theme_color(dpg.mvThemeCol_TabHovered, ACCENT_HOVER)
            dpg.add_theme_color(dpg.mvThemeCol_TabActive, ACCENT_ACTIVE)
            dpg.add_theme_color(dpg.mvThemeCol_CheckMark, ACCENT)
            dpg.add_theme_color(dpg.mvThemeCol_SliderGrab, ACCENT)
            dpg.add_theme_color(dpg.mvThemeCol_SliderGrabActive, ACCENT_HOVER)
            dpg.add_theme_color(dpg.mvThemeCol_Separator, BORDER)
            dpg.add_theme_color(dpg.mvThemeCol_ScrollbarBg, BG)
            dpg.add_theme_color(dpg.mvThemeCol_ScrollbarGrab, BORDER)
            dpg.add_theme_color(dpg.mvThemeCol_ScrollbarGrabHovered, MUTED)
            dpg.add_theme_color(dpg.mvThemeCol_ScrollbarGrabActive, ACCENT)
            dpg.add_theme_color(dpg.mvThemeCol_TableHeaderBg, BG_HEADER)
            dpg.add_theme_color(dpg.mvThemeCol_TableBorderStrong, BORDER)
            dpg.add_theme_color(dpg.mvThemeCol_TableBorderLight, (34, 42, 56, 255))
            dpg.add_theme_color(dpg.mvThemeCol_TableRowBg, BG_CHILD)
            dpg.add_theme_color(dpg.mvThemeCol_TableRowBgAlt, ROW_ALT)
            if hasattr(dpg, "mvPlotCol_PlotBg"):
                dpg.add_theme_color(dpg.mvPlotCol_PlotBg, BG, category=dpg.mvThemeCat_Plots)
                dpg.add_theme_color(dpg.mvPlotCol_PlotBorder, BORDER, category=dpg.mvThemeCat_Plots)
                dpg.add_theme_color(dpg.mvPlotCol_FrameBg, BG_CHILD, category=dpg.mvThemeCat_Plots)
            dpg.add_theme_style(dpg.mvStyleVar_WindowRounding, 8)
            dpg.add_theme_style(dpg.mvStyleVar_ChildRounding, 8)
            dpg.add_theme_style(dpg.mvStyleVar_FrameRounding, 6)
            dpg.add_theme_style(dpg.mvStyleVar_PopupRounding, 8)
            dpg.add_theme_style(dpg.mvStyleVar_TabRounding, 6)
            dpg.add_theme_style(dpg.mvStyleVar_ScrollbarRounding, 6)
            dpg.add_theme_style(dpg.mvStyleVar_GrabRounding, 6)
            dpg.add_theme_style(dpg.mvStyleVar_WindowPadding, 12, 10)
            dpg.add_theme_style(dpg.mvStyleVar_FramePadding, 9, 5)
            dpg.add_theme_style(dpg.mvStyleVar_ItemSpacing, 8, 6)
            dpg.add_theme_style(dpg.mvStyleVar_CellPadding, 8, 6)
            dpg.add_theme_style(dpg.mvStyleVar_ScrollbarSize, 10)
            dpg.add_theme_style(dpg.mvStyleVar_WindowBorderSize, 1)
            dpg.add_theme_style(dpg.mvStyleVar_ChildBorderSize, 1)

    _create_button_theme(USE_BUTTON_THEME, USE_BTN_BG, USE_BTN_HOVER, USE_BTN_ACTIVE)
    _create_button_theme(NOT_USE_BUTTON_THEME, NOT_USE_BTN_BG, NOT_USE_BTN_HOVER, NOT_USE_BTN_ACTIVE, TEXT)
    _create_button_theme(ACCENT_BUTTON_THEME, ACCENT, ACCENT_HOVER, ACCENT_ACTIVE)
    _create_button_theme(DANGER_BUTTON_THEME, DANGER_BTN_BG, DANGER_BTN_HOVER, DANGER_BTN_ACTIVE)

    _reset_theme(CHILD_WINDOW_THEME)
    with dpg.theme(tag=CHILD_WINDOW_THEME):
        with dpg.theme_component(dpg.mvChildWindow):
            dpg.add_theme_color(dpg.mvThemeCol_ChildBg, BG_CHILD)
            dpg.add_theme_color(dpg.mvThemeCol_Border, BORDER)
            dpg.add_theme_style(dpg.mvStyleVar_ChildRounding, 8)
            dpg.add_theme_style(dpg.mvStyleVar_ChildBorderSize, 1)
            dpg.add_theme_style(dpg.mvStyleVar_WindowPadding, 12, 10)

    _reset_theme(CARD_THEME)
    with dpg.theme(tag=CARD_THEME):
        with dpg.theme_component(dpg.mvChildWindow):
            dpg.add_theme_color(dpg.mvThemeCol_ChildBg, BG_CARD)
            dpg.add_theme_color(dpg.mvThemeCol_Border, BORDER)
            dpg.add_theme_style(dpg.mvStyleVar_ChildRounding, 8)
            dpg.add_theme_style(dpg.mvStyleVar_ChildBorderSize, 1)
            dpg.add_theme_style(dpg.mvStyleVar_WindowPadding, 12, 10)
            dpg.add_theme_style(dpg.mvStyleVar_ItemSpacing, 8, 6)

    _reset_theme(STATUS_BAR_THEME)
    with dpg.theme(tag=STATUS_BAR_THEME):
        with dpg.theme_component(dpg.mvAll):
            dpg.add_theme_color(dpg.mvThemeCol_WindowBg, BG_CHILD)
            dpg.add_theme_color(dpg.mvThemeCol_Border, BORDER)
            dpg.add_theme_style(dpg.mvStyleVar_WindowRounding, 8)
            dpg.add_theme_style(dpg.mvStyleVar_WindowPadding, 12, 7)
            dpg.add_theme_style(dpg.mvStyleVar_ItemSpacing, 8, 4)

    _reset_theme(SLOT_WINDOW_THEME)
    with dpg.theme(tag=SLOT_WINDOW_THEME):
        with dpg.theme_component(dpg.mvAll):
            dpg.add_theme_color(dpg.mvThemeCol_WindowBg, BG_CHILD)
            dpg.add_theme_color(dpg.mvThemeCol_TitleBg, BG_HEADER)
            dpg.add_theme_color(dpg.mvThemeCol_TitleBgActive, (36, 48, 68, 255))
            dpg.add_theme_color(dpg.mvThemeCol_Border, BORDER)
            dpg.add_theme_style(dpg.mvStyleVar_WindowRounding, 8)
            dpg.add_theme_style(dpg.mvStyleVar_WindowBorderSize, 1)
            dpg.add_theme_style(dpg.mvStyleVar_WindowPadding, 10, 8)
            dpg.add_theme_style(dpg.mvStyleVar_ItemSpacing, 8, 6)

    _create_button_theme(
        SUBTLE_BUTTON_THEME,
        (26, 33, 46, 255),
        (36, 46, 64, 255),
        (20, 26, 37, 255),
        MUTED,
    )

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
    bind_font(label_id, HEADER_FONT_TAG)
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
        text_id = dpg.add_text(label, color=MUTED)
        _ = text_id
        with dpg.group(indent=label_width):
            widget_id = widget_factory(row)
    return widget_id
