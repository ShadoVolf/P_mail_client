"""Cyrillic font setup for DearPyGui (adapted from Font.py)."""

from __future__ import annotations

import os
import sys
from pathlib import Path

DEFAULT_FONT_NAME = "MonoCondensed"
_EXTENSIONS = (".otf", ".ttf", "")
_FONT_TAGS = ("medium_font1", "medium_font", "large_font")


def _search_dirs() -> list[Path]:
    dirs: list[Path] = []
    meipass = getattr(sys, "_MEIPASS", None)
    if meipass:
        dirs.append(Path(meipass) / "fonts")
    dirs.append(Path(__file__).resolve().parent)
    dirs.append(Path(os.getcwd()) / "fonts")
    return dirs


def resolve_font_path(font_name: str = DEFAULT_FONT_NAME) -> Path:
    """Find ``font_name`` (.otf / .ttf) in the bundled ``fonts/`` directory."""
    for base_dir in _search_dirs():
        for ext in _EXTENSIONS:
            candidate = base_dir / f"{font_name}{ext}"
            if candidate.is_file():
                return candidate
    raise FileNotFoundError(f"Шрифт не найден: {font_name}")


def _apply_cyrillic_remap(dpg_module) -> None:
    """Map Windows-1251 0xC0..0xFF and Cyrillic ranges for DearPyGui 1.x."""
    big_let_start = 0x00C0  # Capital "А" in cp1251
    big_let_end = 0x00DF    # Capital "Я" in cp1251
    remap_big_let = 0x0410  # Unicode "А"
    alph_len = big_let_end - big_let_start + 1

    dpg_module.add_font_range_hint(dpg_module.mvFontRangeHint_Default)
    dpg_module.add_font_range_hint(dpg_module.mvFontRangeHint_Cyrillic)
    dpg_module.add_font_range(0x0400, 0x04FF)
    dpg_module.add_font_range(0x2500, 0x257F)

    biglet = remap_big_let
    for code in range(big_let_start, big_let_end + 1):
        dpg_module.add_char_remap(code, biglet)
        dpg_module.add_char_remap(code + alph_len, biglet + alph_len)
        biglet += 1
    dpg_module.add_char_remap(0x00A8, 0x0401)  # Ё
    dpg_module.add_char_remap(0x00B8, 0x0451)  # ё


def _dpg_major(dpg_module) -> int:
    try:
        ver = str(dpg_module.get_dearpygui_version())
        return int(ver.split(".")[0])
    except Exception:
        return 1


def _cleanup_tags(dpg_module) -> None:
    for tag in ("fonts_font_registry", *_FONT_TAGS):
        if dpg_module.does_item_exist(tag):
            dpg_module.delete_item(tag)


def setup_fonts(dpg_module, FontName: str = DEFAULT_FONT_NAME, size: int = 16):
    """Register and bind Cyrillic fonts in DearPyGui (1.x and 2.x compatible)."""
    font_path = str(resolve_font_path(FontName))
    major = _dpg_major(dpg_module)
    _cleanup_tags(dpg_module)

    with dpg_module.font_registry(tag="fonts_font_registry"):
        if major < 2:
            with dpg_module.font(font_path, size) as default_font:
                _apply_cyrillic_remap(dpg_module)
            dpg_module.bind_font(default_font)
            with dpg_module.font(font_path, 18):
                _apply_cyrillic_remap(dpg_module)
            with dpg_module.font(font_path, 20, tag="medium_font1"):
                _apply_cyrillic_remap(dpg_module)
            with dpg_module.font(font_path, 30, tag="medium_font"):
                _apply_cyrillic_remap(dpg_module)
            with dpg_module.font(font_path, 50, tag="large_font"):
                _apply_cyrillic_remap(dpg_module)
        else:
            default_font = dpg_module.add_font(font_path, size)
            dpg_module.bind_font(default_font)
            dpg_module.add_font(font_path, 18)
            dpg_module.add_font(font_path, 20, tag="medium_font1")
            dpg_module.add_font(font_path, 30, tag="medium_font")
            dpg_module.add_font(font_path, 50, tag="large_font")
    return default_font


def setup_fonts_1(dpg_module, FontName: str = DEFAULT_FONT_NAME, size: int = 16):
    """Simplified loader for DearPyGui >= 1.11 / 2.x with automatic Unicode ranges."""
    font_path = str(resolve_font_path(FontName))
    _cleanup_tags(dpg_module)
    with dpg_module.font_registry(tag="fonts_font_registry"):
        default_font = dpg_module.add_font(font_path, size)
        dpg_module.bind_font(default_font)
        dpg_module.add_font(font_path, 18)
        dpg_module.add_font(font_path, 20, tag="medium_font1")
        dpg_module.add_font(font_path, 30, tag="medium_font")
        dpg_module.add_font(font_path, 50, tag="large_font")
    return default_font
