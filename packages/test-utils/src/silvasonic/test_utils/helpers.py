"""Shared helper utilities for Silvasonic integration and smoke tests.

These are plain functions (not fixtures) that support test setup and
teardown. They are intentionally kept simple and side-effect free.
"""

import asyncio
import sqlite3
import time
from pathlib import Path

import httpx
from testcontainers.community.redis import RedisContainer
from testcontainers.core.container import DockerContainer


def build_redis_url(container: RedisContainer, db: int = 0) -> str:
    """Build a Redis connection URL from a running RedisContainer.

    Args:
        container: A running ``RedisContainer`` instance.
        db: The Redis database number. Defaults to ``0``.

    Returns:
        A connection URL string suitable for ``redis.asyncio.Redis.from_url()``.

    Example::

        url = build_redis_url(redis_container)
        redis = Redis.from_url(url)
    """
    host = container.get_container_host_ip()
    port = container.get_exposed_port(6379)
    return f"redis://{host}:{port}/{db}"


def wait_for_http(
    host: str,
    port: int,
    path: str = "/healthy",
    timeout: float = 60.0,
    poll_interval: float = 0.25,
) -> None:
    """Poll an HTTP endpoint until it returns 200 or the timeout expires.

    Used to wait for a containerised or native HTTP service to become ready
    before running tests against it.

    Args:
        host: Hostname or IP of the service.
        port: Port number.
        path: URL path to poll. Defaults to ``/healthy``.
        timeout: Maximum seconds to wait. Defaults to 60.
        poll_interval: Seconds between polls. Defaults to 0.25.

    Raises:
        TimeoutError: If the service does not respond within ``timeout`` seconds.
    """
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        try:
            resp = httpx.get(f"http://{host}:{port}{path}", timeout=3.0, trust_env=False)
            if resp.status_code == 200:
                return
        except httpx.HTTPError:
            pass
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            break
        time.sleep(min(poll_interval, remaining))
    msg = f"Service on {host}:{port}{path} did not become healthy within {timeout}s"
    raise TimeoutError(msg)


def wait_for_log(
    container: DockerContainer,
    message: str,
    timeout: float = 60.0,
    poll_interval: float = 0.5,
) -> None:
    """Wait for a specific log message to appear in container stdout/stderr.

    Useful for waiting on containers that do not expose an HTTP health endpoint
    (e.g. databases printing "ready to accept connections").

    Args:
        container: A ``testcontainers`` ``DockerContainer`` instance.
        message: The substring to wait for in combined stdout + stderr.
        timeout: Maximum seconds to wait. Defaults to 60.
        poll_interval: Seconds between log polls. Defaults to 0.5.

    Raises:
        TimeoutError: If the message does not appear within ``timeout`` seconds.
    """
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        stdout, stderr = container.get_logs()
        logs = (stdout or b"").decode(errors="replace") + (stderr or b"").decode(errors="replace")
        if message in logs:
            return
        time.sleep(poll_interval)
    msg = f"Log message '{message}' not found within {timeout}s"
    raise TimeoutError(msg)


async def clean_database(path: Path) -> None:
    """Delete every row of every table in the station database at ``path``.

    Tests on one xdist worker share one database file; this resets it
    between tests without hardcoding table names.  Foreign keys are off for
    the connection, so the order of tables does not matter.

    Args:
        path: The database file (see the ``station_db`` fixture).
    """
    if not path.exists():
        return

    def _clean() -> None:
        con = sqlite3.connect(path, timeout=5)
        try:
            con.execute("PRAGMA foreign_keys = OFF")
            tables = [
                row[0]
                for row in con.execute(
                    "SELECT name FROM sqlite_master "
                    "WHERE type = 'table' AND name NOT LIKE 'sqlite_%'"
                )
            ]
            # A table that only grows (switches) refuses DELETE by trigger:
            # the triggers are dropped and created again in the same transaction.
            triggers = con.execute(
                "SELECT name, sql FROM sqlite_master WHERE type = 'trigger'"
            ).fetchall()
            con.isolation_level = None  # explicit BEGIN: the DDL is part of it too
            con.execute("BEGIN IMMEDIATE")
            try:
                for name, _ in triggers:
                    con.execute(f'DROP TRIGGER "{name}"')
                for table in tables:
                    con.execute(f'DELETE FROM "{table}"')
                for _, sql in triggers:
                    con.execute(sql)
                con.execute("COMMIT")
            except BaseException:
                con.execute("ROLLBACK")
                raise
        finally:
            con.close()

    await asyncio.to_thread(_clean)
