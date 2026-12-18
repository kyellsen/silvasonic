"""Disable structlog logger caching for the test session and restore logging per test.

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

At ``pytest_configure`` (before any service module is imported), this plugin
wraps ``structlog.configure`` so every call during the session forces
``cache_logger_on_first_use=False`` while preserving all other arguments, and
calls ``structlog.reset_defaults()`` once.  An autouse fixture then resets
``structlog`` config, ``structlog.contextvars``, and stdlib root/named loggers
around every test.  Loaded via ``pytest_plugins`` in the root ``conftest.py``.
"""

from __future__ import annotations

import logging
from collections.abc import Iterator
from dataclasses import dataclass
from typing import Any

import pytest
import structlog
import structlog._config
import structlog.testing

_installed: bool = False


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


def install() -> None:
    """Wrap ``structlog.configure`` once so logger caching stays disabled in tests.

    Idempotent: safe to call from both ``pytest_configure`` and fixtures.
    """
    global _installed
    if _installed:
        return

    original_configure = structlog.configure

    def _no_cache_configure(
        processors: Any = None,
        wrapper_class: Any = None,
        context_class: Any = None,
        logger_factory: Any = None,
        cache_logger_on_first_use: bool | None = None,
    ) -> None:
        del cache_logger_on_first_use
        original_configure(
            processors=processors,
            wrapper_class=wrapper_class,
            context_class=context_class,
            logger_factory=logger_factory,
            cache_logger_on_first_use=False,
        )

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
    if structlog.is_configured():
        structlog.reset_defaults()
    structlog.contextvars.clear_contextvars()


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
    """Disable logger caching before any service module is imported."""
    del config
    install()
    structlog.reset_defaults()


@pytest.hookimpl(trylast=True)
def pytest_runtest_teardown(item: pytest.Item) -> None:
    """Guarantee clean structlog and root handlers even after outer-fixture failures."""
    del item
    reset_structlog()
    _strip_leaked_structlog_handlers(logging.getLogger())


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
