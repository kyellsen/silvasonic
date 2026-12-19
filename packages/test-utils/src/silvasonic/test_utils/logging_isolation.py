"""Disable structlog caching, restore logging per test, and guard against leaks.

Production entry points (``configure_logging()``, ``configure_uvicorn_logging()``,
``ServiceContext``) mutate process-global logging state:

1. ``configure_logging()`` calls ``structlog.configure(..., cache_logger_on_first_use=True)``.
   Once any module-level ``BoundLoggerLazyProxy`` logs while caching is enabled,
   it pins its ``bind`` closure to that processors list and bypasses later
   ``structlog.testing.capture_logs()`` calls on the same xdist worker.
2. ``root_logger.handlers.clear()`` removes pytest's ``LogCaptureHandler`` and
   replaces it with a stdout handler; ``configure_uvicorn_logging()`` also
   mutates ``uvicorn.*`` loggers (setting ``uvicorn.access.propagate = False``).
3. ``structlog.contextvars`` bindings leak across tests if not cleared.
4. A leaked background thread from an earlier test calling ``structlog.configure``
   or ``configure_logging`` during a later test overwrites global logging config
   mid-``capture_logs()``.

At ``pytest_configure`` (before any service module is imported), this plugin:
- wraps ``structlog.configure`` (plus ``_config.configure`` and ``testing.configure``)
  to force ``cache_logger_on_first_use=False`` while preserving all other arguments,
  and pins ``structlog._config._Configuration.cache_logger_on_first_use`` to ``False``;
- installs a tripwire that records every ``structlog.configure`` call with thread
  name, originating test (tracked on ``threading.Thread.__init__``), and a short
  stack trace, failing loudly at teardown if any call occurs from a non-main thread
  or outside a test;
- calls ``structlog.reset_defaults()`` once.

An autouse fixture then resets ``structlog`` config, ``structlog.contextvars``, and
stdlib root/named loggers around every test.  Loaded via ``pytest_plugins`` in the
root ``conftest.py``.
"""

from __future__ import annotations

import logging
import threading
import traceback
from collections.abc import Generator, Iterator
from dataclasses import dataclass
from typing import Any

import pytest
import structlog
import structlog._config
import structlog.testing

_installed: bool = False
_main_thread_id: int = threading.get_ident()
_current_test: str | None = None
_in_isolation_reset: bool = False
_violations: list[str] = []
_THREAD_ORIGIN_ATTR = "_silvasonic_origin_test"


@dataclass(frozen=True)
class _LoggerState:
    level: int
    propagate: bool
    handlers: list[logging.Handler]
    filters: list[logging.Filter | Any]
    disabled: bool


@dataclass(frozen=True)
class _StdlibSnapshot:
    root: _LoggerState
    named: dict[str, _LoggerState]


def _short_stack(limit: int = 8) -> str:
    frames = traceback.extract_stack(limit=limit + 2)[:-2]
    return " -> ".join(f"{f.filename}:{f.lineno}({f.name})" for f in frames)


def _check_configure_tripwire() -> None:
    """Record a violation if structlog.configure runs off the main thread or outside a test."""
    if _in_isolation_reset:
        return
    tid = threading.get_ident()
    thread = threading.current_thread()
    if tid != _main_thread_id:
        origin = getattr(thread, _THREAD_ORIGIN_ATTR, "unknown test")
        _violations.append(
            f"structlog.configure() called from background thread {thread.name!r} "
            f"(spawned in {origin}) during {_current_test or 'no test'}: "
            f"{_short_stack()}"
        )
    elif _current_test is None:
        _violations.append(
            f"structlog.configure() called outside any test on thread {thread.name!r}: "
            f"{_short_stack()}"
        )


def install() -> None:
    """Wrap ``structlog.configure`` and ``threading.Thread.__init__`` once.

    Idempotent: safe to call from both ``pytest_configure`` and fixtures.
    """
    global _installed, _main_thread_id
    if _installed:
        return

    _main_thread_id = threading.get_ident()
    original_configure = structlog.configure
    original_thread_init = threading.Thread.__init__

    def _tracking_thread_init(self: threading.Thread, *args: Any, **kwargs: Any) -> None:
        original_thread_init(self, *args, **kwargs)
        setattr(self, _THREAD_ORIGIN_ATTR, _current_test or "outside any test")

    def _no_cache_configure(
        processors: Any = None,
        wrapper_class: Any = None,
        context_class: Any = None,
        logger_factory: Any = None,
        cache_logger_on_first_use: bool | None = None,
    ) -> None:
        del cache_logger_on_first_use
        _check_configure_tripwire()
        original_configure(
            processors=processors,
            wrapper_class=wrapper_class,
            context_class=context_class,
            logger_factory=logger_factory,
            cache_logger_on_first_use=False,
        )

    setattr(threading.Thread, "__init__", _tracking_thread_init)  # noqa: B010 - patching class
    setattr(structlog, "configure", _no_cache_configure)  # noqa: B010 - patching module
    setattr(structlog._config, "configure", _no_cache_configure)  # noqa: B010 - patching module
    setattr(structlog.testing, "configure", _no_cache_configure)  # noqa: B010 - patching module
    # Also pin _Configuration.cache_logger_on_first_use to False so even a
    # `from structlog import configure` bound before install() cannot enable caching.
    structlog._config._CONFIG.__dict__.pop("cache_logger_on_first_use", None)
    setattr(  # noqa: B010 - patching class descriptor
        structlog._config._Configuration,
        "cache_logger_on_first_use",
        property(lambda _self: False, lambda _self, _value: None),
    )
    _installed = True


def reset_structlog() -> None:
    """Reset structlog global config and contextvars to clean defaults."""
    global _in_isolation_reset
    _in_isolation_reset = True
    try:
        if structlog.is_configured():
            structlog.reset_defaults()
        structlog.contextvars.clear_contextvars()
    finally:
        _in_isolation_reset = False


def _capture_logger(logger: logging.Logger) -> _LoggerState:
    return _LoggerState(
        level=logger.level,
        propagate=logger.propagate,
        handlers=list(logger.handlers),
        filters=list(logger.filters),
        disabled=logger.disabled,
    )


def _apply_logger(logger: logging.Logger, state: _LoggerState) -> None:
    if logger.level != state.level:
        logger.setLevel(state.level)
    if logger.propagate != state.propagate:
        logger.propagate = state.propagate
    if logger.handlers != state.handlers:
        logger.handlers[:] = state.handlers
    if logger.filters != state.filters:
        logger.filters[:] = state.filters
    if logger.disabled != state.disabled:
        logger.disabled = state.disabled


def _strip_leaked_structlog_handlers(root: logging.Logger) -> None:
    """Drop handlers carrying ``ProcessorFormatter`` left behind outside a test."""
    leaked = [
        handler
        for handler in root.handlers
        if isinstance(handler.formatter, structlog.stdlib.ProcessorFormatter)
    ]
    for handler in leaked:
        root.removeHandler(handler)


def _snapshot_stdlib() -> _StdlibSnapshot:
    root = logging.getLogger()
    named: dict[str, _LoggerState] = {}
    for name, obj in list(logging.Logger.manager.loggerDict.items()):
        if isinstance(obj, logging.Logger):
            named[name] = _capture_logger(obj)
    return _StdlibSnapshot(
        root=_capture_logger(root),
        named=named,
    )


def _restore_stdlib(snapshot: _StdlibSnapshot) -> None:
    root = logging.getLogger()
    _apply_logger(root, snapshot.root)

    for name, obj in list(logging.Logger.manager.loggerDict.items()):
        if not isinstance(obj, logging.Logger):
            continue
        prior = snapshot.named.get(name)
        if prior is not None:
            _apply_logger(obj, prior)
        elif not obj.propagate:
            obj.propagate = True


def pytest_configure(config: pytest.Config) -> None:
    """Disable logger caching and install the tripwire before any service module is imported."""
    del config
    install()
    reset_structlog()


@pytest.hookimpl(wrapper=True)
def pytest_runtest_protocol(item: pytest.Item, nextitem: pytest.Item | None) -> Generator[None]:
    """Track the currently running test nodeid for the configure tripwire."""
    global _current_test
    del nextitem
    _current_test = item.nodeid
    try:
        return (yield)
    finally:
        _current_test = None


@pytest.hookimpl(wrapper=True, trylast=True)
def pytest_runtest_teardown(item: pytest.Item, nextitem: pytest.Item | None) -> Generator[None]:
    """Clean up logging and fail loudly if a background thread reconfigured structlog."""
    del item, nextitem
    result = yield
    reset_structlog()
    _strip_leaked_structlog_handlers(logging.getLogger())
    if _violations:
        found = list(_violations)
        _violations.clear()
        details = "\n  - ".join(found)
        pytest.fail(
            f"Logging isolation tripwire fired ({len(found)} violation(s)):\n  - {details}",
            pytrace=False,
        )
    return result


@pytest.fixture(autouse=True)
def _isolate_logging() -> Iterator[None]:
    """Reset structlog and stdlib logging before and after each test."""
    install()
    reset_structlog()
    _strip_leaked_structlog_handlers(logging.getLogger())
    stdlib_snapshot = _snapshot_stdlib()
    try:
        yield
    finally:
        reset_structlog()
        _restore_stdlib(stdlib_snapshot)
