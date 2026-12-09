"""Configuration loading, validation and saving for P_Mail_Client."""

from __future__ import annotations

import json
import re
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any, Optional

LOGIN_RE = re.compile(r"^[a-z0-9._-]+$")
KNOWN_ROLES = frozenset({"errors", "warnings", "stats", "inbox", "custom"})


class ConfigError(Exception):
    """Raised when configuration is missing, invalid or cannot be loaded/saved."""


@dataclass
class ServerSettings:
    smtp_host: str = "127.0.0.1"
    smtp_port: int = 8025
    pop3_host: str = "127.0.0.1"
    pop3_port: int = 8110
    timeout_seconds: int = 10


@dataclass
class MailboxConfig:
    login: str
    password: str = ""
    role: str = "inbox"
    title: str = ""
    in_feeds: bool = False

    def __post_init__(self) -> None:
        self.login = self.login.lower().strip()
        if not self.title:
            self.title = self.login


@dataclass
class FetchSettings:
    interval_seconds: int = 30
    fetch_on_startup: bool = True


@dataclass
class CleanupSettings:
    auto: bool = True
    older_than_days: int = 30
    keep_unread: bool = False
    interval_hours: int = 24


@dataclass
class LLMSettings:
    enabled: bool = False
    base_url: str = "http://127.0.0.1:1234/v1"
    model: str = "local-model"
    api_key: str = ""
    timeout_seconds: int = 30
    max_text_length: int = 4000
    auto_reply: bool = False
    min_reply_interval_seconds: int = 60


@dataclass
class ReplyTemplate:
    name: str
    roles: list[str] = field(default_factory=list)
    subject_contains: str = ""
    body: str = ""
    use_llm: bool = False


@dataclass
class MySQLLogSettings:
    enabled: bool = False
    host: str = "MES1"
    port: int = 3306
    database: str = "coordinator"
    user: str = "xampp"
    password: str = ""
    table: str = "p_mail_client_log"
    connect_timeout_seconds: int = 5


@dataclass
class ExtensionsSettings:
    directory: str = "extensions"
    enabled: dict[str, bool] = field(default_factory=dict)


@dataclass
class AppearanceSettings:
    """Appearance settings: feed slot count and per-slot mailbox assignments.

    ``slots`` sets the number of feed slots (1..12). ``slot_assignments``
    optionally maps each slot index (0-based) to a list of mailbox logins;
    when empty, mailboxes with ``in_feeds=True`` are auto-distributed.
    """

    slots: int = 4
    slot_assignments: list[list[str]] = field(default_factory=list)


@dataclass
class Config:
    server: ServerSettings = field(default_factory=ServerSettings)
    mailboxes: list[MailboxConfig] = field(default_factory=list)
    fetch: FetchSettings = field(default_factory=FetchSettings)
    cleanup: CleanupSettings = field(default_factory=CleanupSettings)
    llm: LLMSettings = field(default_factory=LLMSettings)
    templates: list[ReplyTemplate] = field(default_factory=list)
    mysql_log: MySQLLogSettings = field(default_factory=MySQLLogSettings)
    extensions: ExtensionsSettings = field(default_factory=ExtensionsSettings)
    appearance: AppearanceSettings = field(default_factory=AppearanceSettings)

    def mailbox(self, login: str) -> Optional[MailboxConfig]:
        """Return mailbox by login (case-insensitive) or None."""
        key = login.lower().strip()
        for mb in self.mailboxes:
            if mb.login == key:
                return mb
        return None


def _require_dict(data: Any, name: str) -> dict:
    if not isinstance(data, dict):
        raise ConfigError(f"{name} must be an object, got {type(data).__name__}")
    return data


def _int_field(data: dict, key: str, default: int, *, min_val: int | None = None, max_val: int | None = None, name: str = "") -> int:
    label = name or key
    if key not in data:
        return default
    val = data[key]
    if isinstance(val, bool) or not isinstance(val, int):
        raise ConfigError(f"{label}: expected integer, got {type(val).__name__}")
    if min_val is not None and val < min_val:
        raise ConfigError(f"{label}: must be >= {min_val}, got {val}")
    if max_val is not None and val > max_val:
        raise ConfigError(f"{label}: must be <= {max_val}, got {val}")
    return val


def _str_field(data: dict, key: str, default: str = "", *, required: bool = False, name: str = "") -> str:
    label = name or key
    if key not in data:
        if required:
            raise ConfigError(f"{label}: required field is missing")
        return default
    val = data[key]
    if not isinstance(val, str):
        raise ConfigError(f"{label}: expected string, got {type(val).__name__}")
    return val


def _bool_field(data: dict, key: str, default: bool, *, name: str = "") -> bool:
    label = name or key
    if key not in data:
        return default
    val = data[key]
    if not isinstance(val, bool):
        raise ConfigError(f"{label}: expected boolean, got {type(val).__name__}")
    return val


def _parse_server(data: Any) -> ServerSettings:
    d = _require_dict(data if data is not None else {}, "server")
    return ServerSettings(
        smtp_host=_str_field(d, "smtp_host", "127.0.0.1"),
        smtp_port=_int_field(d, "smtp_port", 8025, min_val=1, max_val=65535, name="server.smtp_port"),
        pop3_host=_str_field(d, "pop3_host", "127.0.0.1"),
        pop3_port=_int_field(d, "pop3_port", 8110, min_val=1, max_val=65535, name="server.pop3_port"),
        timeout_seconds=_int_field(d, "timeout_seconds", 10, min_val=1, name="server.timeout_seconds"),
    )


def _parse_mailbox(item: Any, index: int) -> MailboxConfig:
    d = _require_dict(item, f"mailboxes[{index}]")
    login = _str_field(d, "login", required=True, name=f"mailboxes[{index}].login").lower().strip()
    if not login:
        raise ConfigError(f"mailboxes[{index}].login: must not be empty")
    if not LOGIN_RE.match(login):
        raise ConfigError(
            f"mailboxes[{index}].login: must match ^[a-z0-9._-]+$, got {login!r}"
        )
    role = _str_field(d, "role", "inbox", name=f"mailboxes[{index}].role").lower().strip()
    if role not in KNOWN_ROLES:
        raise ConfigError(
            f"mailboxes[{index}].role: unknown role {role!r}; "
            f"allowed: {', '.join(sorted(KNOWN_ROLES))}"
        )
    return MailboxConfig(
        login=login,
        password=_str_field(d, "password", "", name=f"mailboxes[{index}].password"),
        role=role,
        title=_str_field(d, "title", "", name=f"mailboxes[{index}].title"),
        in_feeds=_bool_field(d, "in_feeds", False, name=f"mailboxes[{index}].in_feeds"),
    )


def _parse_mailboxes(data: Any) -> list[MailboxConfig]:
    if data is None:
        return []
    if not isinstance(data, list):
        raise ConfigError(f"mailboxes must be a list, got {type(data).__name__}")
    result: list[MailboxConfig] = []
    seen: set[str] = set()
    for i, item in enumerate(data):
        mb = _parse_mailbox(item, i)
        if mb.login in seen:
            raise ConfigError(f"duplicate mailbox login: {mb.login!r}")
        seen.add(mb.login)
        result.append(mb)
    return result


def _parse_fetch(data: Any) -> FetchSettings:
    d = _require_dict(data if data is not None else {}, "fetch")
    return FetchSettings(
        interval_seconds=_int_field(
            d, "interval_seconds", 30, min_val=5, name="fetch.interval_seconds"
        ),
        fetch_on_startup=_bool_field(d, "fetch_on_startup", True, name="fetch.fetch_on_startup"),
    )


def _parse_cleanup(data: Any) -> CleanupSettings:
    d = _require_dict(data if data is not None else {}, "cleanup")
    return CleanupSettings(
        auto=_bool_field(d, "auto", True, name="cleanup.auto"),
        older_than_days=_int_field(
            d, "older_than_days", 30, min_val=1, name="cleanup.older_than_days"
        ),
        keep_unread=_bool_field(d, "keep_unread", False, name="cleanup.keep_unread"),
        interval_hours=_int_field(
            d, "interval_hours", 24, min_val=1, name="cleanup.interval_hours"
        ),
    )


def _parse_llm(data: Any) -> LLMSettings:
    d = _require_dict(data if data is not None else {}, "llm")
    enabled = _bool_field(d, "enabled", False, name="llm.enabled")
    base_url = _str_field(d, "base_url", "http://127.0.0.1:1234/v1", name="llm.base_url")
    if enabled and not base_url.strip():
        raise ConfigError("llm.enabled=true requires non-empty llm.base_url")
    return LLMSettings(
        enabled=enabled,
        base_url=base_url,
        model=_str_field(d, "model", "local-model", name="llm.model"),
        api_key=_str_field(d, "api_key", "", name="llm.api_key"),
        timeout_seconds=_int_field(
            d, "timeout_seconds", 30, min_val=1, name="llm.timeout_seconds"
        ),
        max_text_length=_int_field(
            d, "max_text_length", 4000, min_val=1, name="llm.max_text_length"
        ),
        auto_reply=_bool_field(d, "auto_reply", False, name="llm.auto_reply"),
        min_reply_interval_seconds=_int_field(
            d, "min_reply_interval_seconds", 60, min_val=0, name="llm.min_reply_interval_seconds"
        ),
    )


def _parse_template(item: Any, index: int) -> ReplyTemplate:
    d = _require_dict(item, f"templates[{index}]")
    name = _str_field(d, "name", required=True, name=f"templates[{index}].name")
    roles_raw = d.get("roles", [])
    if not isinstance(roles_raw, list):
        raise ConfigError(f"templates[{index}].roles: expected list, got {type(roles_raw).__name__}")
    roles: list[str] = []
    for j, r in enumerate(roles_raw):
        if not isinstance(r, str):
            raise ConfigError(f"templates[{index}].roles[{j}]: expected string")
        roles.append(r.lower().strip())
    return ReplyTemplate(
        name=name,
        roles=roles,
        subject_contains=_str_field(d, "subject_contains", "", name=f"templates[{index}].subject_contains"),
        body=_str_field(d, "body", "", name=f"templates[{index}].body"),
        use_llm=_bool_field(d, "use_llm", False, name=f"templates[{index}].use_llm"),
    )


def _parse_templates(data: Any) -> list[ReplyTemplate]:
    if data is None:
        return []
    if not isinstance(data, list):
        raise ConfigError(f"templates must be a list, got {type(data).__name__}")
    return [_parse_template(item, i) for i, item in enumerate(data)]


def _parse_mysql_log(data: Any) -> MySQLLogSettings:
    d = _require_dict(data if data is not None else {}, "mysql_log")
    table = _str_field(d, "table", "p_mail_client_log", name="mysql_log.table").strip()
    if not table or not re.match(r"^[a-zA-Z0-9_]+$", table):
        raise ConfigError(f"mysql_log.table: invalid table name {table!r}")
    return MySQLLogSettings(
        enabled=_bool_field(d, "enabled", False, name="mysql_log.enabled"),
        host=_str_field(d, "host", "MES1", name="mysql_log.host"),
        port=_int_field(d, "port", 3306, min_val=1, max_val=65535, name="mysql_log.port"),
        database=_str_field(d, "database", "coordinator", name="mysql_log.database"),
        user=_str_field(d, "user", "xampp", name="mysql_log.user"),
        password=_str_field(d, "password", "", name="mysql_log.password"),
        table=table,
        connect_timeout_seconds=_int_field(
            d, "connect_timeout_seconds", 5, min_val=1, name="mysql_log.connect_timeout_seconds"
        ),
    )


def _parse_extensions(data: Any) -> ExtensionsSettings:
    d = _require_dict(data if data is not None else {}, "extensions")
    directory = _str_field(d, "directory", "extensions", name="extensions.directory").strip()
    if not directory:
        raise ConfigError("extensions.directory: must not be empty")
    enabled_raw = d.get("enabled", {})
    if not isinstance(enabled_raw, dict):
        raise ConfigError(
            f"extensions.enabled must be an object, got {type(enabled_raw).__name__}"
        )
    enabled: dict[str, bool] = {}
    for k, v in enabled_raw.items():
        if not isinstance(k, str) or not k.strip():
            raise ConfigError("extensions.enabled: keys must be non-empty strings")
        if not isinstance(v, bool):
            raise ConfigError(f"extensions.enabled[{k!r}]: expected boolean")
        enabled[k.strip()] = v
    return ExtensionsSettings(directory=directory, enabled=enabled)


def _parse_slot_assignments(raw: Any) -> list[list[str]]:
    if raw is None:
        return []
    if not isinstance(raw, list):
        raise ConfigError(
            f"appearance.slot_assignments must be a list, got {type(raw).__name__}"
        )
    result: list[list[str]] = []
    for i, slot_raw in enumerate(raw):
        if not isinstance(slot_raw, list):
            raise ConfigError(
                f"appearance.slot_assignments[{i}] must be a list, got {type(slot_raw).__name__}"
            )
        seen: set[str] = set()
        logins: list[str] = []
        for j, item in enumerate(slot_raw):
            if not isinstance(item, str):
                raise ConfigError(
                    f"appearance.slot_assignments[{i}][{j}]: expected string"
                )
            login = item.lower().strip()
            if login and login not in seen:
                seen.add(login)
                logins.append(login)
        result.append(logins)
    return result


def _parse_appearance(data: Any) -> AppearanceSettings:
    d = _require_dict(data if data is not None else {}, "appearance")
    return AppearanceSettings(
        slots=_int_field(d, "slots", 4, min_val=1, max_val=12, name="appearance.slots"),
        slot_assignments=_parse_slot_assignments(d.get("slot_assignments")),
    )


def build_config(data: Any) -> Config:
    """Build and validate Config from a Python dict (parsed JSON)."""
    d = _require_dict(data, "config root")
    return Config(
        server=_parse_server(d.get("server")),
        mailboxes=_parse_mailboxes(d.get("mailboxes")),
        fetch=_parse_fetch(d.get("fetch")),
        cleanup=_parse_cleanup(d.get("cleanup")),
        llm=_parse_llm(d.get("llm")),
        templates=_parse_templates(d.get("templates")),
        mysql_log=_parse_mysql_log(d.get("mysql_log")),
        extensions=_parse_extensions(d.get("extensions")),
        appearance=_parse_appearance(d.get("appearance")),
    )


def load_config(path: str | Path) -> Config:
    """Load configuration from a JSON file."""
    p = Path(path)
    if not p.is_file():
        raise ConfigError(f"config file not found: {p}")
    try:
        raw = p.read_text(encoding="utf-8")
    except OSError as e:
        raise ConfigError(f"cannot read config file {p}: {e}") from e
    try:
        data = json.loads(raw)
    except json.JSONDecodeError as e:
        raise ConfigError(f"invalid JSON in {p}: {e}") from e
    return build_config(data)


def _to_dict(cfg: Config) -> dict:
    """Serialize Config to a plain dict suitable for JSON."""
    return {
        "server": asdict(cfg.server),
        "mailboxes": [asdict(m) for m in cfg.mailboxes],
        "fetch": asdict(cfg.fetch),
        "cleanup": asdict(cfg.cleanup),
        "llm": asdict(cfg.llm),
        "templates": [asdict(t) for t in cfg.templates],
        "mysql_log": asdict(cfg.mysql_log),
        "extensions": asdict(cfg.extensions),
        "appearance": asdict(cfg.appearance),
    }


def save_config(path: str | Path, config: Config) -> None:
    """Save configuration to a JSON file (pretty-printed, UTF-8)."""
    p = Path(path)
    try:
        p.parent.mkdir(parents=True, exist_ok=True)
        text = json.dumps(_to_dict(config), ensure_ascii=False, indent=2) + "\n"
        p.write_text(text, encoding="utf-8")
    except OSError as e:
        raise ConfigError(f"cannot write config file {p}: {e}") from e
