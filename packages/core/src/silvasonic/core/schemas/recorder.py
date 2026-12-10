"""Boundary schemas for the Recorder service (ADR-0016, ADR-0042).

``RecorderRuntimeConfig`` is the legacy container-era payload serialized into
``SILVASONIC_RECORDER_CONFIG_JSON``.  ``RecorderConfig`` is the native
configuration file written by the Controller to
``/var/lib/silvasonic/config/recorder/<hardware_id>.json`` and read directly by
the udev-started Recorder unit without database or network access.
"""

from __future__ import annotations

from typing import Annotated, Literal, Self

from pydantic import BaseModel, ConfigDict, Field, model_validator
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

#: Local audio segment container format.
RecorderOutputFormat = Literal["wav", "flac"]

#: Minimum headroom (s) between one segment and the stall timeout (K-07).
STALL_LATENCY_MARGIN_S: float = 10.0

#: Maximum segment duration (s) that leaves >= 30 s headroom inside systemd WatchdogSec=90s.
MAX_SEGMENT_DURATION_S: int = 60

#: Hard ceiling (s) matching systemd WatchdogSec=90s on silvasonic-recorder@.service (ADR-0042).
SYSTEMD_WATCHDOG_S: float = 90.0


class RecorderStreamConfig(StreamConfig):
    """Stream settings for native RecorderConfig bounded to fit inside systemd WatchdogSec=90s."""

    segment_duration_s: int = Field(
        default=10,
        ge=1,
        le=MAX_SEGMENT_DURATION_S,
        description=(
            "File rotation interval in seconds (1-60 s; bounded so one segment plus stall "
            "headroom fits inside systemd WatchdogSec=90s)"
        ),
    )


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
    """Native Recorder configuration file contract (ADR-0042).

    Written atomically by the Controller to
    ``<data_root>/config/recorder/<instance_id>.json`` whenever an enrolled
    microphone's configuration changes.  The Recorder unit gates startup on
    ``ConditionPathExists=`` for this file and reads nothing else.
    """

    revision: int = Field(
        ge=1,
        description="Monotonically increasing revision bumped on every Controller write",
    )
    instance_id: str = Field(
        min_length=1,
        max_length=128,
        pattern=INSTANCE_ID_PATTERN,
        description="Stable hardware identifier (microphones.hardware_id)",
    )
    profile_slug: str = Field(
        min_length=1,
        max_length=100,
        pattern=PROFILE_SLUG_PATTERN,
        description="Slug of the assigned microphone profile",
    )
    workspace_name: str = Field(
        min_length=1,
        max_length=128,
        pattern=WORKSPACE_NAME_PATTERN,
        description="Stable directory name under <data_root>/recorder/ owned by this microphone",
    )
    device: DeviceSelector = Field(
        description="Hardware selector used to resolve the ALSA capture device on startup",
    )
    audio: AudioConfig = Field(description="Hardware capture settings")
    processing: ProcessingConfig = Field(
        default_factory=ProcessingConfig, description="DSP settings"
    )
    stream: RecorderStreamConfig = Field(
        default_factory=RecorderStreamConfig, description="Output stream settings"
    )
    output_format: RecorderOutputFormat = Field(
        default="wav",
        description="Audio container format written to local segment files",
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
    watchdog_stall_timeout_s: float = Field(
        default=60.0,
        ge=30.0,
        le=SYSTEMD_WATCHDOG_S,
        allow_inf_nan=False,
        description=(
            "Seconds without a segment promotion before declaring a capture stall "
            "(30-90 s, matching WatchdogSec=90s; must be >= stream.segment_duration_s + 10 s, K-07)"
        ),
    )
    log_startup_s: float = Field(
        default=300.0,
        ge=60.0,
        le=600.0,
        allow_inf_nan=False,
        description="Duration in seconds of per-segment startup logging phase",
    )
    log_summary_interval_s: float = Field(
        default=300.0,
        ge=60.0,
        le=3600.0,
        allow_inf_nan=False,
        description="Interval in seconds between steady-state summary log entries",
    )

    @model_validator(mode="after")
    def _watchdog_covers_segment(self) -> Self:
        """Ensure watchdog_stall_timeout_s covers one full segment plus latency margin (K-07)."""
        floor_s = self.stream.segment_duration_s + STALL_LATENCY_MARGIN_S
        if self.watchdog_stall_timeout_s < floor_s:
            msg = (
                f"watchdog_stall_timeout_s ({self.watchdog_stall_timeout_s}s) must be >= "
                f"stream.segment_duration_s + {STALL_LATENCY_MARGIN_S:g}s ({floor_s:g}s) "
                "to avoid K-07 stall-restart loops"
            )
            raise ValueError(msg)
        return self
