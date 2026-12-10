//! Thin safe FFI wrapper around `libsoxr` for high-quality resampling.
//!
//! Calls `soxr_create(in_rate, out_rate, channels, &err, NULL, NULL, NULL)`
//! which uses `SOXR_FLOAT32_I` interleaved float32 I/O and `SOXR_HQ` (20-bit
//! linear phase), requiring zero C struct replication across x86_64/arm64.

use std::ffi::CStr;
use std::os::raw::{c_char, c_uint, c_void};
use std::ptr;

#[repr(C)]
struct SoxrHandle {
    _private: [u8; 0],
}

extern "C" {
    fn soxr_create(
        input_rate: f64,
        output_rate: f64,
        num_channels: c_uint,
        error: *mut *const c_char,
        io_spec: *const c_void,
        quality_spec: *const c_void,
        runtime_spec: *const c_void,
    ) -> *mut SoxrHandle;

    fn soxr_process(
        resampler: *mut SoxrHandle,
        in_buf: *const c_void,
        ilen: usize,
        idone: *mut usize,
        out_buf: *mut c_void,
        olen: usize,
        odone: *mut usize,
    ) -> *const c_char;

    fn soxr_delete(resampler: *mut SoxrHandle);
}

/// Streaming high-quality sample-rate converter backed by `libsoxr`.
pub struct SoxrResampler {
    handle: *mut SoxrHandle,
    channels: usize,
    ratio: f64,
    scratch: Vec<f32>,
}

// SAFETY: `SoxrResampler` owns its `soxr_t` exclusively and is never shared across threads.
unsafe impl Send for SoxrResampler {}

impl SoxrResampler {
    pub fn new(input_rate_hz: u32, output_rate_hz: u32, channels: u32) -> Result<Self, String> {
        let mut err: *const c_char = ptr::null();
        // SAFETY: NULL specs select documented libsoxr defaults (FLOAT32_I, SOXR_HQ, 1 thread).
        let handle = unsafe {
            soxr_create(
                f64::from(input_rate_hz),
                f64::from(output_rate_hz),
                channels as c_uint,
                &mut err,
                ptr::null(),
                ptr::null(),
                ptr::null(),
            )
        };
        if handle.is_null() || !err.is_null() {
            let msg = if err.is_null() {
                "soxr_create returned null".to_string()
            } else {
                unsafe { CStr::from_ptr(err).to_string_lossy().into_owned() }
            };
            if !handle.is_null() {
                unsafe { soxr_delete(handle) };
            }
            return Err(format!("libsoxr init failed: {msg}"));
        }
        Ok(Self {
            handle,
            channels: channels as usize,
            ratio: f64::from(output_rate_hz) / f64::from(input_rate_hz),
            scratch: vec![0.0f32; 4096 * (channels as usize)],
        })
    }

    /// Resample interleaved `f32` input frames into `out` (appended).
    pub fn process(&mut self, input: &[f32], out: &mut Vec<f32>) -> Result<(), String> {
        if input.is_empty() {
            return Ok(());
        }
        let in_frames = input.len() / self.channels;
        let est_out_frames = ((in_frames as f64) * self.ratio).ceil() as usize + 64;
        let needed_samples = est_out_frames * self.channels;
        if self.scratch.len() < needed_samples {
            self.scratch.resize(needed_samples, 0.0);
        }
        let mut consumed = 0usize;
        let mut stalled_retries = 0u8;

        while consumed < in_frames {
            let out_frames_cap = self.scratch.len() / self.channels;
            let mut idone = 0usize;
            let mut odone = 0usize;
            let in_ptr = unsafe { input.as_ptr().add(consumed * self.channels) as *const c_void };
            let err = unsafe {
                soxr_process(
                    self.handle,
                    in_ptr,
                    in_frames - consumed,
                    &mut idone,
                    self.scratch.as_mut_ptr() as *mut c_void,
                    out_frames_cap,
                    &mut odone,
                )
            };
            if !err.is_null() {
                let msg = unsafe { CStr::from_ptr(err).to_string_lossy().into_owned() };
                return Err(format!("soxr_process failed: {msg}"));
            }
            if odone > 0 {
                out.extend_from_slice(&self.scratch[..odone * self.channels]);
            }
            consumed += idone;
            if idone == 0 && odone == 0 {
                if stalled_retries == 0 {
                    // Grow scratch once in case output buffer was too small to emit a block.
                    stalled_retries += 1;
                    let new_len = (self.scratch.len() * 2).max(4096 * self.channels);
                    self.scratch.resize(new_len, 0.0);
                    continue;
                }
                return Err(format!(
                    "soxr_process stalled with {} unconsumed frames",
                    in_frames - consumed
                ));
            }
            stalled_retries = 0;
        }
        Ok(())
    }

    /// Flush remaining buffered filter tail at end-of-stream.
    pub fn flush(&mut self, out: &mut Vec<f32>) -> Result<(), String> {
        let min_len = 4096 * self.channels;
        if self.scratch.len() < min_len {
            self.scratch.resize(min_len, 0.0);
        }
        let out_frames_cap = self.scratch.len() / self.channels;
        loop {
            let mut idone = 0usize;
            let mut odone = 0usize;
            let err = unsafe {
                soxr_process(
                    self.handle,
                    ptr::null(),
                    0,
                    &mut idone,
                    self.scratch.as_mut_ptr() as *mut c_void,
                    out_frames_cap,
                    &mut odone,
                )
            };
            if !err.is_null() {
                let msg = unsafe { CStr::from_ptr(err).to_string_lossy().into_owned() };
                return Err(format!("soxr_process flush failed: {msg}"));
            }
            if odone == 0 {
                break;
            }
            out.extend_from_slice(&self.scratch[..odone * self.channels]);
        }
        Ok(())
    }
}

impl Drop for SoxrResampler {
    fn drop(&mut self) {
        // SAFETY: handle is valid and uniquely owned.
        unsafe { soxr_delete(self.handle) };
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn resamples_384khz_to_48khz_accurately() {
        let mut resampler = SoxrResampler::new(384_000, 48_000, 1).expect("soxr");
        let input = vec![0.25f32; 384_000];
        let mut out = Vec::new();
        resampler.process(&input, &mut out).expect("process");
        resampler.flush(&mut out).expect("flush");
        assert!((out.len() as isize - 48_000).abs() <= 4);
        // Steady-state middle sample should match 0.25 closely.
        assert!((out[24_000] - 0.25).abs() < 1e-4);
    }
}
