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
    RecorderAudioConfig,
    RecorderConfig,
    RecorderProcessingConfig,
    RecorderRuntimeConfig,
    RecorderStreamConfig,
    UsbPortSelector,
    UsbSerialSelector,
)
from .release import ModelAsset, ReleaseArtifact, ReleaseManifest
from .segment_journal import SegmentFileEntry, SegmentFiles, SegmentJournalEntry
from .settings import (
    AuthDefaults,
    BirdnetSettings,
    RecordingSettings,
    StationSettings,
    StorageSettings,
    SyncSettings,
    TimeWindow,
)
from .status import HeartbeatPayload, RecorderState, RecorderStatus, RecorderStatusReason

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
    "HeartbeatPayload",
    "MicrophoneProfile",
    "ModelAsset",
    "ProcessingConfig",
    "RecorderAudioConfig",
    "RecorderConfig",
    "RecorderProcessingConfig",
    "RecorderRuntimeConfig",
    "RecorderState",
    "RecorderStatus",
    "RecorderStatusReason",
    "RecorderStreamConfig",
    "RecordingSettings",
    "ReleaseArtifact",
    "ReleaseManifest",
    "S3Config",
    "SFTPConfig",
    "SegmentFileEntry",
    "SegmentFiles",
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
