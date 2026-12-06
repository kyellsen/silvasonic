"""Unit tests: the aiosqlite leak guard fails the test that leaks, and names it.

The inner runs are real pytest runs (``pytester``) with the guard loaded, as
the root ``conftest.py`` loads it.
"""

import pytest
from silvasonic.test_utils import connection_leaks

pytest_plugins = ["pytester"]

_CONFTEST = """
pytest_plugins = ["silvasonic.test_utils.connection_leaks"]

def pytest_configure(config):
    config.addinivalue_line("markers", "integration: guarded")
    config.addinivalue_line("markers", "unit: not guarded")
"""

_TESTS = """
import asyncio

import aiosqlite
import pytest


async def _open_and_drop():
    return await aiosqlite.connect(":memory:")


async def _open_and_close():
    async with aiosqlite.connect(":memory:"):
        pass


@pytest.mark.integration
def test_closes_what_it_opens():
    asyncio.run(_open_and_close())


@pytest.mark.integration
def test_leaks_a_connection():
    asyncio.run(_open_and_drop())


@pytest.mark.integration
def test_after_the_leak():
    asyncio.run(_open_and_close())
"""


@pytest.mark.unit
class TestTheGuardOnARealRun:
    """An intentional leak, in a pytest run of its own."""

    def test_fails_the_leaking_test_with_its_file_and_line(self, pytester: pytest.Pytester) -> None:
        """Its teardown errors; the tests around it stay green."""
        pytester.makeconftest(_CONFTEST)
        pytester.makepyfile(test_leaky=_TESTS)

        result = pytester.runpytest_subprocess("-p", "no:cacheprovider")

        result.assert_outcomes(passed=3, errors=1)
        result.stdout.fnmatch_lines(
            [
                "*ERROR at teardown of test_leaks_a_connection*",
                "*1 aiosqlite connection(s) were left open*",
                # The test's line is its first decorator's; the second is the open call.
                "*created in test_leaky.py:21 (test_leaky.py::test_leaks_a_connection)"
                ", opened at */test_leaky.py:8",
                "*aiosqlite leak guard: 3 checks*",
            ]
        )

    def test_leaves_tests_without_the_integration_marker_alone(
        self, pytester: pytest.Pytester
    ) -> None:
        """Only the integration stage pays for the checks."""
        pytester.makeconftest(_CONFTEST)
        pytester.makepyfile(test_leaky=_TESTS.replace("integration", "unit"))

        result = pytester.runpytest_subprocess("-p", "no:cacheprovider")

        result.assert_outcomes(passed=3)
        assert "aiosqlite leak guard" not in result.stdout.str()


@pytest.mark.unit
class TestLeakMessage:
    """What the failing teardown says."""

    def test_names_every_origin_and_the_fix(self) -> None:
        """One line per connection, and the call that closes it."""
        message = connection_leaks.leak_message(["a.py:3 (a.py::t)", "b.py:9 (b.py::u)"])

        assert "2 aiosqlite connection(s)" in message
        assert "  - created in a.py:3 (a.py::t)" in message
        assert "  - created in b.py:9 (b.py::u)" in message
        assert "await engine.dispose()" in message
