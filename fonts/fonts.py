"""Cyrillic font setup for DearPyGui (adapted from Font.py)."""

from __future__ import annotations

import importlib.metadata
import os
import re
import shutil
import sys
import tempfile
import zlib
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


def _ascii_safe_font_path(font_path: Path) -> str:
    """Return an ASCII-only path safe for C++ ImGui fopen() on Windows."""
    try:
        rel = os.path.relpath(font_path, Path.cwd())
        if rel and not rel.startswith("..") and rel.isascii() and Path(rel).is_file():
            return rel.replace("\\", "/")
    except ValueError:
        pass
    raw = str(font_path)
    if raw.isascii():
        return raw
    if sys.platform == "win32":
        try:
            import ctypes

            buf = ctypes.create_unicode_buffer(1024)
            res = ctypes.windll.kernel32.GetShortPathNameW(raw, buf, len(buf))
            if res and buf.value and buf.value.isascii():
                return buf.value
        except Exception:
            pass
    tmp = tempfile.gettempdir()
    cache_dir = (
        Path(tmp) / "p_mail_client_fonts"
        if tmp.isascii()
        else Path("/tmp/p_mail_client_fonts")
    )
    cache_dir.mkdir(parents=True, exist_ok=True)
    name = font_path.name
    if not name.isascii():
        digest = zlib.crc32(raw.encode("utf-8")) & 0xFFFFFFFF
        suffix = font_path.suffix if font_path.suffix.isascii() else ".ttf"
        name = f"font_{digest:08x}{suffix}"
    dest = cache_dir / name
    try:
        if not dest.is_file() or dest.stat().st_size != font_path.stat().st_size:
            shutil.copy2(font_path, dest)
        return str(dest)
    except OSError:
        return raw


def _apply_cyrillic_remap(dpg_module) -> None:
    """Map Windows-1251 0xC0..0xFF and Cyrillic ranges for DearPyGui < 2.1."""
    big_let_start = 0x00C0
    big_let_end = 0x00DF
    remap_big_let = 0x0410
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
    dpg_module.add_char_remap(0x00A8, 0x0401)
    dpg_module.add_char_remap(0x00B8, 0x0451)


def _dpg_version_tuple(dpg_module) -> tuple[int, int]:
    for getter in (
        lambda: importlib.metadata.version("dearpygui"),
        lambda: str(dpg_module.get_dearpygui_version()),
    ):
        try:
            m = re.match(r"^\s*(\d+)(?:\.(\d+))?", str(getter() or ""))
            if m:
                return (int(m.group(1)), int(m.group(2) or 0))
        except Exception:
            pass
    return (1, 0)


def _dpg_major(dpg_module) -> int:
    return _dpg_version_tuple(dpg_module)[0]


def _cleanup_tags(dpg_module) -> None:
    for tag in ("fonts_font_registry", *_FONT_TAGS):
        if dpg_module.does_item_exist(tag):
            dpg_module.delete_item(tag)


def setup_fonts(dpg_module, FontName: str = DEFAULT_FONT_NAME, size: int = 16):
    """Register and bind Cyrillic fonts in DearPyGui (1.x, 2.0.x and 2.1+ compatible)."""
    font_path = _ascii_safe_font_path(resolve_font_path(FontName))
    needs_ranges = _dpg_version_tuple(dpg_module) < (2, 1)
    _cleanup_tags(dpg_module)

    with dpg_module.font_registry(tag="fonts_font_registry"):
        with dpg_module.font(font_path, size) as default_font:
            if needs_ranges:
                _apply_cyrillic_remap(dpg_module)
        dpg_module.bind_font(default_font)
        with dpg_module.font(font_path, 18):
            if needs_ranges:
                _apply_cyrillic_remap(dpg_module)
        with dpg_module.font(font_path, 20, tag="medium_font1"):
            if needs_ranges:
                _apply_cyrillic_remap(dpg_module)
        with dpg_module.font(font_path, 30, tag="medium_font"):
            if needs_ranges:
                _apply_cyrillic_remap(dpg_module)
        with dpg_module.font(font_path, 50, tag="large_font"):
            if needs_ranges:
                _apply_cyrillic_remap(dpg_module)
    return default_font


def setup_fonts_1(dpg_module, FontName: str = DEFAULT_FONT_NAME, size: int = 16):
    """Simplified loader for DearPyGui >= 2.1 with automatic Unicode ranges."""
    font_path = _ascii_safe_font_path(resolve_font_path(FontName))
    _cleanup_tags(dpg_module)

    with dpg_module.font_registry(tag="fonts_font_registry"):
        default_font = dpg_module.add_font(font_path, size)
        dpg_module.bind_font(default_font)
        dpg_module.add_font(font_path, 18)
        dpg_module.add_font(font_path, 20, tag="medium_font1")
        dpg_module.add_font(font_path, 30, tag="medium_font")
        dpg_module.add_font(font_path, 50, tag="large_font")
    return default_font
