"""The station the e2e tests open: a database and workspaces, written as a station writes them.

Each step calls the function the product itself calls for it, on the host,
before the stack starts:

* settings and microphone profiles: the Controller's ``ConfigSeeder`` and
  ``ProfileBootstrapper`` from ``config/``.  The seeder gets the versioned
  ``defaults.yml`` already loaded, so a checkout's untracked
  ``defaults.override.yml`` is never read: every machine and CI seed the same
  station;
* the microphone: the Controller's ``upsert_microphone`` and
  ``generate_workspace_name``;
* the recordings: the Processor's Indexer (``index_recordings``) over WAV
  files laid out as the Recorder promotes them;
* the detection: BirdNET's ``register_analysis_model``, ``ensure_species``
  and ``write_clip``, and its ``Detection`` row as the worker builds it;
* the recording whose audio is gone: its files deleted, then the Processor's
  Reconciliation (``run_audit``) marks it ``deletion_reason = 'missing'``.

Only the audio files themselves have no Python product function: the native
Recorder writes them on a station, here ``soundfile`` does.
"""

import re
from dataclasses import asdict, dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path

import numpy as np
import soundfile as sf
import yaml
from silvasonic.birdnet.models import BIRDNET_PLUS_V3_0_12K
from silvasonic.birdnet.service import write_clip
from silvasonic.birdnet.species import ModelLabel, ensure_species, label_species_id
from silvasonic.controller.device_scanner import DeviceInfo
from silvasonic.controller.microphone_repository import upsert_microphone
from silvasonic.controller.seeder import ConfigSeeder, ProfileBootstrapper
from silvasonic.controller.workspace_names import generate_workspace_name
from silvasonic.core.database.analysis_models import register_analysis_model
from silvasonic.core.database.models.detections import Detection
from silvasonic.core.database.models.recordings import Recording
from silvasonic.core.database.session import create_station_engine
from silvasonic.core.schemas.detections import BirdnetDetectionDetails
from silvasonic.core.schemas.settings import BirdnetSettings
from silvasonic.processor.indexer import index_recordings
from silvasonic.processor.reconciliation import run_audit
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker

CONFIG = Path(__file__).resolve().parents[2] / "config"
PROFILE = "ultramic_384_evo"
RAW_RATE = 384_000
PROCESSED_RATE = 48_000
DURATION_S = 4
LABEL = "Turdus merula_Eurasian Blackbird"
#: The detection's analysis window within the kept recording, seconds.
WINDOW_S = (0.5, 3.5)


@dataclass(frozen=True)
class SeededStation:
    """The ids a test asks the API about; ``as_env`` hands them to the browser."""

    recording: str
    detection: str
    missing_recording: str

    def as_env(self) -> dict[str, str]:
        """The ids as JSON-ready strings."""
        return {key: str(value) for key, value in asdict(self).items()}


def _segment_name(start: datetime, seq: int) -> str:
    """A segment name as the Recorder promotes it (ADR-0011, the Indexer's pattern)."""
    return f"{start:%Y-%m-%dT%H-%M-%S}Z_{DURATION_S}s_e2e0a0b1_{seq:08d}.wav"


def _tone(rate: int, hz: tuple[float, ...]) -> np.ndarray:
    """``DURATION_S`` seconds of the sum of sines at ``hz``, quiet enough not to clip."""
    t = np.arange(DURATION_S * rate) / rate
    signal = sum(np.sin(2 * np.pi * f * t) for f in hz) / (2 * len(hz))
    return np.asarray(signal, dtype=np.float32)


def _write_segment(recorder: Path, workspace: str, name: str) -> None:
    """Both streams of one segment: raw at 384 kHz with an ultrasonic tone, processed at 48 kHz."""
    for stream, rate, hz in (
        ("raw", RAW_RATE, (3_000.0, 45_000.0)),
        ("processed", PROCESSED_RATE, (3_000.0,)),
    ):
        directory = recorder / workspace / "data" / stream
        directory.mkdir(parents=True, exist_ok=True)
        sf.write(directory / name, _tone(rate, hz), rate, subtype="PCM_16")


async def seed(database_dir: Path, workspace: Path) -> SeededStation:
    """Write the station into ``database_dir`` and ``workspace`` (``recorder``, ``birdnet``)."""
    recorder = workspace / "recorder"
    clips = workspace / "birdnet" / "clips"
    clips.mkdir(parents=True, exist_ok=True)
    engine = create_station_engine(database_dir / "silvasonic.db")
    sessions = async_sessionmaker(engine, expire_on_commit=False)
    try:
        async with sessions() as session:
            # Pre-loaded defaults skip the seeder's lookup of defaults.override.yml.
            defaults = yaml.safe_load((CONFIG / "defaults.yml").read_text(encoding="utf-8"))
            await ConfigSeeder(defaults=defaults).seed(session)
            await ProfileBootstrapper(CONFIG / "profiles").seed(session)
            await session.commit()

            device = DeviceInfo(
                alsa_card_index=2,
                alsa_name="UltraMic 384K EVO",
                alsa_device="hw:2,0",
                usb_vendor_id="0869",
                usb_product_id="0389",
                usb_serial="E2E0A0B1",
            )
            microphone = await upsert_microphone(
                device, session, profile_slug=PROFILE, enrollment_state="enrolled"
            )
            workspace_name = generate_workspace_name(PROFILE, microphone)
            microphone.workspace_name = workspace_name
            await session.commit()

            start = (datetime.now(UTC) - timedelta(hours=1)).replace(microsecond=0)
            kept = _segment_name(start, 0)
            gone = _segment_name(start + timedelta(seconds=DURATION_S), 1)
            _write_segment(recorder, workspace_name, kept)
            _write_segment(recorder, workspace_name, gone)
            indexed = await index_recordings(session, recorder)
            assert indexed.new == 2, indexed

            listed = await session.execute(
                select(Recording.raw_path, Recording.id, Recording.started_at)
            )
            rows = {Path(raw_path).name: (rid, started) for raw_path, rid, started in listed}
            (recording_id, started_at), (missing_id, _) = rows[kept], rows[gone]
            await session.rollback()

            model_id = await register_analysis_model(session, BIRDNET_PLUS_V3_0_12K.acoustic.info)
            blackbird = ModelLabel(
                label=LABEL,
                scientific_name="Turdus merula",
                category="bird",
                common_names={"en": "Eurasian Blackbird"},
            )
            await ensure_species(session, [blackbird], BIRDNET_PLUS_V3_0_12K.acoustic.label_set)
            await session.commit()

            settings = BirdnetSettings()
            processed = recorder / workspace_name / "data" / "processed" / kept
            audio, rate = sf.read(processed, dtype="float32")
            begin_s, end_s = WINDOW_S
            first = max(0, int((begin_s - settings.clip_padding_s) * rate))
            last = min(len(audio), int((end_s + settings.clip_padding_s) * rate))
            safe_label = re.sub(r"[^a-zA-Z0-9]", "", LABEL)
            clip_name = f"{recording_id}_{int(begin_s * 1000)}_{int(end_s * 1000)}_{safe_label}.wav"
            assert write_clip(clips / clip_name, audio[first:last], rate)
            detection = Detection(
                recording_id=recording_id,
                analyzer="birdnet",
                model_id=model_id,
                started_at=started_at + timedelta(seconds=begin_s),
                ended_at=started_at + timedelta(seconds=end_s),
                label=LABEL,
                species_id=label_species_id(LABEL),
                confidence=0.91,
                details=BirdnetDetectionDetails(
                    sensitivity=settings.sensitivity,
                    overlap_s=settings.overlap_s,
                    min_confidence=settings.min_confidence,
                    location_filter_active=False,
                ).model_dump(),
                clip_path=f"clips/{clip_name}",
            )
            session.add(detection)
            await session.commit()
            detection_id = detection.id  # before run_audit's transactions expire it

            for stream in ("raw", "processed"):
                (recorder / workspace_name / "data" / stream / gone).unlink()
            assert await run_audit(session, recorder) == 1
            return SeededStation(
                recording=str(recording_id),
                detection=str(detection_id),
                missing_recording=str(missing_id),
            )
    finally:
        await engine.dispose()
