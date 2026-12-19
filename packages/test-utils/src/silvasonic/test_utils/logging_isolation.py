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
4. As a defensive guard, any ``structlog.configure`` call originating from a
   non-main thread or outside any test is caught and failed loudly at teardown.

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
import os
import random
import sys
import threading
import traceback
from collections.abc import Generator, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import pytest
import structlog
import structlog._config
import structlog.testing

_installed: bool = False
_main_thread_id: int = threading.get_ident()
_current_test: str | None = None
_configured_during_current_test: bool = False
_in_isolation_reset: bool = False
_in_capture_logs_internal: int = 0
_capture_frames: list[tuple[Any, list[str]]] = []
_violations: list[str] = []
_record_order: bool = False
_order_log_path: Path | None = None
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


def _check_configure_tripwire(processors: Any = None) -> None:
    """Record a violation on off-thread, out-of-test, or mid-capture_logs configure calls."""
    global _configured_during_current_test
    if _in_isolation_reset or _in_capture_logs_internal > 0:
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
    else:
        _configured_during_current_test = True
    if _capture_frames and processors is not None:
        expected_procs, frame_violations = _capture_frames[-1]
        if processors is not expected_procs:
            frame_violations.append(
                f"structlog.configure() replaced processors during capture_logs() "
                f"on thread {thread.name!r} in {_current_test or 'no test'}: "
                f"{_short_stack()}"
            )


def install() -> None:
    """Wrap ``structlog.configure``, ``capture_logs``, and ``threading.Thread.__init__`` once.

    Idempotent: safe to call from both ``pytest_configure`` and fixtures.
    """
    global _installed, _main_thread_id
    if _installed:
        return

    _main_thread_id = threading.get_ident()
    original_configure = structlog.configure
    original_capture_logs = structlog.testing.capture_logs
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
        _check_configure_tripwire(processors=processors)
        original_configure(
            processors=processors,
            wrapper_class=wrapper_class,
            context_class=context_class,
            logger_factory=logger_factory,
            cache_logger_on_first_use=False,
        )

    @contextmanager
    def _guarded_capture_logs(processors: Any = ()) -> Generator[list[Any]]:
        global _in_capture_logs_internal
        _in_capture_logs_internal += 1
        cm = original_capture_logs(processors=processors)
        try:
            entries = cm.__enter__()
        finally:
            _in_capture_logs_internal -= 1
        expected_procs = structlog.get_config()["processors"]
        frame_violations: list[str] = []
        _capture_frames.append((expected_procs, frame_violations))
        exc_info: tuple[Any, Any, Any] = (None, None, None)
        try:
            yield entries
        except BaseException:
            exc_info = sys.exc_info()
            raise
        finally:
            _capture_frames.pop()
            current_procs = structlog.get_config()["processors"]
            if current_procs is not expected_procs and not frame_violations:
                frame_violations.append(
                    f"structlog processors replaced during capture_logs() in "
                    f"{_current_test or 'no test'} (origin unknown)"
                )
            _in_capture_logs_internal += 1
            try:
                cm.__exit__(*exc_info)
            finally:
                _in_capture_logs_internal -= 1
            if frame_violations:
                if exc_info[0] is None:
                    details = "\n  - ".join(frame_violations)
                    pytest.fail(
                        f"Logging isolation tripwire fired during capture_logs() "
                        f"({len(frame_violations)} violation(s)):\n  - {details}",
                        pytrace=False,
                    )
                _violations.extend(frame_violations)

    setattr(threading.Thread, "__init__", _tracking_thread_init)  # noqa: B010 - patching class
    setattr(structlog, "configure", _no_cache_configure)  # noqa: B010 - patching module
    setattr(structlog._config, "configure", _no_cache_configure)  # noqa: B010 - patching module
    setattr(structlog.testing, "configure", _no_cache_configure)  # noqa: B010 - patching module
    setattr(structlog.testing, "capture_logs", _guarded_capture_logs)  # noqa: B010 - patching module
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


def pytest_addoption(parser: pytest.Parser) -> None:
    """Register ``--record-worker-order`` and ``--shuffle-seed`` for order testing/replay."""
    parser.addoption(
        "--record-worker-order",
        action="store_true",
        default=False,
        help=(
            "Write each worker's executed nodeids in order to <basetemp>/worker_order_<worker>.txt."
        ),
    )
    parser.addoption(
        "--shuffle-seed",
        action="store",
        type=int,
        default=None,
        help="Deterministically shuffle collected tests with random.Random(seed).",
    )


def pytest_collection_modifyitems(config: pytest.Config, items: list[pytest.Item]) -> None:
    """Deterministically shuffle collected test items when ``--shuffle-seed`` is passed."""
    seed = config.getoption("--shuffle-seed", default=None)
    if seed is not None:
        random.Random(seed).shuffle(items)


def pytest_configure(config: pytest.Config) -> None:
    """Disable logger caching and install the tripwire before any service module is imported."""
    global _record_order, _order_log_path
    _record_order = bool(
        config.getoption("--record-worker-order", default=False)
    ) or os.environ.get("SILVASONIC_RECORD_WORKER_ORDER", "").lower() in ("1", "true", "yes")
    _order_log_path = None
    install()
    reset_structlog()


def _append_worker_order(item: pytest.Item) -> None:
    """Append ``item.nodeid`` to this worker's order log under basetemp."""
    global _order_log_path
    if not _record_order:
        return
    if _order_log_path is None:
        factory = getattr(item.config, "_tmp_path_factory", None)
        if factory is None:
            return
        basetemp: Path = factory.getbasetemp()
        target_dir = basetemp.parent if basetemp.name.startswith("popen-") else basetemp
        worker_id = os.environ.get("PYTEST_XDIST_WORKER", "main")
        _order_log_path = target_dir / f"worker_order_{worker_id}.txt"
    with _order_log_path.open("a", encoding="utf-8") as handle:
        handle.write(f"{item.nodeid}\n")


@pytest.hookimpl(wrapper=True)
def pytest_runtest_protocol(item: pytest.Item, nextitem: pytest.Item | None) -> Generator[None]:
    """Track the currently running test nodeid for the configure tripwire."""
    global _current_test, _configured_during_current_test
    del nextitem
    _current_test = item.nodeid
    _configured_during_current_test = False
    _append_worker_order(item)
    try:
        return (yield)
    finally:
        _current_test = None
        _configured_during_current_test = False


@pytest.hookimpl(wrapper=True)
def pytest_runtest_call(item: pytest.Item) -> Generator[None]:
    """Fail at call entry if logging state is dirty without this test configuring it."""
    if not _configured_during_current_test:
        root = logging.getLogger()
        leaked = [
            handler
            for handler in root.handlers
            if isinstance(handler.formatter, structlog.stdlib.ProcessorFormatter)
        ]
        if leaked or structlog.is_configured():
            pytest.fail(
                f"Logging isolation violation at call start of {item.nodeid}: "
                f"structlog.is_configured()={structlog.is_configured()}, "
                f"leaked ProcessorFormatter handlers={leaked!r}, "
                f"structlog_config={structlog.get_config()!r}",
                pytrace=False,
            )
    return (yield)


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
