"""Tests for UI redesign, explicit mailbox-to-slot assignment, non-overlapping layout and bug fixes."""

from __future__ import annotations

import inspect
import json
import time
from pathlib import Path

import dearpygui.dearpygui as dpg
import pytest

from p_mail_client.cleaner import CleanupReport
from p_mail_client.config import ConfigError, MailboxConfig, build_config, load_config
from p_mail_client.main import AppController
from p_mail_client.storage import MessageStore
from p_mail_client.ui import layout
from p_mail_client.ui.app import MailClientApp
from p_mail_client.ui.cleanup_window import CleanupModel, CleanupWindow
from p_mail_client.ui.feeds import FeedBoard, FeedModel
from p_mail_client.ui.settings_window import (
    SettingsWindow,
    config_to_form_dict,
)
from p_mail_client.ui.slots_window import SLOTS_WINDOW_TAG, SlotsWindow
from p_mail_client.ui.stats_window import StatsModel, StatsWindow


@pytest.fixture
def dpg_context():
    dpg.create_context()
    try:
        yield
    finally:
        dpg.destroy_context()


def _item_rect(tag: str) -> layout.Rect:
    pos = dpg.get_item_pos(tag)
    w = int(dpg.get_item_width(tag))
    h = int(dpg.get_item_height(tag))
    return layout.Rect(x=int(pos[0]), y=int(pos[1]), width=w, height=h)


# ---------------------------------------------------------------------------
# 1. Config & FeedGrid / FeedBoard explicit slot assignments
# ---------------------------------------------------------------------------


def test_config_slot_assignments_parse_and_validate():
    cfg = build_config(
        {
            "appearance": {
                "slots": 4,
                "slot_assignments": [
                    ["Errors", "errors", "  warnings  "],
                    [],
                    ["lazurit"],
                ],
            }
        }
    )
    assert cfg.appearance.slots == 4
    assert cfg.appearance.slot_assignments == [
        ["errors", "warnings"],
        [],
        ["lazurit"],
    ]

    with pytest.raises(ConfigError):
        build_config({"appearance": {"slot_assignments": ["not_a_list"]}})


def test_feed_grid_and_board_explicit_assignments(tmp_path: Path):
    store = MessageStore(tmp_path / "cache.db")
    try:
        boxes = [
            MailboxConfig(login="errors", role="errors", title="Ошибки", in_feeds=True),
            MailboxConfig(login="warn", role="warnings", title="Предупреждения", in_feeds=True),
            MailboxConfig(login="stats", role="stats", title="Отчёты", in_feeds=False),
        ]
        now = int(time.time())
        store.upsert_messages(
            "errors",
            [{"uid": "e1", "from_": "a@x", "subject": "Err 1", "date_ts": now, "is_read": False, "size": 100}],
        )
        store.upsert_messages(
            "stats",
            [{"uid": "s1", "from_": "b@x", "subject": "Stat 1", "date_ts": now, "is_read": False, "size": 120}],
        )

        board = FeedBoard(
            boxes,
            store,
            slots=3,
            assignments=[["errors", "stats"], [], ["warn"]],
        )
        board.refresh_all()
        assert board.is_custom_assignments is True
        assert [len(f.mailboxes) for f in board.feeds] == [2, 0, 1]
        assert [m.login for m in board.feeds[0].mailboxes] == ["errors", "stats"]
        assert board.feeds[0].is_summary is True
        assert {r.uid for r in board.feeds[0].rows} == {"e1", "s1"}
        assert board.feeds[1].rows == []
        assert [m.login for m in board.feeds[2].mailboxes] == ["warn"]

        # Switch slot count trims cleanly without losing assignment mode
        board.set_slot_count(2)
        assert len(board.feeds) == 2
        assert board.is_custom_assignments is True

        # Reset back to auto mode
        board.set_assignments(None)
        assert board.is_custom_assignments is False
        assert [m.login for m in board.feeds[0].mailboxes] == ["errors"]
        assert [m.login for m in board.feeds[1].mailboxes] == ["warn"]
    finally:
        store.close()


# ---------------------------------------------------------------------------
# 2. Bug fix: FeedModel.refresh() filter toggle does not falsely mark is_new
# ---------------------------------------------------------------------------


def test_feed_model_refresh_filter_does_not_reset_known_keys(tmp_path: Path):
    store = MessageStore(tmp_path / "cache.db")
    try:
        mb = MailboxConfig(login="errors", role="errors", title="Ошибки", in_feeds=True)
        now = int(time.time())
        store.upsert_messages(
            "errors",
            [
                {"uid": "u1", "from_": "a@x", "subject": "Alpha error", "date_ts": now - 10, "is_read": False, "size": 50},
                {"uid": "u2", "from_": "b@x", "subject": "Beta notice", "date_ts": now - 5, "is_read": False, "size": 60},
            ],
        )
        feed = FeedModel([mb], store)
        feed.refresh()
        assert all(not r.is_new for r in feed.rows)

        # Apply text filter showing only "Alpha" -> u2 is hidden by filter
        feed.set_filter(text="Alpha")
        feed.refresh()
        assert [r.uid for r in feed.rows] == ["u1"]

        # Clear text filter -> u2 must NOT falsely appear as is_new!
        feed.set_filter(text="")
        feed.refresh()
        assert {r.uid for r in feed.rows} == {"u1", "u2"}
        assert all(not r.is_new for r in feed.rows)
    finally:
        store.close()


# ---------------------------------------------------------------------------
# 3. AppController slot assignment & persistence
# ---------------------------------------------------------------------------


def test_controller_slot_assignments_persist_and_sync(tmp_path: Path):
    cfg = build_config(
        {
            "mailboxes": [
                {"login": "errors", "role": "errors", "title": "Ошибки", "in_feeds": True},
                {"login": "warn", "role": "warnings", "title": "Варнинги", "in_feeds": False},
            ],
            "appearance": {"slots": 2},
        }
    )
    cfg_path = tmp_path / "config.json"
    store = MessageStore(tmp_path / "cache.db")
    try:
        ctrl = AppController(cfg, store, config_path=cfg_path)
        # Assign previously hidden 'warn' into slot 2 -> in_feeds syncs to True
        ctrl.assign_slot(1, ["warn"])
        assert ctrl.config.appearance.slot_assignments == [["errors"], ["warn"]]
        assert ctrl.config.mailbox("warn").in_feeds is True

        reloaded = load_config(cfg_path)
        assert reloaded.appearance.slot_assignments == [["errors"], ["warn"]]

        # Reset back to auto
        ctrl.reset_slot_assignments()
        assert ctrl.config.appearance.slot_assignments == []
        assert json.loads(cfg_path.read_text(encoding="utf-8"))["appearance"]["slot_assignments"] == []
    finally:
        store.close()


# ---------------------------------------------------------------------------
# 4. SlotsWindow & SettingsWindow & CleanupWindow & StatsWindow UI checks
# ---------------------------------------------------------------------------


def test_slots_window_builds_and_applies_assignments(dpg_context):
    boxes = [
        MailboxConfig(login="errors", role="errors", title="Ошибки", in_feeds=True),
        MailboxConfig(login="warn", role="warnings", title="Предупреждения", in_feeds=True),
    ]
    applied: list[tuple[int, list[list[str]]]] = []
    win = SlotsWindow(
        boxes,
        slots=2,
        assignments=[["errors"], ["warn"]],
        on_apply=lambda s, a: applied.append((s, a)),
    )
    win.show()
    assert dpg.does_item_exist(SLOTS_WINDOW_TAG)

    # Toggle 'errors' into slot 2 (summary slot) and click apply
    dpg.set_value(win._checkboxes[1]["errors"], True)
    win._on_checkbox_toggled(1)
    assert win._assignments[1] == ["errors", "warn"]
    win._on_save_clicked()
    assert applied == [(2, [["errors"], ["errors", "warn"]])]


def test_main_app_layout_non_overlapping_and_slot_assignment(dpg_context, tmp_path: Path):
    cfg = build_config(
        {
            "mailboxes": [
                {"login": "errors", "role": "errors", "title": "Ошибки", "in_feeds": True},
                {"login": "warn", "role": "warnings", "title": "Предупреждения", "in_feeds": True},
                {"login": "inbox", "role": "inbox", "title": "Основной", "in_feeds": True},
                {"login": "stats", "role": "stats", "title": "Отчёты", "in_feeds": True},
            ],
            "appearance": {"slots": 4},
        }
    )
    store = MessageStore(tmp_path / "cache.db")
    try:
        ctrl = AppController(cfg, store, config_path=tmp_path / "config.json")
        app = MailClientApp(ctrl)
        app.build_ui(width=1280, height=800)

        for slots in (1, 2, 4, 6):
            app._set_slot_count(slots)
            app.apply_layout(1280, 800)
            rects = [
                _item_rect(MailClientApp.MAIN_PANEL_TAG),
                _item_rect(MailClientApp.STATUS_BOX_TAG),
                *[_item_rect(f"feeds_slot_{i}") for i in range(slots)],
            ]
            for r in rects:
                assert r.x >= 0
                assert r.y >= 28
                assert r.right <= 1280
                assert r.bottom <= 800
            for i in range(len(rects)):
                for j in range(i + 1, len(rects)):
                    assert not rects[i].intersects(rects[j]), (
                        f"Overlap for slots={slots}: {rects[i]} vs {rects[j]}"
                    )

        # Assign specific mailboxes to slot 1 via callback
        app._on_assign_slot(0, ["errors", "warn"])
        assert [m.login for m in app._feed_board.feeds[0].mailboxes] == ["errors", "warn"]

        # Resize viewport narrower -> adaptive toolbar & table rebuild cleanly
        app.apply_layout(980, 680)
        assert dpg.does_item_exist("feeds_slot_0")
        assert dpg.does_item_exist("feeds_table_0")
    finally:
        store.close()


def test_stats_cleanup_and_settings_window_bounds(dpg_context, tmp_path: Path):
    boxes = [
        MailboxConfig(login="errors", role="errors", title="Ошибки", in_feeds=True),
        MailboxConfig(login="warn", role="warnings", title="Предупреждения", in_feeds=True),
    ]
    store = MessageStore(tmp_path / "cache.db")
    try:
        from p_mail_client.stats import StatsService

        svc = StatsService(store)
        s_model = StatsModel(
            boxes,
            lambda mb, d: svc.summary([(b.login, b.title) for b in boxes], mailbox=mb, days=d),
        )
        s_win = StatsWindow(s_model, rect=(20, 40, 820, 600))
        s_win.show()
        w_left = int(dpg.get_item_width("stats_dialog_window_top_senders_box"))
        w_right = int(dpg.get_item_width("stats_dialog_window_top_subjects_box"))
        assert w_left + w_right <= 820

        # Cleanup select-all / clear-all controls
        c_model = CleanupModel(
            boxes,
            lambda logins, days, keep, dry: [CleanupReport(mailbox=l) for l in logins],
        )
        c_win = CleanupWindow(c_model, rect=(20, 40, 560, 480))
        c_win.show()
        c_win._set_all_mailboxes(False)
        assert c_model.selected_logins == []
        c_win._set_all_mailboxes(True)
        assert c_model.selected_logins == ["errors", "warn"]

        # SettingsWindow slot_assignments roundtrip & cleanup of removed mailbox
        cfg = build_config(
            {
                "mailboxes": [
                    {"login": "errors", "role": "errors", "in_feeds": True},
                    {"login": "gone", "role": "inbox", "in_feeds": True},
                ],
                "appearance": {"slots": 2, "slot_assignments": [["errors"], ["gone"]]},
            }
        )
        form = config_to_form_dict(cfg)
        assert form["appearance"]["slot_assignments"] == [["errors"], ["gone"]]
        saved: list = []
        sw = SettingsWindow(cfg, on_save=saved.append)
        sw.show()
        # Simulate user removing 'gone' row via the UI delete action before saving
        sw._remove_mailbox(1)
        collected = sw.collect_form_dict()
        assert collected["appearance"]["slot_assignments"] == [["errors"], []]
    finally:
        store.close()


def _dpg_positional_argcount(callback) -> int:
    """How many positional args DearPyGui fills for this callback.

    Mirrors mvCallbackRegistry.cpp: DPG counts the callback's positional
    parameters (co_argcount, one less for bound methods) and fills them in
    order with sender, app_data, user_data.
    """
    params = inspect.signature(callback).parameters.values()
    return sum(
        1
        for p in params
        if p.kind
        in (inspect.Parameter.POSITIONAL_ONLY, inspect.Parameter.POSITIONAL_OR_KEYWORD)
    )


def _buttons_under(tag) -> list:
    found = []
    for slot in (0, 1):
        for child in dpg.get_item_children(tag, slot) or []:
            if str(dpg.get_item_type(child)).endswith("mvButton"):
                found.append(child)
            found.extend(_buttons_under(child))
    return found


def test_mailbox_delete_button_works_under_dpg_binding(dpg_context):
    """Regression: 'Удалить' must remove the right row when DPG binds args.

    DearPyGui passes callback arguments positionally (sender, app_data,
    user_data) according to co_argcount, so a captured-default third
    parameter received user_data=None and _remove_mailbox crashed with
    TypeError: '<=' not supported between instances of 'int' and 'NoneType'.
    Captured row data must therefore be keyword-only.
    """
    cfg = build_config(
        {
            "mailboxes": [
                {"login": "errors", "role": "errors", "in_feeds": True},
                {"login": "gone", "role": "inbox", "in_feeds": True},
                {"login": "extra", "role": "inbox", "in_feeds": False},
            ],
            "appearance": {"slots": 2},
        }
    )
    sw = SettingsWindow(cfg, on_save=lambda _d: None)
    sw.show()

    buttons = _buttons_under(sw._mailboxes_table_tag)
    assert len(buttons) == 3  # one 'Удалить' button per mailbox row

    # Click the middle row's button exactly the way DPG does: it fills the
    # callback's positional parameters with (sender, app_data, user_data).
    cb = dpg.get_item_callback(buttons[1])
    args = [0, None, None][: _dpg_positional_argcount(cb)]
    cb(*args)

    logins_after = [mb["login"] for mb in sw._mailboxes_data]
    assert logins_after == ["errors", "extra"]

    # The dialog must still be in a consistent state for saving.
    collected = sw.collect_form_dict()
    assert [mb["login"] for mb in collected["mailboxes"]] == ["errors", "extra"]
