"""Keep one session-wide structlog processors list and isolate logging per test.

Production entry points (``configure_logging()``, ``configure_uvicorn_logging()``,
``ServiceContext``) mutate process-global logging state:

1. ``configure_logging()`` calls ``structlog.configure(..., cache_logger_on_first_use=True)``.
   Once any module-level ``BoundLoggerLazyProxy`` logs while caching is enabled,
   it pins its ``bind`` closure to that processors list and bypasses later
   ``structlog.testing.capture_logs()`` calls on the same xdist worker.
2. Long-lived bound loggers (e.g. ``get_logger().bind(...)`` held by a cached
   singleton or app state) keep a direct reference to the processors list that
   was active when they were bound.  Because ``structlog.testing.capture_logs()``
   mutates the *current* processors list in place, replacing that list object
   on ``configure()`` or ``reset_defaults()`` detaches earlier bound loggers
   from later captures.
3. ``root_logger.handlers.clear()`` removes pytest's ``LogCaptureHandler`` and
   replaces it with a stdout handler; ``configure_uvicorn_logging()`` also
   mutates ``uvicorn.*`` loggers (setting ``uvicorn.access.propagate = False``).
4. ``structlog.contextvars`` bindings leak across tests if not cleared.

At ``pytest_configure`` (before any service module is imported), this plugin:
- installs one session-wide processors list object and mutates it in place on
  every ``structlog.configure()`` and ``structlog.reset_defaults()`` call so
  every logger bound anywhere in the session sees ``capture_logs()``;
- forces ``cache_logger_on_first_use=False`` via the ``configure()`` wrapper
  and pins ``structlog._config._Configuration.cache_logger_on_first_use`` to
  ``False``;
- guards ``structlog.testing.capture_logs()`` against any reconfiguration
  replacing or overwriting processors while a capture block is active, and
  checks clean logging state at ``pytest_runtest_call`` entry;
- provides ``--record-worker-order`` / ``SILVASONIC_RECORD_WORKER_ORDER=1``
  and ``--shuffle-seed`` for deterministic order testing and replay.

An autouse fixture resets ``structlog`` config (in place), ``contextvars``, and
stdlib root/named loggers around every test.  Loaded via ``pytest_plugins`` in
the root ``conftest.py``.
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
_current_test: str | None = None
_configured_during_current_test: bool = False
_in_isolation_reset: bool = False
_in_capture_logs_internal: int = 0
_baseline_processors: tuple[Any, ...] = tuple(structlog._config._BUILTIN_DEFAULT_PROCESSORS)
_session_processors: list[Any] = list(_baseline_processors)
_capture_frames: list[tuple[list[Any], Any, list[str]]] = []
_violations: list[str] = []
_record_order: bool = False
_order_log_path: Path | None = None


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
    """Record a violation if structlog.configure runs mid-capture_logs()."""
    global _configured_during_current_test
    if _in_isolation_reset or _in_capture_logs_internal > 0:
        return
    if _current_test is not None:
        _configured_during_current_test = True
    if _capture_frames and processors is not None:
        _expected_procs, _expected_cap, frame_violations = _capture_frames[-1]
        thread = threading.current_thread()
        frame_violations.append(
            f"structlog.configure() replaced processors during capture_logs() "
            f"on thread {thread.name!r} in {_current_test or 'no test'}: "
            f"{_short_stack()}"
        )


def _reset_config_in_place() -> None:
    """Restore structlog global defaults while keeping ``_session_processors`` identity."""
    _session_processors[:] = list(_baseline_processors)
    cfg = structlog._config._CONFIG
    cfg.is_configured = False
    cfg.default_processors = _session_processors
    cfg.default_context_class = structlog._config._BUILTIN_DEFAULT_CONTEXT_CLASS
    cfg.default_wrapper_class = structlog._config._BUILTIN_DEFAULT_WRAPPER_CLASS
    cfg.logger_factory = structlog._config._BUILTIN_DEFAULT_LOGGER_FACTORY


def install() -> None:
    """Wrap ``structlog.configure``, ``reset_defaults``, and ``capture_logs`` once.

    Idempotent: safe to call from both ``pytest_configure`` and fixtures.
    """
    global _installed
    if _installed:
        return

    original_configure = structlog.configure
    original_capture_logs = structlog.testing.capture_logs

    def _no_cache_configure(
        processors: Any = None,
        wrapper_class: Any = None,
        context_class: Any = None,
        logger_factory: Any = None,
        cache_logger_on_first_use: bool | None = None,
    ) -> None:
        del cache_logger_on_first_use
        _check_configure_tripwire(processors=processors)
        effective_processors: Any = None
        if processors is not None:
            if processors is not _session_processors:
                _session_processors[:] = list(processors)
            effective_processors = _session_processors
        original_configure(
            processors=effective_processors,
            wrapper_class=wrapper_class,
            context_class=context_class,
            logger_factory=logger_factory,
            cache_logger_on_first_use=False,
        )

    def _in_place_reset_defaults() -> None:
        _reset_config_in_place()

    @contextmanager
    def _guarded_capture_logs(processors: Any = ()) -> Generator[list[Any]]:
        global _in_capture_logs_internal
        # Ensure capture_logs() mutates the shared session processors list.
        if structlog._config._CONFIG.default_processors is not _session_processors:
            _session_processors[:] = list(structlog._config._CONFIG.default_processors)
            structlog._config._CONFIG.default_processors = _session_processors
        _in_capture_logs_internal += 1
        cm = original_capture_logs(processors=processors)
        try:
            entries = cm.__enter__()
        finally:
            _in_capture_logs_internal -= 1
        expected_procs = _session_processors
        expected_cap = expected_procs[-1] if expected_procs else None
        frame_violations: list[str] = []
        _capture_frames.append((expected_procs, expected_cap, frame_violations))
        exc_info: tuple[Any, Any, Any] = (None, None, None)
        try:
            yield entries
        except BaseException:
            exc_info = sys.exc_info()
            raise
        finally:
            _capture_frames.pop()
            current_procs = structlog.get_config()["processors"]
            if (
                current_procs is not expected_procs
                or (expected_cap is not None and expected_cap not in expected_procs)
            ) and not frame_violations:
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

    setattr(structlog, "configure", _no_cache_configure)  # noqa: B010 - patching module
    setattr(structlog._config, "configure", _no_cache_configure)  # noqa: B010 - patching module
    setattr(structlog.testing, "configure", _no_cache_configure)  # noqa: B010 - patching module
    setattr(structlog, "reset_defaults", _in_place_reset_defaults)  # noqa: B010 - patching module
    setattr(structlog._config, "reset_defaults", _in_place_reset_defaults)  # noqa: B010 - patching module
    setattr(structlog.testing, "capture_logs", _guarded_capture_logs)  # noqa: B010 - patching module
    # Also pin _Configuration.cache_logger_on_first_use to False so even a
    # `from structlog import configure` bound before install() cannot enable caching.
    structlog._config._CONFIG.__dict__.pop("cache_logger_on_first_use", None)
    setattr(  # noqa: B010 - patching class descriptor
        structlog._config._Configuration,
        "cache_logger_on_first_use",
        property(lambda _self: False, lambda _self, _value: None),
    )
    _reset_config_in_place()
    _installed = True


def reset_structlog() -> None:
    """Reset structlog global config in place and clear contextvars."""
    global _in_isolation_reset
    _in_isolation_reset = True
    try:
        _reset_config_in_place()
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
            "Write each worker's executed nodeids in order to "
            "<root-basetemp>/worker_order_<worker>.txt."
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
    """Disable logger caching and install the session processors list before imports."""
    global _record_order, _order_log_path
    _record_order = bool(
        config.getoption("--record-worker-order", default=False)
    ) or os.environ.get("SILVASONIC_RECORD_WORKER_ORDER", "").lower() in ("1", "true", "yes")
    _order_log_path = None
    install()
    reset_structlog()


def _append_worker_order(item: pytest.Item) -> None:
    """Append ``item.nodeid`` to this worker's order log under the root basetemp."""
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
    """Track the currently running test nodeid for logging guards and worker order."""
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
    """Clean up logging and surface any deferred capture_logs() tripwire violations."""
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
    """Reset structlog (in place) and stdlib logging before and after each test."""
    install()
    reset_structlog()
    _strip_leaked_structlog_handlers(logging.getLogger())
    stdlib_snapshot = _snapshot_stdlib()
    try:
        yield
    finally:
        reset_structlog()
        _restore_stdlib(stdlib_snapshot)
