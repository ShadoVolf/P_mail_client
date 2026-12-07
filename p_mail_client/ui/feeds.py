"""Feeds: several mailbox feeds shown on one screen (plan.md, step 7).

The feed model is kept free of DearPyGui so it can be tested without
a GUI (tests/test_feeds_model.py). ``FeedModel`` reads rows from the
local ``MessageStore`` -- the storage abstraction: the ui layer never
calls sqlite or poplib directly -- applies the in-feed filters (text,
period today/week/all) and the column sorting, and counts unread and
newly fetched messages. ``FeedGrid`` distributes the configured
mailboxes over the visible feed slots (1, 2 or 4): every selected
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

#: Feed slot counts allowed on the toolbar switch (1, 2 or 2x2 grid).
ALLOWED_SLOT_COUNTS = (1, 2, 4)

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
        new_keys = keys - self._known_keys if self._known_keys else set()
        self._known_keys = keys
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

    Selected mailboxes (``in_feeds``) are placed one per slot; when
    there are more of them than slots, the first slots get one mailbox
    each and the surplus is collected into one combined "other" feed
    on the last slot. Unselected mailboxes never appear in feeds.
    """

    def __init__(self, mailboxes: Sequence[MailboxConfig], slots: int = 4) -> None:
        if slots not in ALLOWED_SLOT_COUNTS:
            raise ValueError(
                f"feed slot count must be one of {ALLOWED_SLOT_COUNTS}, got {slots}"
            )
        self._mailboxes = list(mailboxes)
        self._slots = int(slots)

    def distribute(self) -> list[FeedAssignment]:
        """Assignments per slot: own mailbox, combined surplus, or empty."""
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
    """All feeds of the screen: one FeedModel per slot plus summaries.

    The board is the model of the whole "feed of feeds" area: it
    re-distributes the mailboxes when the slot switch changes, asks
    every feed model to refresh after a fetch, and prepares the
    status-bar notification about new messages per mailbox.
    """

    def __init__(
        self,
        mailboxes: Sequence[MailboxConfig],
        store: FeedStore,
        *,
        slots: int = 4,
        now: Optional[Callable[[], datetime]] = None,
    ) -> None:
        self._mailboxes = list(mailboxes)
        self._store = store
        self._now = now or _now_stub
        self._grid = FeedGrid(self._mailboxes, slots)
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
        """Number of visible feed slots (1, 2 or 4)."""
        return self._grid._slots

    @property
    def feeds(self) -> list[FeedModel]:
        """Feed models per slot (an empty model for an empty slot)."""
        return list(self._feeds)

    def set_slot_count(self, count: int) -> None:
        """Re-distribute the mailboxes over a new slot count."""
        if count not in ALLOWED_SLOT_COUNTS:
            raise ValueError(
                f"feed slot count must be one of {ALLOWED_SLOT_COUNTS}, got {count}"
            )
        self._grid = FeedGrid(self._mailboxes, count)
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
            f"{mailbox} — {count}" for mailbox, count in new_messages.items()
        )
        return f"новых писем: {parts}"


# -- rendering (DearPyGui, lazy import; bound by step 6) -------------------


class FeedsView:
    """Renders one feed board with DearPyGui.

    This is the thin GUI layer on top of ``FeedBoard``: a child window
    per slot with a heading (title plus unread counter), a toolbar
    (text filter, period preset, column sort, refresh button) and a
    table of the feed rows. New rows are tinted with the role color.
    All data operations go through the board model; the callbacks
    (``on_refresh`` -- "Refresh now", ``on_open`` -- open a message,
    ``on_delete`` -- delete in the feed) are provided by ui/app.py of
    step 6/8.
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

    def __init__(
        self,
        board: FeedBoard,
        *,
        on_refresh: Optional[Callable[[], Any]] = None,
        on_open: Optional[Callable[[FeedRow], Any]] = None,
        on_delete: Optional[Callable[[FeedRow], Any]] = None,
        on_status: Optional[Callable[[str], Any]] = None,
    ) -> None:
        self._board = board
        self._on_refresh = on_refresh
        self._on_open = on_open
        self._on_delete = on_delete
        self._on_status = on_status
        self._parent = 0
        self._selected: Optional[FeedRow] = None
        self._slot_rects: list[tuple[int, int, int, int]] = []

    def build(self, parent: int, slot_rects: Sequence[tuple[int, int, int, int]]) -> None:
        """Build a child window per slot at the given layout rectangles."""
        import dearpygui.dearpygui as dpg  # lazy: the model works without dpg

        self._parent = parent
        self._slot_rects = list(slot_rects)
        for index, feed in enumerate(self._board.feeds):
            if index >= len(self._slot_rects):
                break
            self._build_feed(dpg, index, feed)
        self._register_delete_key(dpg)

    def set_slot_rects(self, slot_rects: Sequence[tuple[int, int, int, int]]) -> None:
        """Move/resize the slot windows (viewport resize handler)."""
        import dearpygui.dearpygui as dpg  # lazy

        self._slot_rects = list(slot_rects)
        for index, _feed in enumerate(self._board.feeds):
            if index >= len(self._slot_rects):
                break
            x, y, w, h = self._slot_rects[index]
            dpg.configure_item(self._feed_tag(index), pos=(x, y), width=w, height=h)

    def set_slot_count(self, count: int) -> None:
        """Toolbar slot switch (1/2/4): re-distribute and rebuild the slots."""
        import dearpygui.dearpygui as dpg  # lazy

        self._board.set_slot_count(count)
        for index in range(len(self._board.feeds) + 4):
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

    def _heading_tag(self, index: int) -> str:
        return f"feeds_heading_{index}"

    def _build_feed(self, dpg, index: int, feed: FeedModel) -> None:
        from p_mail_client.ui import theme

        x, y, w, h = self._slot_rects[index]
        with dpg.child_window(
            tag=self._feed_tag(index),
            parent=self._parent,
            pos=(x, y),
            width=w,
            height=h,
            border=True,
            no_scrollbar=True,
        ) as card:
            theme.bind(card, theme.CHILD_WINDOW_THEME)
            self._build_heading(dpg, index, feed)
            self._build_toolbar(dpg, index, feed)
            dpg.add_separator()
            self._build_table(dpg, index, feed)

    def _build_heading(self, dpg, index: int, feed: FeedModel) -> None:
        from p_mail_client.ui import theme

        title = feed.title or "(пустой слот)"
        accent = theme.ACCENT if feed.is_summary else role_color(feed.role)
        with dpg.group(horizontal=True):
            dpg.add_text("●", color=accent)
            heading_id = dpg.add_text(title, tag=self._heading_tag(index), color=theme.TEXT)
            theme.bind_font(heading_id, theme.HEADER_FONT_TAG)
        self._update_heading(dpg, index, feed)

    def _update_heading(self, dpg, index: int, feed: FeedModel) -> None:
        title = feed.title or "(пустой слот)"
        if feed.unread_count:
            title = f"{title}   •   непрочитано: {feed.unread_count}"
        dpg.set_value(self._heading_tag(index), title)

    def _build_toolbar(self, dpg, index: int, feed: FeedModel) -> None:
        from p_mail_client.ui import theme

        tag_filter = f"feeds_filter_{index}"
        with dpg.group(horizontal=True):
            dpg.add_input_text(
                hint="Поиск по теме, адресу, тексту...",
                tag=tag_filter,
                width=220,
                callback=lambda sender, _app: self._apply_filter(index, dpg.get_value(sender)),
            )
            refresh_btn = dpg.add_button(
                label="Обновить",
                callback=lambda: self._refresh_now(),
            )
            theme.bind(refresh_btn, theme.ACCENT_BUTTON_THEME)
        with dpg.group(horizontal=True):
            dpg.add_combo(
                items=list(self.PERIOD_LABELS.values()),
                default_value=self.PERIOD_LABELS[feed.period],
                width=108,
                callback=lambda sender, _app: self._apply_period(index, dpg.get_value(sender)),
            )
            dpg.add_combo(
                items=[self.CATEGORY_ALL_LABEL] + list(FEED_CATEGORIES),
                default_value=feed.category_filter or self.CATEGORY_ALL_LABEL,
                width=112,
                callback=lambda sender, _app: self._apply_category(index, dpg.get_value(sender)),
            )
            dpg.add_combo(
                items=[self.COLUMN_LABELS[c] for c in SORT_COLUMNS],
                default_value=self.COLUMN_LABELS[feed.sort_column],
                width=116,
                callback=lambda sender, _app: self._apply_sort(index, dpg.get_value(sender)),
            )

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

    def _build_table(self, dpg, index: int, feed: FeedModel) -> None:
        table = self._table_tag(index)
        if dpg.does_item_exist(table):
            dpg.delete_item(table)
        columns = ["read", "date", "from", "subject", "category", "size"]
        if feed.is_summary:
            columns.insert(3, "mailbox")
        columns.append("actions")
        # parent is passed explicitly: the table is (re)built from
        # refresh() too, outside of the child_window context manager.
        fixed_widths = {
            "read": 26,
            "date": 116,
            "mailbox": 100,
            "category": 84,
            "size": 62,
            "actions": 112,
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
                    weight = 1.8 if column == "subject" else 1.1
                    dpg.add_table_column(label=label, init_width_or_weight=weight)
        self._build_table_rows(dpg, index, feed)

    def _rebuild_table(self, dpg, index: int, feed: FeedModel) -> None:
        self._build_table(dpg, index, feed)

    def _build_table_rows(self, dpg, index: int, feed: FeedModel) -> None:
        from p_mail_client.ui import theme

        table = self._table_tag(index)
        columns = ["read", "date", "from", "subject", "category", "size"]
        if feed.is_summary:
            columns.insert(3, "mailbox")
        for row in feed.rows:
            with dpg.table_row(parent=table):
                for column in columns:
                    text, color = self._cell_text(row, column)
                    if color is not None:
                        dpg.add_text(text, color=color)
                    else:
                        dpg.add_text(text)
                with dpg.table_cell():
                    with dpg.group(horizontal=True):
                        open_btn = dpg.add_button(
                            label="Открыть",
                            callback=lambda _s, _a, row=row: self._open_row(row),
                            small=True,
                        )
                        theme.bind(open_btn, theme.ACCENT_BUTTON_THEME)
                        del_btn = dpg.add_button(
                            label="Del",
                            callback=lambda _s, _a, row=row: self._confirm_delete(dpg, row),
                            small=True,
                        )
                        theme.bind(del_btn, theme.DANGER_BUTTON_THEME)

    # -- row actions (open, delete with confirmation) ------------------

    def _open_row(self, row: FeedRow) -> None:
        """Select the row and notify the application (double click open)."""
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
        tag = "feeds_delete_confirm"
        if dpg.does_item_exist(tag):
            dpg.delete_item(tag)
        from p_mail_client.ui import theme

        with dpg.window(
            tag=tag,
            label="Подтверждение удаления",
            modal=True,
            no_resize=True,
            width=450,
            height=155,
        ):
            dpg.add_text(
                f"Удалить письмо \"{row.subject}\" ({row.mailbox}) на сервере?",
                wrap=415,
            )
            dpg.add_spacer(height=4)
            dpg.add_separator()
            with dpg.group(horizontal=True):
                yes_btn = dpg.add_button(
                    label="Удалить",
                    width=110,
                    callback=lambda _s, _a, tag=tag: self._delete_confirmed(dpg, row, tag),
                )
                theme.bind(yes_btn, theme.DANGER_BUTTON_THEME)
                no_btn = dpg.add_button(
                    label="Отмена",
                    width=110,
                    callback=lambda _s, _a, tag=tag: dpg.configure_item(tag, show=False),
                )
                theme.bind(no_btn, theme.NOT_USE_BUTTON_THEME)

    def _delete_confirmed(self, dpg, row: FeedRow, tag: str) -> None:
        if self._on_delete is not None:
            self._on_delete(row)
        self._selected = None
        dpg.configure_item(tag, show=False)

    def _cell_text(self, row: FeedRow, column: str) -> tuple[str, Optional[tuple[int, int, int, int]]]:
        """Text and tint of one table cell; new rows get the role color."""
        if column == "read":
            return ("*" if not row.is_read else ""), None
        if column == "date":
            text = (
                row.date_dt.astimezone().strftime("%d.%m.%Y %H:%M")
                if row.date_dt
                else "-"
            )
            return (text, role_color(row.role) if row.is_new else None)
        if column == "from":
            return (row.from_, role_color(row.role) if row.is_new else None)
        if column == "subject":
            return (row.subject, role_color(row.role) if row.is_new else None)
        if column == "category":
            return (row.category or "-", role_color(row.role) if row.is_new else None)
        if column == "size":
            return (f"{row.size}", role_color(row.role) if row.is_new else None)
        if column == "mailbox":
            return (row.mailbox, role_color(row.role) if row.is_new else None)
        return ("", None)
