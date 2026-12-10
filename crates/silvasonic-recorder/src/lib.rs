//! Native bioacoustic audio recorder for Silvasonic stations (ADR-0042, ADR-0051).
//!
//! Architecture:
//! - Capture thread: direct ALSA (`alsa-rs`) or synthetic/file mock source pushing
//!   interleaved samples into a pre-allocated wait-free `rtrb` ring buffer.
//!   Zero heap allocation, zero disk/network I/O on the capture hot path.
//! - Writer/DSP thread: drains the ring buffer, performs optional channel selection,
//!   encodes sample-accurate `raw` segments directly via `libFLAC` (or WAV),
//!   optionally applies gain + `libsoxr` 48 kHz resampling for `processed`,
//!   promotes each finalized segment durably (`fsync` + atomic `rename`), and
//!   appends one validated line to `journal/segments-YYYY-MM-DD.jsonl`.
//! - Lifecycle & Status: polls one `recorder-config` file and sysfs device presence,
//!   writes single-snapshot atomic `status.json` (`contracts/service-status`), and
//!   reports liveness exclusively via `sd_notify` (zero network sockets).

pub mod capture;
pub mod clock;
pub mod config;
pub mod contracts;
pub mod device;
pub mod dsp;
pub mod durable;
pub mod exit_codes;
pub mod ffi_flac;
pub mod ffi_soxr;
pub mod health;
pub mod journal;
pub mod lifecycle;
pub mod logging;
pub mod pipeline;
pub mod ring;
pub mod sha256;
pub mod stats;
pub mod status;
pub mod sync_check;
pub mod verify;
pub mod version;
pub mod wav;
