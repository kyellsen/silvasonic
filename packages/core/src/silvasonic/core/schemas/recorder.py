"""Boundary schemas for the Recorder service (ADR-0016, ADR-0042).

``RecorderRuntimeConfig`` is the legacy container-era payload serialized into
``SILVASONIC_RECORDER_CONFIG_JSON``.  ``RecorderConfig`` is its own standalone
native configuration file written atomically by the Controller to
``<data_root>/config/recorder/<instance_id>.json`` and watched directly by the
udev-started Recorder unit without database or network access.
"""

from __future__ import annotations

from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, PositiveInt
from silvasonic.core.schemas.microphones import AudioConfig, ProcessingConfig, StreamConfig

#: Valid stable hardware/instance ID matching ``status_dir_name`` in ``runtime_status``.
INSTANCE_ID_PATTERN = r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$"

#: Valid microphone profile slug (ADR-0033).
PROFILE_SLUG_PATTERN = r"^[a-z0-9]+(?:[-_][a-z0-9]+)*$"

#: Valid microphone workspace directory name (lowercase alphanumeric + hyphens).
WORKSPACE_NAME_PATTERN = r"^[a-z0-9]+(?:-[a-z0-9]+)*$"

#: 4-digit lowercase hexadecimal USB vendor or product ID from sysfs.
USB_HEX_ID_PATTERN = r"^[0-9a-f]{4}$"

#: Linux sysfs USB bus path (e.g. ``1-1``, ``1-3.2``).
USB_BUS_PATH_PATTERN = r"^[0-9]+-[0-9]+(?:\.[0-9]+)*$"

#: Explicit ALSA capture device string (e.g. ``hw:0,0``, ``hw:CARD=r0,DEV=0``, ``dsnoop:...``).
ALSA_DEVICE_PATTERN = (
    r"^(?:hw|plughw|default|sysdefault|dsnoop)(?::[A-Za-z0-9_.=-]+(?:,[A-Za-z0-9_.=-]+)*)?$"
)

#: Local audio segment container format (B-1: FLAC is the station local default; WAV optional).
RecorderOutputFormat = Literal["flac", "wav"]

#: Supported PCM capture sample formats for native ALSA capture.
RecorderSampleFormat = Literal["S16LE", "S24LE", "S32LE"]


class RecorderRuntimeConfig(BaseModel):
    """Runtime config payload injected by the Controller (ADR-0016).

    The Controller serializes ``profile.config`` (JSONB) which contains
    exactly ``audio``, ``processing``, and ``stream`` sections.  This
    schema validates that payload at the Recorder's service boundary
    and guarantees a strong cross-service data contract.
    """

    audio: AudioConfig = Field(..., description="Hardware capture settings")
    processing: ProcessingConfig = Field(
        default_factory=ProcessingConfig, description="DSP settings"
    )
    stream: StreamConfig = Field(default_factory=StreamConfig, description="Output stream settings")


class RecorderAudioConfig(BaseModel):
    """Hardware capture settings read by the native Recorder (ADR-0042, B-4).

    Standalone contract section — does not reuse ``AudioConfig`` and omits
    profile-matching metadata (``match``) that the Recorder never reads.
    """

    sample_rate_hz: PositiveInt = Field(
        description="Target ALSA capture sample rate in Hz (e.g. 48000, 384000)",
    )
    channels: PositiveInt = Field(
        default=1,
        description="Number of audio capture channels (one channel per capsule by default)",
    )
    sample_format: RecorderSampleFormat = Field(
        default="S16LE",
        description="ALSA PCM capture sample format ('S16LE', 'S24LE', or 'S32LE')",
    )


class RecorderProcessingConfig(BaseModel):
    """Audio processing settings read by the native Recorder (ADR-0042, B-4)."""

    gain_db: float = Field(
        default=0.0,
        allow_inf_nan=False,
        description="Software gain in dB applied to the processed stream (0.0 disables gain)",
    )


class RecorderStreamConfig(BaseModel):
    """Output stream settings read by the native Recorder (ADR-0042, B-4).

    Standalone contract section — omits ``live_stream_enabled`` and imposes no
    60 s ceiling on ``segment_duration_s``.
    """

    raw_enabled: Literal[True] = Field(
        default=True,
        description=(
            "Native-rate raw stream under data/raw/; always enabled (ADR-0011 and "
            "segment-journal require files.raw, so false is rejected)"
        ),
    )
    processed_enabled: bool = Field(
        default=True,
        description="Whether to write the resampled 48 kHz processed stream under data/processed/",
    )
    segment_duration_s: PositiveInt = Field(
        default=10,
        description="Target segment rotation interval in seconds (positive integer, no upper cap)",
    )


class UsbSerialSelector(BaseModel):
    """Identify a USB microphone by vendor ID, product ID, and unique USB serial."""

    model_config = ConfigDict(extra="forbid")

    kind: Literal["usb_serial"] = Field(
        description="Match a USB audio card by vendor ID, product ID, and serial number",
    )
    usb_vendor_id: str = Field(
        pattern=USB_HEX_ID_PATTERN,
        description="4-digit lowercase hex USB vendor ID from sysfs",
    )
    usb_product_id: str = Field(
        pattern=USB_HEX_ID_PATTERN,
        description="4-digit lowercase hex USB product ID from sysfs",
    )
    usb_serial: str = Field(
        min_length=1,
        max_length=128,
        description="USB serial number reported by sysfs",
    )
    alsa_subdevice: int = Field(
        default=0,
        ge=0,
        description="ALSA PCM capture subdevice index on the matched card",
    )


class UsbPortSelector(BaseModel):
    """Identify a USB microphone without a unique serial by physical USB port path."""

    model_config = ConfigDict(extra="forbid")

    kind: Literal["usb_port"] = Field(
        description="Match a USB audio card by vendor ID, product ID, and sysfs bus path",
    )
    usb_vendor_id: str = Field(
        pattern=USB_HEX_ID_PATTERN,
        description="4-digit lowercase hex USB vendor ID from sysfs",
    )
    usb_product_id: str = Field(
        pattern=USB_HEX_ID_PATTERN,
        description="4-digit lowercase hex USB product ID from sysfs",
    )
    usb_bus_path: str = Field(
        pattern=USB_BUS_PATH_PATTERN,
        description="Linux sysfs USB bus path (e.g. '1-3.2')",
    )
    alsa_subdevice: int = Field(
        default=0,
        ge=0,
        description="ALSA PCM capture subdevice index on the matched card",
    )


class AlsaDeviceSelector(BaseModel):
    """Identify a capture device directly by its ALSA device string (tests or non-USB)."""

    model_config = ConfigDict(extra="forbid")

    kind: Literal["alsa"] = Field(
        description="Open an explicit ALSA PCM capture device string",
    )
    alsa_device: str = Field(
        min_length=1,
        max_length=64,
        pattern=ALSA_DEVICE_PATTERN,
        description="Explicit ALSA capture device string (e.g. 'hw:0,0', 'default')",
    )


#: Discriminated union describing how the Recorder locates its ALSA capture device.
DeviceSelector = Annotated[
    UsbSerialSelector | UsbPortSelector | AlsaDeviceSelector,
    Field(discriminator="kind"),
]


class RecorderConfig(BaseModel):
    """Native Recorder configuration file contract (ADR-0042, B-1 to B-4).

    Written atomically by the Controller to
    ``<data_root>/config/recorder/<instance_id>.json`` to enable or reconfigure
    recording, and removed to disable recording.  The Recorder waits in standby
    until both this file and its capture device are present and valid, ignores
    unknown fields within major version 1, and rejects values with a higher
    major ``contract_version`` or mismatched ``instance_id``.
    """

    contract_version: int = Field(
        default=1,
        ge=1,
        description=(
            "Major version of the recorder-config contract (absent means 1). "
            "Readers refuse only a higher major version."
        ),
    )
    revision: int = Field(
        ge=1,
        description=(
            "Monotonically increasing revision bumped on every Controller write; "
            "echoed in RecorderStatus.config_revision for correlation"
        ),
    )
    instance_id: str = Field(
        min_length=1,
        max_length=128,
        pattern=INSTANCE_ID_PATTERN,
        description=(
            "Opaque instance identifier that must equal the systemd unit instance %i; "
            "a mismatch causes the Recorder to reject the file"
        ),
    )
    profile_slug: str = Field(
        min_length=1,
        max_length=100,
        pattern=PROFILE_SLUG_PATTERN,
        description=(
            "Slug of the assigned microphone profile; echoed in RecorderStatus.profile_slug "
            "for correlation"
        ),
    )
    workspace_name: str = Field(
        min_length=1,
        max_length=128,
        pattern=WORKSPACE_NAME_PATTERN,
        description="Stable directory name under <data_root>/recorder/ owned by this microphone",
    )
    device: DeviceSelector = Field(
        description="Sole hardware selector used by the Recorder to locate its ALSA capture card",
    )
    audio: RecorderAudioConfig = Field(description="Hardware capture settings")
    processing: RecorderProcessingConfig = Field(
        default_factory=RecorderProcessingConfig,
        description="Audio processing settings",
    )
    stream: RecorderStreamConfig = Field(
        default_factory=RecorderStreamConfig,
        description="Output stream settings",
    )
    output_format: RecorderOutputFormat = Field(
        description=(
            "Required audio container format written to local segment files ('flac' or 'wav'); "
            "carries no default (B-1)"
        ),
    )
    flac_compression_level: int = Field(
        default=5,
        ge=0,
        le=8,
        description="FLAC compression level (0-8; applied when output_format is 'flac')",
    )
    heartbeat_interval_s: float = Field(
        default=10.0,
        ge=1.0,
        le=60.0,
        allow_inf_nan=False,
        description="Seconds between status.json updates",
    )
    ring_buffer_s: int = Field(
        default=25,
        ge=5,
        le=60,
        description="In-memory audio capture ring buffer depth in seconds",
    )
    stall_timeout_s: float = Field(
        default=10.0,
        ge=5.0,
        le=30.0,
        allow_inf_nan=False,
        description=(
            "Seconds without audio frames from the capture device after which the "
            "Recorder finalises the open segment and exits for a systemd restart (5-30 s)"
        ),
    )
