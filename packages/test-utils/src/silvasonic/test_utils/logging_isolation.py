"""Restore structlog and stdlib logging state after every test.

Production entry points (``configure_logging()``, ``configure_uvicorn_logging()``,
``ServiceContext``) mutate process-global logging state:

1. ``structlog.configure(..., cache_logger_on_first_use=True)`` installs a new
   processors list and causes any ``BoundLoggerLazyProxy`` used while it is
   active to overwrite its own ``bind`` method with a closure holding that
   processors list.  A later ``structlog.configure(...)`` (or teardown restore)
   replaces ``_CONFIG.default_processors`` with a *new* list, leaving already
   cached proxies pinned to the old list so ``structlog.testing.capture_logs()``
   in a later test captures nothing.
2. ``root_logger.handlers.clear()`` removes pytest's ``LogCaptureHandler`` and
   replaces it with a stdout handler; ``configure_uvicorn_logging()`` also
   mutates ``uvicorn.*`` loggers (setting ``uvicorn.access.propagate = False``).
3. ``structlog.contextvars`` bindings leak across tests if not cleared.

This plugin tracks every ``BoundLoggerLazyProxy`` that caches itself during a
test and restores structlog configuration, cached proxies, contextvars, the
root logger, and mutated named loggers in teardown.  Loaded via
``pytest_plugins`` in the root ``conftest.py``.
"""

from __future__ import annotations

import logging
import weakref
from collections.abc import Iterator
from dataclasses import dataclass
from typing import Any

import pytest
import structlog
from structlog._config import BoundLoggerLazyProxy

#: Proxies that replaced their own ``bind`` method while caching was enabled.
_cached_proxies: weakref.WeakSet[BoundLoggerLazyProxy] = weakref.WeakSet()

_installed: bool = False


@dataclass(frozen=True)
class _LoggerState:
    level: int
    propagate: bool
    handlers: list[logging.Handler]
    filters: list[logging.Filter | Any]
    disabled: bool


@dataclass(frozen=True)
class _LoggingSnapshot:
    structlog_config: dict[str, Any]
    contextvars: dict[str, Any]
    root: _LoggerState
    named: dict[str, _LoggerState]


def install() -> None:
    """Wrap ``BoundLoggerLazyProxy.bind`` once to track cached proxies.

    Idempotent: safe to call from both ``pytest_configure`` and fixtures.
    """
    global _installed
    if _installed:
        return

    original_bind = BoundLoggerLazyProxy.bind

    def tracking_bind(self: BoundLoggerLazyProxy, **new_values: Any) -> Any:
        result = original_bind(self, **new_values)
        if "bind" in self.__dict__:
            _cached_proxies.add(self)
        return result

    setattr(BoundLoggerLazyProxy, "bind", tracking_bind)  # noqa: B010 - patching the class
    _installed = True


def clear_cached_loggers() -> int:
    """Reset every tracked ``BoundLoggerLazyProxy`` back to its lazy state.

    Returns:
        Number of proxies whose cached ``bind`` closure was cleared.
    """
    cleared = 0
    for proxy in list(_cached_proxies):
        if proxy.__dict__.pop("bind", None) is not None:
            cleared += 1
    _cached_proxies.clear()
    return cleared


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


def _snapshot_logging() -> _LoggingSnapshot:
    cfg = structlog.get_config()
    cfg["processors"] = list(cfg["processors"])
    root = logging.getLogger()
    named: dict[str, _LoggerState] = {}
    for name, obj in list(logging.Logger.manager.loggerDict.items()):
        if isinstance(obj, logging.Logger):
            named[name] = _capture_logger(obj)
    return _LoggingSnapshot(
        structlog_config=cfg,
        contextvars=dict(structlog.contextvars.get_contextvars()),
        root=_capture_logger(root),
        named=named,
    )


def _restore_logging(snapshot: _LoggingSnapshot) -> None:
    structlog.configure(**snapshot.structlog_config)
    clear_cached_loggers()

    structlog.contextvars.clear_contextvars()
    if snapshot.contextvars:
        structlog.contextvars.bind_contextvars(**snapshot.contextvars)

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
    """Install the proxy-caching tracker before any test module runs."""
    del config
    install()


@pytest.fixture(autouse=True)
def _isolate_logging() -> Iterator[None]:
    """Snapshot structlog and stdlib logging before each test and restore after."""
    install()
    snapshot = _snapshot_logging()
    try:
        yield
    finally:
        _restore_logging(snapshot)
