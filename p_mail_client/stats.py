"""Mailbox statistics aggregation (plan.md, step 10).

``StatsService`` aggregates the local cache (MessageStore) into one
:class:`StatsSummary`: totals (messages, bytes, unread), a per-day
series (14 or 30 days), average per day, top senders, top subjects
and category shares. ``mailbox=None`` means "All mailboxes" -- the
per-mailbox numbers are merged and the per-mailbox table gets one
row per mailbox plus a total row.

The summary can be exported to CSV (``;``-separated, UTF-8 with BOM
so Russian Excel opens it directly). The DearPyGui window of
ui/stats_window.py only renders what is computed here; the service
never imports dearpygui.
"""

from __future__ import annotations

import csv
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Optional, Protocol

#: Day presets offered by the statistics window (plan.md, step 10).
DAY_PRESETS = (14, 30)

#: Default limit for the top tables.
TOP_LIMIT = 5

#: CSV field separator (Russian Excel default).
CSV_DELIMITER = ";"


class StatsStore(Protocol):
    """Structural storage interface used by StatsService.

    ``MessageStore`` satisfies it structurally; test stubs may too
    (the ui layer must not import sqlite -- plan.md, step 6).
    """

    def get_stats(self, mailbox: str, days: int, *, now: Any = None) -> dict: ...

    def top_senders(
        self, mailbox: str, days: int, *, limit: int = ..., now: Any = None
    ) -> list[dict]: ...

    def get_messages(self, mailbox: str, **kwargs: Any) -> list[dict]: ...


class StatsError(Exception):
    """Raised when statistics cannot be computed or exported."""


@dataclass(frozen=True)
class TopItem:
    """One row of a top table (sender or subject)."""

    name: str
    count: int
    bytes: int = 0
    share: float = 0.0


@dataclass(frozen=True)
class MailboxRow:
    """One row of the summary table: a mailbox (or the total row)."""

    mailbox: str
    title: str
    count: int
    bytes: int
    unread: int
    avg_per_day_count: float
    avg_per_day_bytes: float


@dataclass(frozen=True)
class StatsSummary:
    """Aggregated statistics of one mailbox or of all of them."""

    mailbox: Optional[str]  # None means "Все" (all mailboxes)
    days: int
    total_count: int = 0
    total_bytes: int = 0
    unread: int = 0
    by_day: list[dict] = field(default_factory=list)
    avg_per_day_count: float = 0.0
    avg_per_day_bytes: float = 0.0
    top_senders: list[TopItem] = field(default_factory=list)
    top_subjects: list[TopItem] = field(default_factory=list)
    categories: list[dict] = field(default_factory=list)
    rows: list[MailboxRow] = field(default_factory=list)

    @property
    def label(self) -> str:
        """Human-readable selection label."""
        return self.mailbox or "Все"

    def csv_header(self) -> list[str]:
        return ["Ящик", "Писем", "Байт", "Непрочитанных", "Среднее в день"]

    def csv_rows(self) -> list[list[str]]:
        """Summary table as CSV rows (per mailbox + the total row)."""
        lines = [
            [
                row.title or row.mailbox,
                str(row.count),
                str(row.bytes),
                str(row.unread),
                _format_number(row.avg_per_day_count),
            ]
            for row in self.rows
        ]
        lines.append(
            [
                "Итого",
                str(self.total_count),
                str(self.total_bytes),
                str(self.unread),
                _format_number(self.avg_per_day_count),
            ]
        )
        return lines


def _format_number(value: float) -> str:
    """Compact Russian decimal form (1.5 -> "1,5")."""
    text = f"{float(value):.2f}".rstrip("0").rstrip(".")
    return text.replace(".", ",")


def _merge_top(base: list[TopItem], extra: list[TopItem], limit: int) -> list[TopItem]:
    """Merge and re-rank two top lists by count, then bytes, then name."""
    pool: dict[str, TopItem] = {item.name: item for item in base}
    for item in extra:
        cur = pool.get(item.name)
        if cur is None:
            pool[item.name] = item
        else:
            pool[item.name] = TopItem(
                name=item.name,
                count=cur.count + item.count,
                bytes=cur.bytes + item.bytes,
                share=0.0,
            )
    total = sum(item.count for item in pool.values())
    ranked = sorted(pool.values(), key=lambda i: (-i.count, -i.bytes, i.name))
    result = []
    for item in ranked[: max(0, limit)]:
        share = round(item.count / total, 4) if total else 0.0
        result.append(TopItem(item.name, item.count, item.bytes, share))
    return result


class StatsService:
    """Computes StatsSummary objects from the local message storage."""

    def __init__(self, store: StatsStore) -> None:
        self._store = store

    def summary(
        self,
        mailboxes: list[tuple[str, str]],
        *,
        mailbox: Optional[str] = None,
        days: int = 14,
        limit: int = TOP_LIMIT,
    ) -> StatsSummary:
        """Aggregate statistics over the given selection.

        ``mailboxes`` is [(login, title)] of every configured mailbox
        (used for the per-mailbox table and the "Все" merge);
        ``mailbox`` selects one mailbox or None for all of them;
        ``days`` is the series length (14 or 30).
        """
        if days < 1:
            raise StatsError(f"days must be >= 1, got {days}")
        selection = (
            [(mailbox, next((t for l, t in mailboxes if l == mailbox), mailbox))]
            if mailbox is not None
            else list(mailboxes)
        )
        if mailbox is not None and not selection[0][0]:
            raise StatsError("mailbox must be a non-empty login or None")

        rows: list[MailboxRow] = []
        total_count = 0
        total_bytes = 0
        unread_total = 0
        by_day: dict[str, list[int]] = {}
        day_order: list[str] = []
        categories: dict[str, list[int]] = {}
        senders: list[TopItem] = []
        subjects: list[TopItem] = []

        for login, title in selection:
            stats = self._store.get_stats(login, days)
            count = int(stats.get("total_count", 0))
            size = int(stats.get("total_size", 0))
            unread = int(stats.get("unread", 0))
            rows.append(
                MailboxRow(
                    mailbox=login,
                    title=title or login,
                    count=count,
                    bytes=size,
                    unread=unread,
                    avg_per_day_count=float(stats.get("avg_per_day_count", 0.0)),
                    avg_per_day_bytes=float(stats.get("avg_per_day_bytes", 0.0)),
                )
            )
            total_count += count
            total_bytes += size
            unread_total += unread
            if not day_order:
                day_order = [str(day["date"]) for day in stats.get("by_day", [])]
            for day in stats.get("by_day", []):
                bucket = by_day.setdefault(str(day["date"]), [0, 0])
                bucket[0] += int(day["count"])
                bucket[1] += int(day["bytes"])
            for cat in stats.get("categories", []):
                name = str(cat.get("category") or "")
                cat_bucket = categories.setdefault(name, [0, 0])
                cat_bucket[0] += int(cat.get("count", 0))
                cat_bucket[1] += int(cat.get("bytes", 0))
            senders = _merge_top(
                senders,
                [
                    TopItem(
                        name=str(s.get("from_", "")),
                        count=int(s.get("count", 0)),
                        bytes=int(s.get("bytes", 0)),
                    )
                    for s in self._store.top_senders(login, days, limit=limit)
                ],
                limit,
            )
            subjects = _merge_top(
                subjects, self._top_subjects(login, days, limit), limit
            )

        # the total row is NOT part of ``rows``: it lives in the summary
        # fields (csv_rows/summary_rows append it once for the table).

        if not day_order:
            day_order = [_day_label(days, i) for i in range(days)]
        day_list: list[dict] = []
        for i, date_label in enumerate(day_order):
            count, size = by_day.get(date_label, (0, 0))
            day_list.append({"date": date_label, "index": i, "count": count, "bytes": size})

        category_list = []
        for name, (count, size) in sorted(
            categories.items(), key=lambda kv: (-kv[1][0], kv[0])
        ):
            category_list.append(
                {
                    "category": name,
                    "count": count,
                    "bytes": size,
                    "share": round(count / total_count, 4) if total_count else 0.0,
                }
            )

        return StatsSummary(
            mailbox=mailbox,
            days=days,
            total_count=total_count,
            total_bytes=total_bytes,
            unread=unread_total,
            by_day=day_list,
            avg_per_day_count=round(total_count / days, 2),
            avg_per_day_bytes=round(total_bytes / days, 2),
            top_senders=senders,
            top_subjects=subjects,
            categories=category_list,
            rows=rows,
        )

    def _top_subjects(self, login: str, days: int, limit: int) -> list[TopItem]:
        """Top subjects of one mailbox over the window (from the cache).

        The window is the same set of UTC days the rest of the summary
        uses (get_stats/top_senders), so the period selector of the
        statistics window applies to the subjects as well.
        """
        start_day = datetime.now(timezone.utc).date() - timedelta(days=int(days) - 1)
        start = datetime(
            start_day.year, start_day.month, start_day.day, tzinfo=timezone.utc
        )
        items = self._store.get_messages(login, date_from=start)
        counts: dict[str, list[int]] = {}
        for item in items:
            subject = str(item.get("subject", "")).strip() or "(без темы)"
            bucket = counts.setdefault(subject, [0, 0])
            bucket[0] += 1
            bucket[1] += int(item.get("size", 0) or 0)
        ranked = sorted(counts.items(), key=lambda kv: (-kv[1][0], -kv[1][1], kv[0]))
        return [TopItem(name, c, b) for name, (c, b) in ranked[: max(0, limit)]]

    def export_csv(self, path: Any, summary: StatsSummary) -> Any:
        """Write the summary table to a CSV file; returns the path.

        ``path`` may be a plain path or the dict a DearPyGui file
        dialog returns (``file_path`` and friends), like ``_eml_path``
        of the controller does for the .eml export.
        """
        raw: object = path
        if isinstance(raw, dict):
            raw = (
                raw.get("file_path")
                or raw.get("full_path")
                or raw.get("file_name")
                or ""
            )
        text = str(raw or "").strip()
        if not text:
            raise StatsError("путь экспорта не выбран")
        target = Path(text)
        if target.suffix.lower() != ".csv":
            target = target.with_suffix(".csv")
        try:
            target.parent.mkdir(parents=True, exist_ok=True)
            with open(target, "w", encoding="utf-8-sig", newline="") as fh:
                writer = csv.writer(fh, delimiter=CSV_DELIMITER)
                writer.writerow(summary.csv_header())
                writer.writerows(summary.csv_rows())
        except OSError as exc:
            raise StatsError(f"cannot write CSV {target}: {exc}") from exc
        return target


def _day_label(days: int, index: int) -> str:
    """ISO date of day ``index`` counting back from today (0 = oldest).

    The by_day series of MessageStore uses ISO dates; the merge key is
    the date string itself, computed the same way for every mailbox
    (the store already returns aligned zero-filled rows, so the key
    comes from its own rows; this helper is only the fallback for a
    mailbox without a store row on some day).
    """
    from datetime import datetime, timedelta, timezone

    today = datetime.now(timezone.utc).date()
    return (today - timedelta(days=days - 1 - index)).isoformat()
