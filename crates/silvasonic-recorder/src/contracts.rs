//! Contract data models for `recorder-config`, `service-status`, and `segment-journal`.
//!
//! All shared contract types live in this single module and are parity-tested against
//! `contracts/{recorder-config,service-status,segment-journal}/schema.json` (fallback
//! for offline environments where `typify` cannot be fetched).

use serde::{Deserialize, Serialize};
use serde_json::Value;
use std::collections::BTreeMap;
use std::fmt;

/// Error returned when validating or parsing a contract document or identifier.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct ContractError {
    pub message: String,
}

impl ContractError {
    pub fn new(msg: impl Into<String>) -> Self {
        Self {
            message: msg.into(),
        }
    }
}

impl fmt::Display for ContractError {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        f.write_str(&self.message)
    }
}

impl std::error::Error for ContractError {}

// ============================================================================
// Contract 1: recorder-config (v1)
// ============================================================================

pub const RECORDER_CONFIG_SUPPORTED_MAJOR: u64 = 1;
pub const SERVICE_STATUS_SUPPORTED_MAJOR: u64 = 1;
pub const SEGMENT_JOURNAL_SUPPORTED_MAJOR: u64 = 1;

fn default_contract_version() -> u64 {
    1
}

fn default_channels() -> u32 {
    1
}

fn default_sample_format() -> String {
    "S16LE".to_string()
}

fn default_true() -> bool {
    true
}

fn default_segment_duration_s() -> u64 {
    10
}

fn default_flac_compression_level() -> u32 {
    5
}

fn default_heartbeat_interval_s() -> f64 {
    10.0
}

fn default_ring_buffer_s() -> u32 {
    25
}

fn default_stall_timeout_s() -> f64 {
    10.0
}

#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
pub struct RecorderConfigDoc {
    #[serde(default = "default_contract_version")]
    pub contract_version: u64,
    pub revision: u64,
    pub instance_id: String,
    pub profile_slug: String,
    pub workspace_name: String,
    pub device: DeviceSelector,
    pub audio: RecorderAudioConfig,
    #[serde(default)]
    pub processing: RecorderProcessingConfig,
    #[serde(default)]
    pub stream: RecorderStreamConfig,
    pub output_format: OutputFormatKind,
    #[serde(default = "default_flac_compression_level")]
    pub flac_compression_level: u32,
    #[serde(default = "default_heartbeat_interval_s")]
    pub heartbeat_interval_s: f64,
    #[serde(default = "default_ring_buffer_s")]
    pub ring_buffer_s: u32,
    #[serde(default = "default_stall_timeout_s")]
    pub stall_timeout_s: f64,
}

#[derive(Debug, Clone, Copy, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum OutputFormatKind {
    Flac,
    Wav,
}

impl OutputFormatKind {
    pub fn as_str(&self) -> &'static str {
        match self {
            Self::Flac => "flac",
            Self::Wav => "wav",
        }
    }
}

#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
#[serde(tag = "kind")]
pub enum DeviceSelector {
    #[serde(rename = "usb_serial")]
    UsbSerial(UsbSerialSelector),
    #[serde(rename = "usb_port")]
    UsbPort(UsbPortSelector),
    #[serde(rename = "alsa")]
    Alsa(AlsaDeviceSelector),
}

#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct UsbSerialSelector {
    pub usb_vendor_id: String,
    pub usb_product_id: String,
    pub usb_serial: String,
    #[serde(default)]
    pub alsa_subdevice: u32,
}

#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct UsbPortSelector {
    pub usb_vendor_id: String,
    pub usb_product_id: String,
    pub usb_bus_path: String,
    #[serde(default)]
    pub alsa_subdevice: u32,
}

#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct AlsaDeviceSelector {
    pub alsa_device: String,
}

#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
pub struct RecorderAudioConfig {
    pub sample_rate_hz: u32,
    #[serde(default = "default_channels")]
    pub channels: u32,
    #[serde(default = "default_sample_format")]
    pub sample_format: String,
}

#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
pub struct RecorderProcessingConfig {
    #[serde(default)]
    pub gain_db: f64,
}

impl Default for RecorderProcessingConfig {
    fn default() -> Self {
        Self { gain_db: 0.0 }
    }
}

#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
pub struct RecorderStreamConfig {
    #[serde(default = "default_true")]
    pub raw_enabled: bool,
    #[serde(default = "default_true")]
    pub processed_enabled: bool,
    #[serde(default = "default_segment_duration_s")]
    pub segment_duration_s: u64,
}

impl Default for RecorderStreamConfig {
    fn default() -> Self {
        Self {
            raw_enabled: true,
            processed_enabled: true,
            segment_duration_s: 10,
        }
    }
}

// ============================================================================
// Contract 2: service-status (v1)
// ============================================================================

#[derive(Debug, Clone, Copy, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum RecorderState {
    Standby,
    Recording,
    Stopped,
}

impl RecorderState {
    pub fn as_str(&self) -> &'static str {
        match self {
            Self::Standby => "standby",
            Self::Recording => "recording",
            Self::Stopped => "stopped",
        }
    }
}

#[derive(Debug, Clone, Copy, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum RecorderStatusReason {
    NoConfig,
    ConfigRejected,
    DeviceMissing,
    DeviceBusy,
    CaptureFailed,
    Stall,
    ConfigChanged,
    Signal,
    Crashed,
}

impl RecorderStatusReason {
    pub const ALL: &'static [Self] = &[
        Self::NoConfig,
        Self::ConfigRejected,
        Self::DeviceMissing,
        Self::DeviceBusy,
        Self::CaptureFailed,
        Self::Stall,
        Self::ConfigChanged,
        Self::Signal,
        Self::Crashed,
    ];

    pub fn as_str(&self) -> &'static str {
        match self {
            Self::NoConfig => "no_config",
            Self::ConfigRejected => "config_rejected",
            Self::DeviceMissing => "device_missing",
            Self::DeviceBusy => "device_busy",
            Self::CaptureFailed => "capture_failed",
            Self::Stall => "stall",
            Self::ConfigChanged => "config_changed",
            Self::Signal => "signal",
            Self::Crashed => "crashed",
        }
    }
}

#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
pub struct RecorderStatus {
    pub state: RecorderState,
    #[serde(default)]
    pub reason: Option<RecorderStatusReason>,
    #[serde(default)]
    pub detail: Option<String>,
    pub start_count: u64,
    pub frames_dropped: u64,
    pub segments_promoted: u64,
    #[serde(default)]
    pub config_revision: Option<u64>,
    #[serde(default)]
    pub profile_slug: Option<String>,
    #[serde(default)]
    pub clock_synchronized: Option<bool>,
    #[serde(default)]
    pub last_segment_at: Option<String>,
    #[serde(default)]
    pub level_dbfs: Option<f64>,
}

#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
pub struct ServiceStatusDoc {
    #[serde(default = "default_contract_version")]
    pub contract_version: u64,
    pub service: String,
    pub instance_id: String,
    pub timestamp: f64,
    pub health: BTreeMap<String, Value>,
    pub activity: String,
    pub meta: BTreeMap<String, Value>,
    #[serde(default)]
    pub interval_s: Option<f64>,
    #[serde(default)]
    pub version: Option<String>,
    #[serde(default)]
    pub recorder: Option<RecorderStatus>,
}

// ============================================================================
// Contract 3: segment-journal (v1)
// ============================================================================

#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
pub struct SegmentFileEntry {
    pub name: String,
    pub sample_rate_hz: u32,
    pub channels: u32,
    pub frames: u64,
    pub size_bytes: u64,
    pub sha256: String,
}

#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
pub struct SegmentFiles {
    pub raw: SegmentFileEntry,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub processed: Option<SegmentFileEntry>,
}

#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
pub struct SegmentJournalEntry {
    #[serde(default = "default_contract_version")]
    pub v: u64,
    pub segment: String,
    pub run_id: String,
    pub sequence: u64,
    pub started_at: String,
    pub clock_synced: bool,
    pub frames_lost_before: u64,
    pub files: SegmentFiles,
}

// ============================================================================
// Segment name grammar
// ============================================================================

#[derive(Debug, Clone, PartialEq, Eq)]
pub struct ParsedSegmentName {
    pub started_at: String,
    pub duration_s: u64,
    pub run_id: String,
    pub sequence: u64,
    pub clock_synced: bool,
    pub extension: Option<OutputFormatKind>,
}

pub fn is_valid_instance_id(_id: &str) -> bool {
    false
}

pub fn parse_recorder_config(
    _raw: &str,
    _expected_instance_id: Option<&str>,
) -> Result<RecorderConfigDoc, ContractError> {
    Err(ContractError::new("not implemented"))
}

pub fn parse_service_status(_raw: &str) -> Result<ServiceStatusDoc, ContractError> {
    Err(ContractError::new("not implemented"))
}

pub fn parse_segment_journal_entry(_raw: &str) -> Result<SegmentJournalEntry, ContractError> {
    Err(ContractError::new("not implemented"))
}

pub fn parse_segment_stem(_stem: &str) -> Result<ParsedSegmentName, ContractError> {
    Err(ContractError::new("not implemented"))
}

pub fn parse_segment_filename(_filename: &str) -> Result<ParsedSegmentName, ContractError> {
    Err(ContractError::new("not implemented"))
}

pub fn format_segment_stem(_parsed: &ParsedSegmentName) -> Result<String, ContractError> {
    Err(ContractError::new("not implemented"))
}

pub fn format_segment_filename(
    _parsed: &ParsedSegmentName,
    _ext: OutputFormatKind,
) -> Result<String, ContractError> {
    Err(ContractError::new("not implemented"))
}

pub fn parse_rfc3339_utc_to_unix_ns(_s: &str) -> Result<i128, ContractError> {
    Err(ContractError::new("not implemented"))
}

pub fn format_unix_secs_rfc3339(_secs: i64) -> String {
    String::new()
}
