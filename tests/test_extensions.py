"""Extension mechanism tests (plan.md, step 16).

The registry is exercised without any filesystem (registration, entry
points, enable/disable, isolated dispatch); the loader loads real
modules from a temporary extensions directory (a good extension, a
module with a broken register(), a syntax-broken module) and isolates
their failures. The built-in sample «Дозор» registers and fires on a
test event. The controller part binds the mechanism into the app:
menu entries, notifications after a fetch, post-fetch handlers,
extension feeds in the feeds area, an alternative classifier (LLM
off), extension export formats of the statistics window and the
enable/disable round-trip through the settings.
"""

from __future__ import annotations

import json
from email import policy
from email.message import EmailMessage
from pathlib import Path
from types import SimpleNamespace

import dearpygui.dearpygui as dpg
import pytest

from p_mail_client.config import build_config
from p_mail_client.dblog import LogRecord, check_level
from p_mail_client.extensions import builtin
from p_mail_client.extensions.registry import (
    ExtensionError,
    ExtensionRegistry,
    discover_directory_extensions,
    load_builtin_extensions,
    load_directory_extensions,
)
from p_mail_client.main import AppController
from p_mail_client.storage import MessageStore
from p_mail_client.ui.app import MailClientApp
from tests.pop3_stub import Pop3Stub
from tests.smtp_stub import SmtpStub

DATE_1 = "Sat, 05 Dec 2026 10:00:00 +0000"

GOOD_EXTENSION = '''
SEEN = []

def register(registry):
    registry.register_menu_item("Тестовое окно", open_nothing)
    registry.register_post_fetch(on_fetch)
    registry.register_notifier(notify)
    registry.register_feed("тест-лента", rows)
    registry.register_stats_exporter("Тест-формат", export)
    registry.register_classifier("тест-классификатор", classify)

def open_nothing():
    SEEN.append(("window",))

def on_fetch(report):
    SEEN.append(("post_fetch", report.new_total))

def notify(mailbox, message):
    subject = message.get("subject", "") if isinstance(message, dict) else message.subject
    SEEN.append(("notify", mailbox))
    if "авария" in subject.lower():
        return f"внимание: {subject} ({mailbox})"
    return None

def rows():
    return [
        {"uid": "x1", "subject": "Строка расширения 1", "from_": "ext@client",
         "date_ts": 1765000000.0, "size": 120, "is_read": False,
         "category": "", "severity": ""},
        {"uid": "x2", "subject": "Строка расширения 2", "from_": "ext@client",
         "date_ts": 1765000100.0, "size": 90, "is_read": True,
         "category": "report", "severity": ""},
    ]

def export(path, mailbox, days):
    SEEN.append(("export", str(path), mailbox, days))
    return "тестовый экспорт готов"

def classify(message):
    subject = message.get("subject", "") if isinstance(message, dict) else message.subject
    if "авария" in subject.lower() or "ошибка" in subject.lower():
        return {"category": "error", "severity": "4"}
    return {"category": "junk", "severity": "1"}
'''

BROKEN_REGISTER = "def register(registry):\n    raise RuntimeError('баг расширения')\n"

BROKEN_SYNTAX = "def register(registry:\n    pass\n"  # SyntaxError

NOTIFIER_EXTENSION = '''
def register(registry):
    registry.register_notifier(notify)

def notify(mailbox, message):
    subject = message.get("subject", "") if isinstance(message, dict) else message.subject
    if "авария" in subject.lower():
        return f"АЛЕРТ {mailbox}: {subject}"
    return None
'''


def write_extension(directory: Path, name: str, code: str) -> None:
    directory.mkdir(parents=True, exist_ok=True)
    (directory / f"{name}.py").write_text(code, encoding="utf-8")


def build_message(from_: str, to: str, subject: str, body: str) -> bytes:
    message = EmailMessage()
    message["From"] = from_
    message["To"] = to
    message["Subject"] = subject
    message["Date"] = DATE_1
    message.set_content(body, charset="utf-8")
    return message.as_bytes(policy=policy.SMTP)


ALERT = build_message(
    "monitor@server", "errors@server", "Авария насоса P-101", "Остановка.",
)
PLAIN = build_message(
    "stats@server", "errors@server", "Отчёт за сутки", "Всё в норме.",
)


# -- registry (no filesystem) ------------------------------------------------------


def test_registry_registers_all_entry_points() -> None:
    registry = ExtensionRegistry()
    seen: list = []

    with registry.registering("demo"):
        registry.register_menu_item("Окно демо", lambda: seen.append("menu"))
        registry.register_post_fetch(lambda report: seen.append(("fetch", report)))
        registry.register_notifier(lambda mb, msg: "текст уведомления")
        registry.register_feed("лента", lambda: [])
        registry.register_stats_exporter("формат", lambda path, mb, days: None)
        registry.register_classifier("классификатор", lambda msg: None)

    assert registry.names == ["demo"]
    assert [e.label for e in registry.menu_entries()] == ["Окно демо"]
    assert [e.name for e in registry.feed_entries()] == ["лента"]
    assert [e.name for e in registry.stats_export_entries()] == ["формат"]
    assert registry.classifier() is not None
    assert registry.has_notifiers() is True

    menu = registry.menu_entries()[0]
    menu.callback()
    assert seen == ["menu"]

    notices = registry.collect_notifications("errors", {"subject": "x"})
    assert notices == ["текст уведомления"]


def test_registry_registration_outside_load_fails() -> None:
    registry = ExtensionRegistry()
    with pytest.raises(ExtensionError):
        registry.register_menu_item("без загрузки", lambda: None)


def test_registry_registration_requires_callables() -> None:
    registry = ExtensionRegistry()
    with registry.registering("demo"):
        with pytest.raises(ExtensionError):
            registry.register_menu_item("метка", "не функция")
        with pytest.raises(ExtensionError):
            registry.register_notifier("не функция")


def test_registry_enabled_map_gates_dispatch() -> None:
    registry = ExtensionRegistry(enabled={"off": False})
    seen: list = []
    with registry.registering("on"):
        registry.register_notifier(lambda mb, msg: "уведомление on")
        registry.register_post_fetch(lambda report: seen.append("on"))
    with registry.registering("off"):
        registry.register_notifier(lambda mb, msg: "уведомление off")
        registry.register_menu_item("окно off", lambda: None)
        registry.register_post_fetch(lambda report: seen.append("off"))

    assert registry.is_enabled("on") is True
    assert registry.is_enabled("off") is False
    # the dispatch skips the disabled extension everywhere
    assert registry.collect_notifications("errors", {}) == ["уведомление on"]
    assert registry.menu_entries() == []  # only the disabled one registered a menu
    registry.dispatch_post_fetch(object())
    assert seen == ["on"]

    # flipping on the live registry takes effect immediately
    registry.set_enabled("off", True)
    assert registry.collect_notifications("errors", {}) == [
        "уведомление on", "уведомление off"
    ]


def test_registry_dispatch_isolation_records_errors() -> None:
    errors: list[str] = []
    registry = ExtensionRegistry(on_error=errors.append)

    with registry.registering("first"):
        registry.register_notifier(lambda mb, msg: (_ for _ in ()).throw(RuntimeError("баг")))
    with registry.registering("second"):
        registry.register_notifier(lambda mb, msg: "работает")

    # a broken notifier does not raise and does not stop the others
    assert registry.collect_notifications("errors", {}) == ["работает"]
    assert registry.dispatch_errors == [
        "first: RuntimeError: баг"
    ]
    assert errors == ["first: RuntimeError: баг"]

    registry.dispatch_post_fetch(None)  # no post-fetch handlers: a no-op
    assert registry.dispatch_errors == ["first: RuntimeError: баг"]


# -- loader (temporary directory) --------------------------------------------------


@pytest.fixture()
def ext_dir(tmp_path: Path) -> Path:
    directory = tmp_path / "extensions"
    write_extension(directory, "good", GOOD_EXTENSION)
    write_extension(directory, "bad_register", BROKEN_REGISTER)
    write_extension(directory, "bad_syntax", BROKEN_SYNTAX)
    write_extension(directory, "_ignored", "# служебный файл, не расширение\n")
    return directory


def test_loader_loads_module_and_registers_entry_points(tmp_path: Path) -> None:
    # a clean directory: only the good module, no load errors
    directory = tmp_path / "extensions"
    write_extension(directory, "good", GOOD_EXTENSION)
    errors: list[str] = []
    registry = ExtensionRegistry(on_error=errors.append)
    report = load_directory_extensions(directory, registry)

    assert report.loaded == ["good"]
    assert report.directory_found is True
    assert not report.failed
    assert registry.names == ["good"]
    assert registry.load_errors == []
    assert [e.label for e in registry.menu_entries()] == ["Тестовое окно"]
    assert [e.name for e in registry.feed_entries()] == ["тест-лента"]
    assert errors == []


def test_loader_isolates_broken_modules(ext_dir: Path) -> None:
    errors: list[str] = []
    registry = ExtensionRegistry(on_error=errors.append)
    report = load_directory_extensions(ext_dir, registry)

    # the broken modules are recorded, the good one still loaded
    assert report.loaded == ["good"]
    assert report.failed
    assert len(report.errors) == 2
    assert any("bad_register" in e and "баг расширения" in e for e in report.errors)
    assert any("bad_syntax" in e and "не загрузился" in e for e in report.errors)
    assert errors == report.errors == registry.load_errors
    assert report.status_text().startswith("расширения: загружено 1, ошибок 2")
    # the attempted names include the failed one (settings can disable it)
    assert registry.names == ["bad_register", "good"]


def test_loader_missing_directory_is_not_an_error(tmp_path: Path) -> None:
    registry = ExtensionRegistry()
    report = load_directory_extensions(tmp_path / "нет такого", registry)
    assert report.loaded == []
    assert not report.failed
    assert report.directory_found is False
    assert "не найден" in report.status_text()


def test_loader_module_without_register_records_error(tmp_path: Path) -> None:
    directory = tmp_path / "extensions"
    write_extension(directory, "empty", "# нет функции register\n")
    registry = ExtensionRegistry()
    report = load_directory_extensions(directory, registry)
    assert report.loaded == []
    assert any(
        "empty" in e and "register" in e for e in report.errors
    )


def test_discover_directory_extensions(ext_dir: Path) -> None:
    names = discover_directory_extensions(ext_dir)
    assert names == ["bad_register", "bad_syntax", "good"]
    assert discover_directory_extensions(ext_dir / "нет") == []


# -- built-in sample «Дозор» --------------------------------------------------------


@pytest.fixture()
def clean_dozor():
    """Isolate the module state of the builtin sample between the tests."""
    old_rules = list(builtin.RULES)
    old_alerts = list(builtin.ALERTS)
    old_path = builtin.RULES_PATH
    builtin.RULES = []
    builtin.ALERTS.clear()
    try:
        yield builtin
    finally:
        builtin.RULES = old_rules
        builtin.ALERTS.clear()
        builtin.ALERTS.extend(old_alerts)
        builtin.RULES_PATH = old_path


def test_builtin_dozor_registers_and_fires_on_event(clean_dozor) -> None:
    registry = ExtensionRegistry()
    report = load_builtin_extensions(registry)

    assert report.loaded == [builtin.EXTENSION_NAME]
    assert report.errors == []
    assert registry.has_notifiers() is True
    menu_labels = [e.label for e in registry.menu_entries()]
    assert "Дозор: правила и уведомления" in menu_labels

    # no rules -> no notification
    assert registry.collect_notifications("errors", {"subject": "Авария!"}) == []

    # a rule matching the sender fires the notification
    builtin.RULES = [{"from_contains": "monitor", "subject_contains": ""}]
    texts = registry.collect_notifications(
        "errors", {"from_": "monitor@server", "subject": "Авария насоса"}
    )
    assert texts == [
        "Дозор: письмо от monitor@server — «Авария насоса» (ящик errors)"
    ]
    assert texts[0] in builtin.ALERTS

    # a non-matching message stays silent
    assert registry.collect_notifications(
        "errors", {"from_": "stats@server", "subject": "Отчёт"}
    ) == []


def test_builtin_dozor_matching_is_case_insensitive(clean_dozor) -> None:
    builtin.RULES = [{"from_contains": "", "subject_contains": "ЛАЗУРИТ"}]
    assert builtin.check_message("lazurit", {"subject": "предупреждение лазурит 2"})
    assert builtin.check_message("lazurit", {"subject": "Отчёт"}) is None


def test_builtin_dozor_rules_file_roundtrip(clean_dozor, tmp_path: Path) -> None:
    rules_file = tmp_path / "dozor_rules.json"
    saved = builtin.save_rules(
        rules_file, [{"from_contains": "monitor@server", "subject_contains": "авария"}]
    )
    assert saved == [
        {"from_contains": "monitor@server", "subject_contains": "авария"}
    ]
    assert builtin.load_rules(rules_file) == saved

    # a broken rules file yields no rules instead of an exception
    (tmp_path / "broken.json").write_text("{не json", encoding="utf-8")
    assert builtin.load_rules(tmp_path / "broken.json") == []
    assert builtin.load_rules(tmp_path / "missing.json") == []


def test_builtin_dozor_loads_rules_from_extensions_directory(
    clean_dozor, tmp_path: Path
) -> None:
    directory = tmp_path / "extensions"
    directory.mkdir()
    (directory / builtin.RULES_FILE_NAME).write_text(
        json.dumps([{"from_contains": "lazurit", "subject_contains": ""}]),
        encoding="utf-8",
    )
    registry = ExtensionRegistry()
    registry.context["extensions_directory"] = str(directory)
    load_builtin_extensions(registry)
    assert builtin.RULES == [{"from_contains": "lazurit", "subject_contains": ""}]


def test_builtin_dozor_window_builds(clean_dozor, dpg_context) -> None:
    load_builtin_extensions(ExtensionRegistry())
    builtin.open_window()
    assert dpg.does_item_exist(builtin.WINDOW_TAG)
    assert dpg.does_item_exist(f"{builtin.WINDOW_TAG}_rules")


# -- controller integration ----------------------------------------------------------


@pytest.fixture()
def dpg_context():
    dpg.create_context()
    try:
        yield
    finally:
        dpg.destroy_context()


@pytest.fixture()
def store(tmp_path: Path) -> MessageStore:
    ms = MessageStore(tmp_path / "data" / "cache.db")
    try:
        yield ms
    finally:
        ms.close()


@pytest.fixture()
def pop3_stub():
    server = Pop3Stub()
    server.add_mailbox("errors", "")
    server.add_message("errors", "uid-1", ALERT)
    server.add_message("errors", "uid-2", PLAIN)
    server.start()
    try:
        yield server
    finally:
        server.stop()


@pytest.fixture()
def smtp_stub():
    server = SmtpStub(require_auth=False, user="errors", password="")
    server.start()
    try:
        yield server
    finally:
        server.stop()


def extension_config(ext_dir: Path, pop3=None, smtp=None, **extra) -> dict:
    """Config pointing at the extensions dir (dummy hosts without stubs)."""
    pop3_stub = pop3 or SimpleNamespace(host="127.0.0.1", port=8110)
    smtp_stub = smtp or SimpleNamespace(host="127.0.0.1", port=8025)
    data = {
        "server": {
            "pop3_host": pop3_stub.host,
            "pop3_port": pop3_stub.port,
            "smtp_host": smtp_stub.host,
            "smtp_port": smtp_stub.port,
        },
        "mailboxes": [
            {"login": "errors", "password": "", "role": "errors", "in_feeds": True},
        ],
        "extensions": {"directory": str(ext_dir), "enabled": {}},
    }
    data.update(extra)
    return data


def test_controller_loads_extensions_and_builds_menu(ext_dir, store, tmp_path):
    cfg = build_config(extension_config(ext_dir))
    controller = AppController(cfg, store, config_path=tmp_path / "config.json")
    try:
        assert controller.extension_report.loaded == ["dozor", "good"]
        assert controller.extension_names() == ["dozor", "bad_register", "good"]

        entries = controller.extension_menu_entries()
        labels = [e["label"] for e in entries]
        assert "Дозор: правила и уведомления" in labels
        assert "Тестовое окно" in labels
        # the callback is the real registered function (opens a window)
        assert all(callable(e["callback"]) for e in entries)
    finally:
        controller.close()


def test_controller_fetch_dispatches_notifiers_and_post_fetch(
    ext_dir, pop3_stub, smtp_stub, store, tmp_path
):
    class MemoryWriter:
        def __init__(self):
            self.records = []

        def log(self, level, event, mailbox="", detail=""):
            self.records.append(
                LogRecord(0.0, check_level(level), event, mailbox, detail)
            )

        def recent(self, *args, **kwargs):
            return []

        def healthcheck(self):
            return "заглушка"

        def close(self):
            pass

    cfg = build_config(extension_config(ext_dir, pop3_stub, smtp_stub))
    journal = MemoryWriter()
    controller = AppController(
        cfg, store, config_path=tmp_path / "config.json", dblog=journal
    )
    try:
        assert controller.refresh_now() == "новых: 2"

        # extension notifications surface in the UI report queue
        reports = controller.drain_ui_reports()
        notices = [r for r in reports if type(r).__name__ == "ExtensionsNotice"]
        assert [n.status_text() for n in notices] == [
            "внимание: Авария насоса P-101 (errors)"
        ]
        # the notification landed in the journal as an extension event
        ext_events = [r for r in journal.records if r.event == "расширение"]
        assert any("внимание: Авария" in r.detail for r in ext_events)
    finally:
        controller.close()


def test_controller_extension_feed_joins_the_board(
    ext_dir, store, tmp_path, dpg_context
):
    cfg = build_config(extension_config(ext_dir))
    controller = AppController(cfg, store, config_path=tmp_path / "config.json")
    try:
        extra_boxes = controller.extension_feed_mailboxes()
        assert [mb.login for mb in extra_boxes] == ["тест-лента"]
        assert extra_boxes[0].in_feeds is True

        proxy = controller.extension_feed_store()
        rows = proxy.get_messages("тест-лента")
        assert [r["uid"] for r in rows] == ["x2", "x1"]  # newest first
        # in-memory filters of the feed work over the provider rows
        filtered = proxy.get_messages("тест-лента", text="расширения 1")
        assert [r["uid"] for r in filtered] == ["x1"]
        assert [r["uid"] for r in proxy.get_messages("тест-лента", category="report")] == ["x2"]
        # a real mailbox is routed to the storage
        assert proxy.get_messages("errors") == []

        # the full application: the extension feed appears as its own slot
        app = MailClientApp(controller)
        app.build_ui(width=1280, height=800)
        app._feeds_view.refresh()
        board = app._feeds_view._board
        titles = [feed.title for feed in board.feeds]
        assert "тест-лента (расширение)" in titles
        slot_rows = [
            feed.row("тест-лента", "x1") for feed in board.feeds
        ]
        assert any(row is not None for row in slot_rows)
    finally:
        controller.close()


def test_controller_alternative_classifier_without_llm(ext_dir, store, tmp_path):
    cfg = build_config(extension_config(ext_dir))
    controller = AppController(cfg, store, config_path=tmp_path / "config.json")
    try:
        from p_mail_client.net.pop3_client import _parse_message

        store.upsert_messages("errors", [_parse_message(1, "uid-1", ALERT)])
        store.upsert_messages("errors", [_parse_message(2, "uid-2", PLAIN)])

        report = controller.analyze_mailbox("errors", only_new=True)
        assert report.error == ""
        assert report.analyzed == 2
        by_uid = {r["uid"]: r for r in store.get_messages("errors")}
        assert by_uid["uid-1"]["category"] == "error"
        assert by_uid["uid-2"]["category"] == "junk"

        # the second pass analyzes nothing new
        assert controller.analyze_mailbox("errors", only_new=True).analyzed == 0
    finally:
        controller.close()


def test_controller_stats_export_formats(ext_dir, store, tmp_path):
    cfg = build_config(extension_config(ext_dir))
    controller = AppController(cfg, store, config_path=tmp_path / "config.json")
    try:
        formats = controller.stats_export_formats()
        assert [name for name, _handler in formats] == ["CSV", "Тест-формат"]
        # the extension handler is really called
        assert formats[1][1](tmp_path / "out", None, 14) == "тестовый экспорт готов"
    finally:
        controller.close()


def test_controller_stats_window_with_extension_exporters(
    ext_dir, store, tmp_path, dpg_context
):
    from p_mail_client.ui.stats_window import StatsWindow

    cfg = build_config(extension_config(ext_dir))
    controller = AppController(cfg, store, config_path=tmp_path / "config.json")
    try:
        app = MailClientApp(controller)
        app.build_ui(width=1280, height=800)
        app._on_open_stats()
        assert dpg.does_item_exist("stats_dialog_window")
        assert dpg.does_item_exist("stats_dialog_window_export_format")
        combo_items = dpg.get_item_configuration("stats_dialog_window_export_format")["items"]
        assert combo_items == ["CSV", "Тест-формат"]

        # export through the extension handler: the format combo selects it
        dpg.set_value("stats_dialog_window_export_format", "Тест-формат")
        window = app._stats_window
        handler = window._current_export_handler()
        assert handler(str(tmp_path / "out"), None, 14) == "тестовый экспорт готов"
    finally:
        controller.close()


def test_controller_menu_click_runs_extension_window(ext_dir, store, tmp_path, dpg_context):
    cfg = build_config(extension_config(ext_dir))
    controller = AppController(cfg, store, config_path=tmp_path / "config.json")
    try:
        app = MailClientApp(controller)
        app.build_ui(width=1280, height=800)

        # the menu bar carries the extension submenu with both entries
        assert dpg.does_item_exist(MailClientApp.MENU_BAR_TAG)
        entries = controller.extension_menu_entries()
        test_window_entry = next(e for e in entries if e["label"] == "Тестовое окно")
        app._on_extension_menu(test_window_entry["callback"])  # runs without error

        # a broken callback is caught: a notice popup instead of a crash
        app._on_extension_menu(lambda: (_ for _ in ()).throw(RuntimeError("баг")))
        assert dpg.does_item_exist(MailClientApp.NOTICE_POPUP_TAG)
    finally:
        controller.close()


def test_controller_enable_disable_through_settings(ext_dir, store, tmp_path):
    cfg = build_config(extension_config(ext_dir))
    controller = AppController(cfg, store, config_path=tmp_path / "config.json")
    try:
        assert any(
            e["label"] == "Тестовое окно" for e in controller.extension_menu_entries()
        )

        # switch the good extension off in the settings and apply them
        data = extension_config(ext_dir)
        data["extensions"] = {"directory": str(ext_dir), "enabled": {"good": False}}
        disabled = build_config(data)
        controller.apply_settings(disabled)

        # the config was saved with the new enabled map
        saved = json.loads((tmp_path / "config.json").read_text(encoding="utf-8"))
        assert saved["extensions"]["enabled"] == {"good": False}

        # the registry reloaded: the extension entry points are gone
        assert all(
            e["label"] != "Тестовое окно" for e in controller.extension_menu_entries()
        )
        assert controller.extension_feed_store() is None
        # dispatch is gated too: the good notifier no longer fires
        assert controller._extensions.collect_notifications(
            "errors", {"from_": "monitor@server", "subject": "Авария насоса"}
        ) == []
    finally:
        controller.close()


def test_settings_window_prefills_known_extensions(ext_dir, store, tmp_path, dpg_context):
    from p_mail_client.ui.settings_window import SettingsWindow

    cfg = build_config(extension_config(ext_dir))
    controller = AppController(cfg, store, config_path=tmp_path / "config.json")
    try:
        win = SettingsWindow(
            controller.config,
            on_save=lambda c: None,
            known_extensions=controller.extension_names(),
        )
        win.show()
        names = [name for name, _enabled in win._extensions_data]
        assert names == ["dozor", "bad_register", "good"]
    finally:
        controller.close()
