//! Pure-Rust signal processing kernels for Silvasonic.
//!
//! This crate implements the 384 kHz log-mel spectrogram and rule-3 ultrasonic
//! activity trigger used by the bat analysis worker (`services/bats`), without
//! I/O or Python bindings.

#![forbid(unsafe_code)]
#![warn(missing_docs)]

pub mod error;

pub use error::DspError;
