//! Native bioacoustic audio recorder for Silvasonic stations (ADR-0051).
//!
//! Architecture:
//! - Capture thread: direct ALSA (`alsa-rs`) or synthetic/file source pushing
//!   interleaved samples into a pre-allocated wait-free `rtrb` ring buffer.
//!   Zero heap allocation, zero disk/network I/O on the capture hot path.
//! - Writer/DSP thread: drains the ring buffer, performs optional mono downmix,
//!   encodes sample-accurate `raw` segments directly via `libFLAC` (or WAV),
//!   optionally applies gain + `libsoxr` 48 kHz resampling for `processed`,
//!   and promotes each finalized segment durably (`fsync` + atomic `rename`).
//! - Health/Heartbeat thread: serves `GET /healthy` on port 9500, writes
//!   atomic `status.json` (ADR-0041), publishes best-effort Redis heartbeats
//!   (ADR-0019), and notifies systemd (`sd_notify`).

pub mod capture;
pub mod clock;
pub mod config;
pub mod contracts;
pub mod device;
pub mod dsp;
pub mod durable;
pub mod ffi_flac;
pub mod ffi_soxr;
pub mod health;
pub mod journal;
pub mod logging;
pub mod pipeline;
pub mod ring;
pub mod sha256;
pub mod stats;
pub mod status;
pub mod verify;
pub mod version;
pub mod wav;
