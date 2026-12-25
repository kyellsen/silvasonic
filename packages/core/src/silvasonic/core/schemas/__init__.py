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
from .environment import (
    Aggregation,
    FetchOutcome,
    FetchRecord,
    ObservationBatch,
    ObservationQuality,
    ObservationSeries,
    ObservationSource,
    ObservationValue,
    SourceKind,
)
from .microphones import (
    AudioConfig,
    MicrophoneProfile,
    ProcessingConfig,
    StreamConfig,
)
from .migration_journal import (
    BARE_FILENAME_PATTERN,
    MIGRATION_JOURNAL_CONTRACT_VERSION,
    MigrationJournal,
    MigrationJournalEntry,
    MigrationJournalMigrationEntry,
    MigrationJournalRestoreEntry,
)
from .quantities import (
    QUANTITIES,
    QUANTITY_CATALOGUE,
    QuantityDefinition,
    get_quantity,
    is_catalogue_quantity_unit,
    require_catalogue_quantity_unit,
)
from .recorder import (
    AlsaDeviceSelector,
    DeviceSelector,
    RecorderAudioConfig,
    RecorderConfig,
    RecorderProcessingConfig,
    RecorderStreamConfig,
    UsbPortSelector,
    UsbSerialSelector,
)
from .release import ModelAsset, ReleaseArtifact, ReleaseManifest
from .segment_journal import (
    ClockReanchor,
    SegmentFileEntry,
    SegmentFiles,
    SegmentJournalEntry,
)
from .settings import (
    BirdnetSettings,
    RecordingSettings,
    StationSettings,
    StorageSettings,
    SyncSettings,
    TimeWindow,
)
from .slot_bundle import (
    DEFAULT_SLOT_PLATFORM,
    SLOT_BUNDLE_CONTRACT_VERSION,
    SLOT_PLATFORM_PATTERN,
    SlotBundleManifest,
    SlotBundleModelRef,
    SlotImageSpec,
)
from .station_seed import (
    STATION_SEED_MAX_BYTES,
    STATION_SEED_SCHEMA_VERSION,
    StationSeed,
    StationSeedStation,
)
from .status import HeartbeatPayload, RecorderState, RecorderStatus, RecorderStatusReason

__all__ = [
    "BARE_FILENAME_PATTERN",
    "DEFAULT_SLOT_PLATFORM",
    "MIGRATION_JOURNAL_CONTRACT_VERSION",
    "QUANTITIES",
    "QUANTITY_CATALOGUE",
    "SLOT_BUNDLE_CONTRACT_VERSION",
    "SLOT_PLATFORM_PATTERN",
    "STATION_SEED_MAX_BYTES",
    "STATION_SEED_SCHEMA_VERSION",
    "Aggregation",
    "AlsaDeviceSelector",
    "AnalysisState",
    "AudioConfig",
    "BaseRcloneConfig",
    "BatsAnalysisState",
    "BatsDetectionDetails",
    "BatsSettings",
    "BirdnetSettings",
    "ClockReanchor",
    "DeviceSelector",
    "DriveConfig",
    "FetchOutcome",
    "FetchRecord",
    "HeartbeatPayload",
    "MicrophoneProfile",
    "MigrationJournal",
    "MigrationJournalEntry",
    "MigrationJournalMigrationEntry",
    "MigrationJournalRestoreEntry",
    "ModelAsset",
    "ObservationBatch",
    "ObservationQuality",
    "ObservationSeries",
    "ObservationSource",
    "ObservationValue",
    "ProcessingConfig",
    "QuantityDefinition",
    "RecorderAudioConfig",
    "RecorderConfig",
    "RecorderProcessingConfig",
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
    "SlotBundleManifest",
    "SlotBundleModelRef",
    "SlotImageSpec",
    "SourceKind",
    "StationSeed",
    "StationSeedStation",
    "StationSettings",
    "StorageSettings",
    "StreamConfig",
    "SyncSettings",
    "TimeWindow",
    "UsbPortSelector",
    "UsbSerialSelector",
    "WebDAVConfig",
    "get_quantity",
    "is_catalogue_quantity_unit",
    "require_catalogue_quantity_unit",
    "validate_rclone_config",
]
