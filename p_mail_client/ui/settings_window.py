"""Settings dialog covering all configuration sections via GUI."""

from __future__ import annotations

from dataclasses import asdict
from typing import Any, Callable, Optional, Sequence

import dearpygui.dearpygui as dpg

from p_mail_client.config import Config, ConfigError, build_config
from p_mail_client.ui import layout, theme

ROLE_OPTIONS: tuple[str, ...] = ("errors", "warnings", "stats", "inbox", "custom")
SETTINGS_WINDOW_TAG = "settings_dialog_window"


def config_to_form_dict(cfg: Config) -> dict[str, Any]:
    """Convert a Config object into a plain editable dictionary."""
    return {
        "server": asdict(cfg.server),
        "mailboxes": [asdict(mb) for mb in cfg.mailboxes],
        "fetch": asdict(cfg.fetch),
        "cleanup": asdict(cfg.cleanup),
        "llm": asdict(cfg.llm),
        "templates": [
            {
                "name": t.name,
                "roles": list(t.roles),
                "subject_contains": t.subject_contains,
                "body": t.body,
                "use_llm": t.use_llm,
            }
            for t in cfg.templates
        ],
        "mysql_log": asdict(cfg.mysql_log),
        "extensions": {
            "directory": cfg.extensions.directory,
            "enabled": dict(cfg.extensions.enabled),
        },
    }


def form_dict_to_config(data: dict[str, Any]) -> Config:
    """Validate and convert an edited dictionary back into Config."""
    return build_config(data)


class SettingsWindow:
    """Modal DearPyGui window for editing and saving all config sections."""

    def __init__(
        self,
        config: Config,
        on_save: Callable[[Config], None],
        *,
        on_test_mysql: Optional[Callable[[dict[str, Any]], str]] = None,
        known_extensions: Optional[Sequence[str]] = None,
        tag: str = SETTINGS_WINDOW_TAG,
    ) -> None:
        self._config = config
        self._on_save = on_save
        self._on_test_mysql = on_test_mysql
        self._tag = tag
        self._error_tag = f"{tag}_error"
        self._mysql_test_tag = f"{tag}_mysql_test"

        # Scalar widget references
        self._server_fields: dict[str, int | str] = {}
        self._fetch_fields: dict[str, int | str] = {}
        self._cleanup_fields: dict[str, int | str] = {}
        self._llm_fields: dict[str, int | str] = {}
        self._mysql_fields: dict[str, int | str] = {}
        self._ext_dir_field: int | str | None = None

        # Dynamic list state (preserved across add/remove re-renders)
        form = config_to_form_dict(config)
        self._mailboxes_data: list[dict[str, Any]] = list(form["mailboxes"])
        self._templates_data: list[dict[str, Any]] = list(form["templates"])
        # step 16: prefilled with the extensions discovered by the loader
        # so the user only flips the checkboxes
        enabled_map: dict[str, bool] = dict(form["extensions"]["enabled"])
        for name in known_extensions or []:
            enabled_map.setdefault(str(name), True)
        self._extensions_data: list[tuple[str, bool]] = list(enabled_map.items())

        self._mailbox_widgets: list[dict[str, int | str]] = []
        self._template_widgets: list[dict[str, int | str]] = []
        self._extension_widgets: list[tuple[int | str, int | str]] = []

        self._mailboxes_container: int | str = f"{tag}_mailboxes_list"
        self._templates_container: int | str = f"{tag}_templates_list"
        self._extensions_container: int | str = f"{tag}_extensions_list"

    def show(self) -> int | str:
        """Create (or recreate) and show the settings window."""
        if dpg.does_item_exist(self._tag):
            dpg.delete_item(self._tag)

        rect = layout.dialog_rect()
        with dpg.window(
            label="Настройки P_Mail_Client",
            tag=self._tag,
            modal=True,
            no_collapse=True,
            pos=rect.as_pos(),
            width=rect.width,
            height=rect.height,
            on_close=self.close,
        ):
            dpg.add_text(
                "",
                tag=self._error_tag,
                color=theme.BAD,
                show=False,
                wrap=max(300, rect.width - 40),
            )

            with dpg.child_window(height=-48, border=False):
                with dpg.tab_bar():
                    self._build_server_tab()
                    self._build_mailboxes_tab()
                    self._build_fetch_tab()
                    self._build_cleanup_tab()
                    self._build_llm_tab()
                    self._build_templates_tab()
                    self._build_mysql_tab()
                    self._build_extensions_tab()

            dpg.add_separator()
            with dpg.group(horizontal=True):
                save_btn = dpg.add_button(
                    label="Сохранить и применить",
                    width=190,
                    callback=self._handle_save,
                )
                theme.bind(save_btn, theme.ACCENT_BUTTON_THEME)
                cancel_btn = dpg.add_button(
                    label="Отмена",
                    width=110,
                    callback=lambda: self.close(),
                )
                theme.bind(cancel_btn, theme.NOT_USE_BUTTON_THEME)

        return self._tag

    def close(self) -> None:
        if dpg.does_item_exist(self._tag):
            dpg.delete_item(self._tag)

    # -- Tab builders ----------------------------------------------------------

    def _build_server_tab(self) -> None:
        s = self._config.server
        with dpg.tab(label="Сервер"):
            theme.section("Подключение к почтовому серверу (POP3 / SMTP)")
            self._server_fields["smtp_host"] = theme.field(
                "SMTP хост",
                lambda p: dpg.add_input_text(default_value=s.smtp_host, width=260, parent=p),
            )
            self._server_fields["smtp_port"] = theme.field(
                "SMTP порт",
                lambda p: dpg.add_input_int(
                    default_value=s.smtp_port, min_value=1, max_value=65535, min_clamped=True, max_clamped=True, width=150, parent=p
                ),
            )
            self._server_fields["pop3_host"] = theme.field(
                "POP3 хост",
                lambda p: dpg.add_input_text(default_value=s.pop3_host, width=260, parent=p),
            )
            self._server_fields["pop3_port"] = theme.field(
                "POP3 порт",
                lambda p: dpg.add_input_int(
                    default_value=s.pop3_port, min_value=1, max_value=65535, min_clamped=True, max_clamped=True, width=150, parent=p
                ),
            )
            self._server_fields["timeout_seconds"] = theme.field(
                "Таймаут (с)",
                lambda p: dpg.add_input_int(
                    default_value=s.timeout_seconds, min_value=1, min_clamped=True, width=150, parent=p
                ),
            )

    def _build_mailboxes_tab(self) -> None:
        with dpg.tab(label="Ящики и роли"):
            theme.section("Почтовые ящики и функциональные роли")
            theme.hint("Логин: [a-z0-9._-]+. Пустой пароль — открытый ящик. Пароль маскируется.")
            add_btn = dpg.add_button(
                label="+ Добавить ящик",
                callback=self._add_mailbox,
            )
            theme.bind(add_btn, theme.USE_BUTTON_THEME)
            dpg.add_separator()
            dpg.add_group(tag=self._mailboxes_container)
            self._render_mailboxes()

    def _sync_mailboxes_from_widgets(self) -> None:
        if not self._mailbox_widgets:
            return
        updated: list[dict[str, Any]] = []
        for row in self._mailbox_widgets:
            updated.append(
                {
                    "login": str(dpg.get_value(row["login"])),
                    "password": str(dpg.get_value(row["password"])),
                    "role": str(dpg.get_value(row["role"])),
                    "title": str(dpg.get_value(row["title"])),
                    "in_feeds": bool(dpg.get_value(row["in_feeds"])),
                }
            )
        self._mailboxes_data = updated

    def _render_mailboxes(self) -> None:
        if not dpg.does_item_exist(self._mailboxes_container):
            return
        dpg.delete_item(self._mailboxes_container, children_only=True)
        self._mailbox_widgets.clear()

        for idx, mb in enumerate(self._mailboxes_data):
            with dpg.child_window(
                parent=self._mailboxes_container,
                height=196,
                border=True,
            ) as card:
                theme.bind(card, theme.CARD_THEME)
                with dpg.group(horizontal=True):
                    dpg.add_text(f"Ящик #{idx + 1}", color=theme.role_color(mb.get("role", "inbox")))
                    del_btn = dpg.add_button(
                        label="Удалить",
                        callback=lambda _s, _a, i=idx: self._remove_mailbox(i),
                    )
                    theme.bind(del_btn, theme.DANGER_BUTTON_THEME)

                w_login = theme.field(
                    "Логин",
                    lambda p, val=mb.get("login", ""): dpg.add_input_text(
                        default_value=val, width=220, parent=p
                    ),
                    label_width=150,
                )
                w_pass = theme.field(
                    "Пароль",
                    lambda p, val=mb.get("password", ""): dpg.add_input_text(
                        default_value=val, password=True, width=220, parent=p
                    ),
                    label_width=150,
                )
                w_role = theme.field(
                    "Роль",
                    lambda p, val=mb.get("role", "inbox"): dpg.add_combo(
                        list(ROLE_OPTIONS), default_value=val, width=160, parent=p
                    ),
                    label_width=150,
                )
                w_title = theme.field(
                    "Название",
                    lambda p, val=mb.get("title", ""): dpg.add_input_text(
                        default_value=val, width=260, parent=p
                    ),
                    label_width=150,
                )
                w_feeds = dpg.add_checkbox(
                    label="Показывать в лентах",
                    default_value=bool(mb.get("in_feeds", False)),
                )
                self._mailbox_widgets.append(
                    {
                        "login": w_login,
                        "password": w_pass,
                        "role": w_role,
                        "title": w_title,
                        "in_feeds": w_feeds,
                    }
                )

    def _add_mailbox(self) -> None:
        self._sync_mailboxes_from_widgets()
        self._mailboxes_data.append(
            {
                "login": f"mailbox_{len(self._mailboxes_data) + 1}",
                "password": "",
                "role": "inbox",
                "title": "",
                "in_feeds": False,
            }
        )
        self._render_mailboxes()

    def _remove_mailbox(self, index: int) -> None:
        self._sync_mailboxes_from_widgets()
        if 0 <= index < len(self._mailboxes_data):
            self._mailboxes_data.pop(index)
        self._render_mailboxes()

    def _build_fetch_tab(self) -> None:
        f = self._config.fetch
        with dpg.tab(label="Выборка"):
            theme.section("Расписание выборки почты")
            theme.hint("Изменение интервала применяется сразу без перезапуска приложения.")
            self._fetch_fields["interval_seconds"] = theme.field(
                "Интервал выборки (с, >= 5)",
                lambda p: dpg.add_input_int(
                    default_value=f.interval_seconds, min_value=5, min_clamped=True, width=150, parent=p
                ),
            )
            self._fetch_fields["fetch_on_startup"] = dpg.add_checkbox(
                label="Выполнять выборку при запуске",
                default_value=f.fetch_on_startup,
            )

    def _build_cleanup_tab(self) -> None:
        c = self._config.cleanup
        with dpg.tab(label="Очистка"):
            theme.section("Автоматическая и ручная очистка ящиков")
            theme.hint("Изменение параметров очистки применяется без перезапуска.")
            self._cleanup_fields["auto"] = dpg.add_checkbox(
                label="Включить автоматическую очистку",
                default_value=c.auto,
            )
            self._cleanup_fields["older_than_days"] = theme.field(
                "Удалять старше (дней, >= 1)",
                lambda p: dpg.add_input_int(
                    default_value=c.older_than_days, min_value=1, min_clamped=True, width=150, parent=p
                ),
            )
            self._cleanup_fields["keep_unread"] = dpg.add_checkbox(
                label="Сохранять непрочитанные письма",
                default_value=c.keep_unread,
            )
            self._cleanup_fields["interval_hours"] = theme.field(
                "Период запуска (часов, >= 1)",
                lambda p: dpg.add_input_int(
                    default_value=c.interval_hours, min_value=1, min_clamped=True, width=150, parent=p
                ),
            )

    def _build_llm_tab(self) -> None:
        llm = self._config.llm
        with dpg.tab(label="LLM"):
            theme.section("Подключение к OpenAI-совместимому LLM API")
            self._llm_fields["enabled"] = dpg.add_checkbox(
                label="Включить LLM-анализ",
                default_value=llm.enabled,
            )
            self._llm_fields["base_url"] = theme.field(
                "Base URL",
                lambda p: dpg.add_input_text(default_value=llm.base_url, width=320, parent=p),
            )
            self._llm_fields["model"] = theme.field(
                "Модель",
                lambda p: dpg.add_input_text(default_value=llm.model, width=260, parent=p),
            )
            self._llm_fields["api_key"] = theme.field(
                "API ключ",
                lambda p: dpg.add_input_text(
                    default_value=llm.api_key, password=True, width=260, parent=p
                ),
            )
            self._llm_fields["timeout_seconds"] = theme.field(
                "Таймаут (с)",
                lambda p: dpg.add_input_int(
                    default_value=llm.timeout_seconds, min_value=1, min_clamped=True, width=150, parent=p
                ),
            )
            self._llm_fields["max_text_length"] = theme.field(
                "Макс. длина текста",
                lambda p: dpg.add_input_int(
                    default_value=llm.max_text_length, min_value=1, min_clamped=True, width=150, parent=p
                ),
            )
            self._llm_fields["auto_reply"] = dpg.add_checkbox(
                label="Разрешить автоответы",
                default_value=llm.auto_reply,
            )
            self._llm_fields["min_reply_interval_seconds"] = theme.field(
                "Пауза между ответами (с)",
                lambda p: dpg.add_input_int(
                    default_value=llm.min_reply_interval_seconds,
                    min_value=0,
                    min_clamped=True,
                    width=150,
                    parent=p,
                ),
            )

    def _build_templates_tab(self) -> None:
        with dpg.tab(label="Шаблоны"):
            theme.section("Шаблоны автоответов")
            theme.hint("Плейсхолдеры: {from_}, {subject}, {date}, {summary}. Роли через запятую.")
            add_btn = dpg.add_button(
                label="+ Добавить шаблон",
                callback=self._add_template,
            )
            theme.bind(add_btn, theme.USE_BUTTON_THEME)
            dpg.add_separator()
            dpg.add_group(tag=self._templates_container)
            self._render_templates()

    def _sync_templates_from_widgets(self) -> None:
        if not self._template_widgets:
            return
        updated: list[dict[str, Any]] = []
        for row in self._template_widgets:
            roles_str = str(dpg.get_value(row["roles"]))
            roles = [r.strip().lower() for r in roles_str.split(",") if r.strip()]
            updated.append(
                {
                    "name": str(dpg.get_value(row["name"])),
                    "roles": roles,
                    "subject_contains": str(dpg.get_value(row["subject_contains"])),
                    "body": str(dpg.get_value(row["body"])),
                    "use_llm": bool(dpg.get_value(row["use_llm"])),
                }
            )
        self._templates_data = updated

    def _render_templates(self) -> None:
        if not dpg.does_item_exist(self._templates_container):
            return
        dpg.delete_item(self._templates_container, children_only=True)
        self._template_widgets.clear()

        for idx, tpl in enumerate(self._templates_data):
            with dpg.child_window(
                parent=self._templates_container,
                height=210,
                border=True,
            ):
                with dpg.group(horizontal=True):
                    dpg.add_text(f"Шаблон #{idx + 1}", color=theme.ACCENT)
                    del_btn = dpg.add_button(
                        label="Удалить",
                        callback=lambda _s, _a, i=idx: self._remove_template(i),
                    )
                    theme.bind(del_btn, theme.DANGER_BUTTON_THEME)

                w_name = theme.field(
                    "Название",
                    lambda p, val=tpl.get("name", ""): dpg.add_input_text(
                        default_value=val, width=300, parent=p
                    ),
                    label_width=160,
                )
                roles_val = ", ".join(tpl.get("roles", []))
                w_roles = theme.field(
                    "Роли",
                    lambda p, val=roles_val: dpg.add_input_text(
                        default_value=val, width=260, parent=p
                    ),
                    label_width=160,
                )
                w_subj = theme.field(
                    "Фильтр темы",
                    lambda p, val=tpl.get("subject_contains", ""): dpg.add_input_text(
                        default_value=val, width=260, parent=p
                    ),
                    label_width=160,
                )
                w_body = theme.field(
                    "Текст ответа",
                    lambda p, val=tpl.get("body", ""): dpg.add_input_text(
                        default_value=val, multiline=True, width=340, height=62, parent=p
                    ),
                    label_width=160,
                )
                w_use_llm = dpg.add_checkbox(
                    label="Дополнять с помощью LLM",
                    default_value=bool(tpl.get("use_llm", False)),
                )
                self._template_widgets.append(
                    {
                        "name": w_name,
                        "roles": w_roles,
                        "subject_contains": w_subj,
                        "body": w_body,
                        "use_llm": w_use_llm,
                    }
                )

    def _add_template(self) -> None:
        self._sync_templates_from_widgets()
        self._templates_data.append(
            {
                "name": f"Шаблон {len(self._templates_data) + 1}",
                "roles": ["warnings"],
                "subject_contains": "",
                "body": "Здравствуйте, {from_}.\n\nСообщение \"{subject}\" получено.",
                "use_llm": False,
            }
        )
        self._render_templates()

    def _remove_template(self, index: int) -> None:
        self._sync_templates_from_widgets()
        if 0 <= index < len(self._templates_data):
            self._templates_data.pop(index)
        self._render_templates()

    def _build_mysql_tab(self) -> None:
        m = self._config.mysql_log
        with dpg.tab(label="Журнал MySQL"):
            theme.section("Журнал работы программы в MySQL")
            theme.hint("Пароль хранится только в локальном config.json (в .gitignore).")
            self._mysql_fields["enabled"] = dpg.add_checkbox(
                label="Включить запись журнала в MySQL",
                default_value=m.enabled,
            )
            self._mysql_fields["host"] = theme.field(
                "Хост БД",
                lambda p: dpg.add_input_text(default_value=m.host, width=240, parent=p),
            )
            self._mysql_fields["port"] = theme.field(
                "Порт БД",
                lambda p: dpg.add_input_int(
                    default_value=m.port, min_value=1, max_value=65535, min_clamped=True, max_clamped=True, width=150, parent=p
                ),
            )
            self._mysql_fields["database"] = theme.field(
                "База данных",
                lambda p: dpg.add_input_text(default_value=m.database, width=240, parent=p),
            )
            self._mysql_fields["user"] = theme.field(
                "Пользователь",
                lambda p: dpg.add_input_text(default_value=m.user, width=240, parent=p),
            )
            self._mysql_fields["password"] = theme.field(
                "Пароль БД",
                lambda p: dpg.add_input_text(
                    default_value=m.password, password=True, width=240, parent=p
                ),
            )
            self._mysql_fields["table"] = theme.field(
                "Таблица журнала",
                lambda p: dpg.add_input_text(default_value=m.table, width=240, parent=p),
            )
            self._mysql_fields["connect_timeout_seconds"] = theme.field(
                "Таймаут подключения (с)",
                lambda p: dpg.add_input_int(
                    default_value=m.connect_timeout_seconds, min_value=1, min_clamped=True, width=150, parent=p
                ),
            )
            test_btn = dpg.add_button(
                label="Проверить соединение",
                callback=self._on_test_mysql_clicked,
            )
            theme.bind(test_btn, theme.USE_BUTTON_THEME)
            dpg.add_text("", tag=self._mysql_test_tag, wrap=420, show=False)

    def _build_extensions_tab(self) -> None:
        ext = self._config.extensions
        with dpg.tab(label="Расширения"):
            theme.section("Подключаемые расширения")
            theme.hint(
                "Имя — файл модуля в каталоге расширений. Снятие галочки "
                "отключает расширение после сохранения настроек."
            )
            self._ext_dir_field = theme.field(
                "Каталог расширений",
                lambda p: dpg.add_input_text(default_value=ext.directory, width=280, parent=p),
            )
            add_btn = dpg.add_button(
                label="+ Добавить запись расширения",
                callback=self._add_extension_entry,
            )
            theme.bind(add_btn, theme.USE_BUTTON_THEME)
            dpg.add_separator()
            dpg.add_group(tag=self._extensions_container)
            self._render_extensions()

    def _sync_extensions_from_widgets(self) -> None:
        if not self._extension_widgets:
            return
        updated: list[tuple[str, bool]] = []
        for name_w, en_w in self._extension_widgets:
            updated.append((str(dpg.get_value(name_w)), bool(dpg.get_value(en_w))))
        self._extensions_data = updated

    def _render_extensions(self) -> None:
        if not dpg.does_item_exist(self._extensions_container):
            return
        dpg.delete_item(self._extensions_container, children_only=True)
        self._extension_widgets.clear()

        if not self._extensions_data:
            theme.hint(
                "Записи о включённых расширениях появятся здесь после добавления или обнаружения модулей.",
                parent=self._extensions_container,
            )
            return

        for idx, (ext_name, ext_enabled) in enumerate(self._extensions_data):
            with dpg.group(horizontal=True, parent=self._extensions_container):
                w_name = dpg.add_input_text(default_value=ext_name, width=240)
                w_en = dpg.add_checkbox(label="Включено", default_value=bool(ext_enabled))
                del_btn = dpg.add_button(
                    label="Удалить",
                    callback=lambda _s, _a, i=idx: self._remove_extension_entry(i),
                )
                theme.bind(del_btn, theme.DANGER_BUTTON_THEME)
                self._extension_widgets.append((w_name, w_en))

    def _add_extension_entry(self) -> None:
        self._sync_extensions_from_widgets()
        self._extensions_data.append((f"extension_{len(self._extensions_data) + 1}", True))
        self._render_extensions()

    def _remove_extension_entry(self, index: int) -> None:
        self._sync_extensions_from_widgets()
        if 0 <= index < len(self._extensions_data):
            self._extensions_data.pop(index)
        self._render_extensions()

    # -- MySQL connection test (step 15) ---------------------------------------

    def _collect_mysql_dict(self) -> dict[str, Any]:
        """Read the current mysql_log form values into a raw dict."""
        return {
            "enabled": bool(dpg.get_value(self._mysql_fields["enabled"])),
            "host": str(dpg.get_value(self._mysql_fields["host"])),
            "port": int(dpg.get_value(self._mysql_fields["port"])),
            "database": str(dpg.get_value(self._mysql_fields["database"])),
            "user": str(dpg.get_value(self._mysql_fields["user"])),
            "password": str(dpg.get_value(self._mysql_fields["password"])),
            "table": str(dpg.get_value(self._mysql_fields["table"])),
            "connect_timeout_seconds": int(
                dpg.get_value(self._mysql_fields["connect_timeout_seconds"])
            ),
        }

    def _on_test_mysql_clicked(self) -> None:
        """Run the connection test on the current (unsaved) form values."""
        if self._on_test_mysql is None:
            result = "проверка соединения недоступна (контроллер шага 15)"
        else:
            try:
                result = str(self._on_test_mysql(self._collect_mysql_dict()))
            except Exception as exc:
                result = f"ошибка: {exc}"
        if dpg.does_item_exist(self._mysql_test_tag):
            dpg.set_value(self._mysql_test_tag, result)
            dpg.configure_item(self._mysql_test_tag, show=True)

    # -- Collect & save --------------------------------------------------------

    def collect_form_dict(self) -> dict[str, Any]:
        """Read all current widget values into a raw config dict."""
        self._sync_mailboxes_from_widgets()
        self._sync_templates_from_widgets()
        self._sync_extensions_from_widgets()

        ext_enabled: dict[str, bool] = {}
        for name, flag in self._extensions_data:
            clean = name.strip()
            if clean:
                ext_enabled[clean] = bool(flag)

        return {
            "server": {
                "smtp_host": str(dpg.get_value(self._server_fields["smtp_host"])),
                "smtp_port": int(dpg.get_value(self._server_fields["smtp_port"])),
                "pop3_host": str(dpg.get_value(self._server_fields["pop3_host"])),
                "pop3_port": int(dpg.get_value(self._server_fields["pop3_port"])),
                "timeout_seconds": int(dpg.get_value(self._server_fields["timeout_seconds"])),
            },
            "mailboxes": list(self._mailboxes_data),
            "fetch": {
                "interval_seconds": int(dpg.get_value(self._fetch_fields["interval_seconds"])),
                "fetch_on_startup": bool(dpg.get_value(self._fetch_fields["fetch_on_startup"])),
            },
            "cleanup": {
                "auto": bool(dpg.get_value(self._cleanup_fields["auto"])),
                "older_than_days": int(dpg.get_value(self._cleanup_fields["older_than_days"])),
                "keep_unread": bool(dpg.get_value(self._cleanup_fields["keep_unread"])),
                "interval_hours": int(dpg.get_value(self._cleanup_fields["interval_hours"])),
            },
            "llm": {
                "enabled": bool(dpg.get_value(self._llm_fields["enabled"])),
                "base_url": str(dpg.get_value(self._llm_fields["base_url"])),
                "model": str(dpg.get_value(self._llm_fields["model"])),
                "api_key": str(dpg.get_value(self._llm_fields["api_key"])),
                "timeout_seconds": int(dpg.get_value(self._llm_fields["timeout_seconds"])),
                "max_text_length": int(dpg.get_value(self._llm_fields["max_text_length"])),
                "auto_reply": bool(dpg.get_value(self._llm_fields["auto_reply"])),
                "min_reply_interval_seconds": int(
                    dpg.get_value(self._llm_fields["min_reply_interval_seconds"])
                ),
            },
            "templates": list(self._templates_data),
            "mysql_log": {
                "enabled": bool(dpg.get_value(self._mysql_fields["enabled"])),
                "host": str(dpg.get_value(self._mysql_fields["host"])),
                "port": int(dpg.get_value(self._mysql_fields["port"])),
                "database": str(dpg.get_value(self._mysql_fields["database"])),
                "user": str(dpg.get_value(self._mysql_fields["user"])),
                "password": str(dpg.get_value(self._mysql_fields["password"])),
                "table": str(dpg.get_value(self._mysql_fields["table"])),
                "connect_timeout_seconds": int(
                    dpg.get_value(self._mysql_fields["connect_timeout_seconds"])
                ),
            },
            "extensions": {
                "directory": str(dpg.get_value(self._ext_dir_field)) if self._ext_dir_field else "extensions",
                "enabled": ext_enabled,
            },
        }

    def _show_error(self, message: str) -> None:
        if dpg.does_item_exist(self._error_tag):
            dpg.set_value(self._error_tag, f"Ошибка конфигурации: {message}")
            dpg.configure_item(self._error_tag, show=True)

    def _handle_save(self) -> None:
        try:
            raw = self.collect_form_dict()
            new_cfg = form_dict_to_config(raw)
            self._on_save(new_cfg)
        except ConfigError as exc:
            self._show_error(str(exc))
            return
        self.close()
