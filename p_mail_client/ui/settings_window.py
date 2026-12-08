"""Settings dialog covering all configuration sections via GUI."""

from __future__ import annotations

from dataclasses import asdict
from typing import Any, Callable, Optional, Sequence

import dearpygui.dearpygui as dpg

from p_mail_client.config import Config, ConfigError, build_config
from p_mail_client.ui import layout, theme

ROLE_OPTIONS: tuple[str, ...] = ('errors', 'warnings', 'stats', 'inbox', 'custom')
SETTINGS_WINDOW_TAG = "settings_dialog_window"

#: Mailboxes table of the mail server (P_Mail_Server_console) used by the
#: "add from DB" picker of the settings window.
SERVER_MAILBOXES_TABLE = "mail_server_mailboxes"


def render_check_results(results: Any, container_tag: int | str, wrap: int = 460) -> None:
    """Render the colored status line ('SMTP OK | POP3 OFF | LLM ON').

    ``results`` is a list of CheckResult-like objects (name, ok,
    state_text, detail, disabled). Green for OK/ON, red for OFF with a
    reason, muted for a service that is available but switched off.
    All previous children of ``container_tag`` are removed.
    """
    import dearpygui.dearpygui as dpg
    from p_mail_client.ui import theme

    if not dpg.does_item_exist(container_tag):
        return
    dpg.delete_item(container_tag, children_only=True)
    items = list(results or [])
    if not items:
        dpg.add_text("проверка не выполнена", color=theme.WARN, parent=container_tag)
        return
    with dpg.group(horizontal=True, parent=container_tag):
        for item in items:
            state = str(getattr(item, 'state_text', 'OFF'))
            name = str(getattr(item, 'name', ""))
            ok = bool(getattr(item, "ok", False))
            disabled = bool(getattr(item, "disabled", False))
            if ok and not disabled:
                color = theme.OK
            elif ok and disabled:
                color = theme.MUTED
            else:
                color = theme.BAD
            dpg.add_text(f"{name} {state}", color=color)
    details = [
        str(getattr(item, 'detail', "") or "")
        for item in items
        if str(getattr(item, 'detail', "") or "")
    ]
    if details:
        dpg.add_text(
            "  ".join(details),
            color=theme.MUTED,
            wrap=wrap,
            parent=container_tag,
        )


def role_from_db_func(func: str, description: str = "") -> str:
    """Suggest a client role for a DB mailbox by its func / description."""
    text = f"{func or ''} {description or ''}".lower()
    if 'error' in text or 'ошибк' in text or 'аварий' in text:
        return "errors"
    if 'warn' in text or 'предупрежд' in text:
        return "warnings"
    if any(key in text for key in ('report', 'отчет', 'отчёт', 'статистик', 'stat', 'log', 'журнал')):
        return "stats"
    return "inbox"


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
        "appearance": {
            'slots': int(getattr(cfg.appearance, 'slots', 4)),
            'slot_assignments': [
                list(slot) for slot in (getattr(cfg.appearance, 'slot_assignments', []) or [])
            ],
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
        on_test_server: Optional[Callable[[dict[str, Any]], str]] = None,
        on_test_llm: Optional[Callable[[dict[str, Any]], str]] = None,
        on_fetch_db_mailboxes: Optional[Callable[[dict[str, Any]], list[dict[str, Any]]]] = None,
        known_extensions: Optional[Sequence[str]] = None,
        tag: str = SETTINGS_WINDOW_TAG,
    ) -> None:
        self._config = config
        self._on_save = on_save
        self._on_test_mysql = on_test_mysql
        self._on_test_server = on_test_server
        self._on_test_llm = on_test_llm
        self._on_fetch_db_mailboxes = on_fetch_db_mailboxes
        self._tag = tag
        self._error_tag = f"{tag}_error"
        self._mysql_test_tag = f"{tag}_mysql_test"
        self._server_test_tag = f"{tag}_server_test"
        self._llm_test_tag = f"{tag}_llm_test"

        # Scalar widget references
        self._server_fields: dict[str, int | str] = {}
        self._fetch_fields: dict[str, int | str] = {}
        self._cleanup_fields: dict[str, int | str] = {}
        self._llm_fields: dict[str, int | str] = {}
        self._mysql_fields: dict[str, int | str] = {}
        self._appearance_fields: dict[str, int | str] = {}
        self._ext_dir_field: int | str | None = None

        # Dynamic list state (preserved across add/remove re-renders)
        form = config_to_form_dict(config)
        self._mailboxes_data: list[dict[str, Any]] = list(form["mailboxes"])
        self._templates_data: list[dict[str, Any]] = list(form["templates"])
        self._appearance_slots: int = int(form.get('appearance', {}).get('slots', 4))
        self._slot_assignments: list[list[str]] = [
            list(s) for s in (form.get('appearance', {}).get('slot_assignments', []) or [])
        ]
        self._slot_assign_combos: list[int | str] = []
        self._slot_assign_container: str = f"{tag}_slot_assign_list"
        self._slot_mode_label_tag: str = f"{tag}_slot_mode_label"
        self._appearance_tab_tag: str = f"{tag}_appearance_tab"
        # step 16: prefilled with the extensions discovered by the loader
        # so the user only flips the checkboxes
        enabled_map: dict[str, bool] = dict(form['extensions']['enabled'])
        for name in known_extensions or []:
            enabled_map.setdefault(str(name), True)
        self._extensions_data: list[tuple[str, bool]] = list(enabled_map.items())

        self._mailbox_widgets: list[dict[str, int | str]] = []
        self._template_widgets: list[dict[str, int | str]] = []
        self._extension_widgets: list[tuple[int | str, int | str]] = []

        # "add mailbox from DB" picker state (server table rows)
        self._db_boxes: list[dict[str, Any]] = []

        self._mailboxes_container: int | str = f"{tag}_mailboxes_list"
        self._mailboxes_table_tag: int | str = f"{tag}_mailboxes_table"
        self._db_combo_tag: int | str = f"{tag}_db_combo"
        self._db_hint_tag: int | str = f"{tag}_db_hint"
        self._templates_container: int | str = f"{tag}_templates_list"
        self._extensions_container: int | str = f"{tag}_extensions_list"

    def show(self) -> int | str:
        """Create (or recreate) and show the settings window."""
        if dpg.does_item_exist(self._tag):
            dpg.delete_item(self._tag)

        rect = layout.dialog_rect(
            *layout.screen_size(), width_ratio=0.76, height_ratio=0.84, min_w=680, min_h=500
        )
        with dpg.window(
            label="Настройки Mail Morion Client",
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
                with dpg.tab_bar(callback=lambda _s, app_data: self._on_tab_changed(app_data)):
                    self._build_server_tab()
                    self._build_mailboxes_tab()
                    self._build_fetch_tab()
                    self._build_cleanup_tab()
                    self._build_llm_tab()
                    self._build_templates_tab()
                    self._build_mysql_tab()
                    self._build_extensions_tab()
                    self._build_appearance_tab()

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
            theme.hint(
                "Проверка выполняется по текущим значениям формы (до сохранения): "
                "SMTP и POP3 - TCP + протокольный рукопожатие, LLM - GET /models "
                "по данным вкладки LLM. Результат - цветные статусы "
                "SMTP OK/OFF, POP3 OK/OFF, LLM ON/OFF."
            )
            with dpg.group(horizontal=True):
                test_btn = dpg.add_button(
                    label="Проверить соединение",
                    callback=self._on_test_server_clicked,
                )
                theme.bind(test_btn, theme.USE_BUTTON_THEME)
            dpg.add_group(tag=self._server_test_tag, show=False)

    def _build_mailboxes_tab(self) -> None:
        with dpg.tab(label="Ящики и роли"):
            theme.section("Почтовые ящики и функциональные роли")
            theme.hint(
                "Один ящик - одна строка таблицы. Логин: [a-z0-9._-]+. "
                "Пустой пароль - открытый ящик."
            )
            with dpg.group(horizontal=True):
                add_btn = dpg.add_button(
                    label="+ Добавить ящик",
                    callback=self._add_mailbox,
                )
                theme.bind(add_btn, theme.USE_BUTTON_THEME)
                if self._on_fetch_db_mailboxes is not None:
                    db_btn = dpg.add_button(
                        label="Загрузить из БД",
                        callback=self._load_db_mailboxes,
                    )
                    theme.bind(db_btn, theme.USE_BUTTON_THEME)
                    auto_btn = dpg.add_button(
                        label="Авторегистрация спец. ящиков",
                        callback=self._autoregister_special_from_db,
                    )
                    theme.bind(auto_btn, theme.ACCENT_BUTTON_THEME)
            if self._on_fetch_db_mailboxes is not None:
                theme.hint(
                    "'Загрузить из БД' читает таблицу "
                    f"{SERVER_MAILBOXES_TABLE} сервера почты (по параметрам "
                    "вкладки 'Журнал MySQL') и позволяет выбрать ящики "
                    "для добавления в таблицу."
                )
                with dpg.group(horizontal=True):
                    dpg.add_combo(
                        label="Из БД",
                        items=[],
                        width=300,
                        tag=self._db_combo_tag,
                    )
                    add_one = dpg.add_button(
                        label="Добавить выбранный",
                        callback=self._add_mailbox_from_db,
                    )
                    theme.bind(add_one, theme.ACCENT_BUTTON_THEME)
                    add_all = dpg.add_button(
                        label="Добавить все",
                        callback=self._add_all_from_db,
                    )
                    theme.bind(add_all, theme.NOT_USE_BUTTON_THEME)
                dpg.add_text(
                    "",
                    tag=self._db_hint_tag,
                    color=theme.MUTED,
                    wrap=620,
                    show=False,
                )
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
                    'login': str(dpg.get_value(row['login'])),
                    'password': str(dpg.get_value(row['password'])),
                    'role': str(dpg.get_value(row['role'])),
                    'title': str(dpg.get_value(row['title'])),
                    'in_feeds': bool(dpg.get_value(row['in_feeds'])),
                }
            )
        self._mailboxes_data = updated

    def _render_mailboxes(self) -> None:
        """Draw the mailboxes as editable table rows (one row = one mailbox)."""
        if not dpg.does_item_exist(self._mailboxes_container):
            return
        dpg.delete_item(self._mailboxes_container, children_only=True)
        self._mailbox_widgets.clear()

        if not self._mailboxes_data:
            theme.hint(
                "Ящики не настроены - добавьте строку кнопкой '+ Добавить ящик' "
                "или загрузите список из БД.",
                parent=self._mailboxes_container,
                wrap=560,
            )
            return

        with dpg.table(
            tag=self._mailboxes_table_tag,
            parent=self._mailboxes_container,
            header_row=True,
            row_background=True,
            borders_innerH=True,
            borders_outerH=True,
            resizable=True,
            scrollY=True,
            height=320,
            policy=dpg.mvTable_SizingStretchProp,
        ):
            dpg.add_table_column(label="Логин", width_fixed=True, init_width_or_weight=168)
            dpg.add_table_column(label="Пароль", width_fixed=True, init_width_or_weight=138)
            dpg.add_table_column(label="Роль", width_fixed=True, init_width_or_weight=112)
            dpg.add_table_column(label="Название", init_width_or_weight=1.4)
            dpg.add_table_column(label="В лентах", width_fixed=True, init_width_or_weight=76)
            dpg.add_table_column(label="", width_fixed=True, init_width_or_weight=86)

        for idx, mb in enumerate(self._mailboxes_data):
            self._append_mailbox_row(mb, idx)

    def _append_mailbox_row(self, mb: dict[str, Any], index: int) -> None:
        """Append one editable mailbox row to the mailboxes table."""
        with dpg.table_row(parent=self._mailboxes_table_tag):
            with dpg.table_cell():
                w_login = dpg.add_input_text(
                    default_value=str(mb.get("login", "")), width=-1, hint="login"
                )
            with dpg.table_cell():
                w_pass = dpg.add_input_text(
                    default_value=str(mb.get("password", "")), width=-1, password=True
                )
            with dpg.table_cell():
                w_role = dpg.add_combo(
                    list(ROLE_OPTIONS),
                    default_value=str(mb.get('role', 'inbox')),
                    width=-1,
                )
            with dpg.table_cell():
                w_title = dpg.add_input_text(
                    default_value=str(mb.get("title", "")), width=-1
                )
            with dpg.table_cell():
                w_feeds = dpg.add_checkbox(
                    label="",
                    default_value=bool(mb.get("in_feeds", False)),
                )
            with dpg.table_cell():
                del_btn = dpg.add_button(
                    label="Удалить",
                    small=True,
                    callback=lambda _s, _a, i=index: self._remove_mailbox(i),
                )
                theme.bind(del_btn, theme.DANGER_BUTTON_THEME)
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
                'login': f"mailbox_{len(self._mailboxes_data) + 1}",
                'password': "",
                'role': 'inbox',
                'title': "",
                "in_feeds": False,
            }
        )
        self._render_mailboxes()

    def _remove_mailbox(self, index: int) -> None:
        self._sync_mailboxes_from_widgets()
        if 0 <= index < len(self._mailboxes_data):
            self._mailboxes_data.pop(index)
        self._render_mailboxes()

    # -- "add mailbox from DB" picker (server table mail_server_mailboxes) --

    def _db_box_labels(self) -> list[str]:
        """Combo labels of the loaded DB mailboxes (login + func/description)."""
        labels: list[str] = []
        for box in self._db_boxes:
            label = str(box.get("login", ""))
            extra = str(box.get("func", "") or "").strip()
            if not extra:
                extra = str(box.get("description", "") or "").strip()
            if extra:
                label = f"{label} - {extra[:48]}"
            labels.append(label)
        return labels

    def _selected_db_box(self) -> Optional[dict[str, Any]]:
        if not self._db_boxes or not dpg.does_item_exist(self._db_combo_tag):
            return None
        label = str(dpg.get_value(self._db_combo_tag) or "")
        for box, box_label in zip(self._db_boxes, self._db_box_labels()):
            if box_label == label:
                return box
        return None

    def _set_db_hint(self, text: str) -> None:
        if dpg.does_item_exist(self._db_hint_tag):
            dpg.set_value(self._db_hint_tag, str(text))
            dpg.configure_item(self._db_hint_tag, show=True)

    def _load_db_mailboxes(self) -> None:
        """Load the server mailbox table rows into the picker combo."""
        if self._on_fetch_db_mailboxes is None:
            self._set_db_hint("загрузка из БД недоступна (контроллер)")
            return
        try:
            boxes = self._on_fetch_db_mailboxes(self._collect_mysql_dict())
        except Exception as exc:
            self._set_db_hint(f"ошибка: {exc}")
            return
        self._db_boxes = list(boxes or [])
        if not self._db_boxes:
            self._set_db_hint(
                f"в таблице {SERVER_MAILBOXES_TABLE} нет включённых ящиков"
            )
            return
        if dpg.does_item_exist(self._db_combo_tag):
            labels = self._db_box_labels()
            dpg.configure_item(self._db_combo_tag, items=labels, default_value=labels[0])
        self._set_db_hint(
            f"загружено ящиков из БД: {len(self._db_boxes)}. Выберите ящик "
            "и нажмите 'Добавить выбранный'."
        )

    def _append_db_box(self, box: dict[str, Any]) -> str:
        """Add one DB row as a mailboxes table row; returns a status text."""
        self._sync_mailboxes_from_widgets()
        login = str(box.get("login", "")).strip().lower()
        if not login:
            return "в записи БД пустой логин"
        if any(
            str(item.get("login", "")).strip().lower() == login
            for item in self._mailboxes_data
        ):
            return f"ящик {login} уже есть в таблице"
        role = role_from_db_func(str(box.get("func", "")), str(box.get("description", "")))
        title = str(box.get("description", "") or "").strip() or login
        self._mailboxes_data.append(
            {
                "login": login,
                "password": str(box.get("password", "") or ""),
                "role": role,
                "title": title,
                "in_feeds": True,
            }
        )
        self._render_mailboxes()
        return f"добавлен ящик {login} (роль: {role})"

    def _add_mailbox_from_db(self) -> None:
        box = self._selected_db_box()
        if box is None:
            self._set_db_hint("выберите ящик из списка (сначала 'Загрузить из БД')")
            return
        self._set_db_hint(self._append_db_box(box))

    def _add_all_from_db(self) -> None:
        if not self._db_boxes:
            self._set_db_hint("список пуст - сначала 'Загрузить из БД'")
            return
        added = 0
        skipped: list[str] = []
        for box in list(self._db_boxes):
            result = self._append_db_box(box)
            if result.startswith("добавлен"):
                added += 1
            else:
                skipped.append(result)
        parts = [f"добавлено: {added}"]
        if skipped:
            parts.append('пропущено: ' + '; '.join(skipped[:4]))
        self._set_db_hint(". ".join(parts))

    def _autoregister_special_from_db(self) -> None:
        """One button: add every DB mailbox with a special function.

        Reads the server table rows (by the MySQL section of this form)
        and appends every enabled row that carries a ``func`` value as
        a mailboxes table row (role guessed from the function text,
        feeds enabled). Rows without a function and duplicates are
        skipped. The rows land in the form table: press 'Сохранить и
        применить' to write them into config.json.
        """
        self._sync_mailboxes_from_widgets()
        if self._on_fetch_db_mailboxes is None:
            self._set_db_hint("авторегистрация недоступна (контроллер)")
            return
        try:
            boxes = self._on_fetch_db_mailboxes(self._collect_mysql_dict())
        except Exception as exc:
            self._set_db_hint(f"авторегистрация: ошибка: {exc}")
            return
        boxes = list(boxes or [])
        added: list[str] = []
        skipped: list[str] = []
        for box in boxes:
            login = str(box.get("login", "") or "").strip().lower()
            func = str(box.get("func", "") or "").strip()
            if not login:
                continue
            if not func:
                skipped.append(f"{login}: нет спец функции")
                continue
            if any(
                str(item.get("login", "")).strip().lower() == login
                for item in self._mailboxes_data
            ):
                skipped.append(f"{login}: уже есть")
                continue
            role = role_from_db_func(func, str(box.get("description", "") or ""))
            title = str(box.get("description", "") or "").strip() or login
            self._mailboxes_data.append(
                {
                    "login": login,
                    "password": str(box.get("password", "") or ""),
                    "role": role,
                    "title": title,
                    "in_feeds": True,
                }
            )
            added.append(f"{login} ({role})")
        self._render_mailboxes()
        if not added:
            text = "авторегистрация: специальных ящиков не найдено"
        else:
            text = f"авторегистрация: добавлено {len(added)}: " + ", ".join(added)
            text += ". Нажмите 'Сохранить и применить', чтобы сохранить."
        if skipped:
            text += f"; пропущено {len(skipped)}: " + "; ".join(skipped[:4])
        self._set_db_hint(text)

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
            theme.hint(
                "Проверка выполняется по текущим значениям формы (до сохранения): "
                "GET /models у указанного Base URL. Результат - цветной статус "
                "LLM ON/OFF."
            )
            with dpg.group(horizontal=True):
                test_btn = dpg.add_button(
                    label="Проверить соединение",
                    callback=self._on_test_llm_clicked,
                )
                theme.bind(test_btn, theme.USE_BUTTON_THEME)
            dpg.add_group(tag=self._llm_test_tag, show=False)

    def _build_appearance_tab(self) -> None:
        with dpg.tab(label="Вид и слоты", tag=self._appearance_tab_tag):
            theme.section("Внешний вид и назначение слотов")
            theme.hint(
                "Количество слотов с лентами писем (1..12). Слоты выстраиваются "
                "в неперекрывающуюся сетку и автоматически подгоняются под размер окна."
            )
            with dpg.group(horizontal=True):
                self._appearance_fields["slots"] = theme.field(
                    "Количество слотов (1..12)",
                    lambda p: dpg.add_input_int(
                        default_value=self._appearance_slots,
                        min_value=1,
                        max_value=12,
                        min_clamped=True,
                        max_clamped=True,
                        width=110,
                        callback=lambda _s, v: self._on_appearance_slots_changed(v),
                        parent=p,
                    ),
                )
                auto_btn = dpg.add_button(
                    label="Автораспределение",
                    callback=self._on_appearance_auto_reset,
                )
                theme.bind(auto_btn, theme.USE_BUTTON_THEME)
            mode_text = (
                "Режим: вручную (назначение по слотам)"
                if self._slot_assignments
                else "Режим: авто (по флагу «В лентах»)"
            )
            dpg.add_text(
                mode_text,
                tag=self._slot_mode_label_tag,
                color=theme.ACCENT if self._slot_assignments else theme.OK,
            )
            dpg.add_separator()
            theme.section("Назначение ящиков по слотам")
            theme.hint(
                "Для сложного выбора нескольких ящиков в один слот также доступна кнопка "
                "«Слоты...» в боковой панели или выпадающий список прямо в шапке каждого слота."
            )
            with dpg.child_window(
                tag=self._slot_assign_container,
                height=-4,
                border=False,
            ):
                self._render_slot_assignments()

    def _slot_option_labels(self) -> tuple[list[str], dict[str, list[str]], dict[str, str]]:
        self._sync_mailboxes_from_widgets()
        items = ["Авто (по порядку)", "(пусто)", "Сводная (все в лентах)"]
        active = [
            str(m.get("login", "")).strip().lower()
            for m in self._mailboxes_data
            if m.get("in_feeds") and str(m.get("login", "")).strip()
        ]
        if not active:
            active = [
                str(m.get("login", "")).strip().lower()
                for m in self._mailboxes_data
                if str(m.get("login", "")).strip()
            ]
        mapping: dict[str, list[str]] = {
            "(пусто)": [],
            "Сводная (все в лентах)": active,
        }
        login_to_label: dict[str, str] = {}
        for m in self._mailboxes_data:
            login = str(m.get("login", "")).strip().lower()
            if not login:
                continue
            title = str(m.get("title", "")).strip()
            lbl = f"{title} ({login})" if title and title.lower() != login else login
            items.append(lbl)
            mapping[lbl] = [login]
            login_to_label[login] = lbl
        return items, mapping, login_to_label

    def _render_slot_assignments(self) -> None:
        if not dpg.does_item_exist(self._slot_assign_container):
            return
        dpg.delete_item(self._slot_assign_container, children_only=True)
        self._slot_assign_combos.clear()
        slots_n = self._appearance_slots
        if self._appearance_fields.get("slots") and dpg.does_item_exist(
            self._appearance_fields["slots"]
        ):
            try:
                slots_n = int(dpg.get_value(self._appearance_fields["slots"]))
            except (TypeError, ValueError):
                pass
        slots_n = int(min(12, max(1, slots_n)))
        items, mapping, login_to_label = self._slot_option_labels()

        for idx in range(slots_n):
            row_mapping = dict(mapping)
            if not self._slot_assignments:
                default_val = "Авто (по порядку)"
                row_items = list(items)
            else:
                assigned = self._slot_assignments[idx] if idx < len(self._slot_assignments) else []
                row_items = list(items)
                if not assigned:
                    default_val = "(пусто)"
                elif len(assigned) == 1:
                    default_val = login_to_label.get(assigned[0], assigned[0])
                    if default_val not in row_items:
                        row_items.append(default_val)
                        row_mapping[default_val] = [assigned[0]]
                elif assigned == row_mapping.get("Сводная (все в лентах)"):
                    default_val = "Сводная (все в лентах)"
                else:
                    default_val = f"Сводная ({len(assigned)}): {', '.join(assigned[:3])}"
                    if default_val not in row_items:
                        row_items.insert(3, default_val)
                        row_mapping[default_val] = list(assigned)

            with dpg.group(horizontal=True, parent=self._slot_assign_container):
                dpg.add_text(f"Слот {idx + 1}:", color=theme.MUTED)
                cb = dpg.add_combo(
                    items=row_items,
                    default_value=default_val,
                    width=360,
                    callback=lambda _s, val, i=idx, m=row_mapping: self._on_slot_row_changed(
                        i, str(val), m
                    ),
                )
                self._slot_assign_combos.append(cb)

    def _on_tab_changed(self, tab_id: Any) -> None:
        if dpg.does_item_exist(self._appearance_tab_tag):
            try:
                app_alias = dpg.get_alias_id(self._appearance_tab_tag)
            except Exception:
                app_alias = None
            if tab_id == self._appearance_tab_tag or (app_alias is not None and tab_id == app_alias):
                self._render_slot_assignments()

    def _on_appearance_slots_changed(self, value: Any) -> None:
        try:
            n = int(min(12, max(1, int(value))))
        except (TypeError, ValueError):
            return
        self._appearance_slots = n
        if self._slot_assignments:
            self._slot_assignments = self._slot_assignments[:n]
            while len(self._slot_assignments) < n:
                self._slot_assignments.append([])
        self._render_slot_assignments()

    def _on_appearance_auto_reset(self) -> None:
        self._slot_assignments = []
        if dpg.does_item_exist(self._slot_mode_label_tag):
            dpg.set_value(self._slot_mode_label_tag, "Режим: авто (по флагу «В лентах»)")
            dpg.configure_item(self._slot_mode_label_tag, color=theme.OK)
        self._render_slot_assignments()

    def _on_slot_row_changed(
        self, index: int, label: str, mapping: dict[str, list[str]]
    ) -> None:
        if label == "Авто (по порядку)":
            self._on_appearance_auto_reset()
            return
        slots_n = self._appearance_slots
        if not self._slot_assignments:
            from p_mail_client.config import MailboxConfig
            from p_mail_client.ui.feeds import FeedGrid

            self._sync_mailboxes_from_widgets()
            mbs = []
            for m in self._mailboxes_data:
                login = str(m.get("login", "")).strip().lower()
                if login:
                    mbs.append(
                        MailboxConfig(
                            login=login,
                            role=str(m.get("role", "inbox")),
                            title=str(m.get("title", "")),
                            in_feeds=bool(m.get("in_feeds", False)),
                        )
                    )
            self._slot_assignments = FeedGrid.auto_assignments(mbs, slots_n)
        while len(self._slot_assignments) < slots_n:
            self._slot_assignments.append([])
        if 0 <= index < len(self._slot_assignments) and label in mapping:
            self._slot_assignments[index] = list(mapping[label])
        if dpg.does_item_exist(self._slot_mode_label_tag):
            dpg.set_value(self._slot_mode_label_tag, "Режим: вручную (назначение по слотам)")
            dpg.configure_item(self._slot_mode_label_tag, color=theme.ACCENT)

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
                    'name': str(dpg.get_value(row['name'])),
                    "roles": roles,
                    'subject_contains': str(dpg.get_value(row['subject_contains'])),
                    'body': str(dpg.get_value(row['body'])),
                    'use_llm': bool(dpg.get_value(row['use_llm'])),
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
                height=258,
                border=True,
                no_scrollbar=True,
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
                roles_val = ', '.join(tpl.get('roles', []))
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
                'name': f"Шаблон {len(self._templates_data) + 1}",
                'roles': ['warnings'],
                'subject_contains': "",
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
                "Имя - файл модуля в каталоге расширений. Снятие галочки "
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
            'enabled': bool(dpg.get_value(self._mysql_fields['enabled'])),
            'host': str(dpg.get_value(self._mysql_fields['host'])),
            'port': int(dpg.get_value(self._mysql_fields['port'])),
            'database': str(dpg.get_value(self._mysql_fields['database'])),
            'user': str(dpg.get_value(self._mysql_fields['user'])),
            'password': str(dpg.get_value(self._mysql_fields['password'])),
            'table': str(dpg.get_value(self._mysql_fields['table'])),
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

    # -- Server / LLM connection tests (settings form values) -----------------

    def _collect_server_dict(self) -> dict[str, Any]:
        """Read the current server form values (+ mailboxes + LLM section)."""
        self._sync_mailboxes_from_widgets()
        return {
            'smtp_host': str(dpg.get_value(self._server_fields['smtp_host'])),
            'smtp_port': int(dpg.get_value(self._server_fields['smtp_port'])),
            'pop3_host': str(dpg.get_value(self._server_fields['pop3_host'])),
            'pop3_port': int(dpg.get_value(self._server_fields['pop3_port'])),
            'timeout_seconds': int(dpg.get_value(self._server_fields['timeout_seconds'])),
            "mailboxes": list(self._mailboxes_data),
            "llm": {
                'enabled': bool(dpg.get_value(self._llm_fields['enabled'])),
                'base_url': str(dpg.get_value(self._llm_fields['base_url'])),
                'model': str(dpg.get_value(self._llm_fields['model'])),
                'api_key': str(dpg.get_value(self._llm_fields['api_key'])),
                'timeout_seconds': int(dpg.get_value(self._llm_fields['timeout_seconds'])),
            },
        }

    def _collect_llm_dict(self) -> dict[str, Any]:
        """Read the current LLM form values into a raw llm section dict."""
        return {
            'enabled': bool(dpg.get_value(self._llm_fields['enabled'])),
            'base_url': str(dpg.get_value(self._llm_fields['base_url'])),
            'model': str(dpg.get_value(self._llm_fields['model'])),
            'api_key': str(dpg.get_value(self._llm_fields['api_key'])),
            'timeout_seconds': int(dpg.get_value(self._llm_fields['timeout_seconds'])),
        }

    def _on_test_server_clicked(self) -> None:
        """Run SMTP/POP3/LLM checks on the current (unsaved) form values."""
        if self._on_test_server is None:
            render_check_results([], self._server_test_tag)
        else:
            try:
                results = self._on_test_server(self._collect_server_dict())
            except Exception as exc:
                results = []
                render_check_results([], self._server_test_tag)
                if dpg.does_item_exist(self._server_test_tag):
                    dpg.add_text(f"ошибка: {exc}", color=theme.BAD, parent=self._server_test_tag)
                return
            render_check_results(results, self._server_test_tag)
        if dpg.does_item_exist(self._server_test_tag):
            dpg.configure_item(self._server_test_tag, show=True)

    def _on_test_llm_clicked(self) -> None:
        """Run the LLM connection test on the current (unsaved) form values."""
        if self._on_test_llm is None:
            render_check_results([], self._llm_test_tag)
        else:
            try:
                results = self._on_test_llm(self._collect_llm_dict())
            except Exception as exc:
                results = []
                render_check_results([], self._llm_test_tag)
                if dpg.does_item_exist(self._llm_test_tag):
                    dpg.add_text(f"ошибка: {exc}", color=theme.BAD, parent=self._llm_test_tag)
                return
            render_check_results(results, self._llm_test_tag)
        if dpg.does_item_exist(self._llm_test_tag):
            dpg.configure_item(self._llm_test_tag, show=True)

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
                'smtp_host': str(dpg.get_value(self._server_fields['smtp_host'])),
                'smtp_port': int(dpg.get_value(self._server_fields['smtp_port'])),
                'pop3_host': str(dpg.get_value(self._server_fields['pop3_host'])),
                'pop3_port': int(dpg.get_value(self._server_fields['pop3_port'])),
                'timeout_seconds': int(dpg.get_value(self._server_fields['timeout_seconds'])),
            },
            "mailboxes": list(self._mailboxes_data),
            "fetch": {
                'interval_seconds': int(dpg.get_value(self._fetch_fields['interval_seconds'])),
                'fetch_on_startup': bool(dpg.get_value(self._fetch_fields['fetch_on_startup'])),
            },
            "cleanup": {
                'auto': bool(dpg.get_value(self._cleanup_fields['auto'])),
                'older_than_days': int(dpg.get_value(self._cleanup_fields['older_than_days'])),
                'keep_unread': bool(dpg.get_value(self._cleanup_fields['keep_unread'])),
                'interval_hours': int(dpg.get_value(self._cleanup_fields['interval_hours'])),
            },
            "llm": {
                'enabled': bool(dpg.get_value(self._llm_fields['enabled'])),
                'base_url': str(dpg.get_value(self._llm_fields['base_url'])),
                'model': str(dpg.get_value(self._llm_fields['model'])),
                'api_key': str(dpg.get_value(self._llm_fields['api_key'])),
                'timeout_seconds': int(dpg.get_value(self._llm_fields['timeout_seconds'])),
                'max_text_length': int(dpg.get_value(self._llm_fields['max_text_length'])),
                'auto_reply': bool(dpg.get_value(self._llm_fields['auto_reply'])),
                "min_reply_interval_seconds": int(
                    dpg.get_value(self._llm_fields["min_reply_interval_seconds"])
                ),
            },
            "templates": list(self._templates_data),
            "mysql_log": {
                'enabled': bool(dpg.get_value(self._mysql_fields['enabled'])),
                'host': str(dpg.get_value(self._mysql_fields['host'])),
                'port': int(dpg.get_value(self._mysql_fields['port'])),
                'database': str(dpg.get_value(self._mysql_fields['database'])),
                'user': str(dpg.get_value(self._mysql_fields['user'])),
                'password': str(dpg.get_value(self._mysql_fields['password'])),
                'table': str(dpg.get_value(self._mysql_fields['table'])),
                "connect_timeout_seconds": int(
                    dpg.get_value(self._mysql_fields["connect_timeout_seconds"])
                ),
            },
            "extensions": {
                'directory': str(dpg.get_value(self._ext_dir_field)) if self._ext_dir_field else 'extensions',
                "enabled": ext_enabled,
            },
            "appearance": {
                "slots": int(dpg.get_value(self._appearance_fields["slots"]))
                if self._appearance_fields.get("slots")
                else self._appearance_slots,
                "slot_assignments": self._cleaned_slot_assignments(),
            },
        }

    def _cleaned_slot_assignments(self) -> list[list[str]]:
        if not self._slot_assignments:
            return []
        known = {
            str(m.get("login", "")).strip().lower()
            for m in self._mailboxes_data
            if str(m.get("login", "")).strip()
        }
        return [
            [login for login in slot if login in known]
            for slot in self._slot_assignments
        ]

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
