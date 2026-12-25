"""Unit tests for the main UploadWorker."""

import uuid
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, cast
from unittest.mock import AsyncMock, MagicMock, patch
from zoneinfo import ZoneInfo

import pytest
from silvasonic.core.database.models.system import Module, SettingsSection
from silvasonic.core.health import HealthMonitor
from silvasonic.core.schemas.settings import SyncSettings
from silvasonic.core.schemas.status import ComponentHealthState, HealthComponent
from silvasonic.processor.modules.path_builder import build_remote_path
from silvasonic.processor.modules.rclone_client import RcloneResult
from silvasonic.processor.modules.work_poller import PendingRecording
from silvasonic.processor.upload_worker import UploadWorker
from structlog.testing import capture_logs

BERLIN = ZoneInfo("Europe/Berlin")


def _pending(number: int, raw_path: Path) -> PendingRecording:
    """A pending 48 kHz recording: its raw file is its only stream."""
    return PendingRecording(
        recording_id=uuid.UUID(int=number),
        raw_path=raw_path,
        processed_path=None,
        sample_rate_hz=48_000,
        started_at=datetime.now(UTC),
        hardware_id="mic1",
        profile_slug="prof1",
    )


@pytest.fixture
def worker(tmp_path: Path) -> UploadWorker:
    session = AsyncMock()
    session.add = MagicMock()

    session_factory = MagicMock()
    session_factory.return_value.__aenter__.return_value = session

    health = MagicMock()
    recordings_dir = tmp_path / "recorder"
    worker = UploadWorker(session_factory, health, recordings_dir, temp_dir=tmp_path / "upload")
    return worker


@pytest.fixture(autouse=True)
def mock_encryption_key() -> Any:
    target = "silvasonic.processor.upload_worker.load_encryption_key"
    with patch(target, return_value=b"dummykey") as mock_key:
        yield mock_key


@pytest.mark.unit
@patch("silvasonic.processor.upload_worker.find_pending_uploads")
@patch("silvasonic.processor.upload_worker.encode_wav_to_flac")
@patch("silvasonic.processor.upload_worker.RcloneClient")
@patch("silvasonic.processor.upload_worker.log_upload_attempt")
async def test_poll_loop_processes_pending(
    mock_log: MagicMock,
    mock_rclone_cls: MagicMock,
    mock_encode: MagicMock,
    mock_find: MagicMock,
    worker: UploadWorker,
    tmp_path: Path,
) -> None:
    """Test the happy path of finding, encoding, and uploading a file."""
    dummy_wav = tmp_path / "test.wav"
    dummy_wav.write_bytes(b"data")

    pending = _pending(1, dummy_wav)
    mock_find.return_value = [pending]

    dummy_flac = tmp_path / "test.flac"
    dummy_flac.write_bytes(b"flac data")
    mock_encode.return_value = dummy_flac

    mock_rclone = AsyncMock()
    mock_rclone.upload_file.return_value = RcloneResult(
        success=True,
        bytes_transferred=9,
        error_message=None,
        duration_s=1.0,
        is_connection_error=False,
    )
    mock_rclone_cls.return_value = mock_rclone

    conf = {
        "access_key_id": "d",
        "secret_access_key": "d",
        "region": "d",
        "endpoint": "d",
        "acl": "private",
    }
    settings = SyncSettings(remote_type="s3", remote_config=conf)

    success = await worker._process_batch("my-station", settings, b"dummy-key")

    assert success is True
    mock_encode.assert_called_once()
    mock_rclone.upload_file.assert_called_once()
    mock_log.assert_called_once()
    assert not dummy_flac.exists()


@pytest.mark.unit
@patch("silvasonic.processor.upload_worker.find_pending_uploads")
@patch("silvasonic.processor.upload_worker.encode_wav_to_flac")
@patch("silvasonic.processor.upload_worker.RcloneClient")
@patch("silvasonic.processor.upload_worker.log_upload_attempt")
async def test_connection_error_aborts_batch(
    mock_log: MagicMock,
    mock_rclone_cls: MagicMock,
    mock_encode: MagicMock,
    mock_find: MagicMock,
    worker: UploadWorker,
    tmp_path: Path,
) -> None:
    """Test that a connection error prevents subsequent uploads in the batch."""
    dummy_wav = tmp_path / "test.wav"
    dummy_wav.touch()

    p1 = _pending(1, dummy_wav)
    p2 = _pending(2, dummy_wav)
    mock_find.return_value = [p1, p2]

    dummy_flac = tmp_path / "test.flac"
    dummy_flac.touch()
    mock_encode.return_value = dummy_flac

    mock_rclone = AsyncMock()
    mock_rclone.upload_file.return_value = RcloneResult(
        success=False,
        bytes_transferred=0,
        error_message="timeout",
        duration_s=1.0,
        is_connection_error=True,
    )
    mock_rclone_cls.return_value = mock_rclone

    conf = {
        "access_key_id": "d",
        "secret_access_key": "d",
        "region": "d",
        "endpoint": "d",
        "acl": "private",
    }
    settings = SyncSettings(remote_type="s3", remote_config=conf)
    success = await worker._process_batch("my-station", settings, b"dummy-key")

    assert success is False
    assert mock_encode.call_count == 1
    assert mock_rclone.upload_file.call_count == 1
    # Audited as a connection failure, which does not count against the recording (P-02)
    assert mock_log.call_args.kwargs["connection_error"] is True


S3_SETTINGS = SyncSettings(
    remote_type="s3",
    remote_config={
        "access_key_id": "d",
        "secret_access_key": "d",
        "region": "d",
        "endpoint": "d",
        "acl": "private",
    },
)


@pytest.mark.unit
@patch("silvasonic.processor.upload_worker.find_pending_uploads")
@patch("silvasonic.processor.upload_worker.encode_wav_to_flac")
@patch("silvasonic.processor.upload_worker.RcloneClient")
@patch("silvasonic.processor.upload_worker.log_upload_attempt")
async def test_full_target_aborts_batch(
    mock_log: MagicMock,
    mock_rclone_cls: MagicMock,
    mock_encode: MagicMock,
    mock_find: MagicMock,
    worker: UploadWorker,
    tmp_path: Path,
) -> None:
    """A target without room ends the batch and is audited as ``target_full`` (ADR-0040)."""
    dummy_wav = tmp_path / "test.wav"
    dummy_wav.touch()
    mock_find.return_value = [_pending(1, dummy_wav), _pending(2, dummy_wav)]
    dummy_flac = tmp_path / "test.flac"
    dummy_flac.touch()
    mock_encode.return_value = dummy_flac
    mock_rclone = AsyncMock()
    mock_rclone.upload_file.return_value = RcloneResult(
        success=False,
        bytes_transferred=0,
        error_message="507 Insufficient Storage",
        duration_s=1.0,
        is_connection_error=False,
        is_target_full=True,
    )
    mock_rclone_cls.return_value = mock_rclone

    success = await worker._process_batch("my-station", S3_SETTINGS, b"dummy-key")

    assert success is False
    assert worker.abort_reason == "target_full"
    assert mock_rclone.upload_file.call_count == 1
    assert mock_log.call_args.kwargs["target_full"] is True


@pytest.mark.unit
@patch("silvasonic.processor.upload_worker.find_pending_uploads")
@patch("silvasonic.processor.upload_worker.encode_wav_to_flac")
@patch("silvasonic.processor.upload_worker.RcloneClient")
@patch("silvasonic.processor.upload_worker.log_upload_attempt")
@patch("silvasonic.processor.upload_worker.mark_target_failing", new_callable=AsyncMock)
async def test_refusal_streak_aborts_batch(
    mock_mark: AsyncMock,
    mock_log: MagicMock,
    mock_rclone_cls: MagicMock,
    mock_encode: MagicMock,
    mock_find: MagicMock,
    worker: UploadWorker,
    tmp_path: Path,
) -> None:
    """A target that refuses recording after recording, unnamed, ends the batch.

    OpenSSH's SFTP server reports a full disk only as "Failure": five
    recordings refused in a row stop the batch instead of fifty.
    """
    from silvasonic.processor.upload_worker import TARGET_FAILURE_STREAK

    dummy_wav = tmp_path / "test.wav"
    dummy_wav.touch()
    mock_find.return_value = [_pending(n, dummy_wav) for n in range(1, 21)]

    async def encode(*_args: Any, **_kwargs: Any) -> Path:
        flac = tmp_path / "test.flac"  # the worker deletes it after each attempt
        flac.touch()
        return flac

    mock_encode.side_effect = encode
    mock_rclone = AsyncMock()
    mock_rclone.upload_file.return_value = RcloneResult(
        success=False,
        bytes_transferred=0,
        error_message="Failure",
        duration_s=1.0,
        is_connection_error=False,
    )
    mock_rclone_cls.return_value = mock_rclone

    success = await worker._process_batch("my-station", S3_SETTINGS, b"dummy-key")

    assert success is False
    assert worker.abort_reason == "target_failing"
    assert mock_rclone.upload_file.call_count == TARGET_FAILURE_STREAK
    # The streak's refusals are re-marked so that none counts against its recording
    mock_mark.assert_awaited_once()
    assert mock_mark.await_args is not None
    assert len(mock_mark.await_args.args[1]) == TARGET_FAILURE_STREAK


@pytest.mark.unit
@patch("silvasonic.processor.upload_worker.find_pending_uploads")
@patch("silvasonic.processor.upload_worker.encode_wav_to_flac")
@patch("silvasonic.processor.upload_worker.RcloneClient")
async def test_missing_file_skipped(
    mock_rclone_cls: MagicMock,
    mock_encode: MagicMock,
    mock_find: MagicMock,
    worker: UploadWorker,
    tmp_path: Path,
) -> None:
    """Test that missing WAV files are skipped gracefully."""
    missing_wav = tmp_path / "missing.wav"
    p1 = _pending(1, missing_wav)
    mock_find.return_value = [p1]
    mock_rclone_cls.return_value = AsyncMock()

    conf = {
        "access_key_id": "d",
        "secret_access_key": "d",
        "region": "d",
        "endpoint": "d",
        "acl": "private",
    }
    settings = SyncSettings(remote_type="s3", remote_config=conf)
    success = await worker._process_batch("my-station", settings, b"dummy-key")

    assert success is True
    mock_encode.assert_not_called()


# ────────────────────────────────────────────────────
# Regression: UploadWorker passes recordings_dir
# ────────────────────────────────────────────────────


@pytest.mark.unit
@patch("silvasonic.processor.upload_worker.find_pending_uploads")
async def test_process_batch_passes_recordings_dir(
    mock_find: MagicMock,
    worker: UploadWorker,
) -> None:
    """UploadWorker._process_batch passes recordings_dir to find_pending_uploads.

    Regression: UploadWorker never provided recordings_dir to the poller,
    resulting in relative paths and permanent file_missing warnings.
    """
    mock_find.return_value = []

    conf = {
        "access_key_id": "d",
        "secret_access_key": "d",
        "region": "d",
        "endpoint": "d",
        "acl": "private",
    }
    settings = SyncSettings(remote_type="s3", remote_config=conf)
    await worker._process_batch("my-station", settings, b"dummy-key")

    mock_find.assert_called_once()
    call_args = mock_find.call_args
    # recordings_dir must be the second positional arg (after session)
    assert call_args[1].get("recordings_dir") == worker._recordings_dir or (
        len(call_args[0]) >= 2 and call_args[0][1] == worker._recordings_dir
    )


# ────────────────────────────────────────────────────
# Regression: Encoding errors handled per-item
# ────────────────────────────────────────────────────


@pytest.mark.unit
@patch("silvasonic.processor.upload_worker.find_pending_uploads")
@patch("silvasonic.processor.upload_worker.encode_wav_to_flac")
@patch("silvasonic.processor.upload_worker.log_upload_attempt")
async def test_process_batch_handles_encoding_oserror_gracefully(
    mock_log: MagicMock,
    mock_encode: MagicMock,
    mock_find: MagicMock,
    worker: UploadWorker,
    tmp_path: Path,
) -> None:
    """_process_batch handles OSError from FLAC encoding without crashing.

    Regression: FileNotFoundError (missing source file or encoder failure) propagated past
    ``except FlacEncodingError`` and crashed the entire worker with a
    60-second retry loop. OSError must be caught per-item so the batch
    continues with the next file.
    """
    dummy_wav = tmp_path / "test.wav"
    dummy_wav.write_bytes(b"data")

    pending = _pending(1, dummy_wav)
    mock_find.return_value = [pending]

    # Simulate missing file / OSError during FLAC encoding
    mock_encode.side_effect = FileNotFoundError(2, "No such file or directory", str(dummy_wav))

    conf = {
        "access_key_id": "d",
        "secret_access_key": "d",
        "region": "d",
        "endpoint": "d",
        "acl": "private",
    }
    settings = SyncSettings(remote_type="s3", remote_config=conf)

    # Must NOT raise — should handle gracefully and return True
    success = await worker._process_batch("my-station", settings, b"dummy-key")

    assert success is True
    mock_log.assert_called_once()  # Audit log should capture the failure


# ────────────────────────────────────────────────────
# _fetch_config()
# ────────────────────────────────────────────────────


@pytest.mark.unit
async def test_fetch_config_defaults_when_no_db_entry(
    worker: UploadWorker,
) -> None:
    """Without a ``station`` row there is no station ID, and so no archive folder."""
    session = cast("MagicMock", worker.session_factory)().__aenter__.return_value
    session.get = AsyncMock(return_value=None)

    station, settings, enabled = await worker._fetch_config()

    assert station is None
    assert settings is None
    assert enabled is False  # no cloud_sync module row → switched off


@pytest.mark.unit
async def test_fetch_config_takes_the_station_time_zone(worker: UploadWorker) -> None:
    """The window follows ``station.timezone``; an unusable zone is logged once, not each poll."""
    station_conf = MagicMock()
    session = cast("MagicMock", worker.session_factory)().__aenter__.return_value
    session.get = AsyncMock(
        side_effect=lambda model, key: station_conf if key == "station" else None
    )

    with capture_logs() as logs:
        station_conf.value = {"name": "x", "timezone": "Europe/Berlin"}
        await worker._fetch_config()
        assert worker.zone == BERLIN
        assert logs == []

        station_conf.value = {"name": "x", "timezone": "Mars/Olympus_Mons"}
        await worker._fetch_config()
        await worker._fetch_config()
        assert worker.zone == UTC

        station_conf.value = {"name": "x"}
        await worker._fetch_config()
        assert worker.zone == UTC

    assert [(entry["log_level"], entry["reason"], entry["timezone"]) for entry in logs] == [
        ("warning", "unknown_timezone", "Mars/Olympus_Mons"),
        ("info", "no_timezone", None),
    ]


@pytest.mark.unit
async def test_fetch_config_extracts_station_name(
    worker: UploadWorker,
) -> None:
    """_fetch_config reads the station's folder, sync settings and the module switch."""
    station_conf = MagicMock()
    station_conf.value = {"name": "waldstation-01", "id": "01938a6e-7b2c-7d4e-8f00-0123456789ab"}

    module = MagicMock(spec=Module)
    module.enabled = True

    sync_conf = MagicMock()
    sync_conf.value = {
        "remote_type": "s3",
        "remote_config": {
            "access_key_id": "k",
            "secret_access_key": "s",
            "region": "eu",
            "endpoint": "http://s3",
            "acl": "private",
        },
    }

    session = cast("MagicMock", worker.session_factory)().__aenter__.return_value

    async def fake_get(model: Any, key: str) -> Any:
        if model is SettingsSection and key == "station":
            return station_conf
        if model is SettingsSection and key == "sync":
            return sync_conf
        if model is Module and key == "cloud_sync":
            return module
        return None

    session.get = AsyncMock(side_effect=fake_get)

    station, settings, enabled = await worker._fetch_config()

    assert station == "0123456789ab"
    assert settings is not None
    assert settings.remote_type == "s3"
    assert enabled is True


@pytest.mark.unit
async def test_fetch_config_returns_none_for_invalid_cloud_sync(
    worker: UploadWorker,
) -> None:
    """_fetch_config returns None settings when the sync JSONB causes error."""
    sync_conf = MagicMock()
    # poll_interval_s must be int → dict triggers ValidationError
    sync_conf.value = {"poll_interval_s": {"nested": "invalid"}}

    session = cast("MagicMock", worker.session_factory)().__aenter__.return_value

    async def fake_get(model: Any, key: str) -> Any:
        if model is SettingsSection and key == "sync":
            return sync_conf
        return None

    session.get = AsyncMock(side_effect=fake_get)

    station, settings, _enabled = await worker._fetch_config()

    assert station is None
    assert settings is None


@pytest.mark.unit
@pytest.mark.parametrize(
    ("value", "expected"),
    [
        ({"name": "Garten", "id": "01938a6e-7b2c-7d4e-8f00-0123456789ab"}, "0123456789ab"),
        ({"id": "01938a6e-7b2c-7d4e-8f00-0123456789ab"}, "0123456789ab"),
        ({"name": "!!!", "id": "01938a6e-7b2c-7d4e-8f00-0123456789ab"}, "0123456789ab"),
        ({"name": "Garten"}, None),
        ({"name": "Garten", "id": None}, None),
        ({"name": "Garten", "id": "not-a-uuid"}, None),
    ],
)
async def test_fetch_config_names_the_folder_only_with_an_id(
    worker: UploadWorker, value: object, expected: str | None
) -> None:
    """The station's folder is its ID; a name alone is no folder (ADR-0040 §2.7)."""
    station_conf = MagicMock()
    station_conf.value = value
    session = cast("MagicMock", worker.session_factory)().__aenter__.return_value
    session.get = AsyncMock(
        side_effect=lambda model, key: station_conf if key == "station" else None
    )

    station, _settings, _enabled = await worker._fetch_config()

    assert station == expected


@pytest.mark.unit
async def test_rename_keeps_the_archive_folder(worker: UploadWorker) -> None:
    """Renaming the station does not move its uploads into another folder."""
    station_conf = MagicMock()
    session = cast("MagicMock", worker.session_factory)().__aenter__.return_value
    session.get = AsyncMock(
        side_effect=lambda model, key: station_conf if key == "station" else None
    )
    started = datetime(2027, 1, 1, 3, 0, tzinfo=UTC)
    paths = []

    for name in ("Silvasonic MVP", "Garten Nord", "!!!"):
        station_conf.value = {"name": name, "id": "01938a6e-7b2c-7d4e-8f00-0123456789ab"}
        station, _settings, _enabled = await worker._fetch_config()
        assert station is not None
        paths.append(build_remote_path(station, "rode_nt_usb", "mic_1", started, "a.wav", "raw"))

    assert paths == ["silvasonic/0123456789ab/rode-nt-usb-mic_1/raw/2027-01-01/a.flac"] * 3


@pytest.mark.unit
async def test_no_upload_without_a_station_id(worker: UploadWorker) -> None:
    """While the station has no ID nothing goes up, and the health says why."""
    batches: list[str] = []

    async def fake_batch(station: str, _settings: SyncSettings, _key: bytes) -> bool:
        batches.append(station)
        return True

    async def stop_after_sleep(_seconds: int) -> None:
        worker._shutdown_event.set()

    with (
        patch.object(
            worker,
            "_fetch_config",
            new_callable=AsyncMock,
            return_value=(None, SyncSettings(remote_type="s3"), True),
        ),
        patch.object(worker, "_process_batch", side_effect=fake_batch),
        patch.object(worker, "_sleep", side_effect=stop_after_sleep),
        capture_logs() as logs,
    ):
        await worker.run()

    assert batches == []
    health = cast("MagicMock", worker.health)
    health.update_status.assert_called_with(
        HealthComponent.UPLOAD_WORKER,
        False,
        "error: no_station_id",
        required=False,
        state=ComponentHealthState.FAILED,
    )
    assert [e["event"] for e in logs if e["log_level"] == "warning"] == [
        "upload_worker.no_station_id"
    ]


# ────────────────────────────────────────────────────
# run() fatal error path + stop()
# ────────────────────────────────────────────────────


@pytest.mark.unit
async def test_run_exits_on_missing_encryption_key(
    tmp_path: Path,
) -> None:
    """run() exits immediately and reports fatal health on missing key."""
    session_factory = MagicMock()
    health = MagicMock()

    w = UploadWorker(session_factory, health, tmp_path)

    with patch(
        "silvasonic.processor.upload_worker.load_encryption_key",
        side_effect=RuntimeError("no key"),
    ):
        await w.run()

    health.update_status.assert_called_once()
    call_args = health.update_status.call_args
    assert call_args[0][1] is False  # healthy=False
    assert "fatal" in call_args[0][2].lower()


# ────────────────────────────────────────────────────
# The cloud_sync module switch gates the upload loop
# ────────────────────────────────────────────────────


@pytest.mark.unit
@pytest.mark.parametrize(("enabled", "expected_batches"), [(False, 0), (True, 1)])
async def test_module_switch_gates_uploads(
    worker: UploadWorker, enabled: bool, expected_batches: int
) -> None:
    """Disabled cloud_sync module → no batch; enabled → the batch runs."""
    settings = SyncSettings(remote_type="s3")
    batches: list[str] = []

    async def fake_batch(station: str, _settings: SyncSettings, _key: bytes) -> bool:
        batches.append(station)
        return True

    async def stop_after_sleep(_seconds: int) -> None:
        worker._shutdown_event.set()

    with (
        patch.object(
            worker,
            "_fetch_config",
            new_callable=AsyncMock,
            return_value=("station", settings, enabled),
        ),
        patch.object(worker, "_process_batch", side_effect=fake_batch),
        patch.object(worker, "_sleep", side_effect=stop_after_sleep),
    ):
        await worker.run()

    assert len(batches) == expected_batches
    if not enabled:
        health = cast("MagicMock", worker.health)
        health.update_status.assert_any_call(
            HealthComponent.UPLOAD_WORKER,
            True,
            "state: disabled",
            required=False,
            state=ComponentHealthState.STOPPED,
        )


@pytest.mark.unit
async def test_stop_sets_shutdown_event(worker: UploadWorker) -> None:
    """stop() sets the shutdown event so run() can exit."""
    assert not worker._shutdown_event.is_set()
    await worker.stop()
    assert worker._shutdown_event.is_set()


@pytest.mark.unit
async def test_crash_health_status_omits_exception_text(worker: UploadWorker) -> None:
    """A crash reports only the exception type: its text can quote decrypted settings (S-01)."""
    secret = f"decrypted-{uuid.uuid4().hex}"

    async def stop_after_sleep(_seconds: int) -> None:
        worker._shutdown_event.set()

    with (
        patch.object(
            worker,
            "_fetch_config",
            new_callable=AsyncMock,
            side_effect=ValueError(f"input_value={secret!r}"),
        ),
        patch.object(worker, "_sleep", side_effect=stop_after_sleep),
    ):
        await worker.run()

    health = cast("MagicMock", worker.health)
    health.update_status.assert_called_once_with(
        HealthComponent.UPLOAD_WORKER,
        False,
        "crash: ValueError",
        required=False,
        state=ComponentHealthState.FAILED,
    )
    assert all(secret not in str(c) for c in health.update_status.call_args_list)


@pytest.mark.unit
@patch("silvasonic.processor.upload_worker.find_pending_uploads")
async def test_invalid_remote_config_error_omits_decrypted_values(
    mock_find: MagicMock, worker: UploadWorker
) -> None:
    """An invalid remote config fails without quoting its decrypted values (S-01).

    pydantic's error text repeats the whole decrypted config, plaintext password
    included; the crash log renders it and travels on to Redis.
    """
    import structlog.tracebacks
    from cryptography.fernet import Fernet
    from silvasonic.core.crypto import encrypt_value

    mock_find.return_value = [MagicMock()]
    key = Fernet.generate_key()
    secret = f"plaintext-{uuid.uuid4().hex}"
    # No "url": the WebDAV schema rejects the config after decryption.
    settings = SyncSettings(
        remote_type="webdav",
        remote_config={"user": "station", "pass": encrypt_value(secret, key)},
    )

    with pytest.raises(ValueError, match=r"invalid remote config: url: Field required") as exc:
        await worker._process_batch("my-station", settings, key)

    # What the production log renders for this exception, cause chain included.
    rendered = str(
        structlog.tracebacks.ExceptionDictTransformer(show_locals=False)(
            (type(exc.value), exc.value, exc.value.__traceback__)
        )
    )
    assert secret not in rendered
    assert "input_value" not in rendered


@pytest.mark.unit
@patch("silvasonic.processor.upload_worker.find_pending_uploads")
@patch("silvasonic.processor.upload_worker.encode_wav_to_flac")
@patch("silvasonic.processor.upload_worker.RcloneClient")
@patch("silvasonic.processor.upload_worker.log_upload_attempt")
async def test_file_vanishing_before_encoding_skips_only_that_file(
    mock_log: MagicMock,
    mock_rclone_cls: MagicMock,
    mock_encode: MagicMock,
    mock_find: MagicMock,
    worker: UploadWorker,
    tmp_path: Path,
) -> None:
    """A WAV the Janitor removes between check and encoding ends nothing (bug hunt P-14)."""
    gone = tmp_path / "gone.wav"
    gone.touch()
    kept = tmp_path / "kept.wav"
    kept.touch()
    mock_find.return_value = [
        _pending(1, gone),
        _pending(2, kept),
    ]
    flac = tmp_path / "kept.flac"
    flac.touch()

    async def encode(wav: Path, _out: Path) -> Path:
        if wav == gone:
            wav.unlink()
            raise RuntimeError(f"File not found: {wav}")
        return flac

    mock_encode.side_effect = encode
    mock_rclone = AsyncMock()
    mock_rclone.upload_file.return_value = RcloneResult(
        success=True,
        bytes_transferred=10,
        error_message=None,
        duration_s=0.1,
        is_connection_error=False,
    )
    mock_rclone_cls.return_value = mock_rclone
    settings = SyncSettings(
        remote_type="s3",
        remote_config={
            "access_key_id": "d",
            "secret_access_key": "d",
            "region": "d",
            "endpoint": "d",
            "acl": "private",
        },
    )

    success = await worker._process_batch("my-station", settings, b"dummy-key")

    assert success is True
    mock_rclone.upload_file.assert_awaited_once()
    # Only the kept file's attempt is audited; the vanished one is no failure
    assert mock_log.call_count == 1
    assert mock_log.call_args.args[1] == uuid.UUID(int=2)


@pytest.mark.unit
@pytest.mark.parametrize(
    ("value", "reasons"),
    [
        (
            {"remote_type": "sftp", "remote_config": "host=nas pass=secret-123"},
            "remote_config: Input should be a valid dictionary",
        ),
        (
            {"poll_interval_s": "secret-123", "remote_type": "sftp"},
            "poll_interval_s: Input should be a valid integer, "
            "unable to parse string as an integer",
        ),
        (["secret-123"], "TypeError"),
    ],
)
async def test_invalid_sync_settings_are_logged_without_their_values(
    worker: UploadWorker, value: Any, reasons: str
) -> None:
    """The log names the field and the reason; a credential in the row never reaches it."""
    sync_conf = MagicMock()
    sync_conf.value = value
    session = cast("MagicMock", worker.session_factory)().__aenter__.return_value
    session.get = AsyncMock(side_effect=lambda model, key: sync_conf if key == "sync" else None)

    with capture_logs() as logs:
        _, settings, _ = await worker._fetch_config()

    assert settings is None
    [entry] = [entry for entry in logs if entry["event"] == "upload_worker.config_invalid"]
    assert entry["reasons"] == reasons
    assert "secret-123" not in repr(logs)


@pytest.mark.unit
@pytest.mark.parametrize(
    ("enabled", "details", "healthy", "state"),
    [
        (True, "error: config_invalid", False, "failed"),
        (False, "state: disabled", True, "stopped"),
    ],
)
async def test_a_refused_sync_row_stops_the_upload_loudly(
    tmp_path: Path, enabled: bool, details: str, healthy: bool, state: str
) -> None:
    """A refused row uploads nothing and says so; the Processor itself stays healthy.

    The component is optional: the Processor also runs the Indexer and the
    Janitor, and a restart for an upload setting would stop them too.
    """
    monitor = HealthMonitor()
    worker = UploadWorker(MagicMock(), monitor, tmp_path / "recorder", temp_dir=tmp_path / "up")

    async def refused_row() -> tuple[str, None, bool]:
        worker.config_invalid = True
        return "station", None, enabled

    async def stop(_seconds: float) -> None:
        worker._shutdown_event.set()

    with (
        patch.object(worker, "_fetch_config", side_effect=refused_row),
        patch.object(worker, "_sleep", side_effect=stop),
    ):
        await worker.run()

    status = monitor.get_status()
    assert status["components"]["upload_worker"] == {
        "healthy": healthy,
        "details": details,
        "required": False,
        "state": state,
    }
    assert status["status"] == "ok"


@pytest.mark.unit
async def test_upload_worker_disabled_and_outside_window_match_v096_reader(
    tmp_path: Path,
) -> None:
    """Rolling update (R2, L1): v0.9.6 API still classifies disabled and outside_window."""
    from silvasonic.api.station_status import part_state

    # Frozen v0.9.6 classification rules (before typed ComponentHealth.state existed).
    def v096_part_state(entry: dict[str, Any]) -> str:
        if not entry["healthy"]:
            return "failed"
        detail = str(entry.get("details", "")).strip().lower()
        if detail in {"idle", "polling", "state: outside_window"}:
            return "idle"
        if detail == "state: disabled":
            return "stopped"
        return "running"

    # Case 1: disabled
    hm_disabled = HealthMonitor()
    w_disabled = UploadWorker(
        MagicMock(), hm_disabled, tmp_path / "recorder", temp_dir=tmp_path / "up1"
    )
    with (
        patch("silvasonic.processor.upload_worker.load_encryption_key", return_value=b"k" * 32),
        patch.object(w_disabled, "_fetch_config", new=AsyncMock(return_value=(None, None, False))),
        patch.object(
            w_disabled,
            "_sleep",
            new=AsyncMock(side_effect=lambda _s: w_disabled._shutdown_event.set()),
        ),
    ):
        await w_disabled.run()

    disabled_entry = hm_disabled.get_status()["components"]["upload_worker"]
    assert part_state(disabled_entry) == "stopped"
    assert v096_part_state(disabled_entry) == "stopped"

    # Case 2: outside_window
    hm_window = HealthMonitor()
    w_window = UploadWorker(
        MagicMock(), hm_window, tmp_path / "recorder", temp_dir=tmp_path / "up2"
    )
    settings = SyncSettings(
        remote_type="s3",
        remote_path="bucket/prefix",
        poll_interval_s=1,
    )
    station = MagicMock()
    with (
        patch("silvasonic.processor.upload_worker.load_encryption_key", return_value=b"k" * 32),
        patch("silvasonic.processor.upload_worker.within_window", return_value=False),
        patch.object(
            w_window, "_fetch_config", new=AsyncMock(return_value=(station, settings, True))
        ),
        patch.object(
            w_window,
            "_sleep",
            new=AsyncMock(side_effect=lambda _s: w_window._shutdown_event.set()),
        ),
    ):
        await w_window.run()

    window_entry = hm_window.get_status()["components"]["upload_worker"]
    assert part_state(window_entry) == "idle"
    assert v096_part_state(window_entry) == "idle"


@pytest.mark.unit
@patch("silvasonic.processor.upload_worker.find_pending_uploads")
@patch("silvasonic.processor.upload_worker.encode_wav_to_flac")
@patch("silvasonic.processor.upload_worker.RcloneClient")
@patch("silvasonic.processor.upload_worker.log_upload_attempt")
async def test_flac_recording_uploads_directly_without_unlinking_source(
    mock_log: MagicMock,
    mock_rclone_cls: MagicMock,
    mock_encode: MagicMock,
    mock_find: MagicMock,
    worker: UploadWorker,
    tmp_path: Path,
) -> None:
    """Recordings already stored as .flac skip re-encoding and stay intact on disk (ADR-0051)."""
    source_flac = tmp_path / "2026-12-09T20-00-00Z_10s_aabbccdd_00000000.flac"
    source_flac.write_bytes(b"fLaC-source-bytes")
    mock_find.return_value = [_pending(1, source_flac)]

    mock_rclone = AsyncMock()
    mock_rclone.upload_file.return_value = RcloneResult(
        success=True,
        bytes_transferred=len(source_flac.read_bytes()),
        error_message=None,
        duration_s=0.1,
        is_connection_error=False,
    )
    mock_rclone_cls.return_value = mock_rclone

    success = await worker._process_batch("my-station", S3_SETTINGS, b"dummy-key")

    assert success is True
    mock_encode.assert_not_called()
    mock_rclone.upload_file.assert_awaited_once()
    assert mock_rclone.upload_file.await_args is not None
    assert mock_rclone.upload_file.await_args.args[0] == source_flac
    mock_log.assert_called_once()
    # Source recording MUST NOT be deleted by UploadWorker!
    assert source_flac.exists()


@pytest.mark.unit
@patch("silvasonic.processor.upload_worker.find_pending_uploads")
@patch("silvasonic.processor.upload_worker.RcloneClient")
@patch("silvasonic.processor.upload_worker.log_upload_attempt")
async def test_vanished_source_flac_during_failed_upload_still_audits_without_crashing(
    mock_log: MagicMock,
    mock_rclone_cls: MagicMock,
    mock_find: MagicMock,
    worker: UploadWorker,
    tmp_path: Path,
) -> None:
    """A source FLAC unlinked mid-upload still audits the failure without crashing (A2-F6)."""
    source_flac = tmp_path / "2026-12-09T20-00-00Z_10s_aabbccdd_00000001.flac"
    payload = b"fLaC-source-bytes"
    source_flac.write_bytes(payload)
    mock_find.return_value = [_pending(1, source_flac)]

    async def fail_and_unlink(local: Path, _remote: str) -> RcloneResult:
        local.unlink()
        return RcloneResult(
            success=False,
            bytes_transferred=0,
            error_message="connection reset",
            duration_s=0.2,
            is_connection_error=False,
        )

    mock_rclone = AsyncMock()
    mock_rclone.__aenter__.return_value = mock_rclone
    mock_rclone.upload_file.side_effect = fail_and_unlink
    mock_rclone_cls.return_value = mock_rclone

    success = await worker._process_batch("my-station", S3_SETTINGS, b"dummy-key")

    assert success is True
    assert not source_flac.exists()
    mock_log.assert_called_once()
    # Size recorded in audit row must be the pre-upload size (or non-negative int), never crash.
    assert mock_log.call_args.args[4] == len(payload)
    assert mock_log.call_args.args[5] is False


@pytest.mark.unit
@patch("silvasonic.processor.upload_worker.find_pending_uploads")
@patch("silvasonic.processor.upload_worker.RcloneClient")
@patch("silvasonic.processor.upload_worker.log_upload_attempt")
async def test_process_batch_uses_rclone_async_context_manager(
    mock_log: MagicMock,
    mock_rclone_cls: MagicMock,
    mock_find: MagicMock,
    worker: UploadWorker,
    tmp_path: Path,
) -> None:
    """_process_batch enters and exits the RcloneClient context manager unconditionally (A2-F8)."""
    source_flac = tmp_path / "2026-12-09T20-00-00Z_10s_aabbccdd_00000002.flac"
    source_flac.write_bytes(b"fLaC-ctx-test")
    mock_find.return_value = [_pending(1, source_flac)]

    mock_rclone = AsyncMock()
    mock_rclone.__aenter__.return_value = mock_rclone
    mock_rclone.upload_file.return_value = RcloneResult(
        success=True,
        bytes_transferred=13,
        error_message=None,
        duration_s=0.1,
        is_connection_error=False,
    )
    mock_rclone_cls.return_value = mock_rclone

    success = await worker._process_batch("my-station", S3_SETTINGS, b"dummy-key")

    assert success is True
    mock_rclone.__aenter__.assert_awaited_once()
    mock_rclone.__aexit__.assert_awaited_once()
    mock_log.assert_called_once()
