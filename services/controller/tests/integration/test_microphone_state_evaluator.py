"""Integration test for MicrophoneStateEvaluator — Golden Path.

Verifies that the ORM query mapping within MicrophoneStateEvaluator correctly
constructs Tier2ServiceSpecs when valid Profiles and Devices exist in the
real database. This replaces brittle SQLAlchemy Mock chaining.
"""

from __future__ import annotations

from pathlib import Path

import pytest
from silvasonic.controller.device_scanner import DeviceInfo
from silvasonic.controller.microphone_repository import upsert_microphone
from silvasonic.controller.native_reconciler import MicrophoneStateEvaluator
from silvasonic.controller.seeder import ProfileBootstrapper
from silvasonic.core.database.session import create_station_engine
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

pytestmark = [
    pytest.mark.integration,
]


@pytest.mark.asyncio
async def test_evaluate_golden_path_yields_spec(
    tmp_path: Path,
    station_db: Path,
) -> None:
    """Evaluator generates a valid Tier2ServiceSpec for a connected, enrolled microphone."""
    engine = create_station_engine(station_db)
    session_factory = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)

    # 1. Seed a valid SystemProfile via Bootstrapper
    profiles_dir = tmp_path / "profiles"
    profiles_dir.mkdir()
    (profiles_dir / "test_eval_profile.yml").write_text(
        """
schema_version: "2.0"
slug: eval_profile
name: Evaluation Profile
description: Integration test profile
audio:
  sample_rate_hz: 48000
  channels: 1
  sample_format: S16LE
processing:
  gain_db: 0.0
stream:
  raw_enabled: true
  processed_enabled: true
  segment_duration_s: 15
""",
        encoding="utf-8",
    )
    bootstrapper = ProfileBootstrapper(profiles_dir=profiles_dir)

    async with session_factory() as session:
        await bootstrapper.seed(session)
        await session.commit()

    # 2. Insert a valid Microphone bound to the Profile
    device_info = DeviceInfo(
        alsa_card_index=1,
        alsa_name="EvalMic",
        alsa_device="hw:1,0",
        usb_vendor_id="aaaa",
        usb_product_id="bbbb",
        usb_serial="EVAL-001",
    )

    async with session_factory() as session:
        # Upsert with profile & explicit enrolled state
        await upsert_microphone(
            device_info,
            session,
            profile_slug="eval_profile",
            enrollment_state="enrolled",
        )
        await session.commit()

    # 3. Test the MicrophoneStateEvaluator against the real DB
    evaluator = MicrophoneStateEvaluator()

    async with session_factory() as session:
        configs = await evaluator.evaluate(session)

    await engine.dispose()

    assert len(configs) == 1
    cfg = configs[0]
    assert cfg.instance_id == "aaaa-bbbb-EVAL-001"
    assert cfg.profile_slug == "eval_profile"
    assert cfg.workspace_name.startswith("eval-profile-")
    assert cfg.device.kind == "usb_serial"
    assert cfg.device.usb_vendor_id == "aaaa"
    assert cfg.device.usb_product_id == "bbbb"
    assert cfg.device.usb_serial == "EVAL-001"
    assert cfg.audio.sample_rate_hz == 48_000
    assert cfg.stream.segment_duration_s == 15
    assert cfg.output_format == "flac"
