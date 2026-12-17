//! Error types for [`crate`] signal processing kernels.

use std::fmt;

/// Errors returned by `silvasonic-dsp` functions.
#[derive(Debug, Clone, PartialEq, Eq)]
pub enum DspError {
    /// An input slice contained `NaN` or infinity.
    NonFiniteInput,
    /// Intermediate or output arithmetic produced `NaN` or infinity (for example, overflow or
    /// logarithm of a non-positive value).
    NonFiniteOutput,
    /// A parameter was outside its valid domain (for example, `step == 0`, non-finite frequency or
    /// threshold, or an empty spectrogram where at least one frame is required).
    InvalidParameter(&'static str),
    /// A flat buffer's length or column count did not match the expected dimensions.
    ShapeMismatch {
        /// Expected element or bin count.
        expected: usize,
        /// Actual element or bin count supplied.
        actual: usize,
    },
}

impl fmt::Display for DspError {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        match self {
            Self::NonFiniteInput => write!(f, "input contains NaN or infinity"),
            Self::NonFiniteOutput => write!(f, "arithmetic produced NaN or infinity"),
            Self::InvalidParameter(msg) => write!(f, "invalid parameter: {msg}"),
            Self::ShapeMismatch { expected, actual } => {
                write!(f, "shape mismatch: expected {expected}, got {actual}")
            }
        }
    }
}

impl std::error::Error for DspError {}
