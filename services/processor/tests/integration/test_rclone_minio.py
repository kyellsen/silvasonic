"""Integration tests for RcloneClient against a real MinIO (S3) container.

Tests the full upload pipeline: generating rclone.conf locally, running the
rclone subprocess limit, and actually pushing the file to an S3 bucket.
"""

from __future__ import annotations

from collections.abc import Generator
from pathlib import Path

import pytest
import structlog
from minio import Minio
from silvasonic.core.crypto import encrypt_value, generate_key
from silvasonic.core.schemas.settings import SyncSettings
from silvasonic.processor.modules.rclone_client import RcloneClient
from testcontainers.community.minio import MinioContainer
from testcontainers.core.wait_strategies import HttpWaitStrategy

log = structlog.get_logger()

# Minio bucket name for the test
BUCKET_NAME = "silvasonic-bucket"

# MinIO publishes no server image any more: docker.io/minio/minio is gone and
# quay.io/minio/minio wants a login. Chainguard builds MinIO from its source
# (RELEASE.2026-10-23T20-06-51Z here) with the minio binary as entrypoint, so
# MinioContainer's `server /data` runs unchanged. Its free tier tags only
# `latest`, hence the digest: a moved tag must not change a test run. This
# constant is the single source of truth; `scripts/pull_images.py` reads it
# from here when CI pre-pulls images.
MINIO_IMAGE = (
    "cgr.dev/chainguard/minio"
    "@sha256:053a21cc9dcf3db9f997b5f77f5b5b2973a754631e5369d27aea6341e151d790"
)

# Seconds MinIO may take from container start until it serves buckets. Beside
# a repo-wide integration run it took under 1 s, held to 3 % of one CPU core
# 12.5 s (2026-12-06); the budget is five times that starved start. After it
# the fixture fails with the endpoint and the container's log, instead of a
# bare pytest timeout.
MINIO_STARTUP_BUDGET_S = 60

# Seconds for the test itself: the default per test in pyproject.toml.
TEST_BODY_BUDGET_S = 30

# Whichever test asks for `minio_container` first pays for its start, so every
# test of this module gets the start budget on top of its own.
pytestmark = pytest.mark.timeout(MINIO_STARTUP_BUDGET_S + TEST_BODY_BUDGET_S)


@pytest.fixture(scope="session")
def minio_container() -> Generator[MinioContainer]:
    """Provide a real, ephemeral MinIO S3 bucket for the session.

    MinioContainer waits for ``/minio/health/live``. That endpoint and
    ``/minio/health/ready`` answer 200 while the server still calls itself
    offline; the S3 API then answers 503 with ``Retry-After: 60``, and the
    MinIO client sleeps that minute before it retries. Only
    ``/minio/health/cluster`` answers 503 until buckets are served.
    """
    container = MinioContainer(image=MINIO_IMAGE)
    container.waiting_for(
        HttpWaitStrategy(container.port, "/minio/health/cluster")
        .with_startup_timeout(MINIO_STARTUP_BUDGET_S)
        .with_poll_interval(0.2)
    )
    with container:
        container.get_client().make_bucket(BUCKET_NAME)
        yield container


@pytest.fixture
def run_id(request: pytest.FixtureRequest) -> str:
    """Provide a unique ID per test to avoid path collisions."""
    import uuid

    return f"run_{uuid.uuid4().hex[:8]}"


@pytest.mark.integration
@pytest.mark.asyncio
async def test_rclone_client_uploads_to_minio(
    minio_container: MinioContainer,
    tmp_path: Path,
    run_id: str,
) -> None:
    """Verify that RcloneClient successfully uploads a file to S3 via rclone.

    1. Creates a synthetic FLAC file.
    2. Builds SyncSettings targeting the MinIO container.
    3. Encrypts credentials (simulating DB seeder).
    4. Invokes RcloneClient.upload_file().
    5. Downloads the file via Minio SDK and verifies its contents.
    """
    # 1. Prepare synthetic local file
    flac_content = b"fake-flac-audio-content-12345"
    test_file = tmp_path / "test_recording.flac"
    test_file.write_bytes(flac_content)

    remote_path = f"silvasonic/station-alpha/mic-01/2026-04-03/{run_id}.flac"

    # 2. Get MinIO connection details
    # testcontainers minio returns 'host:port' without scheme. Rclone needs http://
    endpoint = minio_container.get_config()["endpoint"]
    if not endpoint.startswith("http"):
        endpoint = f"http://{endpoint}"
    access_key = minio_container.access_key
    secret_key = minio_container.secret_key

    # 3. Simulate Database State (Encrypted credentials)
    # The Controller's CloudSyncSeeder encrypts string values with the system AES key
    enc_key = generate_key().encode("utf-8")

    settings = SyncSettings(
        remote_type="s3",
        remote_config={
            "access_key_id": encrypt_value(access_key, enc_key),
            "secret_access_key": encrypt_value(secret_key, enc_key),
            "endpoint": endpoint,
            "region": "us-east-1",
            "provider": "Minio",
            "env_auth": "false",
            "force_path_style": "true",
        },
        bandwidth_limit_bytes_per_s=10 * 1024 * 1024,
    )

    # 4. Instantiate RcloneClient and execute the upload
    client = RcloneClient(settings, enc_key)

    # upload_file maps local absolute path to remote relative path inside the bucket
    # Note: RcloneClient automatically prepends 'myremote:'
    rclone_target = f"{BUCKET_NAME}/{remote_path}"

    result = await client.upload_file(test_file, rclone_target)

    # 5. Verify Rclone Result
    assert result.success is True, f"Upload failed: {result.error_message}"
    assert result.bytes_transferred == len(flac_content)
    assert result.is_connection_error is False

    # 6. Verify file exists in MinIO bucket identically
    minio_client: Minio = minio_container.get_client()

    # Download into memory to check
    response = minio_client.get_object(BUCKET_NAME, remote_path)
    downloaded_content = response.read()
    response.close()

    assert downloaded_content == flac_content, "Uploaded content differs from local file"
    log.info("test_rclone_client_uploads_to_minio.success", path=remote_path)
