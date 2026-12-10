"""Integration tests for RcloneClient against a real SFTP server (ADR-0040 §2.7).

The stations upload to the house NAS over SFTP.  The test server, like a NAS
user, has no shell: it serves ``internal-sftp`` in a chroot, so rclone must
not try to run ``md5sum`` (``shell_type = none``, as the Cloud-Sync seeder
writes it).
"""

from __future__ import annotations

import socket
import time
from collections.abc import Generator
from pathlib import Path

import pytest
from silvasonic.core.crypto import encrypt_value, generate_key
from silvasonic.core.schemas.settings import SyncSettings
from silvasonic.processor.modules.rclone_client import RcloneClient
from testcontainers.core.container import DockerContainer

#: atmoz/sftp: OpenSSH with ``ForceCommand internal-sftp`` and a chroot per
#: user. Pinned by digest (alpine tag, built 2026-11-06), so a moved tag
#: cannot change a test run.
SFTP_IMAGE = (
    "docker.io/atmoz/sftp@sha256:c5fb9e4beb8b7054a4c0b65c5e11df47cc20da95ad6002e88aecff62bab06372"
)
USER = "station"
PASSWORD = "nas-password-for-tests"

# Seconds the server may take from container start to its SSH banner; it
# makes its host keys first. Unthrottled that took under 1 s, held to 3 % of
# one CPU core 6 to 20 s (2026-12-06); the budget is three times the slowest
# starved start.
SFTP_STARTUP_BUDGET_S = 60

# Seconds for the test itself: the default per test in pyproject.toml.
TEST_BODY_BUDGET_S = 30

# Whichever test asks for `sftp_server` first pays for its start, so every
# test of this module gets the start budget on top of its own. Without it the
# wait and the test shared the 30 s default, and a slow start ended as a bare
# pytest timeout instead of the message below.
pytestmark = pytest.mark.timeout(SFTP_STARTUP_BUDGET_S + TEST_BODY_BUDGET_S)


def _wait_for_ssh(host: str, port: int, timeout_s: float = SFTP_STARTUP_BUDGET_S) -> None:
    """Wait until the server sends its SSH banner."""
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        try:
            with socket.create_connection((host, port), timeout=2) as conn:
                if conn.recv(4).startswith(b"SSH-"):
                    return
        except OSError:
            pass
        time.sleep(0.3)
    msg = f"no SSH banner on {host}:{port} within {timeout_s:g} s"
    raise TimeoutError(msg)


@pytest.fixture(scope="module")
def sftp_server() -> Generator[DockerContainer]:
    """An SFTP server with one user whose writable folder is ``silvasonic``."""
    container = (
        DockerContainer(SFTP_IMAGE)
        .with_command(f"{USER}:{PASSWORD}:1001::silvasonic")
        .with_exposed_ports(22)
    )
    with container:
        _wait_for_ssh(container.get_container_host_ip(), int(container.get_exposed_port(22)))
        yield container


def _settings(server: DockerContainer, key: bytes, password: str = PASSWORD) -> SyncSettings:
    """The ``sync`` section as the seeder writes it for ``sftp://host:port``."""
    return SyncSettings(
        remote_type="sftp",
        remote_config={
            "host": server.get_container_host_ip(),
            "port": str(server.get_exposed_port(22)),
            "user": encrypt_value(USER, key),
            "pass": encrypt_value(password, key),
            "shell_type": "none",
        },
    )


@pytest.mark.integration
async def test_uploads_into_the_share(sftp_server: DockerContainer, tmp_path: Path) -> None:
    """A FLAC file lands below the share, in the folders of its remote path."""
    content = b"fake-flac-audio-content-sftp"
    local = tmp_path / "a.flac"
    local.write_bytes(content)
    key = generate_key().encode()
    remote_path = "silvasonic/station-alpha/rode_nt_usb-mic_1/raw/2027-01-01/a.flac"

    result = await RcloneClient(_settings(sftp_server, key), key).upload_file(local, remote_path)

    assert result.success is True, result.error_message
    assert result.bytes_transferred == len(content)
    code, output = sftp_server.exec(["cat", f"/home/{USER}/{remote_path}"])
    assert code == 0
    assert output == content


@pytest.mark.integration
async def test_wrong_password_is_a_failure_at_the_target(
    sftp_server: DockerContainer, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A refused login reached the remote: it counts against the recording, never quoting it."""
    # Avoid rclone's default 3x10 auth-retry loop against OpenSSH in this test.
    monkeypatch.setenv("RCLONE_RETRIES", "1")
    monkeypatch.setenv("RCLONE_LOW_LEVEL_RETRIES", "1")
    monkeypatch.setenv("RCLONE_RETRIES_SLEEP", "0s")
    local = tmp_path / "b.flac"
    local.write_bytes(b"x")
    key = generate_key().encode()

    client = RcloneClient(_settings(sftp_server, key, password="wrong-password"), key)
    result = await client.upload_file(local, "silvasonic/b.flac")

    assert result.success is False
    assert result.is_connection_error is False
    assert "wrong-password" not in (result.error_message or "")
