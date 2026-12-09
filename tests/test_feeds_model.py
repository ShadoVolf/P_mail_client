"""Tests for the feed model (ui/feeds.py, plan.md step 7).

The model works on a MessageStore in a temporary directory (the
"storage stub" of the plan: no POP3 server and no GUI are needed).
All dates are fixed so the today/week period filters are
deterministic.
"""

from __future__ import annotations

from datetime import datetime, timezone
from pathlib import Path

import pytest

from p_mail_client.config import MailboxConfig
from p_mail_client.storage import MessageStore
from p_mail_client.ui.feeds import (
    PERIOD_ALL,
    PERIOD_TODAY,
    PERIOD_WEEK,
    FeedBoard,
    FeedGrid,
    FeedModel,
    role_color,
)

D1 = datetime(2026, 12, 3, 10, 0, tzinfo=timezone.utc)
D2 = datetime(2026, 12, 4, 15, 30, tzinfo=timezone.utc)
D3 = datetime(2026, 12, 5, 8, 45, tzinfo=timezone.utc)
NOW = datetime(2026, 12, 5, 12, 0, tzinfo=timezone.utc)


def ts(moment: datetime) -> float:
    return moment.timestamp()


@pytest.fixture()
def store(tmp_path: Path) -> MessageStore:
    s = MessageStore(tmp_path / "data" / "cache.db")
    yield s
    s.close()


def msg(
    uid: str,
    *,
    subject: str = "",
    from_: str = "",
    date: datetime | None = None,
    size: int = 100,
    body: str = "",
    is_read: bool = False,
) -> dict:
    return {
        "uid": uid,
        "subject": subject,
        "from_": from_,
        "to_": "errors@local",
        "date_ts": ts(date) if date is not None else None,
        "size": size,
        "body": body,
        "is_read": is_read,
    }


def mb(
    login: str,
    *,
    role: str = "inbox",
    title: str = "",
    in_feeds: bool = True,
) -> MailboxConfig:
    return MailboxConfig(login=login, role=role, title=title, in_feeds=in_feeds)


def seed(store: MessageStore) -> None:
    """Three messages of 'errors': u1 old, u2 read, u3 fresh."""
    store.upsert_messages(
        "errors",
        [
            msg(
                "u1",
                subject="Ошибка принтера",
                from_="printer@local",
                date=D1,
                size=100,
                body="Тонер закончился",
            ),
            msg(
                "u2",
                subject="Отчёт за сутки",
                from_="stats@local",
                date=D2,
                size=200,
                is_read=True,
            ),
            msg(
                "u3",
                subject="Предупреждение",
                from_="lazurit@local",
                date=D3,
                size=50,
                body="Сбой датчика",
            ),
        ],
    )


# -- one feed: rows, sorting, filters -------------------------------------


def test_feed_rows_from_storage(store: MessageStore):
    seed(store)
    feed = FeedModel([mb("errors", role="errors")], store, now=lambda: NOW)

    feed.refresh()
    rows = feed.rows

    assert [r.uid for r in rows] == ["u3", "u2", "u1"]  # newest first
    u3 = rows[0]
    assert u3.mailbox == "errors"
    assert u3.subject == "Предупреждение"
    assert u3.from_ == "lazurit@local"
    assert u3.size == 50
    assert u3.is_read is False
    assert u3.date_dt == D3
    assert u3.role == "errors"
    assert feed.unread_count == 2
    assert feed.unread_by_mailbox() == {"errors": 2}
    assert feed.title == "errors"
    assert feed.is_summary is False


def test_feed_sort_columns(store: MessageStore):
    seed(store)
    feed = FeedModel([mb("errors")], store, now=lambda: NOW)
    feed.refresh()

    feed.sort_by("subject", descending=False)
    assert [r.uid for r in feed.rows] == ["u2", "u1", "u3"]  # alpha: Отчёт, Ошибка, Предупреждение

    feed.sort_by("subject", descending=True)
    assert [r.uid for r in feed.rows] == ["u3", "u1", "u2"]

    feed.sort_by("size", descending=False)
    assert [r.uid for r in feed.rows] == ["u3", "u1", "u2"]

    feed.sort_by("from", descending=False)
    assert [r.uid for r in feed.rows] == ["u3", "u1", "u2"]  # lazurit, printer, stats

    # toggle on the same column flips the direction
    feed.sort_by("size", descending=False)
    feed.toggle_sort("size")
    assert [r.uid for r in feed.rows] == ["u2", "u1", "u3"]
    # switching to a new column keeps its default direction
    feed.toggle_sort("subject")
    assert [r.uid for r in feed.rows] == ["u2", "u1", "u3"]

    with pytest.raises(ValueError, match="column"):
        feed.sort_by("no_such_column")


def test_feed_filter_text(store: MessageStore):
    seed(store)
    feed = FeedModel([mb("errors")], store, now=lambda: NOW)

    feed.set_filter(text="ошибка")
    feed.refresh()
    assert [r.uid for r in feed.rows] == ["u1"]

    feed.set_filter(text="ОТЧЁТ")  # case-insensitive, Cyrillic
    feed.refresh()
    assert [r.uid for r in feed.rows] == ["u2"]

    feed.set_filter(text="нет такого текста")
    feed.refresh()
    assert feed.rows == []


def test_feed_filter_period(store: MessageStore):
    seed(store)
    feed = FeedModel([mb("errors")], store, now=lambda: NOW)
    feed.refresh()
    assert [r.uid for r in feed.rows] == ["u3", "u2", "u1"]  # all

    feed.set_filter(period=PERIOD_TODAY)  # from 2026-12-05 00:00
    feed.refresh()
    assert [r.uid for r in feed.rows] == ["u3"]

    feed.set_filter(period=PERIOD_WEEK)  # 7 days back from NOW
    feed.refresh()
    assert [r.uid for r in feed.rows] == ["u3", "u2", "u1"]

    feed.set_filter(period=PERIOD_ALL)
    feed.refresh()
    assert [r.uid for r in feed.rows] == ["u3", "u2", "u1"]

    with pytest.raises(ValueError, match="period"):
        feed.set_filter(period="yesterday")


def test_summary_feed_combines_mailboxes(store: MessageStore):
    seed(store)
    store.upsert_messages("lazurit", [msg("z1", subject="Предупр. Лазурит", date=D3, size=10)])

    feed = FeedModel(
        [mb("errors", role="errors", title="Общий лог ошибок"), mb("lazurit", role="warnings")],
        store,
        now=lambda: NOW,
    )
    feed.refresh()

    assert feed.is_summary is True
    assert feed.title.startswith("Сводная: ")
    assert feed.unread_count == 3  # u1, u3 of errors + z1 of lazurit
    # rows of both mailboxes are merged, newest first, mailbox column differs
    uids = [(r.mailbox, r.uid) for r in feed.rows]
    assert ("lazurit", "z1") in uids
    assert ("errors", "u3") in uids
    assert [r.mailbox for r in feed.rows if r.uid == "u1"] == ["errors"]
    # per-mailbox unread counters
    assert feed.unread_by_mailbox() == {"errors": 2, "lazurit": 1}
    # the row lookup works for both mailboxes
    assert feed.row("lazurit", "z1") is not None
    assert feed.row("errors", "z1") is None


# -- slot distribution -----------------------------------------------------


def test_grid_two_selected_fill_four_slots():
    boxes = [mb("errors"), mb("lazurit"), mb("stats", in_feeds=False), mb("inbox", in_feeds=False)]
    assignments = FeedGrid(boxes, slots=4).distribute()

    assert len(assignments) == 4
    assert [a.mailboxes[0].login for a in assignments[:2]] == ["errors", "lazurit"]
    assert assignments[2].is_empty and assignments[3].is_empty
    assert not any(a.is_summary for a in assignments)
    # unselected mailboxes never appear
    assert all(
        m.login not in ("stats", "inbox") for a in assignments for m in a.mailboxes
    )


def test_grid_surplus_goes_to_summary_slot():
    boxes = [mb(f"box{i}") for i in range(6)]
    assignments = FeedGrid(boxes, slots=4).distribute()

    assert len(assignments) == 4
    assert [a.mailboxes[0].login for a in assignments[:3]] == ["box0", "box1", "box2"]
    last = assignments[3]
    assert last.is_summary is True
    assert [m.login for m in last.mailboxes] == ["box3", "box4", "box5"]


def test_grid_slots_1_and_2():
    boxes = [mb(f"box{i}") for i in range(5)]

    two = FeedGrid(boxes, slots=2).distribute()
    assert [a.mailboxes[0].login for a in two[:1]] == ["box0"]
    assert two[1].is_summary is True
    assert [m.login for m in two[1].mailboxes] == ["box1", "box2", "box3", "box4"]

    one = FeedGrid(boxes, slots=1).distribute()
    assert len(one) == 1
    assert one[0].is_summary is True
    assert [m.login for m in one[0].mailboxes] == [f"box{i}" for i in range(5)]

    # any count 1..12 is allowed now (appearance settings); 13 is not
    three = FeedGrid(boxes, slots=3).distribute()
    assert len(three) == 3
    with pytest.raises(ValueError, match="slot count"):
        FeedGrid(boxes, slots=13)


# -- board: counters after a new fetch, status text ------------------------


def test_board_counters_after_new_fetch(store: MessageStore):
    seed(store)
    store.upsert_messages("lazurit", [msg("z1", subject="Предупр. Лазурит", date=D3, size=10)])

    board = FeedBoard(
        [mb("errors", role="errors", title="Общий лог ошибок"), mb("lazurit", role="warnings")],
        store,
        slots=4,
        now=lambda: NOW,
    )
    board.refresh_all()

    # first refresh: nothing is "new", unread counted per mailbox
    assert board.new_by_mailbox() == {}
    assert board.unread_by_mailbox() == {"errors": 2, "lazurit": 1}
    assert board.status_text() == "новых писем нет"

    # a background fetch stores one more unread message in 'errors'
    store.upsert_messages("errors", [msg("u4", subject="Ошибка сканера", date=D3, size=70)])
    board.refresh_all()

    assert board.new_by_mailbox() == {"errors": 1}
    assert board.unread_by_mailbox() == {"errors": 3, "lazurit": 1}
    assert board.status_text() == "новых писем: errors - 1"

    # the new row is marked and sorted to the top
    feed = next(f for f in board.feeds if not f.is_summary and f.mailboxes[0].login == "errors")
    top = feed.rows[0]
    assert (top.uid, top.is_new) == ("u4", True)
    assert all(not r.is_new for r in feed.rows[1:])


def test_board_slot_switch_redistributes(store: MessageStore):
    seed(store)
    boxes = [mb("errors"), mb("lazurit"), mb("stats")]
    board = FeedBoard(boxes, store, slots=4, now=lambda: NOW)
    board.refresh_all()
    assert len(board.feeds) == 4
    assert [f.mailboxes[0].login for f in board.feeds[:3]] == ["errors", "lazurit", "stats"]
    assert board.feeds[3].rows == []

    board.set_slot_count(2)
    board.refresh_all()
    assert len(board.feeds) == 2
    assert board.feeds[0].mailboxes[0].login == "errors"
    assert board.feeds[1].is_summary is True
    assert [m.login for m in board.feeds[1].mailboxes] == ["lazurit", "stats"]

    board.set_slot_count(1)
    board.refresh_all()
    assert len(board.feeds) == 1
    assert [m.login for m in board.feeds[0].mailboxes] == ["errors", "lazurit", "stats"]


def test_role_colors():
    assert role_color("errors") is not None
    assert role_color("warnings") is not None
    assert role_color("stats") is not None
    assert role_color("custom") is not None
    assert role_color("inbox") is None  # plain mail has no tint
    for color in (role_color("errors"), role_color("warnings")):
        assert len(color) == 4  # RGBA
