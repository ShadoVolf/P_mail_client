"""Tests: quick slot-count preset buttons, resilient slot saving,
compose-to-addressee flow and the near full-screen mailboxes form."""

from __future__ import annotations

from pathlib import Path

import dearpygui.dearpygui as dpg
import pytest

from p_mail_client.config import Config, build_config
from p_mail_client.storage import MessageStore
from p_mail_client.ui import theme
from p_mail_client.ui.app import SLOT_PRESETS, MailClientApp
from p_mail_client.ui.compose_window import ComposeDraft, ComposeModel, ComposeWindow

from tests.test_app_integration import IntegrationController


@pytest.fixture
def dpg_context():
    dpg.create_context()
    try:
        yield
    finally:
        dpg.destroy_context()


@pytest.fixture
def config() -> Config:
    return build_config(
        {
            "mailboxes": [
                {"login": "errors", "role": "errors", "title": "Ошибки", "in_feeds": True},
                {"login": "lazurit", "role": "warnings", "title": "Лазурит", "in_feeds": True},
            ]
        }
    )


@pytest.fixture
def store(tmp_path: Path):
    return MessageStore(tmp_path / "cache.db")


@pytest.fixture
def controller(config, store):
    return IntegrationController(config, store)


@pytest.fixture
def app(controller, dpg_context):
    app = MailClientApp(controller)
    app.build_ui(width=1280, height=800)
    return app


# -- quick slot-count presets -------------------------------------------------


def test_preset_buttons_exist_and_are_clickable(app):
    """Every preset digit button exists in the sidebar and switches the count."""
    for preset in SLOT_PRESETS:
        tag = f"{MailClientApp.MAIN_PANEL_TAG}_preset_{preset}"
        assert dpg.does_item_exist(tag), f"preset button {preset} missing"
        assert callable(dpg.get_item_callback(tag))

    dpg.get_item_callback(f"{MailClientApp.MAIN_PANEL_TAG}_preset_6")(None, None)
    assert app._slot_count == 6
    assert dpg.get_value(app.SLOT_INPUT_TAG) == 6
    visible_slots = sum(
        1 for i in range(16) if dpg.does_item_exist(f"feeds_slot_{i}")
    )
    assert visible_slots == 6

    dpg.get_item_callback(f"{MailClientApp.MAIN_PANEL_TAG}_preset_12")(None, None)
    assert app._slot_count == 12

    dpg.get_item_callback(f"{MailClientApp.MAIN_PANEL_TAG}_preset_1")(None, None)
    assert app._slot_count == 1


def test_preset_highlight_follows_active_count(app):
    """The active preset is bound to the accent theme, the rest stay subtle."""
    accent_id = dpg.get_alias_id(theme.ACCENT_BUTTON_THEME)
    subtle_id = dpg.get_alias_id(theme.SUBTLE_BUTTON_THEME)

    def bound(tag):
        return dpg.get_item_theme(tag)

    app._set_slot_count(6)
    assert bound(f"{MailClientApp.MAIN_PANEL_TAG}_preset_6") in (theme.ACCENT_BUTTON_THEME, accent_id)
    assert bound(f"{MailClientApp.MAIN_PANEL_TAG}_preset_4") in (theme.SUBTLE_BUTTON_THEME, subtle_id)
    app._set_slot_count(4)
    assert bound(f"{MailClientApp.MAIN_PANEL_TAG}_preset_4") in (theme.ACCENT_BUTTON_THEME, accent_id)


def test_set_slot_count_survives_config_save_error(app, controller):
    """A failing config write must not abort the slot switch."""

    def broken_save(count):
        raise RuntimeError("disk full")

    controller.set_slot_count = broken_save
    app._set_slot_count(2)
    assert app._slot_count == 2
    visible_slots = sum(
        1 for i in range(16) if dpg.does_item_exist(f"feeds_slot_{i}")
    )
    assert visible_slots == 2
    assert "конфиг не сохранен" in (app._status_notice or "")


# -- compose to addressee ------------------------------------------------------


def test_open_compose_to_prefills_addressee(app):
    app._open_compose_to("lazurit")
    assert dpg.does_item_exist("compose_window")
    assert dpg.get_value("compose_window_to") == "lazurit"
    assert dpg.get_value("compose_window_from") == "errors"


def _addressee_picker(app):
    """Find the recipient picker combo of the open compose window.

    The "От" sender combo lists the same logins but has no callback;
    only the picker carries one.
    """
    for item in dpg.get_all_items():
        try:
            if dpg.get_item_info(item)["type"].endswith("mvCombo"):
                cfg = dpg.get_item_configuration(item)
                items = cfg.get("items") or []
                if "lazurit" in items and "errors" in items and callable(cfg.get("callback")):
                    return item
        except Exception:
            continue
    return None


def test_compose_window_offers_addressee_picker(app):
    """The 'Кому' row carries a picker listing the configured mailboxes."""
    app._open_compose_new()
    picker = _addressee_picker(app)
    assert picker is not None, "addressee picker combo is missing"
    assert dpg.get_item_configuration(picker)["items"] == ["errors", "lazurit"]


def test_addressee_picker_fills_recipient_field(app):
    app._open_compose_new()
    picker = _addressee_picker(app)
    assert picker is not None
    dpg.get_item_callback(picker)(picker, "lazurit")
    assert dpg.get_value("compose_window_to") == "lazurit"


def test_compose_model_send_uses_prefilled_addressee(app, controller):
    app._open_compose_to("lazurit")
    window = app._compose_window
    assert isinstance(window, ComposeWindow)
    model: ComposeModel = window._model
    model.send(
        ComposeDraft(
            sender=dpg.get_value("compose_window_from"),
            recipient=dpg.get_value("compose_window_to"),
            subject="проверка адресата",
            body="текст",
        )
    )
    assert controller.sent == [("errors", "lazurit", "проверка адресата", "текст")]


# -- mailboxes form size --------------------------------------------------------


def test_mailboxes_form_is_near_fullscreen(app):
    from p_mail_client.ui.settings_window import SETTINGS_WINDOW_TAG

    app.open_settings()
    w = int(dpg.get_item_width(SETTINGS_WINDOW_TAG))
    h = int(dpg.get_item_height(SETTINGS_WINDOW_TAG))
    # default headless screen 1280x800 -> ~94% of it
    assert w >= 1150
    assert h >= 730
