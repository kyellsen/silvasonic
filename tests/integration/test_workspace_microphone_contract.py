"""Cross-service contract test: Controller workspace naming vs. Processor indexing.

Validates the implicit contract between Controller and Processor:
the workspace directory name must be stored in ``microphones.workspace_name``
so the Processor can resolve it to the microphone's ``id``.

This test reproduces the exact production flow:
  1. Controller creates a Microphone row via ``upsert_microphone()``
  2. Controller computes workspace_name via ``generate_workspace_name()``
  3. Controller derives workspace dir via ``build_recorder_config()``
  4. Recorder writes FLAC or WAV files into that workspace dir
  5. Processor's ``index_recordings()`` looks up by workspace_name

If the contract holds, recordings are indexed.
If not, the Processor silently skips every file (``microphone_not_registered``).

See: Log Analysis Report 2026-03-30 — Bug #1 (Name-Mismatch).
"""

from __future__ import annotations

from pathlib import Path

import numpy as np
import pytest
import soundfile as sf
from silvasonic.controller.device_scanner import DeviceInfo
from silvasonic.controller.microphone_repository import upsert_microphone
from silvasonic.controller.recorder_config import build_recorder_config
from silvasonic.controller.workspace_names import generate_workspace_name
from silvasonic.core.database.session import (
    _get_engine,
    _get_session_factory,
    create_station_engine,
)
from silvasonic.processor import indexer
from sqlalchemy import text
from sqlalchemy.ext.asyncio import async_sessionmaker


def _create_segment(path: Path, *, duration_s: float = 10.0, sample_rate: int = 48000) -> None:
    """Create a minimal valid FLAC or WAV segment file for testing."""
    path.parent.mkdir(parents=True, exist_ok=True)
    n_frames = int(duration_s * sample_rate)
    sf.write(str(path), np.zeros(n_frames, dtype=np.int16), sample_rate, subtype="PCM_16")


@pytest.mark.integration
class TestWorkspaceMicrophoneContract:
    """Contract test: workspace_name must bridge workspace dir to microphones.id.

    This test simulates the exact production flow:

    1. Scan a USB device (simulated DeviceInfo)
    2. Upsert it into the microphones table (Controller's microphone_repository)
    3. Compute workspace_name (Controller's generate_workspace_name)
    4. Build a native RecorderConfig (Controller's recorder_config)
    5. Create FLAC/WAV files in the workspace dir derived from the config
    6. Run the Processor's index_recordings()
    7. Assert that recordings are actually indexed
    """

    @pytest.fixture(autouse=True)
    def setup_env(self, monkeypatch: pytest.MonkeyPatch, station_db: Path) -> None:
        """Inject testcontainer DB credentials into environment."""
        _get_engine.cache_clear()
        _get_session_factory.cache_clear()
        monkeypatch.setenv("SILVASONIC_DB_PATH", str(station_db))

    @pytest.mark.parametrize("ext", [".flac", ".wav"])
    async def test_controller_workspace_matches_processor_lookup(
        self, station_db: Path, tmp_path: Path, ext: str
    ) -> None:
        """Recordings in Controller-created workspace are indexed by Processor.

        This is the primary contract test. It uses REAL hardware identifiers
        (Ultramic 384K EVO) to match the exact production scenario from the
        log analysis.
        """
        engine = create_station_engine(station_db)
        factory = async_sessionmaker(engine, expire_on_commit=False)

        # --- Step 1: Simulate Controller's device scan ---
        device_info = DeviceInfo(
            alsa_card_index=2,
            alsa_name="UltraMic384K_EVO 16bit r0",
            alsa_device="hw:2,0",
            usb_vendor_id="0869",
            usb_product_id="0389",
            usb_serial="00000000034F",
            usb_bus_path="3-6",
        )

        # --- Step 2: Controller upserts microphone + seeds profile ---
        async with factory() as session:
            # Seed the microphone profile (like the real Seeder does)
            await session.execute(
                text("""
                    INSERT INTO microphone_profiles (slug, name, config, built_in)
                    VALUES (:slug, :name, :config, TRUE)
                    ON CONFLICT (slug) DO NOTHING
                """),
                {
                    "slug": "ultramic_384_evo",
                    "name": "Ultramic 384 EVO",
                    "config": '{"audio": {"sample_rate_hz": 384000, "channels": 1}}',
                },
            )
            await session.commit()

            # Upsert microphone (like the real Controller does)
            microphone = await upsert_microphone(
                device_info,
                session,
                profile_slug="ultramic_384_evo",
                enrollment_state="enrolled",
            )

            # Simulate what the reconciler does: compute and persist workspace_name
            ws = generate_workspace_name("ultramic_384_evo", microphone)
            microphone.workspace_name = ws
            await session.commit()

            # Capture what the Controller stored
            db_microphone_id = microphone.id
            db_hardware_id = microphone.hardware_id
            db_workspace_name = microphone.workspace_name

        # --- Step 3: Controller builds the Recorder spec ---
        async with factory() as session:
            from silvasonic.core.database.models.profiles import (
                MicrophoneProfile as MicProfileDB,
            )

            profile = await session.get(MicProfileDB, "ultramic_384_evo")
            assert profile is not None

            from silvasonic.core.database.models.system import Microphone

            microphone_row = await session.get(Microphone, db_microphone_id)
            assert microphone_row is not None

            cfg = build_recorder_config(microphone_row, profile)
            workspace_dir = cfg.workspace_name

        # --- Step 4: Recorder creates FLAC/WAV segment files in the workspace ---
        processed_dir = tmp_path / workspace_dir / "data" / "processed"
        raw_dir = tmp_path / workspace_dir / "data" / "raw"
        _create_segment(processed_dir / f"2026-03-30T14-52-47Z_15s_1a2b3c4d_00000000{ext}")
        _create_segment(raw_dir / f"2026-03-30T14-52-47Z_15s_1a2b3c4d_00000000{ext}")

        # --- Step 5: Processor indexes the workspace ---
        async with factory() as session:
            result = await indexer.index_recordings(session, tmp_path)

        # --- Step 6: Assert contract ---
        assert result.new >= 1, (
            f"Contract violation: Processor failed to index recordings. "
            f"microphones.hardware_id={db_hardware_id!r}, "
            f"microphones.workspace_name={db_workspace_name!r}, "
            f"workspace_dir={workspace_dir!r}, "
            f"result={result}"
        )

        # Verify the recording is actually in the DB
        async with factory() as session:
            rows = await session.execute(
                text("SELECT COUNT(*) FROM recordings WHERE microphone_id = :mid"),
                {"mid": db_microphone_id},
            )
            count = rows.scalar() or 0
            assert count >= 1, f"Expected at least 1 recording of the microphone, got {count}"

        await engine.dispose()
