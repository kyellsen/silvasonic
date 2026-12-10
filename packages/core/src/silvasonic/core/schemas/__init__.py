"""Pydantic schemas for structured JSONB payloads and service-boundary contracts.

This package validates:
- ``settings`` table sections (ADR-0023)
- Microphone profile configurations
- ``recordings.analysis_state`` entries
- Cross-service runtime payloads (e.g. Controller → Recorder)
- Detection detail contracts (e.g. BirdNET ``details`` JSONB)
- Cloud storage remote configurations
"""

from .analysis import AnalysisState
from .bats import BatsAnalysisState, BatsDetectionDetails, BatsSettings
from .cloud_sync import (
    BaseRcloneConfig,
    DriveConfig,
    S3Config,
    SFTPConfig,
    WebDAVConfig,
    validate_rclone_config,
)
from .microphones import (
    AudioConfig,
    MicrophoneProfile,
    ProcessingConfig,
    StreamConfig,
)
from .recorder import (
    AlsaDeviceSelector,
    DeviceSelector,
    RecorderConfig,
    RecorderRuntimeConfig,
    UsbPortSelector,
    UsbSerialSelector,
)
from .release import ModelAsset, ReleaseArtifact, ReleaseManifest
from .segment_journal import SegmentJournalEntry
from .settings import (
    AuthDefaults,
    BirdnetSettings,
    RecordingSettings,
    StationSettings,
    StorageSettings,
    SyncSettings,
    TimeWindow,
)

__all__ = [
    "AlsaDeviceSelector",
    "AnalysisState",
    "AudioConfig",
    "AuthDefaults",
    "BaseRcloneConfig",
    "BatsAnalysisState",
    "BatsDetectionDetails",
    "BatsSettings",
    "BirdnetSettings",
    "DeviceSelector",
    "DriveConfig",
    "MicrophoneProfile",
    "ModelAsset",
    "ProcessingConfig",
    "RecorderConfig",
    "RecorderRuntimeConfig",
    "RecordingSettings",
    "ReleaseArtifact",
    "ReleaseManifest",
    "S3Config",
    "SFTPConfig",
    "SegmentJournalEntry",
    "StationSettings",
    "StorageSettings",
    "StreamConfig",
    "SyncSettings",
    "TimeWindow",
    "UsbPortSelector",
    "UsbSerialSelector",
    "WebDAVConfig",
    "validate_rclone_config",
]
