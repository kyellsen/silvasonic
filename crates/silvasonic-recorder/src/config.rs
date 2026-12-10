//! Recorder configuration parsed from `SILVASONIC_*` env vars and CLI flags.
//!
//! Mirrors `services/recorder/src/silvasonic/recorder/settings.py` and
//! `packages/core/src/silvasonic/core/schemas/recorder.py` so the binary is a
//! drop-in replacement for the Python+FFmpeg Recorder container and host unit.

use std::env;
use std::path::PathBuf;

use serde::Deserialize;
use serde_json::json;

use crate::logging;

/// Latency margin added on top of one segment duration when computing the
/// minimum watchdog stall timeout (matches `STALL_LATENCY_MARGIN_S` in Python).
pub const STALL_LATENCY_MARGIN_S: f64 = 10.0;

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

#[derive(Debug, Clone, Deserialize)]
struct RuntimeConfigJson {
    audio: RuntimeAudioJson,
    #[serde(default)]
    processing: RuntimeProcessingJson,
    #[serde(default)]
    stream: RuntimeStreamJson,
}

#[derive(Debug, Clone, Deserialize)]
struct RuntimeAudioJson {
    sample_rate_hz: u32,
    #[serde(default = "default_channels")]
    channels: u32,
    #[serde(default)]
    capture_channels: Option<u32>,
    #[serde(default = "default_sample_format")]
    sample_format: String,
}

#[derive(Debug, Clone, Deserialize)]
struct RuntimeProcessingJson {
    #[serde(default)]
    gain_db: f64,
    #[serde(default = "default_chunk_frames")]
    chunk_frames: usize,
}

impl Default for RuntimeProcessingJson {
    fn default() -> Self {
        Self {
            gain_db: 0.0,
            chunk_frames: default_chunk_frames(),
        }
    }
}

#[derive(Debug, Clone, Deserialize)]
struct RuntimeStreamJson {
    #[serde(default = "default_true")]
    raw_enabled: bool,
    #[serde(default = "default_true")]
    processed_enabled: bool,
    #[serde(default = "default_segment_duration_s")]
    segment_duration_s: u32,
    #[serde(default)]
    format: Option<String>,
}

impl Default for RuntimeStreamJson {
    fn default() -> Self {
        Self {
            raw_enabled: true,
            processed_enabled: true,
            segment_duration_s: default_segment_duration_s(),
            format: None,
        }
    }
}

fn default_channels() -> u32 {
    1
}
fn default_sample_format() -> String {
    "S16LE".to_string()
}
fn default_chunk_frames() -> usize {
    4096
}
fn default_true() -> bool {
    true
}
fn default_segment_duration_s() -> u32 {
    10
}

#[derive(Debug, Clone)]
pub struct RecorderConfig {
    pub instance_id: String,
    pub redis_url: Option<String>,
    pub runtime_path: Option<PathBuf>,
    pub development_mode: bool,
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

    pub health_host: String,
    pub health_port: u16,

    pub watchdog_max_restarts: u32,
    pub watchdog_check_interval_s: f64,
    pub watchdog_stall_timeout_s: f64,
    pub watchdog_base_backoff_s: f64,

    pub log_startup_s: f64,
    pub log_summary_interval_s: f64,

    pub oneshot_segments: Option<u64>,
    pub inject_write_delay_ms: u64,
    pub self_test: bool,
    pub show_version: bool,
    pub show_help: bool,
}

impl Default for RecorderConfig {
    fn default() -> Self {
        Self {
            instance_id: "recorder".to_string(),
            redis_url: Some("redis://localhost:6379/0".to_string()),
            runtime_path: None,
            development_mode: false,
            heartbeat_interval_s: 10.0,
            device: "hw:1,0".to_string(),
            mock_source: false,
            mock_file: None,
            fast_mock: false,
            workspace: PathBuf::from("/app/workspace"),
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
            health_host: "0.0.0.0".to_string(),
            health_port: 9500,
            watchdog_max_restarts: 5,
            watchdog_check_interval_s: 5.0,
            watchdog_stall_timeout_s: 60.0,
            watchdog_base_backoff_s: 2.0,
            log_startup_s: 300.0,
            log_summary_interval_s: 300.0,
            oneshot_segments: None,
            inject_write_delay_ms: 0,
            self_test: false,
            show_version: false,
            show_help: false,
        }
    }
}

fn map_str(get_env: &impl Fn(&str) -> Option<String>, key: &str) -> Option<String> {
    get_env(key).filter(|v| !v.trim().is_empty())
}

fn map_bool(get_env: &impl Fn(&str) -> Option<String>, key: &str, default: bool) -> bool {
    match get_env(key) {
        Some(v) => matches!(
            v.trim().to_ascii_lowercase().as_str(),
            "1" | "true" | "yes" | "on"
        ),
        None => default,
    }
}

fn map_f64(get_env: &impl Fn(&str) -> Option<String>, key: &str, default: f64) -> f64 {
    map_str(get_env, key)
        .and_then(|v| v.parse::<f64>().ok())
        .filter(|v| v.is_finite())
        .unwrap_or(default)
}

fn map_u32(get_env: &impl Fn(&str) -> Option<String>, key: &str, default: u32) -> u32 {
    map_str(get_env, key)
        .and_then(|v| v.parse::<u32>().ok())
        .unwrap_or(default)
}

fn map_u64(get_env: &impl Fn(&str) -> Option<String>, key: &str, default: u64) -> u64 {
    map_str(get_env, key)
        .and_then(|v| v.parse::<u64>().ok())
        .unwrap_or(default)
}

impl RecorderConfig {
    /// Load configuration from `SILVASONIC_*` environment variables and CLI args.
    pub fn load_from_env_and_args(args: &[String]) -> Result<Self, String> {
        let cfg = Self::load_with_env(args, |k| env::var(k).ok())?;
        logging::init(cfg.development_mode);
        Ok(cfg)
    }

    /// Pure configuration loader accepting an injectable env lookup (thread-safe in tests).
    #[allow(clippy::field_reassign_with_default)]
    pub fn load_with_env(
        args: &[String],
        get_env: impl Fn(&str) -> Option<String>,
    ) -> Result<Self, String> {
        let mut cfg = Self::default();

        cfg.development_mode = map_bool(&get_env, "SILVASONIC_DEVELOPMENT_MODE", false);

        if let Some(v) = map_str(&get_env, "SILVASONIC_INSTANCE_ID") {
            cfg.instance_id = v;
        }
        if let Some(v) = get_env("SILVASONIC_REDIS_URL") {
            let trimmed = v.trim();
            cfg.redis_url = if trimmed.is_empty() {
                None
            } else {
                Some(trimmed.to_string())
            };
        }
        if let Some(v) = map_str(&get_env, "SILVASONIC_RUNTIME_PATH") {
            cfg.runtime_path = Some(PathBuf::from(v));
        }
        cfg.heartbeat_interval_s =
            map_f64(&get_env, "SILVASONIC_HEARTBEAT_INTERVAL_S", 10.0).clamp(1.0, 86_400.0);

        if let Some(v) = map_str(&get_env, "SILVASONIC_RECORDER_DEVICE") {
            cfg.device = v;
        }
        cfg.mock_source = map_bool(&get_env, "SILVASONIC_RECORDER_MOCK_SOURCE", false);
        if let Some(v) = map_str(&get_env, "SILVASONIC_RECORDER_MOCK_FILE") {
            cfg.mock_file = Some(PathBuf::from(v));
        }
        if let Some(v) = map_str(&get_env, "SILVASONIC_RECORDER_WORKSPACE") {
            cfg.workspace = PathBuf::from(v);
        }
        if let Some(v) = map_str(&get_env, "SILVASONIC_RECORDER_HOST") {
            cfg.health_host = v;
        }
        cfg.health_port =
            map_u32(&get_env, "SILVASONIC_RECORDER_PORT", 9500).min(u32::from(u16::MAX)) as u16;
        cfg.flac_compression_level = map_u32(&get_env, "SILVASONIC_RECORDER_FLAC_LEVEL", 5).min(8);
        cfg.ring_buffer_s = map_u32(&get_env, "SILVASONIC_RECORDER_RING_BUFFER_S", 25).clamp(5, 60);

        cfg.watchdog_max_restarts =
            map_u32(&get_env, "SILVASONIC_RECORDER_WATCHDOG_MAX_RESTARTS", 5).max(1);
        cfg.watchdog_check_interval_s = map_f64(
            &get_env,
            "SILVASONIC_RECORDER_WATCHDOG_CHECK_INTERVAL_S",
            5.0,
        )
        .clamp(0.1, 60.0);
        cfg.watchdog_stall_timeout_s = map_f64(
            &get_env,
            "SILVASONIC_RECORDER_WATCHDOG_STALL_TIMEOUT_S",
            60.0,
        )
        .clamp(1.0, 3_600.0);
        cfg.watchdog_base_backoff_s =
            map_f64(&get_env, "SILVASONIC_RECORDER_WATCHDOG_BASE_BACKOFF_S", 2.0)
                .clamp(0.05, 300.0);

        cfg.log_startup_s =
            map_f64(&get_env, "SILVASONIC_RECORDER_LOG_STARTUP_S", 300.0).clamp(0.0, 86_400.0);
        cfg.log_summary_interval_s = map_f64(
            &get_env,
            "SILVASONIC_RECORDER_LOG_SUMMARY_INTERVAL_S",
            300.0,
        )
        .clamp(1.0, 86_400.0);
        cfg.inject_write_delay_ms = map_u64(&get_env, "SILVASONIC_RECORDER_TEST_WRITE_DELAY_MS", 0);

        let mut config_json = map_str(&get_env, "SILVASONIC_RECORDER_CONFIG_JSON");
        let env_format_override = map_str(&get_env, "SILVASONIC_RECORDER_FORMAT");
        let mut cli_format_override: Option<String> = None;

        // Parse CLI flags (override env vars)
        let mut i = 1;
        while i < args.len() {
            match args[i].as_str() {
                "-V" | "--version" => cfg.show_version = true,
                "-h" | "--help" => cfg.show_help = true,
                "--self-test" => cfg.self_test = true,
                "--mock-source" => cfg.mock_source = true,
                "--fast-mock" => cfg.fast_mock = true,
                "--format" => {
                    i += 1;
                    cli_format_override = Some(
                        args.get(i)
                            .ok_or("--format requires an argument (flac|wav)")?
                            .clone(),
                    );
                }
                "--device" => {
                    i += 1;
                    cfg.device = args.get(i).ok_or("--device requires an argument")?.clone();
                }
                "--workspace" => {
                    i += 1;
                    cfg.workspace =
                        PathBuf::from(args.get(i).ok_or("--workspace requires an argument")?);
                }
                "--config-json" => {
                    i += 1;
                    config_json = Some(
                        args.get(i)
                            .ok_or("--config-json requires an argument")?
                            .clone(),
                    );
                }
                "--mock-file" => {
                    i += 1;
                    cfg.mock_file = Some(PathBuf::from(
                        args.get(i).ok_or("--mock-file requires an argument")?,
                    ));
                    cfg.mock_source = true;
                }
                "--oneshot-segments" => {
                    i += 1;
                    let raw = args
                        .get(i)
                        .ok_or("--oneshot-segments requires an integer")?;
                    cfg.oneshot_segments = Some(
                        raw.parse::<u64>()
                            .map_err(|_| format!("invalid --oneshot-segments: {raw}"))?,
                    );
                }
                "--inject-write-delay-ms" => {
                    i += 1;
                    let raw = args
                        .get(i)
                        .ok_or("--inject-write-delay-ms requires an integer")?;
                    cfg.inject_write_delay_ms = raw
                        .parse::<u64>()
                        .map_err(|_| format!("invalid --inject-write-delay-ms: {raw}"))?;
                }
                other => {
                    return Err(format!("unknown argument: {other}"));
                }
            }
            i += 1;
        }

        if let Some(raw_json) = config_json {
            cfg.apply_runtime_json(&raw_json)?;
        }

        if let Some(fmt) = cli_format_override.or(env_format_override) {
            cfg.output_format = OutputFormat::parse(&fmt)?;
        }

        // Keep stall timeout longer than one segment + margin (K-07)
        let floor_s = f64::from(cfg.segment_duration_s) + STALL_LATENCY_MARGIN_S;
        if cfg.watchdog_stall_timeout_s < floor_s {
            logging::warning(
                "settings.stall_timeout_raised",
                &[
                    ("configured_s", json!(cfg.watchdog_stall_timeout_s)),
                    ("effective_s", json!(floor_s)),
                    ("segment_duration_s", json!(cfg.segment_duration_s)),
                ],
            );
            cfg.watchdog_stall_timeout_s = floor_s;
        }

        Ok(cfg)
    }

    pub fn apply_runtime_json(&mut self, raw_json: &str) -> Result<(), String> {
        let parsed = serde_json::from_str::<RuntimeConfigJson>(raw_json)
            .map_err(|err| format!("invalid SILVASONIC_RECORDER_CONFIG_JSON: {err}"))?;
        let sample_format = SampleFormat::parse(&parsed.audio.sample_format)?;
        let output_format = match parsed.stream.format {
            Some(ref fmt) => Some(OutputFormat::parse(fmt)?),
            None => None,
        };
        self.sample_rate_hz = parsed.audio.sample_rate_hz.max(8_000);
        self.output_channels = parsed.audio.channels.max(1);
        self.capture_channels = parsed
            .audio
            .capture_channels
            .unwrap_or(self.output_channels)
            .max(self.output_channels);
        self.sample_format = sample_format;
        self.gain_db = parsed.processing.gain_db;
        self.chunk_frames = parsed.processing.chunk_frames.max(256);
        self.raw_enabled = parsed.stream.raw_enabled;
        self.processed_enabled = parsed.stream.processed_enabled;
        self.segment_duration_s = parsed.stream.segment_duration_s.max(1);
        if let Some(fmt) = output_format {
            self.output_format = fmt;
        }
        Ok(())
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn parses_rode_mono_downmix_config() {
        let mut cfg = RecorderConfig::default();
        cfg.apply_runtime_json(
            r#"{
                "audio": {"sample_rate_hz": 48000, "channels": 1, "capture_channels": 2, "sample_format": "S16LE"},
                "processing": {"gain_db": 0.0, "chunk_frames": 4096},
                "stream": {"raw_enabled": true, "processed_enabled": false, "segment_duration_s": 30}
            }"#,
        )
        .expect("valid rode config");
        assert_eq!(cfg.sample_rate_hz, 48_000);
        assert_eq!(cfg.capture_channels, 2);
        assert_eq!(cfg.output_channels, 1);
        assert_eq!(cfg.segment_duration_s, 30);
        assert_eq!(cfg.output_format, OutputFormat::Flac);
    }

    #[test]
    fn parses_wav_format_override() {
        let mut cfg = RecorderConfig::default();
        cfg.apply_runtime_json(
            r#"{
                "audio": {"sample_rate_hz": 384000, "channels": 1, "sample_format": "S16LE"},
                "stream": {"raw_enabled": true, "processed_enabled": true, "segment_duration_s": 10, "format": "wav"}
            }"#,
        )
        .expect("valid wav config");
        assert_eq!(cfg.output_format, OutputFormat::Wav);
        assert_eq!(cfg.capture_channels, 1);
        assert_eq!(cfg.output_channels, 1);
    }

    #[test]
    fn clamps_capture_channels_to_at_least_output_channels() {
        let mut cfg = RecorderConfig::default();
        cfg.apply_runtime_json(
            r#"{"audio": {"sample_rate_hz": 48000, "channels": 2, "capture_channels": 1}}"#,
        )
        .expect("valid channels config");
        assert_eq!(cfg.output_channels, 2);
        assert_eq!(cfg.capture_channels, 2);
    }

    #[test]
    fn load_with_env_enforces_k07_stall_floor_cli_overrides_and_watchdog_env() {
        let env_map = |k: &str| -> Option<String> {
            match k {
                "SILVASONIC_RECORDER_WATCHDOG_STALL_TIMEOUT_S" => Some("15".to_string()),
                "SILVASONIC_RECORDER_WATCHDOG_MAX_RESTARTS" => Some("9".to_string()),
                "SILVASONIC_RECORDER_FORMAT" => Some("wav".to_string()),
                "SILVASONIC_RECORDER_CONFIG_JSON" => Some(
                    r#"{"audio":{"sample_rate_hz":48000,"channels":1},"stream":{"segment_duration_s":30,"format":"flac"}}"#
                        .to_string(),
                ),
                "SILVASONIC_REDIS_URL" => Some("".to_string()),
                _ => None,
            }
        };

        let args = vec!["silvasonic-recorder".to_string()];
        let cfg = RecorderConfig::load_with_env(&args, env_map).expect("load");
        // K-07 floor: 30 s segment + 10 s margin = 40 s > configured 15 s
        assert_eq!(cfg.watchdog_stall_timeout_s, 40.0);
        assert_eq!(cfg.watchdog_max_restarts, 9);
        // Env format override wins over JSON format
        assert_eq!(cfg.output_format, OutputFormat::Wav);
        assert_eq!(cfg.redis_url, None);

        // CLI --format overrides env format
        let cli_args = vec![
            "silvasonic-recorder".to_string(),
            "--format".to_string(),
            "flac".to_string(),
            "--oneshot-segments".to_string(),
            "3".to_string(),
        ];
        let cfg_cli = RecorderConfig::load_with_env(&cli_args, env_map).expect("load cli");
        assert_eq!(cfg_cli.output_format, OutputFormat::Flac);
        assert_eq!(cfg_cli.oneshot_segments, Some(3));

        // Unknown CLI flag errors cleanly
        let bad = vec!["silvasonic-recorder".to_string(), "--bogus".to_string()];
        assert!(RecorderConfig::load_with_env(&bad, |_| None).is_err());
    }

    #[test]
    fn defaults_enable_both_streams_allow_long_heartbeat_and_reject_invalid_config() {
        let defaults = RecorderConfig::default();
        assert!(defaults.raw_enabled);
        assert!(defaults.processed_enabled);

        // Long heartbeat interval (e.g. 3600s in health-reconciliation system test) is preserved
        let valid_env = |k: &str| -> Option<String> {
            match k {
                "SILVASONIC_HEARTBEAT_INTERVAL_S" => Some("3600".to_string()),
                _ => None,
            }
        };
        let args = vec!["silvasonic-recorder".to_string()];
        let cfg = RecorderConfig::load_with_env(&args, valid_env).expect("load valid");
        assert_eq!(cfg.heartbeat_interval_s, 3600.0);
        assert!(cfg.raw_enabled);
        assert!(cfg.processed_enabled);
        assert_eq!(cfg.sample_rate_hz, 48_000);

        // Invalid JSON MUST fail startup rather than silently recording at 48 kHz defaults (A1-F8)
        let bad_json_env = |k: &str| -> Option<String> {
            match k {
                "SILVASONIC_RECORDER_CONFIG_JSON" => Some("{not-valid-json".to_string()),
                _ => None,
            }
        };
        let err = RecorderConfig::load_with_env(&args, bad_json_env)
            .expect_err("invalid SILVASONIC_RECORDER_CONFIG_JSON must fail startup");
        assert!(
            err.contains("JSON") || err.contains("config"),
            "expected clear JSON error, got: {err}"
        );

        // Unknown sample format MUST fail startup rather than silently defaulting to S16LE (A1-F8)
        let bad_fmt_env = |k: &str| -> Option<String> {
            match k {
                "SILVASONIC_RECORDER_CONFIG_JSON" => Some(
                    r#"{"audio":{"sample_rate_hz":384000,"channels":1,"sample_format":"FLOAT32"}}"#
                        .to_string(),
                ),
                _ => None,
            }
        };
        let fmt_err = RecorderConfig::load_with_env(&args, bad_fmt_env)
            .expect_err("unknown sample_format must fail startup");
        assert!(
            fmt_err.contains("FLOAT32")
                || fmt_err.contains("sample_format")
                || fmt_err.contains("sample format"),
            "expected clear sample format error, got: {fmt_err}"
        );

        // Unknown output format MUST fail startup rather than silently defaulting to flac
        let bad_out_env = |k: &str| -> Option<String> {
            match k {
                "SILVASONIC_RECORDER_FORMAT" => Some("mp3".to_string()),
                _ => None,
            }
        };
        assert!(
            RecorderConfig::load_with_env(&args, bad_out_env).is_err(),
            "unknown output format must fail startup"
        );

        // Absurd/non-finite backoff values must be bounded safely (A1-F12)
        for bad_backoff in ["1e308", "inf", "NaN", "-5"] {
            let env = |k: &str| -> Option<String> {
                if k == "SILVASONIC_RECORDER_WATCHDOG_BASE_BACKOFF_S" {
                    Some(bad_backoff.to_string())
                } else {
                    None
                }
            };
            let bounded = RecorderConfig::load_with_env(&args, env).expect("bounded backoff");
            assert!(
                bounded.watchdog_base_backoff_s.is_finite()
                    && (0.05..=300.0).contains(&bounded.watchdog_base_backoff_s),
                "backoff for {bad_backoff:?} must be bounded to [0.05, 300], got {}",
                bounded.watchdog_base_backoff_s
            );
        }
    }
}
