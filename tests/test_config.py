"""Tests for p_mail_client.config."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from p_mail_client.config import (
    Config,
    ConfigError,
    CleanupSettings,
    FetchSettings,
    LLMSettings,
    MailboxConfig,
    ReplyTemplate,
    ServerSettings,
    build_config,
    load_config,
    save_config,
)


EXAMPLE = {
    "server": {
        "smtp_host": "127.0.0.1",
        "smtp_port": 8025,
        "pop3_host": "127.0.0.1",
        "pop3_port": 8110,
        "timeout_seconds": 10,
    },
    "mailboxes": [
        {"login": "errors", "password": "", "role": "errors", "title": "Общий лог ошибок", "in_feeds": True},
        {"login": "lazurit", "password": "", "role": "warnings", "title": "Предупреждения Лазурит", "in_feeds": True},
        {"login": "stats", "password": "", "role": "stats", "title": "Статистика", "in_feeds": True},
    ],
    "fetch": {"interval_seconds": 30, "fetch_on_startup": True},
    "cleanup": {"auto": True, "older_than_days": 30, "keep_unread": False, "interval_hours": 24},
    "llm": {
        "enabled": False,
        "base_url": "http://127.0.0.1:1234/v1",
        "model": "local-model",
        "api_key": "",
        "timeout_seconds": 30,
        "max_text_length": 4000,
        "auto_reply": False,
        "min_reply_interval_seconds": 60,
    },
    "templates": [
        {
            "name": "Предупреждения Лазурит: подтверждение",
            "roles": ["warnings"],
            "subject_contains": "",
            "body": "Здравствуйте, {from_}.\n\nВаше сообщение \"{subject}\" от {date} получено и зарегистрировано.\n\nАвтоответ службы P_Mail_Client.",
            "use_llm": True,
        }
    ],
}


def test_full_correct_config():
    cfg = build_config(EXAMPLE)
    assert isinstance(cfg, Config)
    assert cfg.server.smtp_port == 8025
    assert cfg.server.pop3_port == 8110
    assert len(cfg.mailboxes) == 3
    assert cfg.mailboxes[0].login == "errors"
    assert cfg.mailboxes[0].role == "errors"
    assert cfg.mailboxes[0].in_feeds is True
    assert cfg.fetch.interval_seconds == 30
    assert cfg.fetch.fetch_on_startup is True
    assert cfg.cleanup.older_than_days == 30
    assert cfg.llm.enabled is False
    assert len(cfg.templates) == 1
    assert cfg.templates[0].use_llm is True
    assert "warnings" in cfg.templates[0].roles


def test_defaults_on_minimal_config():
    cfg = build_config({})
    assert cfg.server.smtp_host == "127.0.0.1"
    assert cfg.server.smtp_port == 8025
    assert cfg.server.pop3_port == 8110
    assert cfg.server.timeout_seconds == 10
    assert cfg.mailboxes == []
    assert cfg.fetch.interval_seconds == 30
    assert cfg.fetch.fetch_on_startup is True
    assert cfg.cleanup.auto is True
    assert cfg.cleanup.older_than_days == 30
    assert cfg.cleanup.keep_unread is False
    assert cfg.cleanup.interval_hours == 24
    assert cfg.llm.enabled is False
    assert cfg.llm.base_url == "http://127.0.0.1:1234/v1"
    assert cfg.templates == []


def test_file_not_found(tmp_path: Path):
    with pytest.raises(ConfigError, match="not found"):
        load_config(tmp_path / "no_such_file.json")


def test_broken_json(tmp_path: Path):
    p = tmp_path / "bad.json"
    p.write_text("{ not json", encoding="utf-8")
    with pytest.raises(ConfigError, match="invalid JSON"):
        load_config(p)


def test_port_out_of_range():
    with pytest.raises(ConfigError, match="smtp_port"):
        build_config({"server": {"smtp_port": 0}})
    with pytest.raises(ConfigError, match="smtp_port"):
        build_config({"server": {"smtp_port": 65536}})
    with pytest.raises(ConfigError, match="smtp_port"):
        build_config({"server": {"smtp_port": "abc"}})
    with pytest.raises(ConfigError, match="pop3_port"):
        build_config({"server": {"pop3_port": 0}})


def test_duplicate_login():
    data = {
        "mailboxes": [
            {"login": "errors", "role": "errors"},
            {"login": "ERRORS", "role": "inbox"},
        ]
    }
    with pytest.raises(ConfigError, match="duplicate"):
        build_config(data)


def test_empty_login():
    with pytest.raises(ConfigError, match="empty"):
        build_config({"mailboxes": [{"login": "  "}]})


def test_invalid_login_chars():
    with pytest.raises(ConfigError, match=r"\^\[a-z0-9"):
        build_config({"mailboxes": [{"login": "bad login"}]})
    with pytest.raises(ConfigError, match=r"\^\[a-z0-9"):
        build_config({"mailboxes": [{"login": "ошибки"}]})


def test_unknown_role():
    with pytest.raises(ConfigError, match="unknown role"):
        build_config({"mailboxes": [{"login": "x", "role": "foobar"}]})


def test_interval_too_small():
    with pytest.raises(ConfigError, match="interval_seconds"):
        build_config({"fetch": {"interval_seconds": 4}})


def test_older_than_days_too_small():
    with pytest.raises(ConfigError, match="older_than_days"):
        build_config({"cleanup": {"older_than_days": 0}})


def test_llm_enabled_without_base_url():
    with pytest.raises(ConfigError, match="base_url"):
        build_config({"llm": {"enabled": True, "base_url": "  "}})


def test_save_load_roundtrip(tmp_path: Path):
    cfg = build_config(EXAMPLE)
    path = tmp_path / "out.json"
    save_config(path, cfg)
    loaded = load_config(path)
    assert loaded.server == cfg.server
    assert loaded.mailboxes == cfg.mailboxes
    assert loaded.fetch == cfg.fetch
    assert loaded.cleanup == cfg.cleanup
    assert loaded.llm == cfg.llm
    assert loaded.templates == cfg.templates


def test_login_lowercased_and_mailbox_lookup():
    cfg = build_config(
        {
            "mailboxes": [
                {"login": "ERRORS", "role": "errors", "title": "Errors"},
            ]
        }
    )
    assert cfg.mailboxes[0].login == "errors"
    found = cfg.mailbox("ERRORS")
    assert found is not None
    assert found.login == "errors"
    assert found.role == "errors"
    assert cfg.mailbox("missing") is None


def test_load_example_from_repo(tmp_path: Path):
    """If config.example.json is available next to tests, load it."""
    # Write the same content as config.example.json
    p = tmp_path / "config.example.json"
    p.write_text(json.dumps(EXAMPLE, ensure_ascii=False, indent=2), encoding="utf-8")
    cfg = load_config(p)
    assert len(cfg.mailboxes) == 3
    assert cfg.mailbox("lazurit") is not None


def test_mysql_log_and_extensions_defaults_and_validation(tmp_path: Path):
    cfg = build_config({})
    assert cfg.mysql_log.enabled is False
    assert cfg.mysql_log.host == "MES1"
    assert cfg.mysql_log.port == 3306
    assert cfg.mysql_log.database == "coordinator"
    assert cfg.mysql_log.user == "xampp"
    assert cfg.mysql_log.table == "p_mail_client_log"
    assert cfg.extensions.directory == "extensions"
    assert cfg.extensions.enabled == {}

    with pytest.raises(ConfigError, match="mysql_log.table"):
        build_config({"mysql_log": {"table": "bad-table!"}})
    with pytest.raises(ConfigError, match="extensions.enabled"):
        build_config({"extensions": {"enabled": {"ext1": "yes"}}})

    custom = build_config(
        {
            "mysql_log": {"enabled": True, "host": "db.local", "port": 3307, "password": "secret"},
            "extensions": {"directory": "plugins", "enabled": {"ext1": True}},
        }
    )
    out = tmp_path / "full.json"
    save_config(out, custom)
    reloaded = load_config(out)
    assert reloaded.mysql_log == custom.mysql_log
    assert reloaded.extensions == custom.extensions
