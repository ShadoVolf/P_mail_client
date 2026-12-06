"""Extension registry, entry points and the module loader (plan.md, step 16).

An extension is one Python module placed in the ``extensions/``
directory (path from ``config.extensions.directory``). The module
defines ``register(registry)``; inside it the extension registers its
functions on the registry:

======================  ====================================================
entry point              what the core does with it
======================  ====================================================
``register_menu_item``   the item appears in the menu «Расширения» and
                        opens the extension window when clicked
``register_feed``        the extension feed appears as an extra feed of
                        the feeds area (the provider returns cache-like
                        row dicts)
``register_post_fetch``  the handler runs after every fetch pass with
                        the :class:`~p_mail_client.scheduler.FetchReport`
``register_notifier``    the handler runs for every freshly fetched
                        message and may return a notification text
                        (status bar + journal)
``register_stats_export``  an extra export format of the statistics
                        window (handler(path, mailbox, days))
``register_classifier``  an alternative classifier used by «Проанализи-
                        ровать ящик» when the LLM is disabled
                        (handler(message) -> Classification-like)
======================  ====================================================

Two guarantees of the plan (requirement 12 + risk section):

- isolation: an exception inside a register() or inside any dispatched
  handler never breaks the application -- the error is recorded and
  routed to the journal of step 15 through ``on_error``;
- enable/disable: ``config.extensions.enabled`` maps the extension
  (module) name to a bool; a disabled extension's entry points are
  skipped by every dispatch. The settings window edits that map and
  ``apply_settings`` reloads the extensions.
"""

from __future__ import annotations

import importlib.util
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Iterable, Optional


class ExtensionError(Exception):
    """Raised when the extension mechanism is used incorrectly."""


# -- entry records ---------------------------------------------------------------


@dataclass(frozen=True)
class MenuEntry:
    """Menu item / window entry point of one extension."""

    extension: str
    label: str
    callback: Callable[[], Any]


@dataclass(frozen=True)
class FeedEntry:
    """Feed tab entry point: the provider returns cache-like rows.

    The provider is called without arguments and returns a list of
    dicts with the cache row keys (``mailbox`` optional -- it defaults
    to the feed name): ``uid``, ``subject``, ``from_``, ``date_ts``,
    ``size``, ``is_read``, ``category``, ``severity``.
    """

    extension: str
    name: str
    provider: Callable[[], list[dict]]


@dataclass(frozen=True)
class StatsExportEntry:
    """Statistics export entry point: handler(path, mailbox, days)."""

    extension: str
    name: str
    handler: Callable[[Any, Optional[str], int], Any]


@dataclass(frozen=True)
class ClassifierEntry:
    """Alternative classifier entry point (used when the LLM is off).

    The handler receives one message (cache dict or ClientMessage) and
    returns a Classification-like object (``category``, ``severity``)
    -- e.g. :class:`~p_mail_client.llm.classify.Classification`.
    """

    extension: str
    name: str
    handler: Callable[[Any], Any]


@dataclass(frozen=True)
class PostFetchEntry:
    """Handler running after every fetch pass with the FetchReport."""

    extension: str
    handler: Callable[[Any], Any]


@dataclass(frozen=True)
class NotifierEntry:
    """New-message notification generator: handler(mailbox, message)."""

    extension: str
    handler: Callable[[str, Any], Optional[str]]


# -- load report -----------------------------------------------------------------


@dataclass
class ExtensionLoadReport:
    """Outcome of one extension (re)load (builtin + directory)."""

    directory: str = ""
    loaded: list[str] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)
    #: False when the configured extensions directory does not exist
    directory_found: bool = True

    @property
    def failed(self) -> bool:
        return bool(self.errors)

    def status_text(self) -> str:
        if self.errors:
            return (
                f"расширения: загружено {len(self.loaded)}, "
                f"ошибок {len(self.errors)} (" + "; ".join(self.errors[:3]) + ")"
            )
        if not self.loaded:
            if not self.directory_found:
                return f"расширения: каталог {self.directory} не найден (нет расширений)"
            return "расширения: не найдено ни одного расширения"
        return f"расширения: загружено {len(self.loaded)} (" + ", ".join(self.loaded) + ")"


@dataclass(frozen=True)
class ExtensionsNotice:
    """One extension notification delivered to the status bar."""

    text: str

    def status_text(self) -> str:
        return self.text


# -- the registry -----------------------------------------------------------------


class ExtensionRegistry:
    """Registry of the extension entry points with error isolation.

    ``enabled`` maps the extension name to a bool (missing = enabled).
    Every dispatch skips the entry points of disabled extensions and
    wraps every handler call in try/except: an error is recorded
    (``dispatch_errors``) and routed to ``on_error`` (the controller
    writes it to the journal of step 15 and the status bar).
    ``context`` is a free-form dict the host fills for the extensions
    (``extensions_directory`` and so on).
    """

    def __init__(
        self,
        *,
        enabled: Optional[dict[str, bool]] = None,
        on_error: Optional[Callable[[str], None]] = None,
    ) -> None:
        self._enabled: dict[str, bool] = dict(enabled or {})
        self._on_error = on_error
        self.context: dict[str, Any] = {}
        self._current = ""  # extension being registered right now
        self._menus: list[MenuEntry] = []
        self._feeds: list[FeedEntry] = []
        self._stats_exports: list[StatsExportEntry] = []
        self._classifiers: list[ClassifierEntry] = []
        self._post_fetch: list[PostFetchEntry] = []
        self._notifiers: list[NotifierEntry] = []
        self._names: list[str] = []
        self._load_errors: list[str] = []
        self._dispatch_errors: list[str] = []

    # -- registration (inside register() of a module) ----------------

    @contextmanager
    def registering(self, name: str):
        """Mark which extension is being registered (loader use)."""
        value = str(name).strip().lower()
        if not value:
            raise ExtensionError("имя расширения пустое")
        self._current = value
        if value not in self._names:
            self._names.append(value)
        try:
            yield value
        finally:
            self._current = ""

    def _entry(self) -> str:
        if not self._current:
            raise ExtensionError(
                "регистрация вне загрузки: вызывайте register_menu_item() "
                "и остальные методы внутри register(registry)"
            )
        return self._current

    def _register_name(self) -> None:
        if self._current and self._current not in self._names:
            self._names.append(self._current)

    def register_menu_item(self, label: str, callback: Callable[[], Any]) -> None:
        """Menu «Расширения» item opening the extension window."""
        if not callable(callback):
            raise ExtensionError("register_menu_item: callback must be callable")
        self._register_name()
        self._menus.append(MenuEntry(self._entry(), str(label), callback))

    def register_feed(self, name: str, provider: Callable[[], list[dict]]) -> None:
        """Extra feed of the feeds area; provider() returns row dicts."""
        if not callable(provider):
            raise ExtensionError("register_feed: provider must be callable")
        self._register_name()
        self._feeds.append(FeedEntry(self._entry(), str(name), provider))

    def register_stats_exporter(
        self, name: str, handler: Callable[[Any, Optional[str], int], Any]
    ) -> None:
        """Extra export format of the statistics window."""
        if not callable(handler):
            raise ExtensionError("register_stats_exporter: handler must be callable")
        self._register_name()
        self._stats_exports.append(StatsExportEntry(self._entry(), str(name), handler))

    def register_classifier(self, name: str, handler: Callable[[Any], Any]) -> None:
        """Alternative classifier used when the LLM is disabled."""
        if not callable(handler):
            raise ExtensionError("register_classifier: handler must be callable")
        self._register_name()
        self._classifiers.append(ClassifierEntry(self._entry(), str(name), handler))

    def register_post_fetch(self, handler: Callable[[Any], Any]) -> None:
        """Handler running after every fetch pass with the report."""
        if not callable(handler):
            raise ExtensionError("register_post_fetch: handler must be callable")
        self._register_name()
        self._post_fetch.append(PostFetchEntry(self._entry(), handler))

    def register_notifier(
        self, handler: Callable[[str, Any], Optional[str]]
    ) -> None:
        """Notification generator over fresh messages."""
        if not callable(handler):
            raise ExtensionError("register_notifier: handler must be callable")
        self._register_name()
        self._notifiers.append(NotifierEntry(self._entry(), handler))

    # -- enable/disable ------------------------------------------------

    def is_enabled(self, name: str) -> bool:
        """True when the extension is enabled (unknown names are)."""
        return bool(self._enabled.get(str(name).strip().lower(), True))

    def set_enabled(self, name: str, enabled: bool) -> None:
        """Flip one extension on the live registry (settings/tests)."""
        self._enabled[str(name).strip().lower()] = bool(enabled)

    @property
    def enabled_map(self) -> dict[str, bool]:
        return dict(self._enabled)

    # -- introspection ----------------------------------------------------

    @property
    def names(self) -> list[str]:
        """Names of all extensions that (tried to) register."""
        return list(self._names)

    @property
    def load_errors(self) -> list[str]:
        return list(self._load_errors)

    @property
    def dispatch_errors(self) -> list[str]:
        return list(self._dispatch_errors)

    def menu_entries(self) -> list[MenuEntry]:
        return [e for e in self._menus if self.is_enabled(e.extension)]

    def feed_entries(self) -> list[FeedEntry]:
        return [e for e in self._feeds if self.is_enabled(e.extension)]

    def stats_export_entries(self) -> list[StatsExportEntry]:
        return [e for e in self._stats_exports if self.is_enabled(e.extension)]

    def classifier(self) -> Optional[ClassifierEntry]:
        """First enabled alternative classifier (or None)."""
        for entry in self._classifiers:
            if self.is_enabled(entry.extension):
                return entry
        return None

    def has_notifiers(self) -> bool:
        return any(self.is_enabled(e.extension) for e in self._notifiers)

    # -- dispatch (isolated) ------------------------------------------------

    def dispatch_post_fetch(self, report: Any) -> None:
        """Run every enabled post-fetch handler with the fetch report."""
        for entry in self._post_fetch:
            if not self.is_enabled(entry.extension):
                continue
            try:
                entry.handler(report)
            except Exception as exc:
                self._record_dispatch_error(entry.extension, exc)

    def collect_notifications(self, mailbox: str, message: Any) -> list[str]:
        """Ask every enabled notifier; returns the collected texts."""
        texts: list[str] = []
        for entry in self._notifiers:
            if not self.is_enabled(entry.extension):
                continue
            try:
                result = entry.handler(mailbox, message)
            except Exception as exc:
                self._record_dispatch_error(entry.extension, exc)
                continue
            if isinstance(result, str) and result.strip():
                texts.append(result.strip())
        return texts

    # -- error recording ------------------------------------------------------

    def record_load_error(self, name: str, text: str) -> None:
        """A module failed to load/register: record and continue.

        Returns the formatted message so the loader can put it into
        its :class:`ExtensionLoadReport` as well.
        """
        message = f"{name}: {text}"
        self._load_errors.append(message)
        self._notify_error(message)
        return message

    def _record_dispatch_error(self, extension: str, exc: Exception) -> None:
        message = f"{extension}: {type(exc).__name__}: {exc}"
        self._dispatch_errors.append(message)
        self._notify_error(message)

    def _notify_error(self, text: str) -> None:
        if self._on_error is not None:
            try:
                self._on_error(text)
            except Exception:
                pass  # the error sink must never break the registry


# -- the loaders ---------------------------------------------------------------------


def _import_extension_module(path: Path, name: str) -> Any:
    """Import one extension module by file path."""
    spec = importlib.util.spec_from_file_location(f"p_mail_ext_{name}", path)
    if spec is None or spec.loader is None:
        raise ExtensionError(f"не удалось создать модуль из {path}")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)  # noqa: mypy: runtime module loading
    return module


def _register_module(registry: ExtensionRegistry, name: str, module: Any) -> bool:
    """Call module.register(registry); False when it has no register()."""
    register = getattr(module, "register", None)
    if not callable(register):
        registry.record_load_error(name, "в модуле нет функции register(registry)")
        return False
    with registry.registering(name):
        register(registry)
    return True


def load_directory_extensions(
    directory: str | Path,
    registry: ExtensionRegistry,
) -> ExtensionLoadReport:
    """Load every module of the extensions directory; failures isolated.

    One broken module never stops the others: import errors, syntax
    errors and exceptions inside ``register()`` are recorded as load
    errors of that single module and the loader moves on.
    """
    path = Path(directory)
    report = ExtensionLoadReport(directory=str(path))
    if not path.is_dir():
        report.directory_found = False
        return report

    for file in sorted(path.glob("*.py")):
        name = file.stem
        if name.startswith("_"):
            continue
        try:
            module = _import_extension_module(file, name)
        except Exception as exc:  # ImportError, SyntaxError, ...
            report.errors.append(
                registry.record_load_error(name, f"модуль не загрузился: {exc}")
            )
            continue
        try:
            if not _register_module(registry, name, module):
                report.errors.append(registry.load_errors[-1])
                continue
        except Exception as exc:
            report.errors.append(
                registry.record_load_error(name, f"register() упал: {exc}")
            )
            continue
        report.loaded.append(name)
    return report


def load_builtin_extensions(registry: ExtensionRegistry) -> ExtensionLoadReport:
    """Register the built-in sample extensions (extensions/builtin.py)."""
    report = ExtensionLoadReport(directory="(встроенные)")
    from p_mail_client.extensions import builtin

    try:
        _register_module(registry, builtin.EXTENSION_NAME, builtin)
    except Exception as exc:  # pragma: no cover - a bug in the builtin
        registry.record_load_error(builtin.EXTENSION_NAME, f"register() упал: {exc}")
        return report
    report.loaded.append(builtin.EXTENSION_NAME)
    return report


def discover_directory_extensions(directory: str | Path) -> list[str]:
    """Names of the modules in the extensions directory (no import)."""
    path = Path(directory)
    if not path.is_dir():
        return []
    return sorted(
        file.stem for file in path.glob("*.py") if not file.stem.startswith("_")
    )
