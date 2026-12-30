"""Pydantic schemas for structured JSONB payloads and service-boundary contracts.

This package validates:
- ``settings`` table sections (ADR-0023)
- Microphone profile configurations
- ``recordings.analysis_state`` entries
- Cross-service runtime payloads (e.g. Controller → Recorder)
- Detection detail contracts (e.g. BirdNET ``details`` JSONB)
- Cloud storage remote configurations

The names below are imported on first use, not with the package: central
applications import contract schemas (such as ``silvasonic.core.schemas.fleet``)
and must not load station-only schemas like ``silvasonic.core.schemas.settings``
when the package is entered (ADR-0058 §2.3).
"""

from importlib import import_module
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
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
    from .network import NetworkHelperContract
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
        SLOT_BUNDLE_KIND,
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
    from .update_channel import (
        DEFAULT_CHANNEL_VALIDITY_DAYS,
        MAX_CHANNEL_NOTE_LENGTH,
        UPDATE_CHANNEL_CONTRACT_VERSION,
        UPDATE_CHANNEL_KIND,
        UPDATE_CHANNEL_NAME_PATTERN,
        UPDATE_CHANNEL_NOTE_LANG_PATTERN,
        UpdateChannelBundle,
        UpdateChannelEnvelope,
        UpdateChannelPayload,
        UpdateChannelRollout,
        rollout_bucket,
        station_in_wave,
    )

__all__ = [
    "BARE_FILENAME_PATTERN",
    "DEFAULT_CHANNEL_VALIDITY_DAYS",
    "DEFAULT_SLOT_PLATFORM",
    "MAX_CHANNEL_NOTE_LENGTH",
    "MIGRATION_JOURNAL_CONTRACT_VERSION",
    "QUANTITIES",
    "QUANTITY_CATALOGUE",
    "SLOT_BUNDLE_CONTRACT_VERSION",
    "SLOT_BUNDLE_KIND",
    "SLOT_PLATFORM_PATTERN",
    "STATION_SEED_MAX_BYTES",
    "STATION_SEED_SCHEMA_VERSION",
    "UPDATE_CHANNEL_CONTRACT_VERSION",
    "UPDATE_CHANNEL_KIND",
    "UPDATE_CHANNEL_NAME_PATTERN",
    "UPDATE_CHANNEL_NOTE_LANG_PATTERN",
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
    "NetworkHelperContract",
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
    "UpdateChannelBundle",
    "UpdateChannelEnvelope",
    "UpdateChannelPayload",
    "UpdateChannelRollout",
    "UsbPortSelector",
    "UsbSerialSelector",
    "WebDAVConfig",
    "get_quantity",
    "is_catalogue_quantity_unit",
    "require_catalogue_quantity_unit",
    "rollout_bucket",
    "station_in_wave",
    "validate_rclone_config",
]

_HOME: dict[str, str] = {
    "AnalysisState": "silvasonic.core.schemas.analysis",
    "BatsAnalysisState": "silvasonic.core.schemas.bats",
    "BatsDetectionDetails": "silvasonic.core.schemas.bats",
    "BatsSettings": "silvasonic.core.schemas.bats",
    "BaseRcloneConfig": "silvasonic.core.schemas.cloud_sync",
    "DriveConfig": "silvasonic.core.schemas.cloud_sync",
    "S3Config": "silvasonic.core.schemas.cloud_sync",
    "SFTPConfig": "silvasonic.core.schemas.cloud_sync",
    "WebDAVConfig": "silvasonic.core.schemas.cloud_sync",
    "validate_rclone_config": "silvasonic.core.schemas.cloud_sync",
    "Aggregation": "silvasonic.core.schemas.environment",
    "FetchOutcome": "silvasonic.core.schemas.environment",
    "FetchRecord": "silvasonic.core.schemas.environment",
    "ObservationBatch": "silvasonic.core.schemas.environment",
    "ObservationQuality": "silvasonic.core.schemas.environment",
    "ObservationSeries": "silvasonic.core.schemas.environment",
    "ObservationSource": "silvasonic.core.schemas.environment",
    "ObservationValue": "silvasonic.core.schemas.environment",
    "SourceKind": "silvasonic.core.schemas.environment",
    "AudioConfig": "silvasonic.core.schemas.microphones",
    "MicrophoneProfile": "silvasonic.core.schemas.microphones",
    "ProcessingConfig": "silvasonic.core.schemas.microphones",
    "StreamConfig": "silvasonic.core.schemas.microphones",
    "BARE_FILENAME_PATTERN": "silvasonic.core.schemas.migration_journal",
    "MIGRATION_JOURNAL_CONTRACT_VERSION": "silvasonic.core.schemas.migration_journal",
    "MigrationJournal": "silvasonic.core.schemas.migration_journal",
    "MigrationJournalEntry": "silvasonic.core.schemas.migration_journal",
    "MigrationJournalMigrationEntry": "silvasonic.core.schemas.migration_journal",
    "MigrationJournalRestoreEntry": "silvasonic.core.schemas.migration_journal",
    "NetworkHelperContract": "silvasonic.core.schemas.network",
    "QUANTITIES": "silvasonic.core.schemas.quantities",
    "QUANTITY_CATALOGUE": "silvasonic.core.schemas.quantities",
    "QuantityDefinition": "silvasonic.core.schemas.quantities",
    "get_quantity": "silvasonic.core.schemas.quantities",
    "is_catalogue_quantity_unit": "silvasonic.core.schemas.quantities",
    "require_catalogue_quantity_unit": "silvasonic.core.schemas.quantities",
    "AlsaDeviceSelector": "silvasonic.core.schemas.recorder",
    "DeviceSelector": "silvasonic.core.schemas.recorder",
    "RecorderAudioConfig": "silvasonic.core.schemas.recorder",
    "RecorderConfig": "silvasonic.core.schemas.recorder",
    "RecorderProcessingConfig": "silvasonic.core.schemas.recorder",
    "RecorderStreamConfig": "silvasonic.core.schemas.recorder",
    "UsbPortSelector": "silvasonic.core.schemas.recorder",
    "UsbSerialSelector": "silvasonic.core.schemas.recorder",
    "ModelAsset": "silvasonic.core.schemas.release",
    "ReleaseArtifact": "silvasonic.core.schemas.release",
    "ReleaseManifest": "silvasonic.core.schemas.release",
    "ClockReanchor": "silvasonic.core.schemas.segment_journal",
    "SegmentFileEntry": "silvasonic.core.schemas.segment_journal",
    "SegmentFiles": "silvasonic.core.schemas.segment_journal",
    "SegmentJournalEntry": "silvasonic.core.schemas.segment_journal",
    "BirdnetSettings": "silvasonic.core.schemas.settings",
    "RecordingSettings": "silvasonic.core.schemas.settings",
    "StationSettings": "silvasonic.core.schemas.settings",
    "StorageSettings": "silvasonic.core.schemas.settings",
    "SyncSettings": "silvasonic.core.schemas.settings",
    "TimeWindow": "silvasonic.core.schemas.settings",
    "DEFAULT_SLOT_PLATFORM": "silvasonic.core.schemas.slot_bundle",
    "SLOT_BUNDLE_CONTRACT_VERSION": "silvasonic.core.schemas.slot_bundle",
    "SLOT_BUNDLE_KIND": "silvasonic.core.schemas.slot_bundle",
    "SLOT_PLATFORM_PATTERN": "silvasonic.core.schemas.slot_bundle",
    "SlotBundleManifest": "silvasonic.core.schemas.slot_bundle",
    "SlotBundleModelRef": "silvasonic.core.schemas.slot_bundle",
    "SlotImageSpec": "silvasonic.core.schemas.slot_bundle",
    "STATION_SEED_MAX_BYTES": "silvasonic.core.schemas.station_seed",
    "STATION_SEED_SCHEMA_VERSION": "silvasonic.core.schemas.station_seed",
    "StationSeed": "silvasonic.core.schemas.station_seed",
    "StationSeedStation": "silvasonic.core.schemas.station_seed",
    "HeartbeatPayload": "silvasonic.core.schemas.status",
    "RecorderState": "silvasonic.core.schemas.status",
    "RecorderStatus": "silvasonic.core.schemas.status",
    "RecorderStatusReason": "silvasonic.core.schemas.status",
    "DEFAULT_CHANNEL_VALIDITY_DAYS": "silvasonic.core.schemas.update_channel",
    "MAX_CHANNEL_NOTE_LENGTH": "silvasonic.core.schemas.update_channel",
    "UPDATE_CHANNEL_CONTRACT_VERSION": "silvasonic.core.schemas.update_channel",
    "UPDATE_CHANNEL_KIND": "silvasonic.core.schemas.update_channel",
    "UPDATE_CHANNEL_NAME_PATTERN": "silvasonic.core.schemas.update_channel",
    "UPDATE_CHANNEL_NOTE_LANG_PATTERN": "silvasonic.core.schemas.update_channel",
    "UpdateChannelBundle": "silvasonic.core.schemas.update_channel",
    "UpdateChannelEnvelope": "silvasonic.core.schemas.update_channel",
    "UpdateChannelPayload": "silvasonic.core.schemas.update_channel",
    "UpdateChannelRollout": "silvasonic.core.schemas.update_channel",
    "rollout_bucket": "silvasonic.core.schemas.update_channel",
    "station_in_wave": "silvasonic.core.schemas.update_channel",
}


def __getattr__(name: str) -> Any:
    """Import one of the package's names from its module when it is first asked for."""
    module = _HOME.get(name)
    if module is None:
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
    return getattr(import_module(module), name)


def __dir__() -> list[str]:
    """Expose every public re-export to interactive and static introspection."""
    return sorted({*globals(), *__all__})
