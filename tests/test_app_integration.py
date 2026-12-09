"""Integration tests: main window of step 6 bound to feeds (step 7)
and message/compose dialogs (step 8).

The GUI part runs in a headless DearPyGui context (no viewport) with
an IntegrationController over a real MessageStore: the feeds area is
built by MailClientApp.build_ui, rows appear after store updates, the
slot switch and the in_feeds toggle rebuild the board, a feed row
opens the message window, and the reply opens the compose dialog.

The controller part exercises AppController (main.py) against the
POP3/SMTP stubs: refresh_now fills the cache that feeds read from,
delete_message_on_server runs DELE on the stub, send_reply submits
over SMTP and is written to the reply log, save_eml writes a parsable
.eml file.
"""

from __future__ import annotations

from email import policy
from email.message import EmailMessage
from pathlib import Path
import time

import dearpygui.dearpygui as dpg
import pytest

from p_mail_client.config import Config, build_config
from p_mail_client.main import AppController
from p_mail_client.storage import MessageStore
from p_mail_client.ui.app import MailClientApp
from p_mail_client.ui.compose_window import ComposeDraft, ComposeModel
from p_mail_client.ui.feeds import FeedBoard
from tests.pop3_stub import Pop3Stub
from tests.smtp_stub import SmtpStub

DATE_1 = "Sat, 05 Dec 2026 10:00:00 +0000"
DATE_2 = "Sat, 05 Dec 2026 11:20:00 +0000"


def build_message(
    from_: str, to: str, subject: str, body: str, date: str | None = None
) -> bytes:
    """Build one raw message (UTF-8 body, CRLF line endings, policy.SMTP)."""
    message = EmailMessage()
    message["From"] = from_
    message["To"] = to
    message["Subject"] = subject
    if date is not None:
        message["Date"] = date
    message.set_content(body, charset="utf-8")
    return message.as_bytes(policy=policy.SMTP)


ERR_1 = build_message(
    "monitor@server",
    "errors@server",
    "Ошибка насоса P-101",
    "Насос P-101: аварийная остановка.",
    date=DATE_1,
)
ERR_2 = build_message(
    "stats@server",
    "errors@server",
    "Отчёт за сутки",
    "Писем: 12, ошибок: 3.",
    date=DATE_2,
)
WARN_1 = build_message(
    "lazurit@client",
    "lazurit@server",
    "Предупреждение Лазурит",
    "Температура узла 2 близка к пределу.",
    date=DATE_1,
)


@pytest.fixture()
def dpg_context():
    dpg.create_context()
    try:
        yield
    finally:
        dpg.destroy_context()


@pytest.fixture()
def store(tmp_path: Path) -> MessageStore:
    s = MessageStore(tmp_path / "data" / "cache.db")
    yield s
    s.close()


@pytest.fixture()
def config() -> Config:
    return build_config(
        {
            "mailboxes": [
                {"login": "errors", "role": "errors", "title": "Ошибки", "in_feeds": True},
                {
                    "login": "lazurit",
                    "role": "warnings",
                    "title": "Лазурит",
                    "in_feeds": True,
                },
            ]
        }
    )


class IntegrationController:
    """Stub of the application controller with a real MessageStore.

    Records every step-8 action so the tests can assert the routing;
    mark_read/delete operate on the store so the feeds really change.
    """

    def __init__(self, cfg: Config, store: MessageStore) -> None:
        self._config = cfg
        self.store = store
        self.refresh_calls = 0
        self.mark_read_calls: list[tuple[str, str, bool]] = []
        self.delete_calls: list[tuple[str, str]] = []
        self.save_calls: list[tuple[str, str, object]] = []
        self.sent: list[tuple[str, str, str, str]] = []
        # step 9: fetch report queue delivered by MailClientApp.poll_background_events
        self.ui_reports: list = []

    @property
    def config(self) -> Config:
        return self._config

    def unread_counts(self) -> dict[str, int]:
        return {
            mb.login: len(self.store.get_messages(mb.login, is_read=False))
            for mb in self._config.mailboxes
        }

    def total_messages(self) -> int:
        return sum(len(self.store.get_messages(mb.login)) for mb in self._config.mailboxes)

    def last_fetch_text(self) -> str:
        return "12:00:31"

    def seconds_until_next_fetch(self) -> int:
        return self._config.fetch.interval_seconds

    def toggle_mailbox_in_feeds(self, login: str) -> Config:
        mb = self._config.mailbox(login)
        if mb is not None:
            mb.in_feeds = not mb.in_feeds
        return self._config

    def apply_settings(self, new_config: Config) -> Config:
        self._config = new_config
        return self._config

    def refresh_now(self) -> str:
        self.refresh_calls += 1
        return "обновлено писем: 0"

    def drain_ui_reports(self) -> list:
        """Take the queued fetch reports (scheduler delivery, step 9)."""
        reports, self.ui_reports = list(self.ui_reports), []
        return reports

    # -- step 8 actions ----------------------------------------------------

    def mark_read_message(self, mailbox: str, uid: str, read: bool) -> None:
        self.mark_read_calls.append((mailbox, uid, read))
        self.store.mark_read(mailbox, [uid], read)

    def delete_message_on_server(self, mailbox: str, uid: str) -> str:
        self.delete_calls.append((mailbox, uid))
        self.store.remove_local(mailbox, [uid])
        return "письмо удалено на сервере"

    def save_eml(self, mailbox: str, uid: str, path: object) -> None:
        self.save_calls.append((mailbox, uid, path))

    def send_reply(self, sender: str, recipient: str, subject: str, body: str):
        self.sent.append((sender, recipient, subject, body))
        return type("Result", (), {"accepted": True})()


def seed_store(store: MessageStore) -> None:
    """Two messages in 'errors', one in 'lazurit'."""
    from p_mail_client.net.pop3_client import _parse_message

    store.upsert_messages("errors", [_parse_message(1, "uid-1", ERR_1)])
    store.upsert_messages("errors", [_parse_message(2, "uid-2", ERR_2)])
    store.upsert_messages("lazurit", [_parse_message(1, "uid-10", WARN_1)])


def build_app(controller: IntegrationController) -> MailClientApp:
    app = MailClientApp(controller)
    app.build_ui(width=1280, height=800)
    return app


def feed_row(app: MailClientApp, mailbox: str, uid: str):
    """The FeedRow of one message as shown by the current board."""
    board: FeedBoard = app._feeds_view._board
    for feed in board.feeds:
        row = feed.row(mailbox, uid)
        if row is not None:
            return row
    raise AssertionError(f"row {mailbox}/{uid} not found in the feeds")


def table_rows(tag: str) -> list:
    if not dpg.does_item_exist(tag):
        return []
    return dpg.get_item_children(tag, 1)


# -- GUI: feeds area bound to the main window (step 6 + 7) ---------------------


def test_build_ui_creates_feed_slots_and_toolbar(dpg_context, config, store):
    controller = IntegrationController(config, store)
    app = build_app(controller)

    assert dpg.does_item_exist(MailClientApp.FEEDS_TOOLBAR_TAG)
    assert dpg.does_item_exist("feeds_slot_0")
    assert dpg.does_item_exist("feeds_slot_1")
    # two configured mailboxes, one feed per slot (slot count 4 by default)
    assert dpg.does_item_exist("feeds_table_0")
    assert dpg.does_item_exist("feeds_table_1")


def test_feed_rows_appear_after_store_update(dpg_context, config, store):
    seed_store(store)
    controller = IntegrationController(config, store)
    app = build_app(controller)

    app._feeds_view.refresh()
    assert len(table_rows("feeds_table_0")) == 2  # errors: два письма
    assert len(table_rows("feeds_table_1")) == 1  # lazurit: одно


def test_slot_switch_rebuilds_slots(dpg_context, config, store):
    controller = IntegrationController(config, store)
    app = build_app(controller)

    app._set_slot_count(1)
    assert dpg.does_item_exist("feeds_slot_0")
    assert not dpg.does_item_exist("feeds_slot_1")

    app._set_slot_count(2)
    assert dpg.does_item_exist("feeds_slot_0")
    assert dpg.does_item_exist("feeds_slot_1")


def test_toggle_in_feeds_rebuilds_board(dpg_context, config, store):
    seed_store(store)
    controller = IntegrationController(config, store)
    app = build_app(controller)
    app._feeds_view.refresh()
    assert len(table_rows("feeds_table_1")) == 1

    app._on_toggle_feed("lazurit")
    assert config.mailbox("lazurit").in_feeds is False
    # lazurit left the feeds: the second slot is empty now
    assert len(table_rows("feeds_table_1")) == 0
    assert len(table_rows("feeds_table_0")) == 2


def test_refresh_now_updates_status_and_feeds(dpg_context, config, store):
    seed_store(store)
    controller = IntegrationController(config, store)
    app = build_app(controller)

    app._on_refresh_clicked()
    assert controller.refresh_calls == 1
    status = dpg.get_value(MailClientApp.STATUS_TEXT_TAG)
    assert "обновлено писем: 0" in status
    assert len(table_rows("feeds_table_0")) == 2


def test_poll_background_events_delivers_fetch_report(dpg_context, config, store):
    # step 9: the scheduler thread never touches dpg -- the report is
    # delivered through the queue polled by the render loop.
    from p_mail_client.scheduler import FetchReport, MailboxFetchResult

    seed_store(store)
    controller = IntegrationController(config, store)
    app = build_app(controller)
    assert len(table_rows("feeds_table_0")) == 2

    controller.ui_reports.append(
        FetchReport(
            started_at=0.0,
            results=[
                MailboxFetchResult(mailbox="errors", new_count=1, total=3),
                MailboxFetchResult(mailbox="lazurit", new_count=1, total=2),
            ],
        )
    )
    app.poll_background_events()
    status = dpg.get_value(MailClientApp.STATUS_TEXT_TAG)
    assert "новых: 2" in status
    # polling is not refresh_now: the controller stub was not touched
    assert controller.refresh_calls == 0
    assert controller.drain_ui_reports() == []

    # an empty queue does not reset the notice
    app.poll_background_events()
    assert "новых: 2" in dpg.get_value(MailClientApp.STATUS_TEXT_TAG)


# -- GUI: message window & compose dialog (step 6 + 8) -------------------------


def test_open_feed_row_shows_message_window(dpg_context, config, store):
    seed_store(store)
    controller = IntegrationController(config, store)
    app = build_app(controller)
    app._feeds_view.refresh()

    row = feed_row(app, "errors", "uid-1")
    app._on_feed_message_open(row)

    assert dpg.does_item_exist("message_window")
    window_children = dpg.get_item_children("message_window", 1)
    texts = [
        dpg.get_value(child)
        for child in window_children
        if dpg.get_item_info(child)["type"] == "mvAppItemType::mvText"
    ]
    assert any("Ошибка насоса P-101" in text for text in texts)


def test_message_window_toggle_read_routes_to_controller(dpg_context, config, store):
    seed_store(store)
    controller = IntegrationController(config, store)
    app = build_app(controller)
    app._feeds_view.refresh()

    row = feed_row(app, "errors", "uid-1")
    app._on_feed_message_open(row)
    view = app._message_window._view
    message = app._message_window._message

    view.toggle_read(message)
    assert controller.mark_read_calls == [("errors", "uid-1", True)]
    by_uid = {item["uid"]: item for item in store.get_messages("errors")}
    assert by_uid["uid-1"]["is_read"] is True


def test_reply_from_message_window_opens_compose(dpg_context, config, store):
    seed_store(store)
    controller = IntegrationController(config, store)
    app = build_app(controller)
    app._feeds_view.refresh()

    row = feed_row(app, "errors", "uid-1")
    app._on_feed_message_open(row)
    view = app._message_window._view
    message = app._message_window._message

    draft = view.reply(message, sender="errors")
    assert draft.recipient == "monitor@server"
    assert draft.subject == "Re: Ошибка насоса P-101"

    assert dpg.does_item_exist("compose_window")
    assert dpg.get_value("compose_window_to") == "monitor@server"
    assert dpg.get_value("compose_window_subject") == "Re: Ошибка насоса P-101"


def test_compose_send_routes_to_controller(dpg_context, config, store):
    controller = IntegrationController(config, store)
    app = build_app(controller)

    draft = ComposeDraft(
        sender="errors", recipient="monitor@server", subject="Re: отчёт", body="Принято."
    )
    app._open_reply(draft)
    assert dpg.does_item_exist("compose_window")

    model = app._compose_window._model
    model.send(draft)
    assert controller.sent == [("errors", "monitor@server", "Re: отчёт", "Принято.")]


def test_incomplete_draft_is_rejected_before_send(dpg_context, config, store):
    controller = IntegrationController(config, store)
    app = build_app(controller)

    draft = ComposeDraft(sender="errors", recipient="", subject="x", body="y")
    model = ComposeModel(
        type("A", (), {"send": lambda *args: controller.send_reply(*args)})()
    )
    with pytest.raises(ValueError):
        model.send(draft)
    assert controller.sent == []


def test_delete_feed_row_routes_to_controller(dpg_context, config, store):
    seed_store(store)
    controller = IntegrationController(config, store)
    app = build_app(controller)
    app._feeds_view.refresh()

    row = feed_row(app, "errors", "uid-1")
    app._on_feed_message_delete(row)

    assert controller.delete_calls == [("errors", "uid-1")]
    remaining = [item["uid"] for item in store.get_messages("errors")]
    assert remaining == ["uid-2"]
    assert len(table_rows("feeds_table_0")) == 1


# -- AppController (step 6 wiring) against POP3/SMTP stubs ---------------------


@pytest.fixture()
def pop3_stub():
    server = Pop3Stub()
    server.add_mailbox("errors", "")
    server.add_message("errors", "uid-1", ERR_1)
    server.add_message("errors", "uid-2", ERR_2)
    server.add_mailbox("lazurit", "secret")
    server.add_message("lazurit", "uid-10", WARN_1)
    server.start()
    try:
        yield server
    finally:
        server.stop()


@pytest.fixture()
def smtp_stub():
    # open mailbox: the configured password is empty, like the 'errors'
    # mailbox of the POP3 stub
    server = SmtpStub(require_auth=False, user="errors", password="")
    server.start()
    try:
        yield server
    finally:
        server.stop()


def stubbed_config(pop3_stub, smtp_stub) -> Config:
    return build_config(
        {
            "server": {
                "pop3_host": pop3_stub.host,
                "pop3_port": pop3_stub.port,
                "smtp_host": smtp_stub.host,
                "smtp_port": smtp_stub.port,
            },
            "mailboxes": [
                {"login": "errors", "password": "", "role": "errors", "in_feeds": True},
                {
                    "login": "lazurit",
                    "password": "secret",
                    "role": "warnings",
                    "in_feeds": True,
                },
            ],
        }
    )


def test_controller_refresh_now_populates_cache(pop3_stub, smtp_stub, store):
    cfg = stubbed_config(pop3_stub, smtp_stub)
    controller = AppController(cfg, store)
    try:
        notice = controller.refresh_now()
        # both mailboxes of the config are fetched: 2 + 1 messages;
        # step 9 report text: "новых: N"
        assert notice == "новых: 3"
        assert len(store.get_messages("errors")) == 2
        assert controller.unread_counts() == {"errors": 2, "lazurit": 1}
        # the manual pass is queued for the GUI as well
        reports = controller.drain_ui_reports()
        assert len(reports) == 1 and reports[0].new_total == 3
        assert controller.refresh_now() == "новых: 0"
    finally:
        controller.close()


def test_controller_delete_message_on_server(pop3_stub, smtp_stub, store):
    from p_mail_client.net.pop3_client import _parse_message

    cfg = stubbed_config(pop3_stub, smtp_stub)
    controller = AppController(cfg, store)
    try:
        store.upsert_messages("errors", [_parse_message(1, "uid-1", ERR_1)])
        store.upsert_messages("errors", [_parse_message(2, "uid-2", ERR_2)])

        notice = controller.delete_message_on_server("errors", "uid-1")
        assert notice == "письмо удалено на сервере"
        # gone from the stub server and from the local cache
        assert pop3_stub.message("errors", "uid-1") is None
        assert pop3_stub.message("errors", "uid-2") is not None
        assert [item["uid"] for item in store.get_messages("errors")] == ["uid-2"]
    finally:
        controller.close()


def test_controller_delete_missing_message_only_clears_cache(pop3_stub, smtp_stub, store):
    cfg = stubbed_config(pop3_stub, smtp_stub)
    controller = AppController(cfg, store)
    try:
        notice = controller.delete_message_on_server("errors", "uid-unknown")
        assert "не найдено на сервере" in notice
        assert store.get_messages("errors") == []
    finally:
        controller.close()


def test_controller_send_reply_over_smtp(pop3_stub, smtp_stub, store):
    cfg = stubbed_config(pop3_stub, smtp_stub)
    controller = AppController(cfg, store)
    try:
        result = controller.send_reply(
            "errors", "monitor@server", "Re: Ошибка насоса P-101", "Принято, выезжаем."
        )
        assert result.accepted
        assert len(smtp_stub.messages) == 1
        received = smtp_stub.messages[0]
        assert received.sender == "errors"
        assert received.recipient == "monitor@server"
        assert received.message["Subject"] == "Re: Ошибка насоса P-101"

        # the sent reply is written to the reply log
        log = store.get_reply_log("errors")
        assert len(log) == 1
        assert log[0]["ok"] == 1
    finally:
        controller.close()


def test_controller_save_eml(pop3_stub, smtp_stub, store, tmp_path):
    from p_mail_client.net.pop3_client import _parse_message

    cfg = stubbed_config(pop3_stub, smtp_stub)
    controller = AppController(cfg, store)
    try:
        store.upsert_messages("errors", [_parse_message(1, "uid-1", ERR_1)])
        target = tmp_path / "exports" / "uid-1"
        controller.save_eml("errors", "uid-1", str(target))

        saved = tmp_path / "exports" / "uid-1.eml"
        assert saved.is_file()
        with open(saved, "rb") as fh:
            parsed = __import__("email").message_from_binary_file(fh, policy=policy.default)
        assert parsed["Subject"] == "Ошибка насоса P-101"
        assert parsed["From"] == "monitor@server"
    finally:
        controller.close()


def test_controller_mark_read_message(store):
    from p_mail_client.net.pop3_client import _parse_message

    controller = AppController(Config(), store)
    try:
        store.upsert_messages("errors", [_parse_message(1, "uid-1", ERR_1)])
        assert store.get_messages("errors")[0]["is_read"] is False

        controller.mark_read_message("errors", "uid-1", True)
        assert store.get_messages("errors")[0]["is_read"] is True

        controller.mark_read_message("errors", "uid-1", False)
        assert store.get_messages("errors")[0]["is_read"] is False
    finally:
        controller.close()


def test_controller_connection_checks_in_background(pop3_stub, smtp_stub, store):
    """The background checker fills the status-bar queue (step 17).

    The first pass runs in a daemon thread; the results are drained
    once (None afterwards) and carry the short state labels used by
    the main window ('SMTP OK', 'POP3 OK', 'LLM OFF').
    """
    cfg = stubbed_config(pop3_stub, smtp_stub)
    controller = AppController(cfg, store)
    try:
        assert controller.drain_connection_results() is None
        controller.start_connection_checks()
        deadline = time.monotonic() + 5.0
        results = None
        while time.monotonic() < deadline:
            results = controller.drain_connection_results()
            if results is not None:
                break
            time.sleep(0.05)
        assert results is not None
        assert [r.name for r in results] == ["SMTP", "POP3", "LLM"]
        assert results[0].ok is True and results[0].state_text == "OK"
        assert results[1].ok is True and results[1].state_text == "OK"
        # LLM is switched off in the stubbed config and the default
        # endpoint is not reachable: the check reports OFF honestly
        assert results[2].state_text == "OFF"
        assert results[2].detail
        # nothing new after the drain
        assert controller.drain_connection_results() is None
    finally:
        controller.close()
