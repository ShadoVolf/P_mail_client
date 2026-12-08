"""Tests for step 12: LLM client, classification, category in feeds, LLM window."""

from __future__ import annotations

import json
from datetime import datetime, timezone
from pathlib import Path

import dearpygui.dearpygui as dpg
import pytest

from p_mail_client.config import Config, MailboxConfig, build_config
from p_mail_client.llm.classify import (
    CATEGORIES,
    Classification,
    ClassificationError,
    build_user_text,
    classify_mailbox,
    classify_message,
    parse_response,
)
from p_mail_client.llm.client import LlmClient, LlmError
from p_mail_client.storage import MessageStore
from tests.llm_stub import DEFAULT_CLASSIFICATION, LlmStub


@pytest.fixture()
def llm_stub():
    stub = LlmStub()
    stub.start()
    try:
        yield stub
    finally:
        stub.stop()


def make_client(stub: LlmStub, **kwargs) -> LlmClient:
    return LlmClient(stub.base_url, "stub-model", **kwargs)


# -- LlmClient: healthcheck / chat --------------------------------------------------


def test_healthcheck_ok(llm_stub):
    client = make_client(llm_stub, timeout_seconds=5)
    text = client.healthcheck()
    assert "соединение установлено" in text
    assert "stub-model" in text
    assert len(llm_stub.models_requests) == 1


def test_healthcheck_not_200(llm_stub):
    llm_stub.mode = "http-error"
    client = make_client(llm_stub, timeout_seconds=5)
    with pytest.raises(LlmError, match="500"):
        client.healthcheck()


def test_healthcheck_timeout(llm_stub):
    llm_stub.mode = "slow"
    llm_stub.delay = 2.0
    client = make_client(llm_stub, timeout_seconds=0.3)
    with pytest.raises(LlmError, match="ожидания"):
        client.healthcheck()


def test_chat_returns_content(llm_stub):
    client = make_client(llm_stub, timeout_seconds=5)
    answer = client.chat([{"role": "user", "content": "ping"}])
    assert answer == llm_stub.chat_content


def test_chat_broken_json(llm_stub):
    llm_stub.mode = "bad-json"
    client = make_client(llm_stub, timeout_seconds=5)
    with pytest.raises(LlmError, match="JSON"):
        client.chat([{"role": "user", "content": "ping"}])


def test_llm_error_never_contains_api_key(llm_stub):
    llm_stub.mode = "http-error"
    client = LlmClient(llm_stub.base_url, "stub-model", api_key="secret-key-123")
    with pytest.raises(LlmError) as excinfo:
        client.healthcheck()
    assert "secret-key-123" not in str(excinfo.value)


def test_llm_client_rejects_empty_settings(llm_stub):
    with pytest.raises(LlmError):
        LlmClient("", "model")
    with pytest.raises(LlmError):
        LlmClient(llm_stub.base_url, "")
    with pytest.raises(LlmError):
        LlmClient(llm_stub.base_url, "model", timeout_seconds=0)


# -- classify: parse / prompt / truncation -----------------------------------------


def test_parse_response_full_answer():
    result = parse_response(
        json.dumps(
            {
                "category": "warning",
                "severity": 4,
                "signature": "TEMP-SENSOR-2",
                "summary": "Температура узла 2 у предела",
            },
            ensure_ascii=False,
        )
    )
    assert result == Classification(
        category="warning", severity=4, signature="TEMP-SENSOR-2", summary="Температура узла 2 у предела"
    )
    assert set(CATEGORIES) == {"error", "warning", "report", "junk", "unknown"}


def test_parse_response_unknown_category_degrades():
    result = parse_response(json.dumps({"category": "мусор", "severity": 2}))
    assert result.category == "unknown"


def test_parse_response_broken_json():
    with pytest.raises(ClassificationError, match="JSON"):
        parse_response("ой, не могу ответить")


def test_classification_validates_fields():
    with pytest.raises(ClassificationError):
        Classification(category="nope", severity=3, signature="", summary="")
    with pytest.raises(ClassificationError):
        Classification(category="error", severity=9, signature="", summary="")


def test_build_user_text_truncates():
    message = {
        "subject": "Тема письма",
        "body": "А" * 500,
    }
    text = build_user_text(message, 100)
    assert len(text) == 100
    assert text.startswith("Тема: Тема письма")


def test_classify_message_parses_model_answer(llm_stub):
    message = {"subject": "Ошибка насоса", "body": "Насос P-101 остановлен"}
    result = classify_message(make_client(llm_stub, timeout_seconds=5), message)
    assert result.category == DEFAULT_CLASSIFICATION["category"]
    assert result.severity == DEFAULT_CLASSIFICATION["severity"]
    assert result.signature == DEFAULT_CLASSIFICATION["signature"]
    assert result.summary == DEFAULT_CLASSIFICATION["summary"]


def test_classify_message_truncates_by_client_limit(llm_stub):
    llm_stub.chat_content = json.dumps(DEFAULT_CLASSIFICATION, ensure_ascii=False)
    client = make_client(llm_stub, timeout_seconds=5, max_text_length=120)
    message = {"subject": "Длинное письмо", "body": "Т" * 5000}
    classify_message(client, message)
    user_texts = llm_stub.user_texts()
    assert len(user_texts) == 1
    assert len(user_texts[0]) <= 120


# -- classify_mailbox: batch with the store ----------------------------------------


@pytest.fixture()
def store(tmp_path: Path) -> MessageStore:
    s = MessageStore(tmp_path / "data" / "cache.db")
    yield s
    s.close()


def seed_unanalyzed(store: MessageStore, count: int = 3) -> None:
    for i in range(count):
        store.upsert_messages(
            "errors",
            [
                {
                    "uid": f"uid-{i + 1}",
                    "subject": f"Событие {i + 1}",
                    "from_": "monitor@server",
                    "to_": "errors@server",
                    "date_dt": datetime(2026, 12, 6, 10, i, tzinfo=timezone.utc),
                    "size": 100 + i,
                    "body": f"Текст события номер {i + 1}",
                }
            ],
        )


def llm_config(stub: LlmStub) -> Config:
    return build_config(
        {
            "mailboxes": [{"login": "errors", "role": "errors"}],
            "llm": {"enabled": True, "base_url": stub.base_url, "model": "stub-model"},
        }
    )


def test_classify_mailbox_batch_of_three(llm_stub, store):
    seed_unanalyzed(store, count=3)
    report = classify_mailbox(
        llm_config(llm_stub), store, "errors", client=make_client(llm_stub, timeout_seconds=5)
    )
    assert report.analyzed == 3
    assert report.failed == 0
    assert len(llm_stub.chat_requests) == 3
    rows = store.get_messages("errors")
    for row in rows:
        assert row["category"] == "error"
        assert row["severity"] == "3"


def test_classify_mailbox_only_new_skips_analyzed(llm_stub, store):
    seed_unanalyzed(store, count=3)
    client = make_client(llm_stub, timeout_seconds=5)
    config = llm_config(llm_stub)
    classify_mailbox(config, store, "errors", client=client)
    first_count = len(llm_stub.chat_requests)

    report = classify_mailbox(config, store, "errors", only_new=True, client=client)
    assert report.analyzed == 0
    assert len(llm_stub.chat_requests) == first_count

    report_all = classify_mailbox(config, store, "errors", only_new=False, client=client)
    assert report_all.analyzed == 3
    assert len(llm_stub.chat_requests) == first_count + 3


def test_classify_mailbox_continues_after_broken_answer(llm_stub, store):
    seed_unanalyzed(store, count=3)
    llm_stub.chat_responses = [
        json.dumps(DEFAULT_CLASSIFICATION, ensure_ascii=False),
        "битый ответ без JSON",
        json.dumps(DEFAULT_CLASSIFICATION, ensure_ascii=False),
    ]
    report = classify_mailbox(
        llm_config(llm_stub), store, "errors", client=make_client(llm_stub, timeout_seconds=5)
    )
    assert report.analyzed == 2
    assert report.failed == 1
    assert report.errors and "uid-2" in report.errors[0]
    assert "проанализировано 2" in report.status_text()


def test_classify_mailbox_reports_progress(llm_stub, store):
    seed_unanalyzed(store, count=3)
    seen: list[tuple[int, int]] = []
    classify_mailbox(
        llm_config(llm_stub),
        store,
        "errors",
        client=make_client(llm_stub, timeout_seconds=5),
        on_progress=lambda index, total, uid: seen.append((index, total)),
    )
    assert seen == [(0, 3), (1, 3), (2, 3), (3, 3)]


def test_storage_set_classification_keeps_read_flag(store):
    seed_unanalyzed(store, count=1)
    store.mark_read("errors", ["uid-1"], True)
    updated = store.set_classification("errors", "uid-1", "unknown", "4")
    assert updated == 1
    row = store.get_messages("errors")[0]
    assert row["category"] == "unknown"
    assert row["severity"] == "4"
    assert row["is_read"] is True


# -- category filter in feeds (step 12 in the feed area) -----------------------------


def test_feed_model_filters_by_category(store):
    from p_mail_client.ui.feeds import FeedModel, FEED_CATEGORIES

    seed_unanalyzed(store, count=2)
    store.set_classification("errors", "uid-1", "error", "3")
    store.set_classification("errors", "uid-2", "report", "1")

    mailbox = MailboxConfig(login="errors", role="errors")
    feed = FeedModel([mailbox], store)
    feed.refresh()
    assert len(feed.rows) == 2

    feed.set_filter(category="error")
    feed.refresh()
    assert [row.uid for row in feed.rows] == ["uid-1"]

    feed.set_filter(category="")
    feed.refresh()
    assert len(feed.rows) == 2

    with pytest.raises(ValueError):
        feed.set_filter(category="nope")
    assert set(FEED_CATEGORIES) == set(CATEGORIES)


def test_feed_view_table_has_category_column(store):
    from p_mail_client.ui.feeds import FeedBoard, FeedsView

    seed_unanalyzed(store, count=1)
    store.set_classification("errors", "uid-1", "error", "3")
    mailbox = MailboxConfig(login="errors", role="errors", in_feeds=True)
    board = FeedBoard([mailbox], store, slots=1)

    dpg.create_context()
    try:
        with dpg.window(tag="feeds_test_parent"):
            pass
        view = FeedsView(board)
        view.build("feeds_test_parent", [(0, 0, 600, 400)])
        view.refresh()

        table = view._table_tag(0)
        assert dpg.does_item_exist(table)
        headers = dpg.get_item_children(table, 0)
        labels = [dpg.get_item_label(item) for item in headers]
        assert "Категория" in labels
        # the row shows the category text in the table cell
        row = board.feeds[0].rows[0]
        assert view._cell_text(row, "category")[0] == "error"
    finally:
        dpg.destroy_context()


def test_message_view_shows_category():
    from p_mail_client.ui.message_view import format_headers

    rows = format_headers({"from_": "a@b", "subject": "s", "category": "warning", "severity": "4"})
    labels = [label for label, _value in rows]
    assert "Категория" in labels and "Критичность" in labels
    plain = format_headers({"from_": "a@b", "subject": "s"})
    assert "Категория" not in [label for label, _value in plain]


# -- LlmModel / LlmWindow -------------------------------------------------------------


class RecordingActions:
    """Stub of the LlmActions controller callbacks."""

    def __init__(self, report=None, health="соединение установлено"):
        self.health = health
        self.report = report
        self.health_calls = 0
        self.analyze_calls: list[tuple[str, bool]] = []
        self.unknown: list[dict] = []
        self.reclassify_calls: list[tuple[str, str, str]] = []

    def healthcheck(self) -> str:
        self.health_calls += 1
        if self.health is not None and self.health.startswith("raise:"):
            raise RuntimeError(self.health[len("raise:"):])
        return self.health

    def analyze(self, login, only_new, on_progress=None):
        self.analyze_calls.append((login, only_new))
        if self.report is None:
            raise RuntimeError("нет соединения")
        if on_progress is not None:
            on_progress(0, 2, "uid-1")
            on_progress(2, 2, "")
        return self.report

    def list_unknown(self, login):
        return list(self.unknown)

    def reclassify(self, mailbox, uid, category):
        self.reclassify_calls.append((mailbox, uid, category))
        return f"категория письма {uid}: {category}"


def make_report():
    from p_mail_client.llm.classify import ClassifyReport

    return ClassifyReport(mailbox="errors", analyzed=2, failed=0)


def test_llm_model_healthcheck_and_analyze():
    from p_mail_client.ui.llm_window import LlmModel

    actions = RecordingActions(report=make_report())
    model = LlmModel([MailboxConfig(login="errors")], actions)
    assert model.login_options == ["errors"]

    assert model.healthcheck_text() == "соединение установлено"
    assert model.analyze_text("errors", True) == make_report().status_text()
    assert actions.analyze_calls == [("errors", True)]

    failing = RecordingActions(health="raise:нет соединения")
    assert "нет соединения" in LlmModel([], failing).healthcheck_text()
    assert "ошибка" in LlmModel([], failing).analyze_text("errors", False)


def test_llm_model_reclassify_extracts_uid():
    from p_mail_client.ui.llm_window import LlmModel

    actions = RecordingActions()
    actions.unknown = [{"uid": "uid-9", "subject": "Непонятное письмо"}]
    model = LlmModel([MailboxConfig(login="errors")], actions)

    label = model.unknown_label(actions.unknown[0])
    assert label == "uid-9 - Непонятное письмо"
    assert model.unknown_rows("errors") == actions.unknown

    text = model.reclassify_text("errors", label, "junk")
    assert actions.reclassify_calls == [("errors", "uid-9", "junk")]
    assert "junk" in text


def test_llm_window_builds_and_buttons_call_actions(dpg_context=None):
    from p_mail_client.ui.llm_window import LlmWindow, LlmModel

    dpg.create_context()
    try:
        actions = RecordingActions(report=make_report())
        actions.unknown = [{"uid": "uid-5", "subject": "Неясно"}]
        model = LlmModel([MailboxConfig(login="errors")], actions)
        window = LlmWindow(model, rect=(10, 10, 700, 500))
        window.show()

        assert dpg.does_item_exist("llm_window")
        assert dpg.does_item_exist("llm_window_health")

        window._on_healthcheck()
        assert actions.health_calls == 1
        assert dpg.get_value("llm_window_health") == "соединение установлено"

        window._on_analyze()
        assert actions.analyze_calls == [("errors", True)]
        assert dpg.get_value("llm_window_analyze_result") == make_report().status_text()
        assert dpg.get_value("llm_window_progress") == 1.0

        # unknown list is filled on show; reclassification routes through the model
        labels = dpg.get_item_configuration("llm_window_unknown_message")["items"]
        assert labels == ["uid-5 - Неясно"]
        dpg.set_value("llm_window_unknown_message", "uid-5 - Неясно")
        dpg.set_value("llm_window_unknown_category", "junk")
        window._on_reclassify()
        assert actions.reclassify_calls == [("errors", "uid-5", "junk")]
        assert "junk" in dpg.get_value("llm_window_unknown_result")
    finally:
        dpg.destroy_context()


def test_llm_window_analyze_mode_all():
    from p_mail_client.ui.llm_window import LlmWindow, LlmModel, MODE_ALL_LABEL

    dpg.create_context()
    try:
        actions = RecordingActions(report=make_report())
        model = LlmModel([MailboxConfig(login="errors")], actions)
        window = LlmWindow(model, rect=(10, 10, 700, 500))
        window.show()
        dpg.set_value("llm_window_analyze_mode", MODE_ALL_LABEL)
        window._on_analyze()
        assert actions.analyze_calls == [("errors", False)]
    finally:
        dpg.destroy_context()


# -- AppController: LLM operations against the stub -----------------------------------


def test_controller_llm_disabled_by_default(tmp_path: Path):
    from p_mail_client.main import AppController

    config = build_config({"mailboxes": [{"login": "errors", "role": "errors"}]})
    store = MessageStore(tmp_path / "data" / "cache.db")
    try:
        controller = AppController(config, store, config_path=tmp_path / "config.json")
        assert controller.llm_client() is None
        # the LLM window check probes the endpoint even when the feature
        # is off; the default 127.0.0.1:1234 endpoint is unreachable in
        # the test environment, so the status is an honest "LLM OFF"
        assert controller.llm_healthcheck().startswith("LLM OFF")
        report = controller.analyze_mailbox("errors")
        assert report.failed_flag
        assert "отключён" in report.status_text()
    finally:
        store.close()


def test_controller_llm_against_stub(llm_stub, tmp_path: Path):
    from p_mail_client.main import AppController

    seed_unanalyzed(store := MessageStore(tmp_path / "data" / "cache.db"), count=3)
    try:
        controller = AppController(
            llm_config(llm_stub), store, config_path=tmp_path / "config.json"
        )

        assert "соединение установлено" in controller.llm_healthcheck()

        report = controller.analyze_mailbox("errors")
        assert report.analyzed == 3
        assert all(row["category"] == "error" for row in store.get_messages("errors"))

        # reclassification of one unknown message
        store.set_classification("errors", "uid-2", "unknown", "3")
        assert [row["uid"] for row in controller.unknown_messages("errors")] == ["uid-2"]
        text = controller.reclassify_message("errors", "uid-2", "junk")
        assert "junk" in text
        assert store.get_messages("errors", category="junk")[0]["uid"] == "uid-2"
        assert controller.reclassify_message("errors", "uid-2", "nope").startswith("неизвестная")
        assert "не найдено" in controller.reclassify_message("errors", "uid-777", "junk")
    finally:
        store.close()


def test_main_app_opens_llm_window_from_menu(llm_stub, tmp_path: Path):
    from p_mail_client.main import AppController
    from p_mail_client.ui.app import MailClientApp

    store = MessageStore(tmp_path / "data" / "cache.db")
    try:
        controller = AppController(
            llm_config(llm_stub), store, config_path=tmp_path / "config.json"
        )
        dpg.create_context()
        try:
            app = MailClientApp(controller)
            app.build_ui(width=1280, height=800)
            app._on_open_llm()
            assert dpg.does_item_exist("llm_window")
        finally:
            dpg.destroy_context()
    finally:
        store.close()
