"""Mailbox admin functions of the controller: add row, slot count,
auto-registration of the special-function DB mailboxes."""

from __future__ import annotations

from pathlib import Path

import pytest

from p_mail_client.config import build_config
from p_mail_client.main import AppController, _role_from_db_text
from p_mail_client.storage import MessageStore


@pytest.fixture()
def controller(tmp_path: Path):
    cfg_path = tmp_path / "config.json"
    store = MessageStore(tmp_path / "cache.db")
    ctrl = AppController(build_config({}), store, config_path=cfg_path)
    yield ctrl
    ctrl.close()


def test_add_mailbox_row_appends_and_saves(controller):
    notice = controller.add_mailbox_row()
    assert "mailbox_1" in notice
    assert controller.config.mailbox("mailbox_1") is not None
    row = controller.config.mailbox("mailbox_1")
    assert row.password == ""
    assert row.in_feeds is False

    # the row survives a reload from config.json
    from p_mail_client.config import load_config

    loaded = load_config(controller.config_path)
    assert loaded.mailbox("mailbox_1") is not None

    # the next row gets the next free index
    notice2 = controller.add_mailbox_row()
    assert "mailbox_2" in notice2


def test_set_slot_count_persists(controller):
    controller.set_slot_count(6)
    assert controller.config.appearance.slots == 6
    from p_mail_client.config import load_config

    assert load_config(controller.config_path).appearance.slots == 6


def test_set_slot_count_clamps(controller):
    controller.set_slot_count(99)
    assert controller.config.appearance.slots == 12
    controller.set_slot_count(0)
    assert controller.config.appearance.slots == 1


def test_role_from_db_text():
    assert _role_from_db_text("errors", "") == "errors"
    assert _role_from_db_text("lazurit warnings", "") == "warnings"
    assert _role_from_db_text("", "статистика за сутки") == "stats"
    assert _role_from_db_text("special", "") == "custom"


def test_autoregister_db_mailboxes_adds_special_rows(controller, monkeypatch):
    rows = [
        {"login": "errors", "func": "errors", "description": "Общий лог ошибок", "password": ""},
        {"login": "lazurit", "func": "warnings", "description": "Предупреждения Лазурит", "password": "pw"},
        {"login": "plain", "func": "", "description": "обычный ящик", "password": ""},
        {"login": "errors", "func": "errors", "description": "dup", "password": ""},
    ]
    monkeypatch.setattr(
        "p_mail_client.dblog.fetch_server_mailboxes", lambda settings: rows
    )
    notice = controller.autoregister_db_mailboxes()
    assert "добавлено 2" in notice
    assert controller.config.mailbox("errors").role == "errors"
    assert controller.config.mailbox("lazurit").role == "warnings"
    assert controller.config.mailbox("lazurit").in_feeds is True
    assert controller.config.mailbox("lazurit").password == "pw"
    assert controller.config.mailbox("plain") is None

    # second run skips the already registered logins
    notice2 = controller.autoregister_db_mailboxes()
    assert "добавлено" not in notice2
    assert "уже есть" in notice2


def test_autoregister_without_db_reports_readable_error(controller, monkeypatch):
    from p_mail_client.dblog import DbLogError

    def _fail(settings):
        raise DbLogError("не удалось подключиться к БД MES1")

    monkeypatch.setattr("p_mail_client.dblog.fetch_server_mailboxes", _fail)
    notice = controller.autoregister_db_mailboxes()
    assert notice.startswith("авторегистрация невозможна")
    assert "MES1" in notice
