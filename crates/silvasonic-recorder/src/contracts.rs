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
    code: Option<&'static str>,
}

impl ContractError {
    pub fn new(msg: impl Into<String>) -> Self {
        Self {
            message: msg.into(),
            code: None,
        }
    }

    pub fn with_code(code: &'static str, msg: impl Into<String>) -> Self {
        Self {
            message: msg.into(),
            code: Some(code),
        }
    }

    pub fn code(&self) -> Option<&'static str> {
        self.code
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

fn default_health_status() -> String {
    "ok".to_string()
}

#[derive(Debug, Clone, Copy, PartialEq, Eq, PartialOrd, Ord, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum HealthComponent {
    Init,
    Main,
    Service,
    Database,
    DatabaseSchema,
    Recorder,
    DiskSpace,
    Controller,
    Reconciler,
    Recorders,
    DeviceScan,
    WorkerMarkers,
    StatusFiles,
    Processor,
    Indexer,
    Janitor,
    UploadWorker,
    Birdnet,
    Bats,
    Fleet,
}

impl HealthComponent {
    pub const ALL: &'static [Self] = &[
        Self::Init,
        Self::Main,
        Self::Service,
        Self::Database,
        Self::DatabaseSchema,
        Self::Recorder,
        Self::DiskSpace,
        Self::Controller,
        Self::Reconciler,
        Self::Recorders,
        Self::DeviceScan,
        Self::WorkerMarkers,
        Self::StatusFiles,
        Self::Processor,
        Self::Indexer,
        Self::Janitor,
        Self::UploadWorker,
        Self::Birdnet,
        Self::Bats,
        Self::Fleet,
    ];

    pub fn as_str(&self) -> &'static str {
        match self {
            Self::Init => "init",
            Self::Main => "main",
            Self::Service => "service",
            Self::Database => "database",
            Self::DatabaseSchema => "database_schema",
            Self::Recorder => "recorder",
            Self::DiskSpace => "disk_space",
            Self::Controller => "controller",
            Self::Reconciler => "reconciler",
            Self::Recorders => "recorders",
            Self::DeviceScan => "device_scan",
            Self::WorkerMarkers => "worker_markers",
            Self::StatusFiles => "status_files",
            Self::Processor => "processor",
            Self::Indexer => "indexer",
            Self::Janitor => "janitor",
            Self::UploadWorker => "upload_worker",
            Self::Birdnet => "birdnet",
            Self::Bats => "bats",
            Self::Fleet => "fleet",
        }
    }
}

#[derive(Debug, Clone, Copy, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum ComponentHealthState {
    Running,
    Idle,
    Starting,
    Stopped,
    Failed,
}

impl ComponentHealthState {
    pub const ALL: &'static [Self] = &[
        Self::Running,
        Self::Idle,
        Self::Starting,
        Self::Stopped,
        Self::Failed,
    ];

    pub fn as_str(&self) -> &'static str {
        match self {
            Self::Running => "running",
            Self::Idle => "idle",
            Self::Starting => "starting",
            Self::Stopped => "stopped",
            Self::Failed => "failed",
        }
    }
}

fn deserialize_tolerant_component_state<'de, D>(
    deserializer: D,
) -> Result<Option<ComponentHealthState>, D::Error>
where
    D: serde::Deserializer<'de>,
{
    let raw: Option<String> = Option::deserialize(deserializer)?;
    match raw {
        None => Ok(None),
        Some(text) if text.is_empty() => Err(serde::de::Error::custom(
            "ComponentHealth.state must not be an empty string",
        )),
        Some(text) => match text.as_str() {
            "running" => Ok(Some(ComponentHealthState::Running)),
            "idle" => Ok(Some(ComponentHealthState::Idle)),
            "starting" => Ok(Some(ComponentHealthState::Starting)),
            "stopped" => Ok(Some(ComponentHealthState::Stopped)),
            "failed" => Ok(Some(ComponentHealthState::Failed)),
            // Forward-tolerant reading within major version 1 (B-2): unknown
            // non-empty state words from a newer v1 minor release read as None.
            _ => Ok(None),
        },
    }
}

#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
pub struct ComponentHealth {
    pub healthy: bool,
    #[serde(default)]
    pub details: String,
    #[serde(default = "default_true")]
    pub required: bool,
    #[serde(
        default,
        skip_serializing_if = "Option::is_none",
        deserialize_with = "deserialize_tolerant_component_state"
    )]
    pub state: Option<ComponentHealthState>,
}

#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
pub struct ServiceHealth {
    #[serde(default = "default_health_status")]
    pub status: String,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub live: Option<bool>,
    #[serde(default)]
    pub components: BTreeMap<String, ComponentHealth>,
    #[serde(flatten, default)]
    pub extra: BTreeMap<String, Value>,
}

impl ServiceHealth {
    pub fn insert_component(&mut self, component: HealthComponent, entry: ComponentHealth) {
        self.components
            .insert(component.as_str().to_string(), entry);
    }
}

#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
pub struct AnalysisMeta {
    #[serde(default)]
    pub backlog_pending: u64,
    #[serde(default)]
    pub total_analyzed: u64,
    #[serde(default)]
    pub total_detections: u64,
    #[serde(default)]
    pub total_errors: u64,
    #[serde(default)]
    pub avg_inference_ms: f64,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub total_silent: Option<u64>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub total_skipped: Option<u64>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub windows_total: Option<u64>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub windows_active: Option<u64>,
}

#[derive(Debug, Clone, Default, PartialEq, Serialize, Deserialize)]
pub struct ServiceMeta {
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub analysis: Option<AnalysisMeta>,
    #[serde(flatten, default)]
    pub extra: BTreeMap<String, Value>,
}

impl ServiceMeta {
    pub fn get(&self, key: &str) -> Option<&Value> {
        self.extra.get(key)
    }

    pub fn insert(&mut self, key: String, value: Value) -> Option<Value> {
        self.extra.insert(key, value)
    }
}

impl std::ops::Index<&str> for ServiceMeta {
    type Output = Value;

    fn index(&self, key: &str) -> &Self::Output {
        &self.extra[key]
    }
}

#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
pub struct ServiceStatusDoc {
    #[serde(default = "default_contract_version")]
    pub contract_version: u64,
    pub service: String,
    pub instance_id: String,
    pub timestamp: f64,
    pub health: ServiceHealth,
    pub activity: String,
    pub meta: ServiceMeta,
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

#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
pub struct ClockReanchor {
    pub run_id: String,
    pub at_sequence: u64,
    pub offset_s: f64,
}

#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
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
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub clock_reanchor: Option<ClockReanchor>,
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

// ============================================================================
// Pattern and timestamp validators (no regex crate required)
// ============================================================================

/// Enforce `^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$` (matches `status_dir_name`).
pub fn is_valid_instance_id(id: &str) -> bool {
    let bytes = id.as_bytes();
    if bytes.is_empty() || bytes.len() > 128 {
        return false;
    }
    if !bytes[0].is_ascii_alphanumeric() {
        return false;
    }
    bytes[1..]
        .iter()
        .all(|&b| b.is_ascii_alphanumeric() || b == b'.' || b == b'_' || b == b'-')
}

/// Find the first character in a candidate instance ID that violates the pattern.
pub fn first_invalid_instance_id_char(candidate: &str) -> Option<char> {
    let mut chars = candidate.chars();
    let first = chars.next()?;
    if !first.is_ascii_alphanumeric() {
        return Some(first);
    }
    chars.find(|&c| !(c.is_ascii_alphanumeric() || c == '.' || c == '_' || c == '-'))
}

fn is_valid_profile_slug(slug: &str) -> bool {
    if slug.is_empty() || slug.len() > 100 {
        return false;
    }
    let mut prev_sep = true;
    for b in slug.bytes() {
        if b.is_ascii_lowercase() || b.is_ascii_digit() {
            prev_sep = false;
        } else if (b == b'-' || b == b'_') && !prev_sep {
            prev_sep = true;
        } else {
            return false;
        }
    }
    !prev_sep
}

fn is_valid_workspace_name(name: &str) -> bool {
    if name.is_empty() || name.len() > 128 {
        return false;
    }
    let mut prev_sep = true;
    for b in name.bytes() {
        if b.is_ascii_lowercase() || b.is_ascii_digit() {
            prev_sep = false;
        } else if b == b'-' && !prev_sep {
            prev_sep = true;
        } else {
            return false;
        }
    }
    !prev_sep
}

fn is_lower_hex_len(s: &str, expected_len: usize) -> bool {
    s.len() == expected_len
        && s.bytes()
            .all(|b| b.is_ascii_digit() || (b'a'..=b'f').contains(&b))
}

fn is_valid_usb_bus_path(path: &str) -> bool {
    let Some((bus, rest)) = path.split_once('-') else {
        return false;
    };
    if bus.is_empty() || !bus.bytes().all(|b| b.is_ascii_digit()) {
        return false;
    }
    if rest.is_empty() {
        return false;
    }
    rest.split('.')
        .all(|seg| !seg.is_empty() && seg.bytes().all(|b| b.is_ascii_digit()))
}

fn is_valid_alsa_device(dev: &str) -> bool {
    if dev.is_empty() || dev.len() > 64 {
        return false;
    }
    let (prefix, rest) = match dev.split_once(':') {
        Some((p, r)) => (p, Some(r)),
        None => (dev, None),
    };
    if !matches!(
        prefix,
        "hw" | "plughw" | "default" | "sysdefault" | "dsnoop"
    ) {
        return false;
    }
    match rest {
        None => true,
        Some(args) => {
            if args.is_empty() {
                return false;
            }
            args.split(',').all(|part| {
                !part.is_empty()
                    && part.bytes().all(|b| {
                        b.is_ascii_alphanumeric() || matches!(b, b'_' | b'.' | b'=' | b'-')
                    })
            })
        }
    }
}

fn check_major_version(
    root: &serde_json::Map<String, Value>,
    field: &str,
    supported_major: u64,
) -> Result<u64, ContractError> {
    let Some(val) = root.get(field) else {
        return Ok(1);
    };
    let Some(v) = val.as_u64() else {
        return Err(ContractError::new(format!(
            "{field} must be a positive integer"
        )));
    };
    if v < 1 {
        return Err(ContractError::new(format!("{field} must be >= 1, got {v}")));
    }
    if v > supported_major {
        return Err(ContractError::new(format!(
            "unsupported {field} {v} (supported major version: {supported_major})"
        )));
    }
    Ok(v)
}

pub fn parse_recorder_config(
    raw: &str,
    expected_instance_id: Option<&str>,
) -> Result<RecorderConfigDoc, ContractError> {
    let value: Value =
        serde_json::from_str(raw).map_err(|e| ContractError::new(format!("invalid JSON: {e}")))?;
    let obj = value
        .as_object()
        .ok_or_else(|| ContractError::new("recorder-config root must be a JSON object"))?;

    check_major_version(obj, "contract_version", RECORDER_CONFIG_SUPPORTED_MAJOR)?;

    let doc: RecorderConfigDoc = serde_json::from_value(value)
        .map_err(|e| ContractError::new(format!("recorder-config schema violation: {e}")))?;

    validate_recorder_config(&doc, expected_instance_id)?;
    Ok(doc)
}

pub fn validate_recorder_config(
    doc: &RecorderConfigDoc,
    expected_instance_id: Option<&str>,
) -> Result<(), ContractError> {
    if doc.contract_version < 1 || doc.contract_version > RECORDER_CONFIG_SUPPORTED_MAJOR {
        return Err(ContractError::new(format!(
            "unsupported contract_version {}",
            doc.contract_version
        )));
    }
    if doc.revision < 1 {
        return Err(ContractError::new("revision must be >= 1"));
    }
    if !is_valid_instance_id(&doc.instance_id) {
        return Err(ContractError::new(format!(
            "invalid instance_id '{}'",
            doc.instance_id
        )));
    }
    if let Some(expected) = expected_instance_id {
        if doc.instance_id != expected {
            return Err(ContractError::new(format!(
                "instance_id mismatch: config has '{}', expected '{}'",
                doc.instance_id, expected
            )));
        }
    }
    if !is_valid_profile_slug(&doc.profile_slug) {
        return Err(ContractError::new(format!(
            "invalid profile_slug '{}'",
            doc.profile_slug
        )));
    }
    if !is_valid_workspace_name(&doc.workspace_name) {
        return Err(ContractError::new(format!(
            "invalid workspace_name '{}'",
            doc.workspace_name
        )));
    }

    match &doc.device {
        DeviceSelector::UsbSerial(s) => {
            if !is_lower_hex_len(&s.usb_vendor_id, 4) {
                return Err(ContractError::new(format!(
                    "invalid usb_vendor_id '{}'",
                    s.usb_vendor_id
                )));
            }
            if !is_lower_hex_len(&s.usb_product_id, 4) {
                return Err(ContractError::new(format!(
                    "invalid usb_product_id '{}'",
                    s.usb_product_id
                )));
            }
            let serial_len = s.usb_serial.chars().count();
            if serial_len == 0 || serial_len > 128 {
                return Err(ContractError::new(
                    "usb_serial length must be between 1 and 128 characters",
                ));
            }
        }
        DeviceSelector::UsbPort(p) => {
            if !is_lower_hex_len(&p.usb_vendor_id, 4) {
                return Err(ContractError::new(format!(
                    "invalid usb_vendor_id '{}'",
                    p.usb_vendor_id
                )));
            }
            if !is_lower_hex_len(&p.usb_product_id, 4) {
                return Err(ContractError::new(format!(
                    "invalid usb_product_id '{}'",
                    p.usb_product_id
                )));
            }
            if !is_valid_usb_bus_path(&p.usb_bus_path) {
                return Err(ContractError::new(format!(
                    "invalid usb_bus_path '{}'",
                    p.usb_bus_path
                )));
            }
        }
        DeviceSelector::Alsa(a) => {
            if !is_valid_alsa_device(&a.alsa_device) {
                return Err(ContractError::new(format!(
                    "invalid alsa_device '{}'",
                    a.alsa_device
                )));
            }
        }
    }

    if doc.audio.sample_rate_hz == 0 {
        return Err(ContractError::new("audio.sample_rate_hz must be > 0"));
    }
    if doc.audio.channels == 0 {
        return Err(ContractError::new("audio.channels must be > 0"));
    }
    if !matches!(
        doc.audio.sample_format.as_str(),
        "S16LE" | "S24LE" | "S32LE"
    ) {
        return Err(ContractError::new(format!(
            "invalid audio.sample_format '{}'",
            doc.audio.sample_format
        )));
    }
    if !doc.processing.gain_db.is_finite() {
        return Err(ContractError::new("processing.gain_db must be finite"));
    }
    if !doc.stream.raw_enabled {
        return Err(ContractError::new(
            "stream.raw_enabled must be true (raw stream is always required)",
        ));
    }
    if doc.stream.segment_duration_s == 0 {
        return Err(ContractError::new("stream.segment_duration_s must be > 0"));
    }
    if u32::try_from(doc.stream.segment_duration_s).is_err() {
        return Err(ContractError::new(
            "stream.segment_duration_s exceeds u32 range",
        ));
    }
    if u64::from(doc.audio.sample_rate_hz)
        .checked_mul(doc.stream.segment_duration_s)
        .is_none()
    {
        return Err(ContractError::new(
            "audio.sample_rate_hz * stream.segment_duration_s overflows u64",
        ));
    }
    if (doc.audio.sample_rate_hz as usize)
        .checked_mul(doc.audio.channels as usize)
        .and_then(|v| v.checked_mul(doc.ring_buffer_s as usize))
        .is_none()
    {
        return Err(ContractError::new(
            "ring buffer sample capacity overflows usize",
        ));
    }
    if doc.flac_compression_level > 8 {
        return Err(ContractError::new(format!(
            "flac_compression_level must be in 0..=8, got {}",
            doc.flac_compression_level
        )));
    }
    if !doc.heartbeat_interval_s.is_finite() || !(1.0..=60.0).contains(&doc.heartbeat_interval_s) {
        return Err(ContractError::new(format!(
            "heartbeat_interval_s must be in 1.0..=60.0, got {}",
            doc.heartbeat_interval_s
        )));
    }
    if !(5..=60).contains(&doc.ring_buffer_s) {
        return Err(ContractError::new(format!(
            "ring_buffer_s must be in 5..=60, got {}",
            doc.ring_buffer_s
        )));
    }
    if !doc.stall_timeout_s.is_finite() || !(5.0..=30.0).contains(&doc.stall_timeout_s) {
        return Err(ContractError::new(format!(
            "stall_timeout_s must be in 5.0..=30.0, got {}",
            doc.stall_timeout_s
        )));
    }

    Ok(())
}

pub fn parse_service_status(raw: &str) -> Result<ServiceStatusDoc, ContractError> {
    let value: Value =
        serde_json::from_str(raw).map_err(|e| ContractError::new(format!("invalid JSON: {e}")))?;
    let obj = value
        .as_object()
        .ok_or_else(|| ContractError::new("service-status root must be a JSON object"))?;

    check_major_version(obj, "contract_version", SERVICE_STATUS_SUPPORTED_MAJOR)?;

    let doc: ServiceStatusDoc = serde_json::from_value(value)
        .map_err(|e| ContractError::new(format!("service-status schema violation: {e}")))?;

    validate_service_status(&doc)?;
    Ok(doc)
}

pub fn validate_service_status(doc: &ServiceStatusDoc) -> Result<(), ContractError> {
    if doc.contract_version < 1 || doc.contract_version > SERVICE_STATUS_SUPPORTED_MAJOR {
        return Err(ContractError::new(format!(
            "unsupported contract_version {}",
            doc.contract_version
        )));
    }
    if doc.service.is_empty() {
        return Err(ContractError::new("service must be non-empty"));
    }
    if doc.instance_id.is_empty() {
        return Err(ContractError::new("instance_id must be non-empty"));
    }
    if !doc.timestamp.is_finite() {
        return Err(ContractError::new("timestamp must be finite"));
    }
    if doc.health.status != "ok" && doc.health.status != "error" {
        return Err(ContractError::new(format!(
            "health.status must be 'ok' or 'error', got '{}'",
            doc.health.status
        )));
    }
    if doc.health.components.keys().any(|k| k.is_empty()) {
        return Err(ContractError::new(
            "health.components keys must be non-empty",
        ));
    }
    if let Some(analysis) = &doc.meta.analysis {
        if !analysis.avg_inference_ms.is_finite() || analysis.avg_inference_ms < 0.0 {
            return Err(ContractError::new(
                "meta.analysis.avg_inference_ms must be finite and >= 0",
            ));
        }
    }
    if let Some(interval) = doc.interval_s {
        if !interval.is_finite() || interval <= 0.0 {
            return Err(ContractError::new(format!(
                "interval_s must be > 0, got {interval}"
            )));
        }
    }
    if let Some(version) = &doc.version {
        if version.is_empty() {
            return Err(ContractError::new("version must be non-empty when present"));
        }
    }
    if let Some(rec) = &doc.recorder {
        if rec.start_count < 1 {
            return Err(ContractError::new("recorder.start_count must be >= 1"));
        }
        if let Some(rev) = rec.config_revision {
            if rev < 1 {
                return Err(ContractError::new(
                    "recorder.config_revision must be >= 1 when present",
                ));
            }
        }
        if let Some(ts) = &rec.last_segment_at {
            parse_rfc3339_utc_to_unix_ns(ts)?;
        }
        if let Some(level) = rec.level_dbfs {
            if !level.is_finite() {
                return Err(ContractError::new("recorder.level_dbfs must be finite"));
            }
        }
    }
    Ok(())
}

pub fn parse_segment_journal_entry(raw: &str) -> Result<SegmentJournalEntry, ContractError> {
    let value: Value =
        serde_json::from_str(raw).map_err(|e| ContractError::new(format!("invalid JSON: {e}")))?;
    let obj = value
        .as_object()
        .ok_or_else(|| ContractError::new("segment-journal line must be a JSON object"))?;

    check_major_version(obj, "v", SEGMENT_JOURNAL_SUPPORTED_MAJOR)?;

    let entry: SegmentJournalEntry = serde_json::from_value(value)
        .map_err(|e| ContractError::new(format!("segment-journal schema violation: {e}")))?;

    validate_segment_journal_entry(&entry)?;
    Ok(entry)
}

pub fn validate_segment_journal_entry(entry: &SegmentJournalEntry) -> Result<(), ContractError> {
    if entry.v < 1 || entry.v > SEGMENT_JOURNAL_SUPPORTED_MAJOR {
        return Err(ContractError::new(format!(
            "unsupported journal version {}",
            entry.v
        )));
    }
    let parsed_stem = parse_segment_stem(&entry.segment)?;
    if !is_lower_hex_len(&entry.run_id, 8) {
        return Err(ContractError::new(format!(
            "invalid run_id '{}'",
            entry.run_id
        )));
    }
    if parsed_stem.run_id != entry.run_id {
        return Err(ContractError::new(format!(
            "run_id '{}' does not match segment '{}'",
            entry.run_id, entry.segment
        )));
    }
    if parsed_stem.sequence != entry.sequence {
        return Err(ContractError::new(format!(
            "sequence {} does not match segment '{}'",
            entry.sequence, entry.segment
        )));
    }
    if parsed_stem.clock_synced != entry.clock_synced {
        return Err(ContractError::new(format!(
            "clock_synced {} does not match segment '{}'",
            entry.clock_synced, entry.segment
        )));
    }
    let started_ns = parse_rfc3339_utc_to_unix_ns(&entry.started_at)?;
    let stem_ns = parse_rfc3339_utc_to_unix_ns(&parsed_stem.started_at)?;
    let started_secs = started_ns.div_euclid(1_000_000_000);
    let stem_secs = stem_ns.div_euclid(1_000_000_000);
    if started_secs != stem_secs {
        return Err(ContractError::with_code(
            "started_at_mismatch",
            format!(
                "started_at '{}' (whole second {}) does not match segment '{}' timestamp '{}'",
                entry.started_at,
                format_unix_secs_rfc3339(started_secs as i64),
                entry.segment,
                parsed_stem.started_at
            ),
        ));
    }

    validate_segment_file_entry(&entry.files.raw, &entry.segment)?;
    if let Some(proc_file) = &entry.files.processed {
        validate_segment_file_entry(proc_file, &entry.segment)?;
    }
    if let Some(reanchor) = &entry.clock_reanchor {
        if !is_lower_hex_len(&reanchor.run_id, 8) {
            return Err(ContractError::new(format!(
                "invalid clock_reanchor.run_id '{}'",
                reanchor.run_id
            )));
        }
        if reanchor.at_sequence == 0 {
            return Err(ContractError::new(
                "clock_reanchor.at_sequence must be >= 1",
            ));
        }
        if !reanchor.offset_s.is_finite() {
            return Err(ContractError::new("clock_reanchor.offset_s must be finite"));
        }
        if !entry.clock_synced {
            return Err(ContractError::new(
                "clock_reanchor is only valid when clock_synced is true",
            ));
        }
        if reanchor.run_id != entry.run_id {
            return Err(ContractError::new(format!(
                "clock_reanchor.run_id '{}' does not match entry run_id '{}'",
                reanchor.run_id, entry.run_id
            )));
        }
        if reanchor.at_sequence != entry.sequence {
            return Err(ContractError::new(format!(
                "clock_reanchor.at_sequence {} does not match entry sequence {}",
                reanchor.at_sequence, entry.sequence
            )));
        }
    }
    Ok(())
}

fn validate_segment_file_entry(
    file: &SegmentFileEntry,
    expected_stem: &str,
) -> Result<(), ContractError> {
    let parsed = parse_segment_filename(&file.name)?;
    let stem = format_segment_stem(&parsed)?;
    if stem != expected_stem {
        return Err(ContractError::new(format!(
            "file name '{}' does not match segment stem '{}'",
            file.name, expected_stem
        )));
    }
    if file.sample_rate_hz == 0 {
        return Err(ContractError::new("file.sample_rate_hz must be > 0"));
    }
    if file.channels == 0 {
        return Err(ContractError::new("file.channels must be > 0"));
    }
    if file.frames == 0 {
        return Err(ContractError::new("file.frames must be >= 1"));
    }
    if file.size_bytes == 0 {
        return Err(ContractError::new("file.size_bytes must be >= 1"));
    }
    if !is_lower_hex_len(&file.sha256, 64) {
        return Err(ContractError::new(format!(
            "file.sha256 must be 64 lowercase hex characters, got '{}'",
            file.sha256
        )));
    }
    Ok(())
}

// ============================================================================
// Segment name grammar parser & formatter
// ============================================================================

pub fn parse_segment_stem(stem: &str) -> Result<ParsedSegmentName, ContractError> {
    if stem.is_empty() || stem.len() > 255 || stem.contains('/') || stem.contains('\\') {
        return Err(ContractError::new(format!("invalid segment stem '{stem}'")));
    }

    let (base, clock_synced) = match stem.strip_suffix("_unsynced") {
        Some(b) => (b, false),
        None => (stem, true),
    };

    let parts: Vec<&str> = base.split('_').collect();
    if parts.len() != 4 {
        return Err(ContractError::new(format!(
            "segment stem '{stem}' must have 4 underscore-separated parts (plus optional _unsynced)"
        )));
    }

    let started_at = parse_filename_timestamp_to_rfc3339(parts[0])?;

    let dur_str = parts[1].strip_suffix('s').ok_or_else(|| {
        ContractError::new(format!("duration part '{}' must end with 's'", parts[1]))
    })?;
    if dur_str.is_empty()
        || dur_str.starts_with('0')
        || !dur_str.bytes().all(|b| b.is_ascii_digit())
    {
        return Err(ContractError::new(format!(
            "invalid duration '{}' in segment '{stem}'",
            parts[1]
        )));
    }
    let duration_s: u64 = dur_str
        .parse()
        .map_err(|_| ContractError::new(format!("duration overflow in segment '{stem}'")))?;

    let run_id = parts[2];
    if !is_lower_hex_len(run_id, 8) {
        return Err(ContractError::new(format!(
            "invalid run_id '{run_id}' in segment '{stem}'"
        )));
    }

    let seq_str = parts[3];
    if seq_str.len() != 8 || !seq_str.bytes().all(|b| b.is_ascii_digit()) {
        return Err(ContractError::new(format!(
            "invalid 8-digit sequence '{seq_str}' in segment '{stem}'"
        )));
    }
    let sequence: u64 = seq_str
        .parse()
        .map_err(|_| ContractError::new(format!("sequence parse error in segment '{stem}'")))?;

    Ok(ParsedSegmentName {
        started_at,
        duration_s,
        run_id: run_id.to_string(),
        sequence,
        clock_synced,
        extension: None,
    })
}

pub fn parse_segment_filename(filename: &str) -> Result<ParsedSegmentName, ContractError> {
    if filename.is_empty()
        || filename.len() > 255
        || filename.contains('/')
        || filename.contains('\\')
    {
        return Err(ContractError::new(format!(
            "invalid segment filename '{filename}'"
        )));
    }

    let (stem, ext) = if let Some(s) = filename.strip_suffix(".flac") {
        (s, OutputFormatKind::Flac)
    } else if let Some(s) = filename.strip_suffix(".wav") {
        (s, OutputFormatKind::Wav)
    } else {
        return Err(ContractError::new(format!(
            "segment filename '{filename}' must end with .flac or .wav"
        )));
    };

    let mut parsed = parse_segment_stem(stem)?;
    parsed.extension = Some(ext);
    Ok(parsed)
}

pub fn format_segment_stem(parsed: &ParsedSegmentName) -> Result<String, ContractError> {
    if parsed.duration_s == 0 {
        return Err(ContractError::new("duration_s must be >= 1"));
    }
    if !is_lower_hex_len(&parsed.run_id, 8) {
        return Err(ContractError::new(format!(
            "invalid run_id '{}'",
            parsed.run_id
        )));
    }
    if parsed.sequence > 99_999_999 {
        return Err(ContractError::new(format!(
            "sequence {} exceeds 8 digits",
            parsed.sequence
        )));
    }
    let unix_ns = parse_rfc3339_utc_to_unix_ns(&parsed.started_at)?;
    let secs = unix_ns.div_euclid(1_000_000_000) as i64;
    let ts_filename = format_unix_secs_filename(secs);
    let suffix = if parsed.clock_synced { "" } else { "_unsynced" };
    Ok(format!(
        "{}_{}s_{}_{:08}{}",
        ts_filename, parsed.duration_s, parsed.run_id, parsed.sequence, suffix
    ))
}

pub fn format_segment_filename(
    parsed: &ParsedSegmentName,
    ext: OutputFormatKind,
) -> Result<String, ContractError> {
    let stem = format_segment_stem(parsed)?;
    Ok(format!("{stem}.{}", ext.as_str()))
}

// ============================================================================
// UTC calendar / RFC 3339 conversion helpers
// ============================================================================

fn parse_u32_exact(s: &str) -> Result<u32, ContractError> {
    if !s.bytes().all(|b| b.is_ascii_digit()) {
        return Err(ContractError::new(format!("expected digits, got '{s}'")));
    }
    s.parse::<u32>()
        .map_err(|_| ContractError::new(format!("integer overflow in '{s}'")))
}

fn is_leap_year(year: i64) -> bool {
    (year % 4 == 0 && year % 100 != 0) || (year % 400 == 0)
}

fn days_in_month(year: i64, month: u32) -> u32 {
    match month {
        1 | 3 | 5 | 7 | 8 | 10 | 12 => 31,
        4 | 6 | 9 | 11 => 30,
        2 => {
            if is_leap_year(year) {
                29
            } else {
                28
            }
        }
        _ => 0,
    }
}

/// Howard Hinnant's civil-to-days algorithm (Unix epoch 1970-01-01 = day 0).
fn days_from_civil(year: i64, month: u32, day: u32) -> i64 {
    let y = year - if month <= 2 { 1 } else { 0 };
    let era = y.div_euclid(400);
    let yoe = (y - era * 400) as u64;
    let m = month as u64;
    let d = day as u64;
    let doy = (153 * (if m > 2 { m - 3 } else { m + 9 }) + 2) / 5 + d - 1;
    let doe = yoe * 365 + yoe / 4 - yoe / 100 + doy;
    era * 146_097 + (doe as i64) - 719_468
}

/// Howard Hinnant's days-to-civil algorithm (Unix epoch 1970-01-01 = day 0).
fn civil_from_days(z: i64) -> (i64, u32, u32) {
    let z = z + 719_468;
    let era = z.div_euclid(146_097);
    let doe = (z - era * 146_097) as u64;
    let yoe = (doe - doe / 1460 + doe / 36524 - doe / 146_096) / 365;
    let y = (yoe as i64) + era * 400;
    let doy = doe - (365 * yoe + yoe / 4 - yoe / 100);
    let mp = (5 * doy + 2) / 153;
    let d = doy - (153 * mp + 2) / 5 + 1;
    let m = if mp < 10 { mp + 3 } else { mp - 9 };
    let year = y + if m <= 2 { 1 } else { 0 };
    (year, m as u32, d as u32)
}

fn validate_ymd_hms(
    year: i64,
    month: u32,
    day: u32,
    hour: u32,
    minute: u32,
    second: u32,
) -> Result<(), ContractError> {
    if !(1..=12).contains(&month) {
        return Err(ContractError::new(format!("invalid month {month}")));
    }
    let max_day = days_in_month(year, month);
    if day < 1 || day > max_day {
        return Err(ContractError::new(format!(
            "invalid day {day} for {year:04}-{month:02}"
        )));
    }
    if hour > 23 || minute > 59 || second > 59 {
        return Err(ContractError::new(format!(
            "invalid time {hour:02}:{minute:02}:{second:02}"
        )));
    }
    Ok(())
}

fn parse_filename_timestamp_to_rfc3339(ts: &str) -> Result<String, ContractError> {
    if !ts.is_ascii() {
        return Err(ContractError::new(format!(
            "invalid segment filename timestamp '{ts}'"
        )));
    }
    let bytes = ts.as_bytes();
    if bytes.len() != 20
        || bytes[4] != b'-'
        || bytes[7] != b'-'
        || bytes[10] != b'T'
        || bytes[13] != b'-'
        || bytes[16] != b'-'
        || bytes[19] != b'Z'
    {
        return Err(ContractError::new(format!(
            "invalid segment filename timestamp '{ts}'"
        )));
    }
    let year = parse_u32_exact(&ts[0..4])? as i64;
    let month = parse_u32_exact(&ts[5..7])?;
    let day = parse_u32_exact(&ts[8..10])?;
    let hour = parse_u32_exact(&ts[11..13])?;
    let minute = parse_u32_exact(&ts[14..16])?;
    let second = parse_u32_exact(&ts[17..19])?;
    validate_ymd_hms(year, month, day, hour, minute, second)?;
    Ok(format!(
        "{year:04}-{month:02}-{day:02}T{hour:02}:{minute:02}:{second:02}Z"
    ))
}

pub fn parse_rfc3339_utc_to_unix_ns(s: &str) -> Result<i128, ContractError> {
    if !s.is_ascii() {
        return Err(ContractError::new(format!(
            "invalid RFC 3339 timestamp '{s}'"
        )));
    }
    let bytes = s.as_bytes();
    if bytes.len() < 20
        || bytes[4] != b'-'
        || bytes[7] != b'-'
        || (bytes[10] != b'T' && bytes[10] != b't')
        || bytes[13] != b':'
        || bytes[16] != b':'
    {
        return Err(ContractError::new(format!(
            "invalid RFC 3339 timestamp '{s}'"
        )));
    }
    let year = parse_u32_exact(&s[0..4])? as i64;
    let month = parse_u32_exact(&s[5..7])?;
    let day = parse_u32_exact(&s[8..10])?;
    let hour = parse_u32_exact(&s[11..13])?;
    let minute = parse_u32_exact(&s[14..16])?;
    let second = parse_u32_exact(&s[17..19])?;
    validate_ymd_hms(year, month, day, hour, minute, second)?;

    let mut rest = &s[19..];
    let mut frac_ns: i128 = 0;
    if let Some(after_dot) = rest.strip_prefix('.') {
        let digits_len = after_dot.bytes().take_while(|b| b.is_ascii_digit()).count();
        if digits_len == 0 {
            return Err(ContractError::new(format!(
                "empty fractional seconds in '{s}'"
            )));
        }
        let frac_str = &after_dot[..digits_len];
        let mut scale: i128 = 100_000_000;
        for b in frac_str.bytes().take(9) {
            frac_ns += ((b - b'0') as i128) * scale;
            scale /= 10;
        }
        rest = &after_dot[digits_len..];
    }

    let offset_secs: i64 = if rest == "Z" || rest == "z" {
        0
    } else if rest.len() == 6
        && (rest.starts_with('+') || rest.starts_with('-'))
        && rest.as_bytes()[3] == b':'
    {
        let sign: i64 = if rest.starts_with('+') { 1 } else { -1 };
        let off_h = parse_u32_exact(&rest[1..3])? as i64;
        let off_m = parse_u32_exact(&rest[4..6])? as i64;
        if off_h > 23 || off_m > 59 {
            return Err(ContractError::new(format!(
                "invalid timezone offset in '{s}'"
            )));
        }
        sign * (off_h * 3600 + off_m * 60)
    } else {
        return Err(ContractError::new(format!(
            "missing or invalid timezone suffix in '{s}'"
        )));
    };

    let days = days_from_civil(year, month, day);
    let secs =
        days * 86_400 + (hour as i64) * 3600 + (minute as i64) * 60 + (second as i64) - offset_secs;
    Ok((secs as i128) * 1_000_000_000 + frac_ns)
}

pub fn format_unix_secs_rfc3339(secs: i64) -> String {
    let days = secs.div_euclid(86_400);
    let rem = secs.rem_euclid(86_400) as u32;
    let (year, month, day) = civil_from_days(days);
    let hour = rem / 3600;
    let minute = (rem % 3600) / 60;
    let second = rem % 60;
    format!("{year:04}-{month:02}-{day:02}T{hour:02}:{minute:02}:{second:02}Z")
}

pub fn format_unix_ns_rfc3339(unix_ns: i128) -> String {
    let secs = unix_ns.div_euclid(1_000_000_000) as i64;
    let sub_us = (unix_ns.rem_euclid(1_000_000_000) / 1_000) as u32;
    let days = secs.div_euclid(86_400);
    let rem = secs.rem_euclid(86_400) as u32;
    let (year, month, day) = civil_from_days(days);
    let hour = rem / 3600;
    let minute = (rem % 3600) / 60;
    let second = rem % 60;
    if sub_us == 0 {
        format!("{year:04}-{month:02}-{day:02}T{hour:02}:{minute:02}:{second:02}Z")
    } else {
        format!("{year:04}-{month:02}-{day:02}T{hour:02}:{minute:02}:{second:02}.{sub_us:06}Z")
    }
}

pub fn format_unix_secs_utc_date(secs: i64) -> String {
    let days = secs.div_euclid(86_400);
    let (year, month, day) = civil_from_days(days);
    format!("{year:04}-{month:02}-{day:02}")
}

fn format_unix_secs_filename(secs: i64) -> String {
    let days = secs.div_euclid(86_400);
    let rem = secs.rem_euclid(86_400) as u32;
    let (year, month, day) = civil_from_days(days);
    let hour = rem / 3600;
    let minute = (rem % 3600) / 60;
    let second = rem % 60;
    format!("{year:04}-{month:02}-{day:02}T{hour:02}-{minute:02}-{second:02}Z")
}
