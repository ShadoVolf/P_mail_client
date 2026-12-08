"""Tests for p_mail_client.ui (theme, layout, MailClientApp, SettingsWindow)."""

from __future__ import annotations

import ast
from pathlib import Path

import dearpygui.dearpygui as dpg
import pytest

from p_mail_client.config import Config, ConfigError, MailboxConfig, build_config
from p_mail_client.ui import layout, theme
from p_mail_client.ui.app import MailClientApp
from p_mail_client.ui.settings_window import (
    SettingsWindow,
    config_to_form_dict,
    form_dict_to_config,
)


@pytest.fixture()
def dpg_context():
    dpg.create_context()
    try:
        yield
    finally:
        dpg.destroy_context()


# -- layout --------------------------------------------------------------------


def test_compute_main_layout_1920x1080():
    screen = layout.Rect(0, 0, 1920, 1080)
    ml = layout.compute_main_layout(1920, 1080)

    panels = [ml.left, ml.feeds_area, ml.status_bar]
    for rect in panels:
        assert rect.inside(screen)

    assert not ml.left.intersects(ml.feeds_area)
    assert not ml.left.intersects(ml.status_bar)
    assert not ml.feeds_area.intersects(ml.status_bar)

    # Left panel is roughly ~26% of screen width
    assert 0.22 <= ml.left.width / 1920 <= 0.30


@pytest.mark.parametrize("count", [1, 2, 4])
def test_feed_layout_non_overlapping_and_inside(count: int):
    ml = layout.compute_main_layout(1920, 1080)
    slots = layout.feed_layout(ml.feeds_area, count=count)
    assert len(slots) == count

    for i, rect in enumerate(slots):
        assert rect.inside(ml.feeds_area)
        for j in range(i + 1, len(slots)):
            assert not rect.intersects(slots[j])


@pytest.mark.parametrize("count", list(range(1, 13)))
def test_slot_grid_shape_near_square(count: int):
    cols, rows = layout.slot_grid_shape(count)
    assert cols * rows >= count
    assert abs(cols - rows) <= 1


def test_slot_grid_shape_known_values():
    assert layout.slot_grid_shape(1) == (1, 1)
    assert layout.slot_grid_shape(2) == (2, 1)
    assert layout.slot_grid_shape(4) == (2, 2)
    assert layout.slot_grid_shape(6) == (3, 2)
    assert layout.slot_grid_shape(12) == (4, 3)


@pytest.mark.parametrize("count", list(range(1, 13)))
def test_compute_slot_rects_auto_fit(count: int):
    area = layout.Rect(0, 40, 900, 700)
    rects = layout.compute_slot_rects(count, area)
    assert len(rects) == count
    for rect in rects:
        assert rect.inside(area), rect
    for i, rect in enumerate(rects):
        for j in range(i + 1, len(rects)):
            assert not rect.intersects(rects[j]), (i, j)


def test_compute_slot_rects_resizes_with_screen():
    small = layout.compute_slot_rects(4, layout.Rect(0, 30, 800, 500))
    large = layout.compute_slot_rects(4, layout.Rect(0, 30, 1920, 1000))
    assert large[0].width > small[0].width
    assert large[0].height > small[0].height


def test_feed_layout_invalid_count():
    area = layout.Rect(0, 0, 800, 600)
    with pytest.raises(ValueError):
        layout.feed_layout(area, count=3)


def test_dialog_rect_fits_screen():
    for w, h in [(1920, 1080), (800, 600)]:
        screen = layout.Rect(0, 0, w, h)
        dlg = layout.dialog_rect(w, h)
        assert dlg.inside(screen)


# -- theme ---------------------------------------------------------------------


def test_palette_all_rgba_len4():
    assert theme.PALETTE
    for name, color in theme.PALETTE.items():
        assert isinstance(color, tuple), name
        assert len(color) == 4, name
        assert all(isinstance(c, int) and 0 <= c <= 255 for c in color), name

    for role in ("errors", "warnings", "stats", "inbox", "custom"):
        col = theme.role_color(role)
        assert len(col) == 4


def test_theme_tags_created_in_dpg_context(dpg_context):
    created = theme.setup_theme()
    assert set(created) == set(theme.THEME_TAGS)
    for tag in theme.THEME_TAGS:
        assert dpg.does_item_exist(tag)
    assert dpg.does_item_exist(theme.USE_BUTTON_THEME)
    assert dpg.does_item_exist(theme.NOT_USE_BUTTON_THEME)


# -- app & settings window (controller abstraction) ----------------------------


class StubController:
    def __init__(self, cfg: Config) -> None:
        self._config = cfg
        self.saved_configs: list[Config] = []
        self.refreshed = 0

    @property
    def config(self) -> Config:
        return self._config

    def unread_counts(self) -> dict[str, int]:
        return {mb.login: idx + 1 for idx, mb in enumerate(self._config.mailboxes)}

    def total_messages(self) -> int:
        return 15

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
        self.saved_configs.append(new_config)
        return self._config

    def refresh_now(self) -> str:
        self.refreshed += 1
        return "обновлено писем: 0"


def test_main_app_builds_and_toggles_mailboxes(dpg_context):
    cfg = build_config(
        {
            "mailboxes": [
                {"login": "errors", "role": "errors", "title": "Ошибки", "in_feeds": True},
                {"login": "lazurit", "role": "warnings", "title": "Лазурит", "in_feeds": False},
            ]
        }
    )
    ctrl = StubController(cfg)
    app = MailClientApp(ctrl)
    ml = app.build_ui(width=1280, height=800)

    assert dpg.does_item_exist(MailClientApp.MAIN_PANEL_TAG)
    assert dpg.does_item_exist(MailClientApp.LEFT_LIST_TAG)
    assert dpg.does_item_exist(MailClientApp.STATUS_BOX_TAG)
    assert "127.0.0.1:8110" in dpg.get_value(MailClientApp.STATUS_TEXT_TAG)
    assert "писем: 15" in dpg.get_value(MailClientApp.STATUS_TEXT_TAG)

    app._on_toggle_feed("lazurit")
    assert ctrl.config.mailbox("lazurit").in_feeds is True


def test_main_app_slot_count_switch(dpg_context):
    cfg = build_config(
        {
            "mailboxes": [
                {"login": "errors", "role": "errors", "title": "Ошибки", "in_feeds": True},
            ],
            "appearance": {"slots": 2},
        }
    )
    ctrl = StubController(cfg)
    app = MailClientApp(ctrl)
    app.build_ui(width=1280, height=800)

    # the appearance section drives the initial slot count
    assert app._slot_count == 2
    assert dpg.get_value(MailClientApp.SLOT_INPUT_TAG) == 2

    app._set_slot_count(6)
    assert app._slot_count == 6
    assert dpg.get_value(MailClientApp.SLOT_INPUT_TAG) == 6


def test_settings_window_edits_and_saves_all_sections(dpg_context):
    cfg = build_config(
        {
            "mailboxes": [
                {"login": "errors", "password": "secret", "role": "errors", "in_feeds": True}
            ],
            "templates": [
                {"name": "T1", "roles": ["warnings"], "body": "Hi {from_}", "use_llm": True}
            ],
            "mysql_log": {"enabled": True, "password": "dbpw"},
            "extensions": {"directory": "ext_dir", "enabled": {"sample": True}},
        }
    )
    saved: list[Config] = []
    win = SettingsWindow(cfg, on_save=saved.append)
    win.show()

    # Password inputs must be masked
    assert dpg.get_item_configuration(win._llm_fields["api_key"])["password"] is True
    assert dpg.get_item_configuration(win._mysql_fields["password"])["password"] is True
    assert dpg.get_item_configuration(win._mailbox_widgets[0]["password"])["password"] is True

    # Change fetch interval and cleanup days live via widget values
    dpg.set_value(win._fetch_fields["interval_seconds"], 45)
    dpg.set_value(win._cleanup_fields["older_than_days"], 14)
    dpg.set_value(win._mysql_fields["host"], "MES2")

    win._handle_save()
    assert len(saved) == 1
    assert saved[0].fetch.interval_seconds == 45
    assert saved[0].cleanup.older_than_days == 14
    assert saved[0].mysql_log.host == "MES2"
    assert saved[0].mysql_log.password == "dbpw"
    assert saved[0].extensions.enabled == {"sample": True}

    # appearance section: the slot count survives the form roundtrip
    # (_handle_save closes the modal, so the window is rebuilt first)
    win.show()
    dpg.set_value(win._appearance_fields["slots"], 6)
    win._handle_save()
    assert saved[1].appearance.slots == 6


def test_settings_form_roundtrip_and_validation():
    cfg = build_config(
        {
            "mailboxes": [MailboxConfig("errors", "pw", "errors", "Ошибки", True).__dict__],
            "mysql_log": {"enabled": True, "host": "MES1", "port": 3306},
            "extensions": {"directory": "extensions", "enabled": {"notifier": False}},
            "appearance": {"slots": 3},
        }
    )
    form = config_to_form_dict(cfg)
    rebuilt = form_dict_to_config(form)
    assert rebuilt == cfg

    form["fetch"]["interval_seconds"] = 2
    with pytest.raises(ConfigError):
        form_dict_to_config(form)

    form["fetch"]["interval_seconds"] = 30
    form["appearance"]["slots"] = 13
    with pytest.raises(ConfigError):
        form_dict_to_config(form)


def test_ui_layer_has_no_direct_poplib_smtplib_or_sqlite_imports():
    ui_dir = Path(__file__).resolve().parent.parent / "p_mail_client" / "ui"
    forbidden = {"poplib", "smtplib", "sqlite3"}
    for py_file in ui_dir.glob("*.py"):
        tree = ast.parse(py_file.read_text(encoding="utf-8"), filename=str(py_file))
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    assert alias.name.split(".")[0] not in forbidden, py_file
            elif isinstance(node, ast.ImportFrom) and node.module:
                top = node.module.split(".")[0]
                assert top not in forbidden, py_file
                assert not node.module.startswith("p_mail_client.net"), py_file
                assert not node.module.startswith("p_mail_client.storage"), py_file


def test_app_controller_create_and_live_settings(tmp_path: Path, dpg_context):
    from p_mail_client.config import save_config
    from p_mail_client.main import create_app

    cfg_path = tmp_path / "config.json"
    example_path = Path(__file__).resolve().parent.parent / "config.example.json"
    db_path = tmp_path / "cache.db"

    app, ctrl = create_app(config_path=cfg_path, db_path=db_path, example_path=example_path)
    try:
        assert len(ctrl.config.mailboxes) == 3
        app.build_ui(width=1280, height=800)
        assert ctrl.total_messages() == 0

        # Toggle in_feeds persists config.json
        ctrl.toggle_mailbox_in_feeds("errors")
        assert cfg_path.is_file()
        assert ctrl.config.mailbox("errors").in_feeds is False

        # Live settings update changes fetch interval and cleanup without restart
        edited = form_dict_to_config(config_to_form_dict(ctrl.config))
        edited.fetch.interval_seconds = 60
        edited.cleanup.older_than_days = 7
        ctrl.apply_settings(edited)
        assert ctrl.fetch_interval_seconds == 60
        assert ctrl.cleanup_settings.older_than_days == 7
    finally:
        ctrl.close()


def test_bundled_fonts_and_setup_fonts(dpg_context):
    root = Path(__file__).resolve().parent.parent
    fonts_dir = root / "fonts"
    assert (fonts_dir / "fonts.py").is_file()
    assert (fonts_dir / "MonoCondensed.otf").is_file()
    assert (fonts_dir / "ArialRegular.ttf").is_file()
    assert (fonts_dir / "Roboto-Regular.ttf").is_file()

    found = theme.find_cyrillic_font()
    assert found is not None
    assert found.parent == fonts_dir

    font_tag = theme.setup_fonts()
    assert font_tag == theme.DEFAULT_FONT_TAG
    assert dpg.does_item_exist(theme.FONT_REGISTRY_TAG)
    assert dpg.does_item_exist(theme.DEFAULT_FONT_TAG)


def test_bundled_fonts_meipass_resolution(tmp_path: Path, monkeypatch):
    meipass = tmp_path / "_internal"
    bundled_fonts = meipass / "fonts"
    bundled_fonts.mkdir(parents=True)
    fake_font = bundled_fonts / "MonoCondensed.otf"
    fake_font.write_bytes(b"OTTO")

    monkeypatch.setattr(
        "p_mail_client.ui.theme.sys",
        type("FakeSys", (), {"_MEIPASS": str(meipass)}),
        raising=False,
    )
    found = theme.find_cyrillic_font()
    assert found == fake_font


def test_fonts_module_setup_helpers(dpg_context):
    from fonts.fonts import resolve_font_path, setup_fonts, setup_fonts_1

    assert resolve_font_path("MonoCondensed").is_file()
    assert resolve_font_path("ArialRegular").is_file()
    assert resolve_font_path("Roboto-Regular").is_file()

    f1 = setup_fonts(dpg, "MonoCondensed")
    assert f1 is not None
    f2 = setup_fonts_1(dpg, "ArialRegular")
    assert f2 is not None


def test_dpg1_cyrillic_remap_helper(monkeypatch):
    calls: list[tuple] = []

    class FakeDpg:
        mvFontRangeHint_Default = 1
        mvFontRangeHint_Cyrillic = 2

        @staticmethod
        def add_font_range_hint(hint):
            calls.append(("hint", hint))

        @staticmethod
        def add_font_range(start, end):
            calls.append(("range", start, end))

        @staticmethod
        def add_char_remap(src, dst):
            calls.append(("remap", src, dst))

    monkeypatch.setattr(theme, "dpg", FakeDpg)
    theme._apply_cyrillic_remap_dpg1()

    assert ("hint", 2) in calls
    assert ("range", 0x0400, 0x04FF) in calls
    assert ("remap", 0x00C0, 0x0410) in calls  # А
    assert ("remap", 0x00DF, 0x042F) in calls  # Я
    assert ("remap", 0x00E0, 0x0430) in calls  # а
    assert ("remap", 0x00FF, 0x044F) in calls  # я
    assert ("remap", 0x00A8, 0x0401) in calls  # Ё
    assert ("remap", 0x00B8, 0x0451) in calls  # ё


def test_dpg_needs_explicit_ranges_for_1x_and_20x(monkeypatch):
    monkeypatch.setattr(theme.importlib.metadata, "version", lambda _pkg: "1.11.1")
    assert theme._dpg_needs_explicit_ranges() is True

    monkeypatch.setattr(theme.importlib.metadata, "version", lambda _pkg: "2.0.0")
    assert theme._dpg_needs_explicit_ranges() is True

    monkeypatch.setattr(theme.importlib.metadata, "version", lambda _pkg: "2.0.9")
    assert theme._dpg_needs_explicit_ranges() is True

    monkeypatch.setattr(theme.importlib.metadata, "version", lambda _pkg: "2.1.0")
    assert theme._dpg_needs_explicit_ranges() is False

    monkeypatch.setattr(theme.importlib.metadata, "version", lambda _pkg: "2.3.1")
    assert theme._dpg_needs_explicit_ranges() is False


def test_setup_fonts_applies_cyrillic_ranges_on_dpg_2_0(dpg_context, monkeypatch):
    monkeypatch.setattr(theme.importlib.metadata, "version", lambda _pkg: "2.0.0")
    called: list[str] = []
    orig = theme._apply_cyrillic_remap_dpg1

    def spy():
        called.append("remap")
        # DearPyGui 2.3.1 marks add_font_range_hint deprecated; call char_remap only
        theme.dpg.add_char_remap(0x00A8, 0x0401)

    monkeypatch.setattr(theme, "_apply_cyrillic_remap_dpg1", spy)
    tag = theme.setup_fonts()
    assert tag == theme.DEFAULT_FONT_TAG
    assert len(called) >= 1 and all(item == "remap" for item in called)
    _ = orig


def test_ascii_safe_font_path_handles_cyrillic_directories(tmp_path: Path, dpg_context):
    root = Path(__file__).resolve().parent.parent
    src_font = root / "fonts" / "MonoCondensed.otf"

    cyr_dir = tmp_path / "кириллица" / "папка со шрифтами"
    cyr_dir.mkdir(parents=True)
    cyr_font = cyr_dir / "MonoCondensed.otf"
    cyr_font.write_bytes(src_font.read_bytes())

    safe = theme._ascii_safe_font_path(cyr_font)
    assert safe.isascii()
    assert Path(safe).is_file()
    assert Path(safe).read_bytes() == src_font.read_bytes()

    tag = theme.setup_fonts(candidates=[str(cyr_font)])
    assert tag == theme.DEFAULT_FONT_TAG
    assert dpg.does_item_exist(theme.DEFAULT_FONT_TAG)
    cfg = dpg.get_item_configuration(theme.DEFAULT_FONT_TAG)
    assert cfg["file"].isascii()


def test_ascii_safe_font_path_prefers_relative_under_cwd(monkeypatch):
    root = Path(__file__).resolve().parent.parent
    src_font = root / "fonts" / "MonoCondensed.otf"
    monkeypatch.chdir(root)
    safe = theme._ascii_safe_font_path(src_font)
    assert safe == "fonts/MonoCondensed.otf"


def test_modern_theme_font_hierarchy_and_cards(dpg_context):
    font_tag = theme.setup_fonts()
    assert font_tag == theme.DEFAULT_FONT_TAG
    assert dpg.does_item_exist(theme.HEADER_FONT_TAG)
    assert dpg.does_item_exist(theme.SMALL_FONT_TAG)

    created = theme.setup_theme()
    assert theme.CARD_THEME in created
    assert theme.STATUS_BAR_THEME in created
    assert dpg.does_item_exist(theme.CARD_THEME)
    assert dpg.does_item_exist(theme.STATUS_BAR_THEME)


def test_main_app_connection_status_row(dpg_context):
    """The status bar carries the colored SMTP/POP3/LLM row (step 17).

    Before the first check finishes the row shows a placeholder; after
    render_connection_status the labels follow the check results:
    green OK/ON, muted for an available-but-disabled service, red OFF.
    """
    from p_mail_client.net.healthcheck import CheckResult
    from p_mail_client.ui import theme as _theme

    cfg = build_config(
        {
            "mailboxes": [
                {"login": "errors", "role": "errors", "title": "Ошибки", "in_feeds": True},
            ]
        }
    )
    ctrl = StubController(cfg)
    app = MailClientApp(ctrl)
    app.build_ui(width=1280, height=800)

    # placeholder until the background checker returns its first pass
    children = dpg.get_item_children(MailClientApp.STATUS_CONN_TAG, 1)
    assert children
    assert "проверка соединений" in dpg.get_value(children[0])

    app.render_connection_status(
        [
            CheckResult("SMTP", True, "EHLO ok"),
            CheckResult("POP3", True, "вход errors, писем: 0"),
            CheckResult("LLM", True, "доступен, но выключен в настройках", disabled=True),
        ]
    )
    kids = dpg.get_item_children(MailClientApp.STATUS_CONN_TAG, 1)
    assert [dpg.get_value(k) for k in kids] == ["SMTP OK", "POP3 OK", "LLM ON"]
    # DearPyGui returns colors normalized to 0..1: compare via 0..255
    def _as255(color):
        return tuple(int(round(float(c) * 255)) for c in color)

    colors = [_as255(dpg.get_item_configuration(k)["color"]) for k in kids]
    assert colors[0] == _theme.OK
    assert colors[1] == _theme.OK
    assert colors[2] == _theme.MUTED

    app.render_connection_status(
        [
            CheckResult("SMTP", False, "нет связи"),
            CheckResult("POP3", False, "нет связи"),
            CheckResult("LLM", False, "нет связи"),
        ]
    )
    kids = dpg.get_item_children(MailClientApp.STATUS_CONN_TAG, 1)
    assert [dpg.get_value(k) for k in kids] == ["SMTP OFF", "POP3 OFF", "LLM OFF"]
    assert all(_as255(dpg.get_item_configuration(k)["color"]) == _theme.BAD for k in kids)
