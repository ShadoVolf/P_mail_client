"""Tests for p_mail_client.storage (local SQLite cache)."""

from __future__ import annotations

from datetime import datetime, timezone
from pathlib import Path

import pytest

from p_mail_client.net.models import ClientMessage
from p_mail_client.storage import MessageStore, StorageError

D1 = datetime(2026, 12, 3, 10, 0, tzinfo=timezone.utc)
D2 = datetime(2026, 12, 4, 15, 30, tzinfo=timezone.utc)
D3 = datetime(2026, 12, 5, 8, 45, tzinfo=timezone.utc)
NOW = datetime(2026, 12, 5, 12, 0, tzinfo=timezone.utc)
OLD = datetime(2026, 11, 20, 9, 0, tzinfo=timezone.utc)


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
    to_: str = "",
    date: datetime | None = None,
    size: int = 100,
    body: str = "",
    category: str = "",
    severity: str = "",
    is_read: bool = False,
) -> dict:
    return {
        "uid": uid,
        "subject": subject,
        "from_": from_,
        "to_": to_,
        "date_ts": ts(date) if date is not None else None,
        "size": size,
        "body": body,
        "category": category,
        "severity": severity,
        "is_read": is_read,
    }


# -- schema, path, persistence ------------------------------------------------


def test_db_created_at_configured_path_and_reopen(tmp_path: Path):
    db = tmp_path / "nested" / "cache.db"
    store1 = MessageStore(db)
    assert db.is_file()
    store1.upsert_messages("errors", [msg("u1", subject="Первый")])
    store1.close()

    store2 = MessageStore(db)  # schema is recreated with IF NOT EXISTS
    rows = store2.get_messages("errors")
    assert len(rows) == 1
    assert rows[0]["subject"] == "Первый"
    store2.close()


# -- upsert --------------------------------------------------------------------


def test_upsert_no_duplicates(store: MessageStore):
    store.upsert_messages("errors", [msg("u1", subject="Первый", size=10)])
    store.upsert_messages("errors", [msg("u1", subject="Первый (обновлён)", size=20)])

    rows = store.get_messages("errors")
    assert len(rows) == 1
    assert rows[0]["uid"] == "u1"
    assert rows[0]["subject"] == "Первый (обновлён)"
    assert rows[0]["size"] == 20


def test_upsert_preserves_read_state(store: MessageStore):
    store.upsert_messages("errors", [msg("u1", subject="Первый")])
    assert store.mark_read("errors", "u1") == 1

    store.upsert_messages("errors", [msg("u1", subject="Первый", size=10)])
    rows = store.get_messages("errors")
    assert len(rows) == 1
    assert rows[0]["is_read"] is True


def test_mailbox_login_normalized(store: MessageStore):
    store.upsert_messages("ERRORS", [msg("u1", subject="Первый")])
    assert len(store.get_messages("errors")) == 1
    assert len(store.get_messages("Errors")) == 1


def test_empty_uid_raises(store: MessageStore):
    with pytest.raises(StorageError, match="uid"):
        store.upsert_messages("errors", [msg("  ")])


def test_client_message_integration(store: MessageStore):
    raw = b"From: a@local\r\nTo: errors@local\r\nSubject: t\r\n\r\nbody"
    message = ClientMessage(
        number=1,
        uid="cm1",
        size=len(raw),
        from_="a@local",
        to="errors@local",
        subject="Тема письма",
        date=D2.strftime("%a, %d %b %Y %H:%M:%S +0000"),
        date_dt=D2,
        body="тело письма",
        raw=raw,
    )
    assert store.upsert_messages("errors", [message]) == 1

    rows = store.get_messages("errors")
    assert len(rows) == 1
    row = rows[0]
    assert row["uid"] == "cm1"
    assert row["from_"] == "a@local"
    assert row["to_"] == "errors@local"
    assert row["subject"] == "Тема письма"
    assert row["body"] == "тело письма"
    assert row["size"] == len(raw)
    assert row["date_ts"] == pytest.approx(ts(D2))
    assert row["is_read"] is False


# -- filters -------------------------------------------------------------------


@pytest.fixture()
def filtered_store(store: MessageStore) -> MessageStore:
    store.upsert_messages(
        "errors",
        [
            msg(
                "u1",
                subject="Ошибка принтера",
                from_="printer@local",
                to_="errors@local",
                date=D1,
                size=100,
                body="Тонер закончился",
                category="errors",
                severity="critical",
            ),
            msg(
                "u2",
                subject="Отчёт за сутки",
                from_="stats@local",
                to_="errors@local",
                date=D2,
                size=200,
                body="Отчёт во вложении",
                category="stats",
                is_read=True,
            ),
            msg(
                "u3",
                subject="Предупреждение",
                from_="lazurit@local",
                to_="errors@local",
                date=D3,
                size=50,
                body="Лазурит: сбой датчика температуры",
                category="warnings",
                severity="warning",
            ),
        ],
    )
    return store


def test_filters_text(filtered_store: MessageStore):
    # Cyrillic case folding must work in both directions.
    assert [r["uid"] for r in filtered_store.get_messages("errors", text="ошибка")] == ["u1"]
    assert [r["uid"] for r in filtered_store.get_messages("errors", text="ОШИБКА")] == ["u1"]
    assert [r["uid"] for r in filtered_store.get_messages("errors", text="лазурит")] == ["u3"]
    assert [r["uid"] for r in filtered_store.get_messages("errors", text="stats@local")] == ["u2"]
    assert filtered_store.get_messages("errors", text="нет такого текста") == []


def test_filters_period(filtered_store: MessageStore):
    assert [r["uid"] for r in filtered_store.get_messages("errors", date_from=ts(D2))] == ["u3", "u2"]
    assert [r["uid"] for r in filtered_store.get_messages("errors", date_to=ts(D1))] == ["u1"]
    assert (
        filtered_store.get_messages("errors", date_from=ts(D2), date_to=ts(D2) + 60)[0]["uid"]
        == "u2"
    )


def test_filters_category_and_read(filtered_store: MessageStore):
    assert [r["uid"] for r in filtered_store.get_messages("errors", category="warnings")] == ["u3"]
    assert [r["uid"] for r in filtered_store.get_messages("errors", severity="critical")] == ["u1"]
    assert [r["uid"] for r in filtered_store.get_messages("errors", is_read=True)] == ["u2"]
    assert [r["uid"] for r in filtered_store.get_messages("errors", is_read=False)] == ["u1", "u3"]


def test_filters_combined_and_limit(filtered_store: MessageStore):
    rows = filtered_store.get_messages("errors", category="errors", text="принтер")
    assert [r["uid"] for r in rows] == ["u1"]

    all_uids = [r["uid"] for r in filtered_store.get_messages("errors")]
    assert all_uids == ["u3", "u2", "u1"]  # newest first
    page = filtered_store.get_messages("errors", limit=2, offset=1)
    assert [r["uid"] for r in page] == all_uids[1:3]


def test_message_without_date_stored_but_out_of_stats(store: MessageStore):
    store.upsert_messages("errors", [msg("u1", subject="Без даты", size=10)])

    assert len(store.get_messages("errors")) == 1
    assert len(store.get_messages("errors", date_from=ts(D1))) == 0
    stats = store.get_stats("errors", days=3, now=NOW)
    assert stats["total_count"] == 0


# -- statistics ----------------------------------------------------------------


@pytest.fixture()
def stats_store(store: MessageStore) -> MessageStore:
    store.upsert_messages(
        "errors",
        [
            msg("u1", from_="printer@local", date=D1, size=100, category="errors", is_read=True),
            msg("u2", from_="printer@local", date=D1, size=300, category="errors", is_read=True),
            msg("u3", from_="lazurit@local", date=D2, size=50, category="warnings", is_read=True),
            msg("u4", from_="other@local", date=D3, size=250, category="stats", is_read=False),
            # Outside the 3-day window: must not be counted.
            msg("u5", from_="printer@local", date=OLD, size=9999, category="errors", is_read=True),
        ],
    )
    return store


def test_stats_totals_by_day_categories(stats_store: MessageStore):
    stats = stats_store.get_stats("errors", days=3, now=NOW)

    assert stats["mailbox"] == "errors"
    assert stats["total_count"] == 4
    assert stats["total_size"] == 100 + 300 + 50 + 250
    assert stats["unread"] == 1

    assert [(d["date"], d["count"], d["bytes"]) for d in stats["by_day"]] == [
        ("2026-12-03", 2, 400),
        ("2026-12-04", 1, 50),
        ("2026-12-05", 1, 250),
    ]
    assert stats["avg_per_day_count"] == pytest.approx(4 / 3, abs=0.01)
    assert stats["avg_per_day_bytes"] == pytest.approx(700 / 3, abs=0.01)

    assert [(c["category"], c["count"], c["bytes"], c["share"]) for c in stats["categories"]] == [
        ("errors", 2, 400, 0.5),
        ("stats", 1, 250, 0.25),
        ("warnings", 1, 50, 0.25),
    ]


def test_stats_window_covers_all_days(stats_store: MessageStore):
    stats = stats_store.get_stats("errors", days=7, now=NOW)
    assert len(stats["by_day"]) == 7
    assert stats["by_day"][0]["date"] == "2026-11-29"
    assert stats["by_day"][-1]["date"] == "2026-12-05"
    assert stats["by_day"][0]["count"] == 0


def test_stats_invalid_days(store: MessageStore):
    with pytest.raises(StorageError, match="days"):
        store.get_stats("errors", days=0)


def test_top_senders(stats_store: MessageStore):
    top = stats_store.top_senders("errors", days=3, now=NOW)
    assert [(s["from_"], s["count"], s["bytes"], s["share"]) for s in top] == [
        ("printer@local", 2, 400, 0.5),
        ("other@local", 1, 250, 0.25),
        ("lazurit@local", 1, 50, 0.25),
    ]

    top2 = stats_store.top_senders("errors", days=3, limit=1, now=NOW)
    assert len(top2) == 1
    assert top2[0]["from_"] == "printer@local"


# -- local cache removal -------------------------------------------------------


def test_remove_local_scope(store: MessageStore):
    store.upsert_messages("errors", [msg("u1"), msg("u2")])
    store.upsert_messages("stats", [msg("s1")])

    assert store.remove_local("errors", ["u1"]) == 1
    assert [r["uid"] for r in store.get_messages("errors")] == ["u2"]
    assert [r["uid"] for r in store.get_messages("stats")] == ["s1"]

    assert store.remove_local("stats") == 1  # whole mailbox cache
    assert store.get_messages("stats") == []
    assert [r["uid"] for r in store.get_messages("errors")] == ["u2"]  # untouched

    assert store.remove_local("errors") == 1
    assert store.get_messages("errors") == []


# -- fetch log / reply log -----------------------------------------------------


def test_fetch_log_and_last_fetch(store: MessageStore):
    store.log_fetch("errors", started_at=1000.0, duration_s=2.5, count=3)
    store.log_fetch("errors", started_at=2000.0, duration_s=1.0, count=0, error="connection refused")

    log = store.get_fetch_log("errors")
    assert len(log) == 2
    assert log[0]["started_at"] == 2000.0  # newest first
    assert log[0]["error"] == "connection refused"
    assert log[1]["count"] == 3
    assert log[1]["error"] == ""

    last = store.last_fetch("errors")
    assert last is not None
    assert last["started_at"] == 2000.0
    assert last["duration_s"] == 1.0
    assert last["error"] == "connection refused"

    assert store.last_fetch("stats") is None
    assert store.get_fetch_log("stats") == []


def test_fetch_log_accepts_datetime(store: MessageStore):
    store.log_fetch("errors", started_at=D1, duration_s=0.5, count=1)
    last = store.last_fetch("errors")
    assert last is not None
    assert last["started_at"] == pytest.approx(ts(D1))


def test_reply_log(store: MessageStore):
    store.log_reply("errors", "u1", "Подтверждение", sent_at=3000.0, ok=True, detail="250 OK")
    store.log_reply("lazurit", "u9", "Шаблон Лазурит", sent_at=3100.0, ok=False, detail="535 bad password")

    replies = store.get_reply_log("errors")
    assert len(replies) == 1
    assert replies[0]["uid"] == "u1"
    assert replies[0]["template"] == "Подтверждение"
    assert replies[0]["sent_at"] == 3000.0
    assert replies[0]["ok"] is True
    assert replies[0]["detail"] == "250 OK"

    failed = store.get_reply_log("lazurit")[0]
    assert failed["ok"] is False
    assert failed["detail"] == "535 bad password"

    assert store.get_reply_log("stats") == []
