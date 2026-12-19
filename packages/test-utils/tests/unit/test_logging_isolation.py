"""Unit tests: logging isolation restores structlog, cached proxies, and stdlib loggers.

The inner runs are real pytest subprocesses (``pytester``) so the failure
without the plugin and the pass with the plugin are both exercised end-to-end.
"""

from __future__ import annotations

import pytest

pytest_plugins = ["pytester"]

_CONFTEST_WITH_PLUGIN = """
pytest_plugins = ["silvasonic.test_utils.logging_isolation"]
"""

_TESTS_CACHED_PROXY = """
import logging

import structlog
import structlog.testing
from silvasonic.core.logging import configure_logging

MODULE_LOGGER = structlog.get_logger("test.module")


def test_first_configures_and_caches_module_logger():
    configure_logging("api")
    MODULE_LOGGER.info("first.event")


def test_second_reconfigures_logging():
    configure_logging("network-helper")


def test_third_captures_module_logger_events():
    with structlog.testing.capture_logs() as captured:
        MODULE_LOGGER.warning("third.event", reason="missing")
    assert any(
        entry.get("event") == "third.event" and entry.get("reason") == "missing"
        for entry in captured
    )
"""

_TESTS_STDLIB_AND_CONTEXTVARS = """
import logging

import structlog
from silvasonic.core.logging import configure_logging


def test_mutates_root_named_logger_and_contextvars():
    configure_logging("api")
    named = logging.getLogger("uvicorn.access")
    named.propagate = False
    structlog.contextvars.bind_contextvars(leaked_key="leaked_value")


def test_sees_clean_logging_and_caplog_works(caplog):
    assert structlog.contextvars.get_contextvars() == {}
    assert logging.getLogger("uvicorn.access").propagate is True
    with caplog.at_level(logging.INFO):
        logging.getLogger("silvasonic.test.caplog").info("visible_after_configure")
    assert "visible_after_configure" in caplog.text
"""

_TESTS_OUTSIDE_FUNCTION_SCOPE = """
import pytest
import structlog
import structlog.testing
from silvasonic.core.logging import configure_logging

CONTROLLER_LOGGER = structlog.get_logger("silvasonic.controller.native_reconciler")


@pytest.fixture(scope="module", autouse=True)
def _dirty_module_setup():
    configure_logging("api")
    CONTROLLER_LOGGER.info("module_setup.event")


def test_capture_logs_sees_events_despite_module_scoped_configure():
    assert not structlog.is_configured()
    with structlog.testing.capture_logs() as captured:
        CONTROLLER_LOGGER.warning("worker_markers.module_row_missing", worker="birdnet")
    assert any(
        entry.get("event") == "worker_markers.module_row_missing"
        and entry.get("worker") == "birdnet"
        for entry in captured
    )
"""


_TESTS_FORCE_NO_CACHE = """
import structlog
from silvasonic.core.logging import configure_logging


def test_configure_logging_forces_cache_false_and_keeps_other_args():
    configure_logging("api")
    cfg = structlog.get_config()
    assert cfg["cache_logger_on_first_use"] is False
    assert isinstance(cfg["logger_factory"], structlog.stdlib.LoggerFactory)
    assert cfg["wrapper_class"] is structlog.stdlib.BoundLogger
"""

_CONFTEST_EARLY_IMPORT = """
from structlog import configure as EARLY_CONFIGURE

pytest_plugins = ["silvasonic.test_utils.logging_isolation"]
"""

_TESTS_EARLY_CONFIGURE_IMPORT = """
import structlog
import structlog.testing
from conftest import EARLY_CONFIGURE
from silvasonic.core.logging import configure_logging

STATION_LOGGER = structlog.get_logger("silvasonic.api.station_settings")


def test_early_imported_configure_cannot_enable_caching():
    EARLY_CONFIGURE(
        processors=[structlog.dev.ConsoleRenderer()],
        cache_logger_on_first_use=True,
    )
    assert structlog.get_config()["cache_logger_on_first_use"] is False
    STATION_LOGGER.warning("api.station_settings_invalid", fields=["latitude"])


def test_second_service_configures_logging():
    configure_logging("pubsub-lifecycle")


def test_capture_logs_still_sees_station_logger_after_early_configure():
    with structlog.testing.capture_logs() as logs:
        STATION_LOGGER.warning("api.station_settings_invalid", fields=["latitude"])
    assert any(entry.get("event") == "api.station_settings_invalid" for entry in logs)
"""

_TESTS_BACKGROUND_THREAD_TRIPWIRE = """
import threading

from silvasonic.core.logging import configure_logging


def test_background_thread_calling_configure_logging_trips_guard():
    done = threading.Event()

    def _worker():
        configure_logging("leaked-thread-svc")
        done.set()

    t = threading.Thread(target=_worker, name="leaky-bg-thread")
    t.start()
    assert done.wait(timeout=5.0)
    t.join(timeout=5.0)
"""


def _run_inner_pytest(
    pytester: pytest.Pytester,
    test_source: str,
    *,
    conftest_source: str | None,
) -> pytest.RunResult:
    """Write isolated test files at pytester's root and run pytest in a subprocess."""
    files: dict[str, str] = {"test_isolation": test_source}
    if conftest_source is not None:
        files["conftest"] = conftest_source
    pytester.makepyfile(**files)
    ini = pytester.makefile(".ini", pytest="[pytest]\n")
    return pytester.runpytest_subprocess(
        "-p",
        "no:cacheprovider",
        "-c",
        str(ini),
        f"--rootdir={pytester.path}",
    )


@pytest.mark.unit
class TestLoggingIsolationPlugin:
    """Regression tests for structlog cached-proxy and stdlib logging isolation."""

    def test_cached_proxy_breaks_capture_logs_without_plugin(
        self, pytester: pytest.Pytester
    ) -> None:
        """Without the plugin, a cached module logger bypasses capture_logs()."""
        result = _run_inner_pytest(
            pytester,
            _TESTS_CACHED_PROXY,
            conftest_source=None,
        )
        result.assert_outcomes(passed=2, failed=1)

    def test_cached_proxy_is_isolated_with_plugin(self, pytester: pytest.Pytester) -> None:
        """With the plugin, capture_logs() receives events after configure_logging()."""
        result = _run_inner_pytest(
            pytester,
            _TESTS_CACHED_PROXY,
            conftest_source=_CONFTEST_WITH_PLUGIN,
        )
        result.assert_outcomes(passed=3)

    def test_restores_root_handlers_named_propagate_and_contextvars(
        self, pytester: pytest.Pytester
    ) -> None:
        """Root handlers (caplog), named logger propagate, and contextvars are restored."""
        result = _run_inner_pytest(
            pytester,
            _TESTS_STDLIB_AND_CONTEXTVARS,
            conftest_source=_CONFTEST_WITH_PLUGIN,
        )
        result.assert_outcomes(passed=2)

    def test_resets_structlog_dirtied_by_module_scoped_fixture(
        self, pytester: pytest.Pytester
    ) -> None:
        """A module-scoped fixture calling configure_logging() does not poison tests."""
        result = _run_inner_pytest(
            pytester,
            _TESTS_OUTSIDE_FUNCTION_SCOPE,
            conftest_source=_CONFTEST_WITH_PLUGIN,
        )
        result.assert_outcomes(passed=1)

    def test_configure_logging_forces_cache_false_and_preserves_other_args(
        self, pytester: pytest.Pytester
    ) -> None:
        """structlog.configure wrapper forces cache_logger_on_first_use=False only."""
        result = _run_inner_pytest(
            pytester,
            _TESTS_FORCE_NO_CACHE,
            conftest_source=_CONFTEST_WITH_PLUGIN,
        )
        result.assert_outcomes(passed=1)

    def test_early_from_structlog_import_configure_cannot_enable_caching(
        self, pytester: pytest.Pytester
    ) -> None:
        """A `from structlog import configure` bound before install() still cannot cache."""
        result = _run_inner_pytest(
            pytester,
            _TESTS_EARLY_CONFIGURE_IMPORT,
            conftest_source=_CONFTEST_EARLY_IMPORT,
        )
        result.assert_outcomes(passed=3)

    def test_tripwire_fails_when_background_thread_reconfigures_logging(
        self, pytester: pytest.Pytester
    ) -> None:
        """A background thread calling configure_logging() fails teardown naming thread & test."""
        result = _run_inner_pytest(
            pytester,
            _TESTS_BACKGROUND_THREAD_TRIPWIRE,
            conftest_source=_CONFTEST_WITH_PLUGIN,
        )
        result.assert_outcomes(passed=1, errors=1)
        out = result.stdout.str()
        assert "Logging isolation tripwire fired" in out
        assert "leaky-bg-thread" in out
        assert "test_background_thread_calling_configure_logging_trips_guard" in out
