"""Unit tests: logging isolation restores structlog, cached proxies, and stdlib loggers.

The inner runs are real pytest subprocesses (``pytester``) so the failure
without the plugin and the pass with the plugin are both exercised end-to-end.
"""

from __future__ import annotations

from pathlib import Path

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

_TESTS_BACKGROUND_THREAD_MID_CAPTURE_TRIPWIRE = """
import threading

import structlog
from silvasonic.core.logging import configure_logging


def test_background_thread_reconfiguring_inside_capture_logs_trips_guard():
    done = threading.Event()

    def _worker():
        configure_logging("leaked-thread-svc")
        done.set()

    with structlog.testing.capture_logs():
        t = threading.Thread(target=_worker, name="leaky-bg-thread")
        t.start()
        assert done.wait(timeout=5.0)
        t.join(timeout=5.0)
"""

_TESTS_OUTER_TEARDOWN_HANDLER_LEAK_MOD1 = """
import logging

import pytest
import structlog


@pytest.fixture(scope="module")
def outer_leaky_fixture():
    yield
    handler = logging.StreamHandler()
    handler.setFormatter(
        structlog.stdlib.ProcessorFormatter(processor=structlog.dev.ConsoleRenderer())
    )
    logging.getLogger().addHandler(handler)


def test_leaks_processor_formatter_in_outer_teardown(outer_leaky_fixture):
    pass
"""

_TESTS_OUTER_TEARDOWN_HANDLER_LEAK_MOD2 = """
import logging

import pytest
import structlog


@pytest.fixture(scope="module")
def assert_root_clean_before_function_fixtures():
    leaked = [
        h
        for h in logging.getLogger().handlers
        if isinstance(h.formatter, structlog.stdlib.ProcessorFormatter)
    ]
    assert leaked == [], f"leaked ProcessorFormatter handler(s) survived teardown: {leaked}"


def test_sees_clean_root_in_module_setup(assert_root_clean_before_function_fixtures):
    pass
"""

_TESTS_WRAPPER_FORCES_FALSE_WITHOUT_PIN = """
import structlog
import structlog._config


def test_wrapper_alone_forces_cache_false():
    # Temporarily restore a plain class attribute so only the configure() wrapper
    # (not the _Configuration property pin) is under test.
    saved = structlog._config._Configuration.cache_logger_on_first_use
    try:
        setattr(structlog._config._Configuration, "cache_logger_on_first_use", False)
        structlog.configure(cache_logger_on_first_use=True)
        assert structlog.get_config()["cache_logger_on_first_use"] is False
    finally:
        setattr(structlog._config._Configuration, "cache_logger_on_first_use", saved)
"""

_TESTS_SAME_THREAD_CAPTURE_LOGS_TRIPWIRE = """
import structlog

from silvasonic.core.logging import configure_logging


def test_same_thread_reconfigure_inside_capture_logs_trips_guard():
    with structlog.testing.capture_logs():
        configure_logging("mid-capture-svc")
"""

_TESTS_WORKER_ORDER_RECORDING = """
def test_first():
    assert True


def test_second():
    assert True
"""

_TESTS_SHUFFLE_ORDER = """
def test_a():
    assert True


def test_b():
    assert True


def test_c():
    assert True


def test_d():
    assert True


def test_e():
    assert True
"""

_TESTS_CALL_PHASE_DIRTY_ROOT = """
import logging

import pytest
import structlog


@pytest.fixture
def dirty_root_without_configure():
    handler = logging.StreamHandler()
    handler.setFormatter(
        structlog.stdlib.ProcessorFormatter(processor=structlog.dev.ConsoleRenderer())
    )
    logging.getLogger().addHandler(handler)


def test_victim_sees_dirty_root_at_call(dirty_root_without_configure):
    assert True
"""

_TESTS_BOUND_SINGLETON_ACROSS_RESET = """
from functools import lru_cache

import structlog
import structlog.testing
from silvasonic.core.logging import configure_logging


@lru_cache(maxsize=1)
def singleton():
    class S:
        log = structlog.get_logger("silvasonic.fleet.x").bind(component="s")

    return S()


def test_a_creates_singleton_under_configured_logging():
    configure_logging("api")
    singleton()


def test_b_victim_capture_logs_sees_singletons_logger():
    with structlog.testing.capture_logs() as logs:
        singleton().log.warning("fleet.alert_dropped")
    assert any(e["event"] == "fleet.alert_dropped" for e in logs)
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

    def test_tripwire_fails_when_background_thread_reconfigures_inside_capture_logs(
        self, pytester: pytest.Pytester
    ) -> None:
        """A background thread calling configure_logging() mid-capture_logs() trips the guard."""
        result = _run_inner_pytest(
            pytester,
            _TESTS_BACKGROUND_THREAD_MID_CAPTURE_TRIPWIRE,
            conftest_source=_CONFTEST_WITH_PLUGIN,
        )
        result.assert_outcomes(failed=1)
        out = result.stdout.str()
        assert "replaced processors during capture_logs()" in out
        assert "leaky-bg-thread" in out
        assert "configure_logging" in out

    def test_teardown_strips_processor_formatter_leaked_by_outer_fixture(
        self, pytester: pytest.Pytester
    ) -> None:
        """Teardown hook strips ProcessorFormatter handlers added after _isolate_logging."""
        pytester.makepyfile(
            conftest=_CONFTEST_WITH_PLUGIN,
            test_a_leak=_TESTS_OUTER_TEARDOWN_HANDLER_LEAK_MOD1,
            test_b_check=_TESTS_OUTER_TEARDOWN_HANDLER_LEAK_MOD2,
        )
        ini = pytester.makefile(".ini", pytest="[pytest]\n")
        result = pytester.runpytest_subprocess(
            "-p",
            "no:cacheprovider",
            "-c",
            str(ini),
            f"--rootdir={pytester.path}",
            "test_a_leak.py",
            "test_b_check.py",
        )
        result.assert_outcomes(passed=2)

    def test_configure_wrapper_forces_false_even_without_class_pin(
        self, pytester: pytest.Pytester
    ) -> None:
        """The configure() wrapper forces cache_logger_on_first_use=False independent of the pin."""
        result = _run_inner_pytest(
            pytester,
            _TESTS_WRAPPER_FORCES_FALSE_WITHOUT_PIN,
            conftest_source=_CONFTEST_WITH_PLUGIN,
        )
        result.assert_outcomes(passed=1)

    def test_tripwire_fails_when_same_thread_reconfigures_inside_capture_logs(
        self, pytester: pytest.Pytester
    ) -> None:
        """Replacing structlog processors inside capture_logs() fails once with replacing stack."""
        result = _run_inner_pytest(
            pytester,
            _TESTS_SAME_THREAD_CAPTURE_LOGS_TRIPWIRE,
            conftest_source=_CONFTEST_WITH_PLUGIN,
        )
        result.assert_outcomes(failed=1)
        out = result.stdout.str()
        assert "replaced processors during capture_logs()" in out
        assert "configure_logging" in out

    def test_record_worker_order_writes_nodeids_under_basetemp(
        self, pytester: pytest.Pytester, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """--record-worker-order writes executed nodeids in order under basetemp."""
        monkeypatch.delenv("PYTEST_XDIST_WORKER", raising=False)
        basetemp = pytester.path / "bt"
        pytester.makepyfile(
            conftest=_CONFTEST_WITH_PLUGIN,
            test_order=_TESTS_WORKER_ORDER_RECORDING,
        )
        ini = pytester.makefile(".ini", pytest="[pytest]\n")
        result = pytester.runpytest_subprocess(
            "-p",
            "no:cacheprovider",
            "-c",
            str(ini),
            f"--rootdir={pytester.path}",
            f"--basetemp={basetemp}",
            "--record-worker-order",
            "test_order.py",
        )
        result.assert_outcomes(passed=2)
        order_file = basetemp / "worker_order_main.txt"
        assert order_file.exists()
        lines = order_file.read_text(encoding="utf-8").splitlines()
        assert lines == [
            "test_order.py::test_first",
            "test_order.py::test_second",
        ]

    def test_shuffle_seed_varies_order_deterministically(
        self, pytester: pytest.Pytester, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """--shuffle-seed deterministically reorders collected tests per seed."""
        monkeypatch.delenv("PYTEST_XDIST_WORKER", raising=False)
        pytester.makepyfile(
            conftest=_CONFTEST_WITH_PLUGIN,
            test_shuf=_TESTS_SHUFFLE_ORDER,
        )
        ini = pytester.makefile(".ini", pytest="[pytest]\n")

        def _run(seed: int, tag: str) -> list[str]:
            basetemp = pytester.path / f"bt_{tag}"
            result = pytester.runpytest_subprocess(
                "-p",
                "no:cacheprovider",
                "-c",
                str(ini),
                f"--rootdir={pytester.path}",
                f"--basetemp={basetemp}",
                "--record-worker-order",
                f"--shuffle-seed={seed}",
                "test_shuf.py",
            )
            result.assert_outcomes(passed=5)
            return (basetemp / "worker_order_main.txt").read_text(encoding="utf-8").splitlines()

        order_seed1_a = _run(1, "1a")
        order_seed1_b = _run(1, "1b")
        order_seed2 = _run(2, "2")
        assert order_seed1_a == order_seed1_b
        assert order_seed1_a != order_seed2
        assert sorted(order_seed1_a) == sorted(order_seed2)

    def test_call_phase_fails_when_root_has_leaked_processor_formatter(
        self, pytester: pytest.Pytester
    ) -> None:
        """pytest_runtest_call fails naming the test if a ProcessorFormatter is on root."""
        result = _run_inner_pytest(
            pytester,
            _TESTS_CALL_PHASE_DIRTY_ROOT,
            conftest_source=_CONFTEST_WITH_PLUGIN,
        )
        result.assert_outcomes(failed=1)
        out = result.stdout.str()
        assert "test_victim_sees_dirty_root_at_call" in out
        assert "ProcessorFormatter" in out

    def test_bound_logger_in_lru_cache_singleton_still_captured_by_capture_logs(
        self, pytester: pytest.Pytester
    ) -> None:
        """A logger bound under an earlier configure_logging() still feeds later capture_logs()."""
        result = _run_inner_pytest(
            pytester,
            _TESTS_BOUND_SINGLETON_ACROSS_RESET,
            conftest_source=_CONFTEST_WITH_PLUGIN,
        )
        result.assert_outcomes(passed=2)

    def test_real_four_test_auth_setup_order_isolated_with_plugin(self, tmp_path: Path) -> None:
        """The real 4-test repo sequence fails without logging_isolation and passes with it."""
        import subprocess
        import sys

        repo_root = Path(__file__).resolve().parents[4]
        four_tests = [
            "packages/core/tests/unit/test_logging.py::TestConfigureLogging::test_dev_mode_no_tty",
            (
                "services/api/tests/integration/test_auth_setup.py::"
                "TestStationClaimAndRace::"
                "test_claim_rechecks_spent_code_under_write_lock_after_hashing"
            ),
            (
                "packages/core/tests/unit/test_logging.py::"
                "TestConfigureLogging::test_service_name_injected"
            ),
            (
                "services/api/tests/integration/test_auth_setup.py::"
                "TestSetupStateAndVerification::"
                "test_setup_status_reports_missing_not_configured_unreadable_and_ready"
            ),
        ]

        def _run_real(extra_args: list[str], tag: str) -> subprocess.CompletedProcess[str]:
            cmd = [
                sys.executable,
                "-m",
                "pytest",
                "-n",
                "0",
                "-p",
                "no:cov",
                "-p",
                "no:cacheprovider",
                f"--basetemp={tmp_path / tag}",
                "--tb=short",
                "-q",
                *extra_args,
                *four_tests,
            ]
            return subprocess.run(
                cmd,
                cwd=repo_root,
                capture_output=True,
                text=True,
                check=False,
            )

        without_plugin = _run_real(["-p", "no:silvasonic.test_utils.logging_isolation"], "without")
        assert without_plugin.returncode == 1, without_plugin.stdout + without_plugin.stderr
        assert "1 failed, 3 passed" in without_plugin.stdout

        with_plugin = _run_real([], "with")
        assert with_plugin.returncode == 0, with_plugin.stdout + with_plugin.stderr
        assert "4 passed" in with_plugin.stdout
