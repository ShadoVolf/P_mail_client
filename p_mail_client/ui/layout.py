"""Adaptive viewport layout helpers (ported from _layout.py).

Also hosts the desk layout of the free feed slot windows: the slot
grid shape follows the slot count (1..12) and the rectangles always
fill the available screen area, so the size adapts automatically.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Callable

import dearpygui.dearpygui as dpg

DEFAULT_SCREEN_WIDTH = 1280
DEFAULT_SCREEN_HEIGHT = 800
SUPPORTED_FEED_COUNTS = (1, 2, 4)
#: Allowed slot counts of the appearance settings (1..12).
MAX_SLOT_COUNT = 12


def allowed_slot_counts() -> tuple[int, ...]:
    """All slot counts supported by the desk layout (1..12)."""
    return tuple(range(1, MAX_SLOT_COUNT + 1))


def slot_grid_shape(count: int) -> tuple[int, int]:
    """Grid shape (columns, rows) for ``count`` slots.

    Near-square grid: 1 -> (1,1), 2 -> (2,1), 3 -> (2,2) with the last
    cell spanning, 4 -> (2,2), 6 -> (3,2), 9 -> (3,3), 12 -> (4,3).
    """
    count = max(1, min(int(count), MAX_SLOT_COUNT))
    cols = int(round(count ** 0.5))
    if cols * cols < count:
        cols += 1
    # balance wide grids: 4 -> (2,2) rather than (4,1)
    while cols > 1 and int(-(-count // cols)) < cols - 1:
        cols -= 1
    rows = int(-(-count // cols))
    return (cols, rows)


def compute_slot_rects(count: int, area: "Rect", *, gap: int = 8) -> list["Rect"]:
    """Auto-fit rectangles for ``count`` free slot windows inside ``area``.

    The grid shape follows the slot count and the rectangles always
    fill the whole area: the size adapts to the placement on the
    current screen automatically. A not-full last row keeps the same
    cell size and simply stays shorter.
    """
    if area.width <= 0 or area.height <= 0:
        raise ValueError("area must have positive width and height")
    count = max(1, min(int(count), MAX_SLOT_COUNT))
    cols, rows = slot_grid_shape(count)
    col_w = max(1, (area.width - (cols - 1) * gap) // cols)
    row_h = max(1, (area.height - (rows - 1) * gap) // rows)
    rects: list["Rect"] = []
    for index in range(count):
        col = index % cols
        row = index // cols
        rects.append(
            Rect(
                x=area.x + col * (col_w + gap),
                y=area.y + row * (row_h + gap),
                width=col_w,
                height=row_h,
            )
        )
    return rects


@dataclass(frozen=True)
class Rect:
    """Integer screen rectangle (top-left origin)."""

    x: int
    y: int
    width: int
    height: int

    @property
    def right(self) -> int:
        return self.x + self.width

    @property
    def bottom(self) -> int:
        return self.y + self.height

    def as_pos(self) -> tuple[int, int]:
        return (self.x, self.y)

    def intersects(self, other: "Rect") -> bool:
        """True if two rectangles overlap with positive area."""
        return (
            self.x < other.right
            and self.right > other.x
            and self.y < other.bottom
            and self.bottom > other.y
        )

    def inside(self, outer: "Rect") -> bool:
        """True if this rectangle lies completely inside ``outer``."""
        return (
            self.width > 0
            and self.height > 0
            and self.x >= outer.x
            and self.y >= outer.y
            and self.right <= outer.right
            and self.bottom <= outer.bottom
        )


@dataclass(frozen=True)
class MainLayout:
    """Layout rectangles for the main application window."""

    screen_width: int
    screen_height: int
    left: Rect
    feeds_area: Rect
    status_bar: Rect


def screen_size(
    default: tuple[int, int] = (DEFAULT_SCREEN_WIDTH, DEFAULT_SCREEN_HEIGHT),
) -> tuple[int, int]:
    """Return active DearPyGui viewport client size, or ``default`` when unavailable."""
    try:
        w = int(dpg.get_viewport_client_width())
        h = int(dpg.get_viewport_client_height())
        if w > 0 and h > 0:
            return (w, h)
    except Exception:
        pass
    return default


def compute_main_layout(
    width: int,
    height: int,
    *,
    menu_height: int = 28,
    status_height: int = 52,
    padding: int = 10,
    gap: int = 10,
    left_ratio: float = 0.25,
) -> MainLayout:
    """Compute non-overlapping main UI rectangles inside (0, 0, width, height)."""
    w = max(480, int(width))
    h = max(320, int(height))

    usable_w = max(200, w - 2 * padding)
    status_y = max(menu_height + padding + 80, h - padding - status_height)
    actual_status_h = max(24, h - padding - status_y)
    status_bar = Rect(x=padding, y=status_y, width=usable_w, height=actual_status_h)

    content_top = menu_height + padding
    content_height = max(80, status_bar.y - gap - content_top)

    left_w = max(180, min(int(round(w * left_ratio)), usable_w - gap - 180))
    left = Rect(x=padding, y=content_top, width=left_w, height=content_height)

    feeds_x = left.right + gap
    feeds_w = max(120, (w - padding) - feeds_x)
    feeds_area = Rect(x=feeds_x, y=content_top, width=feeds_w, height=content_height)

    return MainLayout(
        screen_width=w,
        screen_height=h,
        left=left,
        feeds_area=feeds_area,
        status_bar=status_bar,
    )


def feed_layout(area: Rect, count: int = 4, *, gap: int = 8) -> list[Rect]:
    """Split ``area`` into 1, 2 or 4 non-overlapping feed rectangles."""
    if count not in SUPPORTED_FEED_COUNTS:
        raise ValueError(f"count must be one of {SUPPORTED_FEED_COUNTS}, got {count!r}")
    if area.width <= 0 or area.height <= 0:
        raise ValueError("area must have positive width and height")

    if count == 1:
        return [Rect(x=area.x, y=area.y, width=area.width, height=area.height)]

    if count == 2:
        top_h = max(1, (area.height - gap) // 2)
        bot_y = area.y + top_h + gap
        bot_h = max(1, area.bottom - bot_y)
        return [
            Rect(x=area.x, y=area.y, width=area.width, height=top_h),
            Rect(x=area.x, y=bot_y, width=area.width, height=bot_h),
        ]

    # count == 4 -> 2x2 grid
    col_w = max(1, (area.width - gap) // 2)
    right_x = area.x + col_w + gap
    right_w = max(1, area.right - right_x)

    row_h = max(1, (area.height - gap) // 2)
    bot_y = area.y + row_h + gap
    bot_h = max(1, area.bottom - bot_y)

    return [
        Rect(x=area.x, y=area.y, width=col_w, height=row_h),
        Rect(x=right_x, y=area.y, width=right_w, height=row_h),
        Rect(x=area.x, y=bot_y, width=col_w, height=bot_h),
        Rect(x=right_x, y=bot_y, width=right_w, height=bot_h),
    ]


def clamp_rect(
    rect: Rect,
    screen_w: int | None = None,
    screen_h: int | None = None,
    *,
    margin: int = 8,
    top_margin: int = 32,
) -> Rect:
    """Clamp ``rect`` so it stays completely inside the viewport."""
    if screen_w is None or screen_h is None:
        cur_w, cur_h = screen_size()
        screen_w = cur_w if screen_w is None else screen_w
        screen_h = cur_h if screen_h is None else screen_h
    max_w = max(200, int(screen_w) - 2 * margin)
    max_h = max(160, int(screen_h) - top_margin - margin)
    w = min(max(120, rect.width), max_w)
    h = min(max(100, rect.height), max_h)
    x = max(margin, min(rect.x, int(screen_w) - margin - w))
    y = max(top_margin, min(rect.y, int(screen_h) - margin - h))
    return Rect(x=x, y=y, width=w, height=h)


def dialog_rect(
    screen_w: int | None = None,
    screen_h: int | None = None,
    *,
    width_ratio: float = 0.68,
    height_ratio: float = 0.78,
    min_w: int = 560,
    min_h: int = 420,
    max_w: int = 1100,
    max_h: int = 860,
) -> Rect:
    """Compute centered modal/dialog rectangle scaled to the viewport."""
    if screen_w is None or screen_h is None:
        cur_w, cur_h = screen_size()
        screen_w = cur_w if screen_w is None else screen_w
        screen_h = cur_h if screen_h is None else screen_h

    w = max(min_w, min(max_w, int(round(screen_w * width_ratio))))
    h = max(min_h, min(max_h, int(round(screen_h * height_ratio))))
    w = min(w, max(200, screen_w - 24))
    h = min(h, max(180, screen_h - 44))
    x = max(12, (screen_w - w) // 2)
    y = max(32, (screen_h - h) // 2)
    return Rect(x=x, y=y, width=w, height=h)


def apply_rect(item: int | str, rect: Rect) -> None:
    """Position and size a DearPyGui window item according to ``rect``."""
    if dpg.does_item_exist(item):
        dpg.configure_item(item, pos=rect.as_pos(), width=rect.width, height=rect.height)


def center_on_screen(
    item: int | str,
    width: int,
    height: int,
    *,
    screen_w: int | None = None,
    screen_h: int | None = None,
) -> Rect:
    """Center a DearPyGui window on the viewport and return its rectangle."""
    if screen_w is None or screen_h is None:
        cur_w, cur_h = screen_size()
        screen_w = cur_w if screen_w is None else screen_w
        screen_h = cur_h if screen_h is None else screen_h

    w = min(max(100, int(width)), max(100, screen_w - 16))
    h = min(max(100, int(height)), max(100, screen_h - 16))
    rect = Rect(
        x=max(0, (screen_w - w) // 2),
        y=max(0, (screen_h - h) // 2),
        width=w,
        height=h,
    )
    apply_rect(item, rect)
    return rect


def bind_resize_handler(callback: Callable[[int, int], None]) -> None:
    """Register a viewport resize callback receiving ``(width, height)``."""

    def _on_resize(_sender: int | str, app_data: object) -> None:
        if isinstance(app_data, (list, tuple)) and len(app_data) >= 2:
            w, h = int(app_data[0]), int(app_data[1])
        else:
            w, h = screen_size()
        callback(w, h)

    dpg.set_viewport_resize_callback(_on_resize)
