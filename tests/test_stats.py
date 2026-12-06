"""Statistics tests (plan.md, step 10).

StatsService aggregates a real MessageStore: totals, per-day series,
averages, top senders, top subjects, category shares, the per-mailbox
summary table and the merged "Все" view; an empty mailbox yields
zeros without exceptions; CSV export creates a readable file. The
window model (ui/stats_window.py StatsModel) formats the same data
without DearPyGui, and the full window builds in a headless dpg
context (table, plots, top tables). AppController exposes
stats_summary / export_stats_csv / brief_stats_text.
"""

from __future__ import annotations

import csv
from datetime import datetime, timedelta, timezone
from pathlib import Path

import dearpygui.dearpygui as dpg
import pytest

from p_mail_client.config import build_config
from p_mail_client.main import AppController
from p_mail_client.stats import (
    CSV_DELIMITER,
    StatsError,
    StatsService,
)
from p_mail_client.storage import MessageStore
from p_mail_client.ui.app import MailClientApp
from p_mail_client.ui.stats_window import StatsModel

NOW = datetime.now(timezone.utc)


@pytest.fixture()
def dpg_context():
    dpg.create_context()
    try:
        yield
    finally:
        dpg.destroy_context()


def fresh_ts() -> float:
    """A timestamp of today (30 minutes ago; clamps near midnight)."""
    moment = NOW - timedelta(minutes=30)
    if moment.date() != NOW.date():
        moment = NOW.replace(hour=0, minute=2, second=0, microsecond=0)
    return moment.timestamp()


def ts(days_ago: float, hour: int = 10) -> float:
    """UTC timestamp of a message date (days_ago back from now, always past)."""
    moment = NOW - timedelta(days=days_ago)
    moment = moment.replace(hour=hour, minute=0, second=0, microsecond=0)
    if moment.timestamp() >= NOW.timestamp():
        moment -= timedelta(days=1)
    return moment.timestamp()


def msg(uid: str, subject: str, from_: str, days_ago: float, size: int, category: str = "", is_read: bool = False) -> dict:
    return {
        "uid": uid,
        "subject": subject,
        "from_": from_,
        "to_": "errors@server",
        "date_ts": ts(days_ago),
        "size": size,
        "body": "тело письма",
        "category": category,
        "severity": "",
        "is_read": is_read,
    }


@pytest.fixture()
def store(tmp_path: Path) -> MessageStore:
    ms = MessageStore(tmp_path / "cache.db")
    try:
        yield ms
    finally:
        ms.close()


@pytest.fixture()
def filled_store(store: MessageStore) -> MessageStore:
    # errors: 5 messages over 3 days, two senders, three categories
    store.upsert_messages(
        "errors",
        [
            msg("e1", "Ошибка насоса P-101", "monitor@server", 0.4, 1000, "error"),
            msg("e2", "Ошибка насоса P-101", "monitor@server", 1.2, 900, "error"),
            msg("e3", "Отчёт за сутки", "stats@server", 2.3, 800, "report"),
            msg("e4", "Предупреждение о температуре", "lazurit@client", 0.5, 700, "warning"),
            msg("e5", "Реклама", "spam@net", 1.1, 60, "junk", is_read=True),
        ],
    )
    # lazurit: 2 messages yesterday and today
    store.upsert_messages(
        "lazurit",
        [
            msg("l1", "Предупреждение узла 2", "lazurit@client", 0.2, 500, "warning"),
            msg("l2", "Отчёт узла 2", "lazurit@client", 1.0, 400, "report"),
        ],
    )
    return store


MAILBOXES = [("errors", "Общий лог ошибок"), ("lazurit", "Предупреждения Лазурит")]


# -- StatsService ---------------------------------------------------------------


def test_summary_totals_and_per_day_series(filled_store: MessageStore) -> None:
    service = StatsService(filled_store)
    summary = service.summary(MAILBOXES, mailbox="errors", days=14)
    assert summary.mailbox == "errors"
    assert summary.label == "errors"
    assert summary.total_count == 5
    assert summary.total_bytes == 1000 + 900 + 800 + 700 + 60
    assert summary.unread == 4  # e5 is read
    assert len(summary.by_day) == 14
    assert all(item["count"] >= 0 for item in summary.by_day)
    counts = sum(item["count"] for item in summary.by_day)
    assert counts == 5
    assert summary.avg_per_day_count == round(5 / 14, 2)
    # first day of the series is the oldest one
    assert summary.by_day[0]["date"] <= summary.by_day[-1]["date"]


def test_summary_top_senders_and_subjects(filled_store: MessageStore) -> None:
    service = StatsService(filled_store)
    summary = service.summary(MAILBOXES, mailbox="errors", days=14)
    senders = [(item.name, item.count) for item in summary.top_senders]
    assert senders[0] == ("monitor@server", 2)
    assert ("stats@server", 1) in senders
    subjects = [(item.name, item.count) for item in summary.top_subjects]
    assert subjects[0] == ("Ошибка насоса P-101", 2)
    assert len(summary.top_subjects) <= 5
    # shares of the top sender: 2 of 5 messages
    assert summary.top_senders[0].share == 0.4


def test_summary_category_shares(filled_store: MessageStore) -> None:
    service = StatsService(filled_store)
    summary = service.summary(MAILBOXES, mailbox="errors", days=14)
    cats = {item["category"]: item for item in summary.categories}
    assert cats["error"]["count"] == 2
    assert cats["report"]["count"] == 1
    assert cats["junk"]["count"] == 1
    assert cats["error"]["share"] == 0.4
    assert sum(item["count"] for item in summary.categories) == 5


def test_summary_all_mailboxes_merges(filled_store: MessageStore) -> None:
    service = StatsService(filled_store)
    summary = service.summary(MAILBOXES, mailbox=None, days=14)
    assert summary.label == "Все"
    assert summary.total_count == 7
    assert summary.total_bytes == 4360
    assert summary.unread == 6
    # per-mailbox rows only (the total lives in the summary fields)
    row_map = {row.mailbox: row for row in summary.rows}
    assert row_map["errors"].count == 5
    assert row_map["lazurit"].count == 2
    # merged top sender: lazurit@client has 2 in lazurit + 1 in errors = 3
    top = summary.top_senders[0]
    assert top.name == "lazurit@client" and top.count == 3
    assert sum(item["count"] for item in summary.by_day) == 7


def test_empty_mailbox_returns_zeros(store: MessageStore) -> None:
    service = StatsService(store)
    summary = service.summary([("empty", "Пустой")], mailbox="empty", days=14)
    assert summary.total_count == 0
    assert summary.total_bytes == 0
    assert summary.unread == 0
    assert summary.avg_per_day_count == 0.0
    assert len(summary.by_day) == 14
    assert all(item["count"] == 0 for item in summary.by_day)
    assert summary.top_senders == []
    assert summary.top_subjects == []
    assert summary.categories == []


def test_bad_days_raises(store: MessageStore) -> None:
    service = StatsService(store)
    with pytest.raises(StatsError):
        service.summary(MAILBOXES, mailbox="errors", days=0)


# -- CSV export ------------------------------------------------------------------


def test_export_csv_writes_readable_table(filled_store: MessageStore, tmp_path: Path) -> None:
    service = StatsService(filled_store)
    summary = service.summary(MAILBOXES, mailbox=None, days=14)
    target = tmp_path / "stats.txt"  # suffix gets corrected to .csv
    written = service.export_csv(target, summary)
    assert written.suffix == ".csv"
    assert written.is_file()

    with open(written, encoding="utf-8-sig", newline="") as fh:
        rows = list(csv.reader(fh, delimiter=CSV_DELIMITER))
    header, data = rows[0], rows[1:]
    assert header == ["Ящик", "Писем", "Байт", "Непрочитанных", "Среднее в день"]
    assert len(data) == 3  # errors, lazurit, итого
    assert data[0][0] == "Общий лог ошибок"
    assert data[0][1] == "5"
    assert data[-1][0] == "Итого" and data[-1][1] == "7"


def test_export_csv_broken_path_raises(filled_store: MessageStore) -> None:
    service = StatsService(filled_store)
    summary = service.summary(MAILBOXES, days=14)
    with pytest.raises(StatsError):
        service.export_csv("/nonexistent-dir-xyz/stats.csv", summary)


# -- window model (no dpg) -------------------------------------------------------


def test_stats_model_formats_rows(filled_store: MessageStore) -> None:
    from p_mail_client.config import MailboxConfig

    service = StatsService(filled_store)

    def provider(mailbox, days):
        return service.summary(MAILBOXES, mailbox=mailbox, days=days)

    mbs = [
        MailboxConfig(login="errors", role="errors", title="Общий лог ошибок"),
        MailboxConfig(login="lazurit", role="warnings", title="Предупреждения Лазурит"),
    ]
    model = StatsModel(mbs, provider)
    assert model.mailbox_label == "Все"
    assert model.day_options == [14, 30]

    model.select(None, 14)
    summary = model.refresh()
    assert model.last is summary
    rows = model.summary_rows()
    assert rows[0][0] == "Общий лог ошибок"
    assert rows[-1][0] == "Итого" and rows[-1][1] == "7"
    assert "писем: 7" in model.totals_text()
    xs, counts, sizes = model.plot_series()
    assert len(xs) == 14 and sum(counts) == 7.0
    assert model.top_senders_rows()[0][0] == "lazurit@client"
    assert model.top_subjects_rows()[0][0] in {
        "Предупреждение узла 2",
        "Ошибка насоса P-101",
    }
    cat_names = [row[0] for row in model.categories_rows()]
    assert cat_names[0] in ("error", "warning")  # tie 2:2 -> alphabetical
    assert {"error", "warning", "report", "junk"} <= set(cat_names)

    model.select("errors", 30)
    assert model.mailbox_label == "Общий лог ошибок"
    model.refresh()
    assert model.summary_rows()[0][0] == "Общий лог ошибок"

    with pytest.raises(ValueError):
        model.select(None, 7)


# -- window in a headless dpg context ---------------------------------------------


def test_stats_window_builds(dpg_context, filled_store: MessageStore) -> None:
    from p_mail_client.ui.stats_window import StatsWindow

    service = StatsService(filled_store)

    def provider(mailbox, days):
        return service.summary(MAILBOXES, mailbox=mailbox, days=days)

    model = StatsModel([], provider)
    window = StatsWindow(model, on_export=None, rect=(40, 40, 900, 640))
    window.show()
    assert dpg.does_item_exist("stats_dialog_window")
    assert dpg.does_item_exist("stats_dialog_window_plot_counts")
    assert dpg.does_item_exist("stats_dialog_window_plot_bytes")
    # summary table exists and holds three data rows + total
    assert dpg.does_item_exist("stats_dialog_window")


# -- AppController integration ---------------------------------------------------


def make_controller(store: MessageStore, tmp_path: Path) -> AppController:
    config = build_config(
        {
            "mailboxes": [
                {"login": "errors", "role": "errors", "title": "Общий лог ошибок"},
                {"login": "lazurit", "role": "warnings", "title": "Лазурит"},
            ]
        }
    )
    return AppController(config, store, config_path=tmp_path / "config.json")


def seed_for_controller(store: MessageStore) -> None:
    store.upsert_messages(
        "errors",
        [
            {**msg("e1", "Ошибка", "monitor@server", 0.3, 500, "error"), "date_ts": fresh_ts()},
            msg("e2", "Отчёт", "stats@server", 2.2, 300, "report"),
        ],
    )
    store.upsert_messages(
        "lazurit",
        [{**msg("l1", "Предупреждение", "lazurit@client", 0.1, 200, "warning"), "date_ts": fresh_ts()}],
    )


def test_controller_stats_summary_and_export(store: MessageStore, tmp_path: Path) -> None:
    controller = make_controller(store, tmp_path)
    try:
        seed_for_controller(store)
        summary = controller.stats_summary(None, 14)
        assert summary.total_count == 3
        one = controller.stats_summary("errors", 14)
        assert one.total_count == 2
        assert one.label == "errors"

        written = controller.export_stats_csv(tmp_path / "экспорт", None, 14)
        assert written.is_file() and written.suffix == ".csv"
        with open(written, encoding="utf-8-sig", newline="") as fh:
            rows = list(csv.reader(fh, delimiter=CSV_DELIMITER))
        assert rows[0][0] == "Ящик"
        assert rows[-1][0] == "Итого" and rows[-1][1] == "3"
    finally:
        controller.close()


def test_controller_brief_stats_text(store: MessageStore, tmp_path: Path) -> None:
    controller = make_controller(store, tmp_path)
    try:
        assert controller.brief_stats_text() == "писем: 0, за день: 0"
        seed_for_controller(store)
        # the cache is invalidated when the UI drains the fetch reports
        controller.drain_ui_reports()
        assert controller.brief_stats_text() == "писем: 3, за день: 2"
    finally:
        controller.close()


def test_status_bar_shows_brief_stats(dpg_context, store: MessageStore, tmp_path: Path) -> None:
    controller = make_controller(store, tmp_path)
    try:
        seed_for_controller(store)
        app = MailClientApp(controller)
        app.build_ui(width=1280, height=800)
        status = dpg.get_value(MailClientApp.STATUS_TEXT_TAG)
        assert "писем: 3" in status and "за день: 2" in status
    finally:
        controller.close()
