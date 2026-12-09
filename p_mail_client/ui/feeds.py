"""Feeds: several mailbox feeds shown on one screen (plan.md, step 7).

The feed model is kept free of DearPyGui so it can be tested without
a GUI (tests/test_feeds_model.py). ``FeedModel`` reads rows from the
local ``MessageStore`` -- the storage abstraction: the ui layer never
calls sqlite or poplib directly -- applies the in-feed filters (text,
period today/week/all) and the column sorting, and counts unread and
newly fetched messages. ``FeedGrid`` distributes the configured
mailboxes over the visible feed slots (any count 1..12): every selected
mailbox gets a slot of its own while the surplus goes into one
combined "other" feed. ``FeedBoard`` keeps one model per slot and
prepares the status-bar notification about new messages per mailbox.

The rendering class at the bottom of the file imports dearpygui
lazily: the model stays importable (and testable) in environments
without the GUI library; ui/app.py of step 6 will bind the view to
the main window and feed it the layout rectangles.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any, Callable, Optional, Protocol, Sequence

from p_mail_client.config import MailboxConfig

# -- constants -----------------------------------------------------------

#: Period presets of the in-feed filter.
PERIOD_ALL = "all"
PERIOD_TODAY = "today"
PERIOD_WEEK = "week"

#: Period label -> days to look back (None = no date filter).
PERIOD_DAYS: dict[str, Optional[int]] = {
    PERIOD_ALL: None,
    PERIOD_TODAY: 0,
    PERIOD_WEEK: 7,
}

#: Feed slot counts allowed on the desk: any number from 1 to 12.
ALLOWED_SLOT_COUNTS = tuple(range(1, 13))

#: Sortable columns of the feed table.
SORT_COLUMNS = ("date", "from", "subject", "size", "mailbox", "read", "category")

#: Server-side categories of the LLM analysis (plan.md, step 12);
#: the feed filter offers exactly these values plus "все".
FEED_CATEGORIES = ("error", "warning", "report", "junk", "unknown")

#: Highlight colors of the mailbox roles (RGBA); rows of new messages
#: are tinted with the color of their mailbox role. "inbox" has no
#: color (plan.md section 4.3: plain mail, no feed tinting).
ROLE_COLORS: dict[str, tuple[int, int, int, int]] = {
    "errors": (222, 64, 64, 255),
    "warnings": (235, 185, 60, 255),
    "stats": (160, 160, 165, 255),
    "custom": (110, 150, 220, 255),
}


def role_color(role: str) -> Optional[tuple[int, int, int, int]]:
    """RGBA tint of a mailbox role, or None when the role has no color."""
    return ROLE_COLORS.get(role)


class FeedStore(Protocol):
    """Structural storage interface used by feed models.

    The ui layer must not import ``p_mail_client.storage`` directly
    (plan.md, step 6: GUI talks to the storage abstraction only).
    The concrete ``MessageStore`` of step 5 satisfies this protocol
    structurally, and so does every test stub providing
    ``get_messages``.
    """

    def get_messages(
        self,
        mailbox: str,
        *,
        text: str = "",
        date_from: Any = None,
        date_to: Any = None,
        category: Optional[str] = None,
        severity: Optional[str] = None,
        is_read: Optional[bool] = None,
        limit: Optional[int] = None,
        offset: int = 0,
    ) -> list[dict]: ...


# -- model ---------------------------------------------------------------


@dataclass(frozen=True)
class FeedRow:
    """One table row of a feed: a cached message of one mailbox.

    ``mailbox``/``uid`` identify the message in the local cache;
    ``date_dt`` is the parsed Date header (None for undated messages);
    ``role`` carries the mailbox role for row tinting; ``is_new`` is
    True after a refresh that fetched this message for the first
    time (incremental feed update).
    """

    mailbox: str
    uid: str
    subject: str
    from_: str
    date_dt: Optional[datetime]
    size: int
    is_read: bool
    category: str
    severity: str
    role: str = "inbox"
    is_new: bool = False


def _row_key(row: FeedRow, column: str) -> tuple:
    """Sort key of one row for the given column; uid breaks ties."""
    if column == "date":
        return (row.date_dt is None, row.date_dt.timestamp() if row.date_dt else 0.0)
    if column == "from":
        return (row.from_.casefold(), row.uid)
    if column == "subject":
        return (row.subject.casefold(), row.uid)
    if column == "size":
        return (row.size, row.uid)
    if column == "mailbox":
        return (row.mailbox, row.uid)
    if column == "read":
        return (row.is_read, row.uid)
    if column == "category":
        return (row.category.casefold(), row.uid)
    raise ValueError(f"unknown feed column: {column!r}; allowed: {', '.join(SORT_COLUMNS)}")


class FeedModel:
    """The messages of one feed: a single mailbox or a combined one.

    Typical use::

        feed = FeedModel([mb_errors], store)   # one mailbox feed
        feed.set_filter(text="принтер", period=PERIOD_WEEK)
        feed.refresh()
        rows = feed.rows                       # newest first by default
        feed.sort_by("subject", descending=False)

    A combined feed holds several mailboxes (``is_summary`` is True)
    and shows the "Mailbox" column so rows of different mailboxes can
    be told apart.
    """

    def __init__(
        self,
        mailboxes: Sequence[MailboxConfig],
        store: FeedStore,
        *,
        now: Optional[Callable[[], datetime]] = None,
    ) -> None:
        self._mailboxes = list(mailboxes)
        self._store = store
        self._now = now or (lambda: datetime.now().astimezone())
        self._rows: list[FeedRow] = []
        self._known_keys: set[tuple[str, str]] = set()
        self._new_keys: set[tuple[str, str]] = set()
        self._ever_refreshed: bool = False
        self._text = ""
        self._period = PERIOD_ALL
        self._category = ""
        self._sort_column = "date"
        self._sort_desc = True

    # -- identity ---------------------------------------------------

    @property
    def mailboxes(self) -> list[MailboxConfig]:
        """Mailboxes shown in this feed (empty for an empty slot)."""
        return list(self._mailboxes)

    @property
    def is_summary(self) -> bool:
        """True for a combined feed of several mailboxes."""
        return len(self._mailboxes) > 1

    @property
    def title(self) -> str:
        """Feed heading: the mailbox title, or a combined heading."""
        if not self._mailboxes:
            return ""
        if not self.is_summary:
            return self._mailboxes[0].title or self._mailboxes[0].login
        return "Сводная: " + ", ".join(
            mb.title or mb.login for mb in self._mailboxes
        )

    @property
    def role(self) -> str:
        """Primary role of the feed (or custom for summary feeds)."""
        if not self._mailboxes or self.is_summary:
            return "custom"
        return getattr(self._mailboxes[0], "role", "inbox")

    # -- filters and sorting ----------------------------------------

    @property
    def text_filter(self) -> str:
        """Case-insensitive substring filter over Subject/From/Body."""
        return self._text

    @property
    def period(self) -> str:
        """Period preset: PERIOD_TODAY / PERIOD_WEEK / PERIOD_ALL."""
        return self._period

    @property
    def sort_column(self) -> str:
        """Column the rows are sorted by."""
        return self._sort_column

    @property
    def category_filter(self) -> str:
        """LLM category filter: "" shows all categories (step 12)."""
        return self._category

    @property
    def sort_desc(self) -> bool:
        """True when the current sort direction is descending."""
        return self._sort_desc

    def set_filter(
        self,
        *,
        text: Optional[str] = None,
        period: Optional[str] = None,
        category: Optional[str] = None,
    ) -> None:
        """Change filters; call refresh() afterwards to apply them."""
        if text is not None:
            self._text = str(text)
        if period is not None:
            if period not in PERIOD_DAYS:
                raise ValueError(
                    f"unknown period: {period!r}; allowed: {', '.join(PERIOD_DAYS)}"
                )
            self._period = period
        if category is not None:
            value = str(category).strip().lower()
            if value and value not in FEED_CATEGORIES:
                raise ValueError(
                    f"unknown category: {value!r}; allowed: {', '.join(FEED_CATEGORIES)}"
                )
            self._category = value

    def sort_by(self, column: str, descending: Optional[bool] = None) -> None:
        """Sort by a column; without ``descending`` keep/choose the default."""
        if column not in SORT_COLUMNS:
            raise ValueError(
                f"unknown feed column: {column!r}; allowed: {', '.join(SORT_COLUMNS)}"
            )
        self._sort_column = column
        if descending is None:
            descending = column in ("date", "size")
        self._sort_desc = bool(descending)
        self._rows = self._sorted(self._rows)

    def toggle_sort(self, column: str) -> None:
        """Click on a column header: same column flips the direction."""
        if column not in SORT_COLUMNS:
            raise ValueError(
                f"unknown feed column: {column!r}; allowed: {', '.join(SORT_COLUMNS)}"
            )
        if column == self._sort_column:
            self._sort_desc = not self._sort_desc
        else:
            self._sort_column = column
            self._sort_desc = column in ("date", "size")
        self._rows = self._sorted(self._rows)

    def _sorted(self, rows: list[FeedRow]) -> list[FeedRow]:
        """Apply the current sort; undated rows always sink on date sort."""
        if self._sort_column == "date":
            dated = [r for r in rows if r.date_dt is not None]
            undated = [r for r in rows if r.date_dt is None]
            dated.sort(key=lambda r: r.date_dt.timestamp(), reverse=self._sort_desc)  # type: ignore[union-attr]
            return dated + undated
        return sorted(
            rows,
            key=lambda r: _row_key(r, self._sort_column),
            reverse=self._sort_desc,
        )

    # -- data --------------------------------------------------------

    def _period_start(self) -> Optional[float]:
        """date_from timestamp of the current period preset, or None."""
        days = PERIOD_DAYS.get(self._period)
        if days is None:
            return None
        now = self._now()
        if days == 0:
            start = now.replace(hour=0, minute=0, second=0, microsecond=0)
            return start.timestamp()
        return (now - timedelta(days=days)).timestamp()

    def refresh(self) -> None:
        """Re-read the rows from the storage and apply the filters.

        Messages that appear in the local cache for the first time
        (``(mailbox, uid)`` pairs not seen by this model before) are
        marked ``is_new`` -- the incremental "new messages on top"
        update of a feed. The very first refresh of a feed marks
        nothing as new: the board starts with a known initial state.
        """
        fetched: list[tuple[MailboxConfig, dict]] = []
        date_from = self._period_start()
        for mb in self._mailboxes:
            for row in self._store.get_messages(
                mb.login,
                text=self._text,
                date_from=date_from,
                category=self._category or None,
            ):
                fetched.append((mb, row))

        keys = {(row["mailbox"], row["uid"]) for _mb, row in fetched}
        if not self._ever_refreshed:
            new_keys: set[tuple[str, str]] = set()
            self._ever_refreshed = True
        else:
            new_keys = keys - self._known_keys
        self._known_keys |= keys
        self._new_keys = new_keys

        rows: list[FeedRow] = []
        for mb, row in fetched:
            rows.append(
                FeedRow(
                    mailbox=row["mailbox"],
                    uid=row["uid"],
                    subject=row["subject"],
                    from_=row["from_"],
                    date_dt=(
                        datetime.fromtimestamp(row["date_ts"], tz=timezone.utc)
                        if row["date_ts"] is not None
                        else None
                    ),
                    size=int(row["size"]),
                    is_read=bool(row["is_read"]),
                    category=row["category"],
                    severity=row["severity"],
                    role=mb.role,
                    is_new=(row["mailbox"], row["uid"]) in new_keys,
                )
            )
        self._rows = self._sorted(rows)

    @property
    def rows(self) -> list[FeedRow]:
        """Current rows in the current sort order."""
        return list(self._rows)

    @property
    def unread_count(self) -> int:
        """Number of unread messages in the feed."""
        return sum(1 for row in self._rows if not row.is_read)

    def unread_by_mailbox(self) -> dict[str, int]:
        """Unread counter per mailbox of the feed."""
        counts: dict[str, int] = {}
        for row in self._rows:
            if not row.is_read:
                counts[row.mailbox] = counts.get(row.mailbox, 0) + 1
        return counts

    def new_by_mailbox(self) -> dict[str, int]:
        """Newly fetched counter per mailbox of the last refresh."""
        counts: dict[str, int] = {}
        for mailbox, _uid in self._new_keys:
            counts[mailbox] = counts.get(mailbox, 0) + 1
        return counts

    def row(self, mailbox: str, uid: str) -> Optional[FeedRow]:
        """The row of one message, or None when it is not in the feed."""
        for row in self._rows:
            if row.mailbox == mailbox.lower().strip() and row.uid == uid:
                return row
        return None


@dataclass(frozen=True)
class FeedAssignment:
    """One slot of the feed grid: the mailboxes it shows.

    An assignment with one mailbox is a normal feed, with several
    mailboxes a combined ("other") feed, with no mailboxes an empty
    slot of the grid.
    """

    mailboxes: tuple[MailboxConfig, ...]

    @property
    def is_summary(self) -> bool:
        """True for a combined feed of the surplus mailboxes."""
        return len(self.mailboxes) > 1

    @property
    def is_empty(self) -> bool:
        """True for an empty grid slot."""
        return not self.mailboxes


class FeedGrid:
    """Distributes the configured mailboxes over the feed slots.

    When explicit ``assignments`` are provided, each slot shows the
    specified mailboxes (single, combined, or empty). Otherwise
    selected mailboxes (``in_feeds``) are placed one per slot; when
    there are more of them than slots, the first slots get one mailbox
    each and the surplus is collected into one combined "other" feed
    on the last slot.
    """

    def __init__(
        self,
        mailboxes: Sequence[MailboxConfig],
        slots: int = 4,
        assignments: Optional[Sequence[Sequence[str]]] = None,
    ) -> None:
        if slots not in ALLOWED_SLOT_COUNTS:
            raise ValueError(
                f"feed slot count must be one of {ALLOWED_SLOT_COUNTS}, got {slots}"
            )
        self._mailboxes = list(mailboxes)
        self._slots = int(slots)
        self._assignments = [
            [str(login).lower().strip() for login in slot if str(login).strip()]
            for slot in (assignments or [])
        ]

    @staticmethod
    def auto_assignments(
        mailboxes: Sequence[MailboxConfig], slots: int
    ) -> list[list[str]]:
        """Return default per-slot login lists matching auto-distribution."""
        grid = FeedGrid(mailboxes, slots)
        return [[mb.login for mb in a.mailboxes] for a in grid.distribute()]

    def distribute(self) -> list[FeedAssignment]:
        """Assignments per slot: explicit mapping or auto-distribution."""
        if self._assignments:
            by_login = {mb.login.lower().strip(): mb for mb in self._mailboxes}
            result: list[FeedAssignment] = []
            for index in range(self._slots):
                raw = self._assignments[index] if index < len(self._assignments) else []
                seen: set[str] = set()
                matched: list[MailboxConfig] = []
                for login in raw:
                    key = str(login).lower().strip()
                    if key in by_login and key not in seen:
                        seen.add(key)
                        matched.append(by_login[key])
                result.append(FeedAssignment(tuple(matched)))
            return result

        selected = [mb for mb in self._mailboxes if mb.in_feeds]
        if not selected:
            return [FeedAssignment(()) for _ in range(self._slots)]
        if len(selected) <= self._slots:
            assignments = [FeedAssignment((mb,)) for mb in selected]
            assignments.extend(
                FeedAssignment(()) for _ in range(self._slots - len(selected))
            )
            return assignments
        singles = selected[: self._slots - 1]
        surplus = selected[self._slots - 1 :]
        assignments = [FeedAssignment((mb,)) for mb in singles]
        assignments.append(FeedAssignment(tuple(surplus)))
        return assignments


def _now_stub() -> datetime:  # pragma: no cover - default clock
    return datetime.now().astimezone()


class FeedBoard:
    """All feeds of the screen: one FeedModel per slot plus summaries."""

    def __init__(
        self,
        mailboxes: Sequence[MailboxConfig],
        store: FeedStore,
        *,
        slots: int = 4,
        assignments: Optional[Sequence[Sequence[str]]] = None,
        now: Optional[Callable[[], datetime]] = None,
    ) -> None:
        self._mailboxes = list(mailboxes)
        self._store = store
        self._now = now or _now_stub
        self._assignments: list[list[str]] = (
            [list(s) for s in assignments] if assignments else []
        )
        self._grid = FeedGrid(self._mailboxes, slots, self._assignments or None)
        self._feeds: list[FeedModel] = []
        self._rebuild_feeds()

    def _rebuild_feeds(self) -> None:
        """Create the feed models for the current grid assignments."""
        self._feeds = [
            FeedModel(list(assignment.mailboxes), self._store, now=self._now)
            for assignment in self._grid.distribute()
        ]

    @property
    def slots(self) -> int:
        """Number of visible feed slots (1..12)."""
        return self._grid._slots

    @property
    def is_custom_assignments(self) -> bool:
        """True when explicit per-slot assignments are active."""
        return bool(self._assignments)

    @property
    def assignments(self) -> list[list[str]]:
        """Effective per-slot mailbox login lists."""
        return [[mb.login for mb in f.mailboxes] for f in self._feeds]

    @property
    def feeds(self) -> list[FeedModel]:
        """Feed models per slot (an empty model for an empty slot)."""
        return list(self._feeds)

    def set_assignments(self, assignments: Optional[Sequence[Sequence[str]]]) -> None:
        """Apply explicit per-slot mailbox assignments (None/[] resets to auto)."""
        self._assignments = [list(s) for s in assignments] if assignments else []
        self._grid = FeedGrid(
            self._mailboxes, self._grid._slots, self._assignments or None
        )
        self._rebuild_feeds()

    def set_slot_count(self, count: int) -> None:
        """Re-distribute the mailboxes over a new slot count."""
        if count not in ALLOWED_SLOT_COUNTS:
            raise ValueError(
                f"feed slot count must be one of {ALLOWED_SLOT_COUNTS}, got {count}"
            )
        if self._assignments:
            trimmed = [list(s) for s in self._assignments[:count]]
            while len(trimmed) < count:
                trimmed.append([])
            self._assignments = trimmed
        self._grid = FeedGrid(self._mailboxes, count, self._assignments or None)
        self._rebuild_feeds()

    def refresh_all(self) -> None:
        """Refresh every feed model after a fetch or a filter change."""
        for feed in self._feeds:
            feed.refresh()

    def unread_by_mailbox(self) -> dict[str, int]:
        """Unread counter per mailbox over all feeds."""
        counts: dict[str, int] = {}
        for feed in self._feeds:
            for mailbox, count in feed.unread_by_mailbox().items():
                counts[mailbox] = counts.get(mailbox, 0) + count
        return counts

    def new_by_mailbox(self) -> dict[str, int]:
        """Newly fetched counter per mailbox over all feeds."""
        counts: dict[str, int] = {}
        for feed in self._feeds:
            for mailbox, count in feed.new_by_mailbox().items():
                counts[mailbox] = counts.get(mailbox, 0) + count
        return counts

    def status_text(self) -> str:
        """Status-bar notification about new messages per mailbox."""
        new_messages = self.new_by_mailbox()
        if not new_messages:
            return "новых писем нет"
        parts = ", ".join(
            f"{mailbox} - {count}" for mailbox, count in new_messages.items()
        )
        return f"новых писем: {parts}"


# -- rendering (DearPyGui, lazy import; bound by step 6) -------------------


class FeedsView:
    """Renders one feed board with DearPyGui.

    Each slot is a pinned, non-overlapping grid window inside the feeds
    workspace: the window title carries the slot number, assigned feed
    name, and unread counter. Inside each slot:
    - Row 1: Slot mailbox assignment selector + refresh button
    - Row 2 (adaptive): text search, period, category, sort
    - Table: messages with adaptive columns so nothing clips at any size.
    """

    PERIOD_LABELS = {PERIOD_ALL: "всё", PERIOD_TODAY: "сегодня", PERIOD_WEEK: "неделя"}
    CATEGORY_ALL_LABEL = "все"
    COLUMN_LABELS = {
        "date": "Дата",
        "from": "От",
        "subject": "Тема",
        "category": "Категория",
        "size": "Размер",
        "mailbox": "Ящик",
        "read": "Прочитано",
    }
    ASSIGN_AUTO_LABEL = "Авто (по порядку)"
    ASSIGN_EMPTY_LABEL = "(пусто — очистить слот)"
    ASSIGN_SUMMARY_LABEL = "Сводная (все в лентах)"
    ASSIGN_MULTI_LABEL = "Несколько ящиков..."

    def __init__(
        self,
        board: FeedBoard,
        *,
        all_mailboxes: Optional[Sequence[MailboxConfig]] = None,
        on_refresh: Optional[Callable[[], Any]] = None,
        on_open: Optional[Callable[[FeedRow], Any]] = None,
        on_delete: Optional[Callable[[FeedRow], Any]] = None,
        on_status: Optional[Callable[[str], Any]] = None,
        on_assign_slot: Optional[Callable[[int, list[str]], Any]] = None,
        on_reset_slots: Optional[Callable[[], Any]] = None,
        on_open_slot_manager: Optional[Callable[[], Any]] = None,
    ) -> None:
        self._board = board
        self._all_mailboxes = (
            list(all_mailboxes)
            if all_mailboxes is not None
            else list(getattr(board, "_mailboxes", []))
        )
        self._on_refresh = on_refresh
        self._on_open = on_open
        self._on_delete = on_delete
        self._on_status = on_status
        self._on_assign_slot = on_assign_slot
        self._on_reset_slots = on_reset_slots
        self._on_open_slot_manager = on_open_slot_manager
        self._parent = 0
        self._selected: Optional[FeedRow] = None
        self._slot_rects: list[tuple[int, int, int, int]] = []

    def build(self, parent: int, slot_rects: Sequence[tuple[int, int, int, int]]) -> None:
        """Build a non-overlapping slot window per slot at the given rectangles."""
        import dearpygui.dearpygui as dpg  # lazy: the model works without dpg

        self._parent = parent
        self._slot_rects = list(slot_rects)
        for index, feed in enumerate(self._board.feeds):
            if index >= len(self._slot_rects):
                break
            self._build_feed(dpg, index, feed)
        self._register_delete_key(dpg)

    def _layout_signature(self, feed: FeedModel, width: int) -> tuple[bool, bool, tuple[str, ...]]:
        inner_w = max(180, width - 26)
        return (inner_w >= 490, inner_w < 380, tuple(self._visible_columns(feed, width)))

    def set_slot_rects(self, slot_rects: Sequence[tuple[int, int, int, int]]) -> None:
        """Move/resize the slot windows (viewport resize handler)."""
        import dearpygui.dearpygui as dpg  # lazy

        old_rects = list(self._slot_rects)
        self._slot_rects = list(slot_rects)
        for index, feed in enumerate(self._board.feeds):
            if index >= len(self._slot_rects):
                break
            tag = self._feed_tag(index)
            if not dpg.does_item_exist(tag):
                continue
            x, y, w, h = self._slot_rects[index]
            dpg.configure_item(tag, pos=(x, y), width=w, height=h)
            old_w = old_rects[index][2] if index < len(old_rects) else w
            if self._layout_signature(feed, old_w) != self._layout_signature(feed, w):
                dpg.delete_item(tag, children_only=True)
                self._build_toolbar(dpg, index, feed, w, parent=tag)
                dpg.add_separator(parent=tag)
                self._build_table(dpg, index, feed)

    def set_slot_count(self, count: int) -> None:
        """Re-distribute the mailboxes over a new slot count (1..12)."""
        import dearpygui.dearpygui as dpg  # lazy

        self._board.set_slot_count(count)
        for index in range(len(self._board.feeds) + 12):
            tag = self._feed_tag(index)
            if dpg.does_item_exist(tag):
                dpg.delete_item(tag)
        for index, feed in enumerate(self._board.feeds):
            if index >= len(self._slot_rects):
                break
            self._build_feed(dpg, index, feed)

    def refresh(self) -> None:
        """Refresh the models, rebuild the tables, update the status text."""
        import dearpygui.dearpygui as dpg  # lazy

        self._board.refresh_all()
        for index, feed in enumerate(self._board.feeds):
            if index >= len(self._slot_rects):
                break
            self._update_heading(dpg, index, feed)
            self._rebuild_table(dpg, index, feed)
        if self._on_status is not None:
            self._on_status(self._board.status_text())

    # -- internals ----------------------------------------------------

    def _feed_tag(self, index: int) -> str:
        return f"feeds_slot_{index}"

    def _table_tag(self, index: int) -> str:
        return f"feeds_table_{index}"

    def _slot_width(self, index: int) -> int:
        if 0 <= index < len(self._slot_rects):
            return max(180, int(self._slot_rects[index][2]))
        return 460

    def _build_feed(self, dpg, index: int, feed: FeedModel) -> None:
        from p_mail_client.ui import theme

        x, y, w, h = self._slot_rects[index]
        with dpg.window(
            tag=self._feed_tag(index),
            label=self._heading_text(index, feed),
            pos=(x, y),
            width=w,
            height=h,
            no_move=True,
            no_resize=True,
            no_collapse=True,
            no_close=True,
            no_bring_to_front_on_focus=True,
        ) as slot_win:
            theme.bind(slot_win, getattr(theme, "SLOT_WINDOW_THEME", theme.CHILD_WINDOW_THEME))
            self._build_toolbar(dpg, index, feed, w)
            dpg.add_separator()
            self._build_table(dpg, index, feed)

    def _heading_text(self, index: int, feed: FeedModel) -> str:
        base = feed.title or "(пусто)"
        prefix = f"Слот {index + 1}: {base}"
        if feed.unread_count:
            return f"{prefix}  •  непрочитано: {feed.unread_count}"
        return prefix

    def _update_heading(self, dpg, index: int, feed: FeedModel) -> None:
        """The window title carries the slot number, feed name and unread count."""
        title = self._heading_text(index, feed)
        if dpg.does_item_exist(self._feed_tag(index)):
            dpg.configure_item(self._feed_tag(index), label=title)

    def _mailbox_assign_label(self, mb: MailboxConfig) -> str:
        title = (mb.title or "").strip()
        if title and title.lower() != mb.login.lower():
            return f"{title} ({mb.login})"
        return mb.login

    def _assignment_options(self, feed: FeedModel) -> tuple[list[str], str, dict[str, list[str]]]:
        """Return (combo_items, current_label, label_to_logins)."""
        items: list[str] = [
            self.ASSIGN_AUTO_LABEL,
            self.ASSIGN_EMPTY_LABEL,
            self.ASSIGN_SUMMARY_LABEL,
        ]
        mapping: dict[str, list[str]] = {
            self.ASSIGN_EMPTY_LABEL: [],
            self.ASSIGN_SUMMARY_LABEL: [
                mb.login for mb in self._all_mailboxes if mb.in_feeds
            ] or [mb.login for mb in self._all_mailboxes],
        }
        login_to_label: dict[str, str] = {}
        for mb in self._all_mailboxes:
            lbl = self._mailbox_assign_label(mb)
            items.append(lbl)
            mapping[lbl] = [mb.login]
            login_to_label[mb.login] = lbl
        items.append(self.ASSIGN_MULTI_LABEL)

        if not self._board.is_custom_assignments and not feed.mailboxes:
            current = self.ASSIGN_EMPTY_LABEL if not self._all_mailboxes else self.ASSIGN_AUTO_LABEL
        elif not feed.mailboxes:
            current = self.ASSIGN_EMPTY_LABEL
        elif len(feed.mailboxes) == 1:
            current = login_to_label.get(
                feed.mailboxes[0].login, self._mailbox_assign_label(feed.mailboxes[0])
            )
            if current not in items:
                items.insert(1, current)
                mapping[current] = [feed.mailboxes[0].login]
        else:
            custom_lbl = f"Сводная ({len(feed.mailboxes)}): " + ", ".join(
                mb.login for mb in feed.mailboxes[:3]
            )
            if len(feed.mailboxes) > 3:
                custom_lbl += "..."
            items.insert(3, custom_lbl)
            mapping[custom_lbl] = [mb.login for mb in feed.mailboxes]
            current = custom_lbl
        return items, current, mapping

    def _build_toolbar(
        self, dpg, index: int, feed: FeedModel, width: int, *, parent: int | str | None = None
    ) -> None:
        from p_mail_client.ui import theme

        tb_kwargs: dict[str, Any] = {}
        if parent is not None:
            tb_kwargs["parent"] = parent
        inner_w = max(180, width - 26)
        narrow = inner_w < 380

        # Row 1: Slot mailbox assignment selector + refresh button
        assign_items, current_assign, assign_map = self._assignment_options(feed)
        refresh_label = "Обн." if narrow else "Обновить"
        refresh_w = 54 if narrow else 86
        assign_w = max(100, inner_w - refresh_w - 10)
        with dpg.group(horizontal=True, **tb_kwargs):
            dpg.add_combo(
                items=assign_items,
                default_value=current_assign,
                tag=f"feeds_slot_assign_{index}",
                width=assign_w,
                callback=lambda sender, app_data, *, idx=index, m=assign_map: self._on_slot_assign_changed(
                    idx, str(app_data), m
                ),
            )
            refresh_btn = dpg.add_button(
                label=refresh_label,
                width=refresh_w,
                callback=lambda: self._refresh_now(),
            )
            theme.bind(refresh_btn, theme.ACCENT_BUTTON_THEME)

        # Row 2+: Adaptive search + filters (wraps cleanly on narrow slots)
        tag_filter = f"feeds_filter_{index}"
        period_items = list(self.PERIOD_LABELS.values())
        cat_items = [self.CATEGORY_ALL_LABEL] + list(FEED_CATEGORIES)
        sort_items = [self.COLUMN_LABELS[c] for c in SORT_COLUMNS]

        if inner_w >= 490:
            combo_w = 96
            search_w = max(110, inner_w - 3 * combo_w - 28)
            with dpg.group(horizontal=True, **tb_kwargs):
                dpg.add_input_text(
                    hint="Поиск...",
                    default_value=feed.text_filter,
                    tag=tag_filter,
                    width=search_w,
                    callback=lambda sender, _app, *, idx=index: self._apply_filter(
                        idx, dpg.get_value(sender)
                    ),
                )
                dpg.add_combo(
                    items=period_items,
                    default_value=self.PERIOD_LABELS[feed.period],
                    width=combo_w,
                    callback=lambda sender, _app, *, idx=index: self._apply_period(
                        idx, dpg.get_value(sender)
                    ),
                )
                dpg.add_combo(
                    items=cat_items,
                    default_value=feed.category_filter or self.CATEGORY_ALL_LABEL,
                    width=combo_w,
                    callback=lambda sender, _app, *, idx=index: self._apply_category(
                        idx, dpg.get_value(sender)
                    ),
                )
                dpg.add_combo(
                    items=sort_items,
                    default_value=self.COLUMN_LABELS[feed.sort_column],
                    width=combo_w,
                    callback=lambda sender, _app, *, idx=index: self._apply_sort(
                        idx, dpg.get_value(sender)
                    ),
                )
        else:
            dpg.add_input_text(
                hint="Поиск по теме, адресу, тексту...",
                default_value=feed.text_filter,
                tag=tag_filter,
                width=-1,
                **tb_kwargs,
                callback=lambda sender, _app, *, idx=index: self._apply_filter(
                    idx, dpg.get_value(sender)
                ),
            )
            combo_w = max(62, (inner_w - 18) // 3)
            with dpg.group(horizontal=True, **tb_kwargs):
                dpg.add_combo(
                    items=period_items,
                    default_value=self.PERIOD_LABELS[feed.period],
                    width=combo_w,
                    callback=lambda sender, _app, *, idx=index: self._apply_period(
                        idx, dpg.get_value(sender)
                    ),
                )
                dpg.add_combo(
                    items=cat_items,
                    default_value=feed.category_filter or self.CATEGORY_ALL_LABEL,
                    width=combo_w,
                    callback=lambda sender, _app, *, idx=index: self._apply_category(
                        idx, dpg.get_value(sender)
                    ),
                )
                dpg.add_combo(
                    items=sort_items,
                    default_value=self.COLUMN_LABELS[feed.sort_column],
                    width=combo_w,
                    callback=lambda sender, _app, *, idx=index: self._apply_sort(
                        idx, dpg.get_value(sender)
                    ),
                )

    def _on_slot_assign_changed(
        self, index: int, label: str, mapping: dict[str, list[str]]
    ) -> None:
        if label == self.ASSIGN_MULTI_LABEL:
            if callable(self._on_open_slot_manager):
                self._on_open_slot_manager()
            return
        if label == self.ASSIGN_AUTO_LABEL:
            if callable(self._on_reset_slots):
                self._on_reset_slots()
            return
        if label in mapping and callable(self._on_assign_slot):
            self._on_assign_slot(index, list(mapping[label]))

    def _refresh_now(self) -> None:
        if self._on_refresh is not None:
            self._on_refresh()
        self.refresh()

    def _apply_filter(self, index: int, text: str) -> None:
        import dearpygui.dearpygui as dpg  # lazy

        feed = self._board.feeds[index]
        feed.set_filter(text=text)
        feed.refresh()
        self._update_heading(dpg, index, feed)
        self._rebuild_table(dpg, index, feed)

    def _apply_period(self, index: int, label: str) -> None:
        import dearpygui.dearpygui as dpg  # lazy

        for preset, text in self.PERIOD_LABELS.items():
            if text == label:
                feed = self._board.feeds[index]
                feed.set_filter(period=preset)
                feed.refresh()
                self._update_heading(dpg, index, feed)
                self._rebuild_table(dpg, index, feed)
                return

    def _apply_category(self, index: int, label: str) -> None:
        """Category filter of step 12: one LLM category or all."""
        import dearpygui.dearpygui as dpg  # lazy

        feed = self._board.feeds[index]
        value = "" if label == self.CATEGORY_ALL_LABEL else label
        feed.set_filter(category=value)
        feed.refresh()
        self._update_heading(dpg, index, feed)
        self._rebuild_table(dpg, index, feed)

    def _apply_sort(self, index: int, label: str) -> None:
        import dearpygui.dearpygui as dpg  # lazy

        for column, text in self.COLUMN_LABELS.items():
            if text == label:
                feed = self._board.feeds[index]
                feed.toggle_sort(column)
                self._rebuild_table(dpg, index, feed)
                return

    def _visible_columns(self, feed: FeedModel, width: int) -> list[str]:
        columns = ["read", "date"]
        if width >= 330:
            columns.append("from")
        if feed.is_summary:
            columns.append("mailbox")
        columns.append("subject")
        if width >= 380:
            columns.append("category")
        if width >= 540:
            columns.append("size")
        columns.append("actions")
        return columns

    def _build_table(self, dpg, index: int, feed: FeedModel) -> None:
        table = self._table_tag(index)
        if dpg.does_item_exist(table):
            dpg.delete_item(table)
        slot_w = self._slot_width(index)
        columns = self._visible_columns(feed, slot_w)
        compact = slot_w < 400
        fixed_widths = {
            "read": 22,
            "date": 88 if compact else 112,
            "mailbox": 84,
            "category": 76,
            "size": 56,
            "actions": 84 if compact else 112,
        }
        with dpg.table(
            tag=table,
            parent=self._feed_tag(index),
            header_row=True,
            row_background=True,
            borders_innerH=True,
            borders_innerV=False,
            borders_outerH=True,
            resizable=True,
            scrollY=True,
            policy=dpg.mvTable_SizingStretchProp,
        ):
            for column in columns:
                label = "Действия" if column == "actions" else self.COLUMN_LABELS[column]
                if column in fixed_widths:
                    dpg.add_table_column(
                        label=label,
                        width_fixed=True,
                        init_width_or_weight=fixed_widths[column],
                    )
                else:
                    weight = 1.9 if column == "subject" else 1.0
                    dpg.add_table_column(label=label, init_width_or_weight=weight)
        self._build_table_rows(dpg, index, feed, columns=columns, compact=compact)

    def _rebuild_table(self, dpg, index: int, feed: FeedModel) -> None:
        self._build_table(dpg, index, feed)

    def _build_table_rows(
        self,
        dpg,
        index: int,
        feed: FeedModel,
        *,
        columns: Optional[list[str]] = None,
        compact: bool = False,
    ) -> None:
        from p_mail_client.ui import theme

        table = self._table_tag(index)
        if columns is None:
            columns = self._visible_columns(feed, self._slot_width(index))
        data_cols = [c for c in columns if c != "actions"]
        open_label = "Откр" if compact else "Открыть"
        for row in feed.rows:
            with dpg.table_row(parent=table):
                for column in data_cols:
                    text, color = self._cell_text(row, column, compact=compact)
                    if color is not None:
                        dpg.add_text(text, color=color)
                    else:
                        dpg.add_text(text)
                with dpg.table_cell():
                    with dpg.group(horizontal=True):
                        open_btn = dpg.add_button(
                            label=open_label,
                            callback=lambda _s, _a, *, row=row: self._open_row(row),
                            small=True,
                        )
                        theme.bind(open_btn, theme.ACCENT_BUTTON_THEME)
                        del_btn = dpg.add_button(
                            label="Del",
                            callback=lambda _s, _a, *, row=row: self._confirm_delete(dpg, row),
                            small=True,
                        )
                        theme.bind(del_btn, theme.DANGER_BUTTON_THEME)

    # -- row actions (open, delete with confirmation) ------------------

    def _open_row(self, row: FeedRow) -> None:
        """Select the row and notify the application."""
        self._selected = row
        if self._on_open is not None:
            self._on_open(row)

    def _register_delete_key(self, dpg) -> None:
        """Global Delete key: delete the selected message with a confirmation."""
        tag = "feeds_delete_key_handler"
        if not dpg.does_item_exist(tag):
            with dpg.handler_registry(tag=tag):
                dpg.add_key_press_handler(
                    dpg.mvKey_Delete,
                    callback=lambda: self._delete_selected(),
                )

    def _delete_selected(self) -> None:
        import dearpygui.dearpygui as dpg  # lazy

        if self._selected is not None:
            self._confirm_delete(dpg, self._selected)

    def _confirm_delete(self, dpg, row: FeedRow) -> None:
        """Ask for a confirmation, then delegate the deletion to the app."""
        from p_mail_client.ui import layout, theme

        tag = "feeds_delete_confirm"
        if dpg.does_item_exist(tag):
            dpg.delete_item(tag)

        with dpg.window(
            tag=tag,
            label="Подтверждение удаления",
            modal=True,
            no_resize=True,
            width=450,
            height=165,
        ):
            dpg.add_text(
                f"Удалить письмо «{row.subject}» ({row.mailbox}) на сервере?",
                wrap=415,
            )
            dpg.add_spacer(height=4)
            dpg.add_separator()
            with dpg.group(horizontal=True):
                yes_btn = dpg.add_button(
                    label="Удалить",
                    width=110,
                    callback=lambda _s, _a, *, tag=tag: self._delete_confirmed(dpg, row, tag),
                )
                theme.bind(yes_btn, theme.DANGER_BUTTON_THEME)
                no_btn = dpg.add_button(
                    label="Отмена",
                    width=110,
                    callback=lambda _s, _a, *, tag=tag: dpg.configure_item(tag, show=False),
                )
                theme.bind(no_btn, theme.NOT_USE_BUTTON_THEME)
        layout.center_on_screen(tag, 450, 165)

    def _delete_confirmed(self, dpg, row: FeedRow, tag: str) -> None:
        if self._on_delete is not None:
            self._on_delete(row)
        self._selected = None
        dpg.configure_item(tag, show=False)

    def _cell_text(
        self, row: FeedRow, column: str, *, compact: bool = False
    ) -> tuple[str, Optional[tuple[int, int, int, int]]]:
        """Text and tint of one table cell; new rows get the role color."""
        tint = role_color(row.role) if row.is_new else None
        if column == "read":
            return ("*" if not row.is_read else ""), None
        if column == "date":
            fmt = "%d.%m %H:%M" if compact else "%d.%m.%Y %H:%M"
            text = row.date_dt.astimezone().strftime(fmt) if row.date_dt else "-"
            return (text, tint)
        if column == "from":
            return (row.from_, tint)
        if column == "subject":
            return (row.subject, tint)
        if column == "category":
            return (row.category or "-", tint)
        if column == "size":
            return (f"{row.size}", tint)
        if column == "mailbox":
            return (row.mailbox, tint)
        return ("", None)
