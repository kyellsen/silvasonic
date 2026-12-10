//! Pure-Rust signal processing kernels for Silvasonic.
//!
//! This crate implements the 384 kHz log-mel spectrogram and rule-3 ultrasonic
//! activity trigger used by the bat analysis worker (`services/bats`), without
//! I/O or Python bindings.

#![forbid(unsafe_code)]
#![warn(missing_docs)]

pub mod error;
pub mod spectrogram;

pub use error::DspError;
pub use spectrogram::{
    F_MAX, F_MIN, FRAME_S, GROUP_FRAMES, GROUP_SAMPLES, HOP, LOG_FLOOR, MelSpectrogram, MelStream,
    N_FFT, N_FFT_BINS, N_MELS, SAMPLE_RATE, STEP_FRAMES, WINDOW_FRAMES, frame_count, hz_to_mel,
    mel_filterbank, mel_frequencies, mel_power, mel_power_stream, mel_to_hz, normalize, segment,
    window_starts,
};
