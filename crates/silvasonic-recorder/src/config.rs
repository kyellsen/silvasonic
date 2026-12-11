//! Native Recorder runtime configuration and environment contract (N-1).
//!
//! Production configuration comes strictly from one `recorder-config` JSON file
//! (`--config <path>`) plus `/etc/silvasonic/station.env` supplying exactly
//! `SILVASONIC_DATA_ROOT` and `SILVASONIC_RUNTIME_PATH`.
//!
//! Every other environment variable is strictly test/development-only
//! (`SILVASONIC_RECORDER_TEST_*` and `SILVASONIC_DEVELOPMENT_MODE`).

use crate::contracts::{OutputFormatKind, RecorderConfigDoc};
use std::env;
use std::path::{Path, PathBuf};

/// Production environment variable naming the station data root (`/var/lib/silvasonic`).
pub const ENV_DATA_ROOT: &str = "SILVASONIC_DATA_ROOT";

/// Production environment variable naming the runtime status root (`/run/silvasonic`).
pub const ENV_RUNTIME_PATH: &str = "SILVASONIC_RUNTIME_PATH";

/// Development-only toggle for human-readable console logs.
pub const ENV_DEVELOPMENT_MODE: &str = "SILVASONIC_DEVELOPMENT_MODE";

/// Test-only environment variables (`SILVASONIC_RECORDER_TEST_*`, N-1).
pub const ENV_TEST_MOCK_SOURCE: &str = "SILVASONIC_RECORDER_TEST_MOCK_SOURCE";
pub const ENV_TEST_MOCK_FILE: &str = "SILVASONIC_RECORDER_TEST_MOCK_FILE";
pub const ENV_TEST_FAST_MOCK: &str = "SILVASONIC_RECORDER_TEST_FAST_MOCK";
pub const ENV_TEST_WRITE_DELAY_MS: &str = "SILVASONIC_RECORDER_TEST_WRITE_DELAY_MS";
pub const ENV_TEST_SYSFS_ROOT: &str = "SILVASONIC_RECORDER_TEST_SYSFS_ROOT";
pub const ENV_TEST_POLL_INTERVAL_MS: &str = "SILVASONIC_RECORDER_TEST_POLL_INTERVAL_MS";
pub const ENV_TEST_BUSY_FILE: &str = "SILVASONIC_RECORDER_TEST_BUSY_FILE";
pub const ENV_TEST_STALL_FILE: &str = "SILVASONIC_RECORDER_TEST_STALL_FILE";
pub const ENV_TEST_CAPTURE_ERROR_FILE: &str = "SILVASONIC_RECORDER_TEST_CAPTURE_ERROR_FILE";
pub const ENV_TEST_EXIT_DEADLINE_MS: &str = "SILVASONIC_RECORDER_TEST_EXIT_DEADLINE_MS";
pub const ENV_TEST_ONESHOT_SEGMENTS: &str = "SILVASONIC_RECORDER_TEST_ONESHOT_SEGMENTS";
pub const ENV_TEST_SYNC_CHECK_DELAY_MS: &str = "SILVASONIC_RECORDER_TEST_SYNC_CHECK_DELAY_MS";

/// Default data root matching ADR-0042.
pub const DEFAULT_DATA_ROOT: &str = "/var/lib/silvasonic";

/// Default runtime status directory matching ADR-0041 / ADR-0042.
pub const DEFAULT_RUNTIME_PATH: &str = "/run/silvasonic";

/// Default config & device polling interval in milliseconds (N-4: 2 s).
pub const DEFAULT_POLL_INTERVAL_MS: u64 = 2_000;

/// Default total exit deadline in milliseconds (A-2: fits inside `TimeoutStopSec=45s`).
pub const DEFAULT_EXIT_DEADLINE_MS: u64 = 35_000;

/// Target sample rate for the processed analysis stream (ADR-0011).
pub const PROCESSED_SAMPLE_RATE_HZ: u32 = 48_000;

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum SampleFormat {
    S16LE,
    S24LE,
    S32LE,
}

impl SampleFormat {
    pub fn parse(s: &str) -> Result<Self, String> {
        match s.trim().to_ascii_uppercase().as_str() {
            "S16LE" => Ok(Self::S16LE),
            "S24LE" | "S24_3LE" => Ok(Self::S24LE),
            "S32LE" => Ok(Self::S32LE),
            other => Err(format!(
                "unsupported sample format: {other:?} (expected S16LE, S24LE, S24_3LE, or S32LE)"
            )),
        }
    }

    pub fn bits_per_sample(self) -> u32 {
        match self {
            Self::S16LE => 16,
            Self::S24LE => 24,
            Self::S32LE => 24, // FLAC standard max 24-bit for 32-bit padded USB audio
        }
    }

    pub fn wav_bits_per_sample(self) -> u16 {
        match self {
            Self::S16LE => 16,
            Self::S24LE => 24,
            Self::S32LE => 32,
        }
    }

    pub fn as_str(self) -> &'static str {
        match self {
            Self::S16LE => "S16LE",
            Self::S24LE => "S24LE",
            Self::S32LE => "S32LE",
        }
    }
}

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum OutputFormat {
    Flac,
    Wav,
}

impl OutputFormat {
    pub fn parse(s: &str) -> Result<Self, String> {
        match s.trim().to_ascii_lowercase().as_str() {
            "flac" => Ok(Self::Flac),
            "wav" => Ok(Self::Wav),
            other => Err(format!(
                "unsupported output format: {other:?} (expected flac or wav)"
            )),
        }
    }

    pub fn from_contract(kind: OutputFormatKind) -> Self {
        match kind {
            OutputFormatKind::Flac => Self::Flac,
            OutputFormatKind::Wav => Self::Wav,
        }
    }

    pub fn to_contract(self) -> OutputFormatKind {
        match self {
            Self::Flac => OutputFormatKind::Flac,
            Self::Wav => OutputFormatKind::Wav,
        }
    }

    pub fn extension(self) -> &'static str {
        match self {
            Self::Flac => "flac",
            Self::Wav => "wav",
        }
    }

    pub fn as_str(self) -> &'static str {
        self.extension()
    }
}

/// Test-only environment overrides (never set in production systemd units).
#[derive(Debug, Clone)]
pub struct TestOverrides {
    pub mock_source: bool,
    pub mock_file: Option<PathBuf>,
    pub fast_mock: bool,
    pub inject_write_delay_ms: u64,
    pub sysfs_root: Option<PathBuf>,
    pub poll_interval_ms: u64,
    pub busy_file: Option<PathBuf>,
    pub stall_file: Option<PathBuf>,
    pub capture_error_file: Option<PathBuf>,
    pub exit_deadline_ms: u64,
    pub oneshot_segments: Option<u64>,
    pub sync_check_delay_ms: u64,
}

impl Default for TestOverrides {
    fn default() -> Self {
        Self {
            mock_source: false,
            mock_file: None,
            fast_mock: false,
            inject_write_delay_ms: 0,
            sysfs_root: None,
            poll_interval_ms: DEFAULT_POLL_INTERVAL_MS,
            busy_file: None,
            stall_file: None,
            capture_error_file: None,
            exit_deadline_ms: DEFAULT_EXIT_DEADLINE_MS,
            oneshot_segments: None,
            sync_check_delay_ms: 0,
        }
    }
}

fn env_str(get_env: &impl Fn(&str) -> Option<String>, key: &str) -> Option<String> {
    get_env(key).filter(|v| !v.trim().is_empty())
}

fn env_bool(get_env: &impl Fn(&str) -> Option<String>, key: &str) -> bool {
    match get_env(key) {
        Some(v) => matches!(
            v.trim().to_ascii_lowercase().as_str(),
            "1" | "true" | "yes" | "on"
        ),
        None => false,
    }
}

fn env_u64(get_env: &impl Fn(&str) -> Option<String>, key: &str, default: u64) -> u64 {
    env_str(get_env, key)
        .and_then(|v| v.trim().parse::<u64>().ok())
        .unwrap_or(default)
}

impl TestOverrides {
    pub fn from_process_env() -> Self {
        Self::from_env(|k| env::var(k).ok())
    }

    pub fn from_env(get_env: impl Fn(&str) -> Option<String>) -> Self {
        let mock_file = env_str(&get_env, ENV_TEST_MOCK_FILE).map(PathBuf::from);
        let mock_source = env_bool(&get_env, ENV_TEST_MOCK_SOURCE) || mock_file.is_some();
        Self {
            mock_source,
            mock_file,
            fast_mock: env_bool(&get_env, ENV_TEST_FAST_MOCK),
            inject_write_delay_ms: env_u64(&get_env, ENV_TEST_WRITE_DELAY_MS, 0),
            sysfs_root: env_str(&get_env, ENV_TEST_SYSFS_ROOT).map(PathBuf::from),
            poll_interval_ms: env_u64(
                &get_env,
                ENV_TEST_POLL_INTERVAL_MS,
                DEFAULT_POLL_INTERVAL_MS,
            )
            .clamp(50, 60_000),
            busy_file: env_str(&get_env, ENV_TEST_BUSY_FILE).map(PathBuf::from),
            stall_file: env_str(&get_env, ENV_TEST_STALL_FILE).map(PathBuf::from),
            capture_error_file: env_str(&get_env, ENV_TEST_CAPTURE_ERROR_FILE).map(PathBuf::from),
            exit_deadline_ms: env_u64(
                &get_env,
                ENV_TEST_EXIT_DEADLINE_MS,
                DEFAULT_EXIT_DEADLINE_MS,
            )
            .clamp(100, 120_000),
            oneshot_segments: env_str(&get_env, ENV_TEST_ONESHOT_SEGMENTS)
                .and_then(|v| v.trim().parse::<u64>().ok()),
            sync_check_delay_ms: env_u64(&get_env, ENV_TEST_SYNC_CHECK_DELAY_MS, 0)
                .clamp(0, 60_000),
        }
    }
}

/// Station environment read from `/etc/silvasonic/station.env` (N-1).
#[derive(Debug, Clone)]
pub struct StationEnv {
    pub data_root: PathBuf,
    pub runtime_path: PathBuf,
    pub development_mode: bool,
}

impl StationEnv {
    pub fn from_process_env() -> Self {
        Self::from_env(|k| env::var(k).ok())
    }

    pub fn from_env(get_env: impl Fn(&str) -> Option<String>) -> Self {
        let data_root = env_str(&get_env, ENV_DATA_ROOT)
            .map(PathBuf::from)
            .unwrap_or_else(|| PathBuf::from(DEFAULT_DATA_ROOT));
        let runtime_path = env_str(&get_env, ENV_RUNTIME_PATH)
            .map(PathBuf::from)
            .unwrap_or_else(|| PathBuf::from(DEFAULT_RUNTIME_PATH));
        let development_mode = env_bool(&get_env, ENV_DEVELOPMENT_MODE);
        Self {
            data_root,
            runtime_path,
            development_mode,
        }
    }
}

/// Resolved execution parameters for one recording session of `pipeline.rs`.
#[derive(Debug, Clone)]
pub struct RecorderConfig {
    pub instance_id: String,
    pub runtime_path: Option<PathBuf>,
    pub heartbeat_interval_s: f64,

    pub device: String,
    pub mock_source: bool,
    pub mock_file: Option<PathBuf>,
    pub fast_mock: bool,
    pub workspace: PathBuf,

    pub sample_rate_hz: u32,
    pub capture_channels: u32,
    pub output_channels: u32,
    pub sample_format: SampleFormat,
    pub gain_db: f64,
    pub chunk_frames: usize,

    pub raw_enabled: bool,
    pub processed_enabled: bool,
    pub segment_duration_s: u32,
    pub output_format: OutputFormat,
    pub flac_compression_level: u32,
    pub ring_buffer_s: u32,
    pub stall_timeout_s: f64,

    pub exit_deadline_ms: u64,
    pub oneshot_segments: Option<u64>,
    pub inject_write_delay_ms: u64,
    pub busy_file: Option<PathBuf>,
    pub stall_file: Option<PathBuf>,
    pub capture_error_file: Option<PathBuf>,
}

impl Default for RecorderConfig {
    fn default() -> Self {
        Self {
            instance_id: "recorder".to_string(),
            runtime_path: None,
            heartbeat_interval_s: 10.0,
            device: "hw:0,0".to_string(),
            mock_source: false,
            mock_file: None,
            fast_mock: false,
            workspace: PathBuf::from("/var/lib/silvasonic/recorder/default"),
            sample_rate_hz: 48_000,
            capture_channels: 1,
            output_channels: 1,
            sample_format: SampleFormat::S16LE,
            gain_db: 0.0,
            chunk_frames: 4096,
            raw_enabled: true,
            processed_enabled: true,
            segment_duration_s: 10,
            output_format: OutputFormat::Flac,
            flac_compression_level: 5,
            ring_buffer_s: 25,
            stall_timeout_s: 10.0,
            exit_deadline_ms: DEFAULT_EXIT_DEADLINE_MS,
            oneshot_segments: None,
            inject_write_delay_ms: 0,
            busy_file: None,
            stall_file: None,
            capture_error_file: None,
        }
    }
}

impl RecorderConfig {
    /// Build a session `RecorderConfig` from a validated `recorder-config` contract document.
    pub fn from_contract_doc(
        doc: &RecorderConfigDoc,
        data_root: &Path,
        runtime_path: PathBuf,
        resolved_device: String,
        test_opts: &TestOverrides,
    ) -> Result<Self, String> {
        let sample_format = SampleFormat::parse(&doc.audio.sample_format)?;
        let workspace = data_root.join("recorder").join(&doc.workspace_name);
        let segment_duration_s = u32::try_from(doc.stream.segment_duration_s)
            .map_err(|_| "segment_duration_s exceeds u32 range".to_string())?;

        Ok(Self {
            instance_id: doc.instance_id.clone(),
            runtime_path: Some(runtime_path),
            heartbeat_interval_s: doc.heartbeat_interval_s,
            device: resolved_device,
            mock_source: test_opts.mock_source,
            mock_file: test_opts.mock_file.clone(),
            fast_mock: test_opts.fast_mock,
            workspace,
            sample_rate_hz: doc.audio.sample_rate_hz,
            capture_channels: doc.audio.channels,
            output_channels: doc.audio.channels,
            sample_format,
            gain_db: doc.processing.gain_db,
            chunk_frames: 4096,
            raw_enabled: doc.stream.raw_enabled,
            processed_enabled: doc.stream.processed_enabled,
            segment_duration_s,
            output_format: OutputFormat::from_contract(doc.output_format),
            flac_compression_level: doc.flac_compression_level,
            ring_buffer_s: doc.ring_buffer_s,
            stall_timeout_s: doc.stall_timeout_s,
            exit_deadline_ms: test_opts.exit_deadline_ms,
            oneshot_segments: test_opts.oneshot_segments,
            inject_write_delay_ms: test_opts.inject_write_delay_ms,
            busy_file: test_opts.busy_file.clone(),
            stall_file: test_opts.stall_file.clone(),
            capture_error_file: test_opts.capture_error_file.clone(),
        })
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::contracts::parse_recorder_config;

    #[test]
    fn station_env_reads_only_data_root_runtime_path_and_dev_mode() {
        let env_map = |k: &str| match k {
            "SILVASONIC_DATA_ROOT" => Some("/srv/silvasonic".to_string()),
            "SILVASONIC_RUNTIME_PATH" => Some("/run/custom".to_string()),
            "SILVASONIC_DEVELOPMENT_MODE" => Some("1".to_string()),
            _ => None,
        };
        let st = StationEnv::from_env(env_map);
        assert_eq!(st.data_root, PathBuf::from("/srv/silvasonic"));
        assert_eq!(st.runtime_path, PathBuf::from("/run/custom"));
        assert!(st.development_mode);
    }

    #[test]
    fn builds_recorder_config_from_contract_document() {
        let raw = r#"{
            "contract_version": 1,
            "revision": 4,
            "instance_id": "0869-0389-00000000CAFE",
            "profile_slug": "ultramic_384_evo",
            "workspace_name": "ultramic-384-evo-cafe",
            "device": {
                "kind": "usb_serial",
                "usb_vendor_id": "0869",
                "usb_product_id": "0389",
                "usb_serial": "00000000CAFE"
            },
            "audio": {"sample_rate_hz": 384000, "channels": 1, "sample_format": "S16LE"},
            "processing": {"gain_db": 12.0},
            "stream": {"raw_enabled": true, "processed_enabled": true, "segment_duration_s": 10},
            "output_format": "flac",
            "flac_compression_level": 5,
            "heartbeat_interval_s": 10.0,
            "ring_buffer_s": 25,
            "stall_timeout_s": 10.0
        }"#;
        let doc = parse_recorder_config(raw, Some("0869-0389-00000000CAFE")).unwrap();
        let cfg = RecorderConfig::from_contract_doc(
            &doc,
            Path::new("/var/lib/silvasonic"),
            PathBuf::from("/run/silvasonic"),
            "hw:2,0".to_string(),
            &TestOverrides::default(),
        )
        .unwrap();
        assert_eq!(
            cfg.workspace,
            PathBuf::from("/var/lib/silvasonic/recorder/ultramic-384-evo-cafe")
        );
        assert_eq!(cfg.device, "hw:2,0");
        assert_eq!(cfg.sample_rate_hz, 384_000);
        assert_eq!(cfg.output_format, OutputFormat::Flac);
        assert_eq!(cfg.stall_timeout_s, 10.0);
    }
}
