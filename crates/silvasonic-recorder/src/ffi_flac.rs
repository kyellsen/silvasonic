//! Thin safe FFI wrapper around Xiph `libFLAC` for per-segment FLAC encoding.
//!
//! Opens a fresh `FLAC__StreamEncoder` per segment so every file gets an exact
//! `STREAMINFO.total_samples`, a valid 128-bit PCM MD5 checksum, and Vorbis
//! comment provenance tags.

use std::ffi::{CStr, CString};
use std::os::raw::{c_char, c_int, c_uint, c_void};
use std::path::Path;
use std::ptr;

#[repr(C)]
struct FlacStreamEncoder {
    _private: [u8; 0],
}

#[repr(C)]
struct FlacStreamMetadata {
    _private: [u8; 0],
}

#[repr(C)]
struct FlacVorbisCommentEntry {
    length: u32,
    entry: *mut u8,
}

const FLAC_METADATA_TYPE_VORBIS_COMMENT: c_int = 4;
const FLAC_INIT_STATUS_OK: c_int = 0;

extern "C" {
    fn FLAC__stream_encoder_new() -> *mut FlacStreamEncoder;
    fn FLAC__stream_encoder_delete(encoder: *mut FlacStreamEncoder);
    fn FLAC__stream_encoder_set_verify(encoder: *mut FlacStreamEncoder, value: c_int) -> c_int;
    fn FLAC__stream_encoder_set_channels(encoder: *mut FlacStreamEncoder, value: u32) -> c_int;
    fn FLAC__stream_encoder_set_bits_per_sample(
        encoder: *mut FlacStreamEncoder,
        value: u32,
    ) -> c_int;
    fn FLAC__stream_encoder_set_sample_rate(encoder: *mut FlacStreamEncoder, value: u32) -> c_int;
    fn FLAC__stream_encoder_set_compression_level(
        encoder: *mut FlacStreamEncoder,
        value: u32,
    ) -> c_int;
    fn FLAC__stream_encoder_set_total_samples_estimate(
        encoder: *mut FlacStreamEncoder,
        value: u64,
    ) -> c_int;
    fn FLAC__stream_encoder_set_metadata(
        encoder: *mut FlacStreamEncoder,
        metadata: *mut *mut FlacStreamMetadata,
        num_blocks: u32,
    ) -> c_int;
    fn FLAC__stream_encoder_get_resolved_state_string(
        encoder: *const FlacStreamEncoder,
    ) -> *const c_char;
    fn FLAC__stream_encoder_init_file(
        encoder: *mut FlacStreamEncoder,
        filename: *const c_char,
        progress_callback: *const c_void,
        client_data: *mut c_void,
    ) -> c_int;
    fn FLAC__stream_encoder_process_interleaved(
        encoder: *mut FlacStreamEncoder,
        buffer: *const i32,
        samples: u32,
    ) -> c_int;
    fn FLAC__stream_encoder_finish(encoder: *mut FlacStreamEncoder) -> c_int;

    fn FLAC__metadata_object_new(meta_type: c_int) -> *mut FlacStreamMetadata;
    fn FLAC__metadata_object_delete(object: *mut FlacStreamMetadata);
    fn FLAC__metadata_object_vorbiscomment_entry_from_name_value_pair(
        entry: *mut FlacVorbisCommentEntry,
        field_name: *const c_char,
        field_value: *const c_char,
    ) -> c_int;
    fn FLAC__metadata_object_vorbiscomment_append_comment(
        object: *mut FlacStreamMetadata,
        entry: FlacVorbisCommentEntry,
        copy: c_int,
    ) -> c_int;
}

/// Per-segment native FLAC encoder backed by `libFLAC`.
pub struct FlacEncoder {
    encoder: *mut FlacStreamEncoder,
    metadata: *mut FlacStreamMetadata,
    channels: u32,
    frames_written: u64,
    finished: bool,
}

// SAFETY: `FlacEncoder` owns its `libFLAC` pointers exclusively and is only used
// from one thread at a time (moved to writer thread, never shared via `&self`).
unsafe impl Send for FlacEncoder {}

impl FlacEncoder {
    /// Open a new FLAC file at `path` with the given PCM parameters and Vorbis tags.
    pub fn create(
        path: &Path,
        sample_rate_hz: u32,
        channels: u32,
        bits_per_sample: u32,
        compression_level: u32,
        total_samples_estimate: u64,
        tags: &[(&str, &str)],
    ) -> Result<Self, String> {
        let c_path = CString::new(path.to_string_lossy().as_bytes())
            .map_err(|_| format!("invalid path for FLAC encoder: {}", path.display()))?;

        // SAFETY: libFLAC C API called with valid pointers and checked return codes.
        unsafe {
            let encoder = FLAC__stream_encoder_new();
            if encoder.is_null() {
                return Err("FLAC__stream_encoder_new returned null".to_string());
            }

            let mut metadata = ptr::null_mut();

            let mut setup = || -> Result<(), String> {
                if FLAC__stream_encoder_set_verify(encoder, 0) == 0 {
                    return Err("FLAC set_verify failed".to_string());
                }
                if FLAC__stream_encoder_set_channels(encoder, channels) == 0 {
                    return Err(format!("FLAC set_channels({channels}) failed"));
                }
                if FLAC__stream_encoder_set_bits_per_sample(encoder, bits_per_sample) == 0 {
                    return Err(format!(
                        "FLAC set_bits_per_sample({bits_per_sample}) failed"
                    ));
                }
                if FLAC__stream_encoder_set_sample_rate(encoder, sample_rate_hz) == 0 {
                    return Err(format!("FLAC set_sample_rate({sample_rate_hz}) failed"));
                }
                if FLAC__stream_encoder_set_compression_level(encoder, compression_level.min(8))
                    == 0
                {
                    return Err(format!(
                        "FLAC set_compression_level({compression_level}) failed"
                    ));
                }
                if total_samples_estimate > 0 {
                    let _ = FLAC__stream_encoder_set_total_samples_estimate(
                        encoder,
                        total_samples_estimate,
                    );
                }

                if !tags.is_empty() {
                    metadata = FLAC__metadata_object_new(FLAC_METADATA_TYPE_VORBIS_COMMENT);
                    if !metadata.is_null() {
                        for (k, v) in tags {
                            if let (Ok(ck), Ok(cv)) = (CString::new(*k), CString::new(*v)) {
                                let mut entry = FlacVorbisCommentEntry {
                                    length: 0,
                                    entry: ptr::null_mut(),
                                };
                                if FLAC__metadata_object_vorbiscomment_entry_from_name_value_pair(
                                    &mut entry,
                                    ck.as_ptr(),
                                    cv.as_ptr(),
                                ) != 0
                                {
                                    // copy=0 hands ownership of entry.entry to `metadata`.
                                    let _ = FLAC__metadata_object_vorbiscomment_append_comment(
                                        metadata, entry, 0,
                                    );
                                }
                            }
                        }
                        let mut meta_array = [metadata];
                        if FLAC__stream_encoder_set_metadata(encoder, meta_array.as_mut_ptr(), 1)
                            == 0
                        {
                            return Err("FLAC set_metadata failed".to_string());
                        }
                    }
                }

                let init_status = FLAC__stream_encoder_init_file(
                    encoder,
                    c_path.as_ptr(),
                    ptr::null(),
                    ptr::null_mut(),
                );
                if init_status != FLAC_INIT_STATUS_OK {
                    let state =
                        CStr::from_ptr(FLAC__stream_encoder_get_resolved_state_string(encoder))
                            .to_string_lossy()
                            .into_owned();
                    return Err(format!(
                        "FLAC init_file failed (status={init_status}, state={state}) for {}",
                        path.display()
                    ));
                }
                Ok(())
            };

            if let Err(err) = setup() {
                FLAC__stream_encoder_delete(encoder);
                if !metadata.is_null() {
                    FLAC__metadata_object_delete(metadata);
                }
                return Err(err);
            }

            Ok(Self {
                encoder,
                metadata,
                channels,
                frames_written: 0,
                finished: false,
            })
        }
    }

    /// Encode interleaved right-justified `i32` samples (length must be a multiple of `channels`).
    pub fn write_interleaved(&mut self, samples: &[i32]) -> Result<(), String> {
        if samples.is_empty() {
            return Ok(());
        }
        let ch = self.channels as usize;
        debug_assert_eq!(samples.len() % ch, 0);
        let frames = (samples.len() / ch) as c_uint;
        // SAFETY: `samples` holds `frames * channels` initialized `i32` values.
        let ok = unsafe {
            FLAC__stream_encoder_process_interleaved(self.encoder, samples.as_ptr(), frames)
        };
        if ok == 0 {
            let state = unsafe {
                CStr::from_ptr(FLAC__stream_encoder_get_resolved_state_string(self.encoder))
                    .to_string_lossy()
                    .into_owned()
            };
            return Err(format!("FLAC process_interleaved failed: {state}"));
        }
        self.frames_written += u64::from(frames);
        Ok(())
    }

    /// Flush encoder, seek back to finalize `STREAMINFO.total_samples` + MD5, and close file.
    pub fn finish(mut self) -> Result<u64, String> {
        self.finished = true;
        // SAFETY: encoder is initialized and valid.
        let ok = unsafe { FLAC__stream_encoder_finish(self.encoder) };
        if ok == 0 {
            let state = unsafe {
                CStr::from_ptr(FLAC__stream_encoder_get_resolved_state_string(self.encoder))
                    .to_string_lossy()
                    .into_owned()
            };
            return Err(format!("FLAC finish failed: {state}"));
        }
        Ok(self.frames_written)
    }

    pub fn frames_written(&self) -> u64 {
        self.frames_written
    }
}

impl Drop for FlacEncoder {
    fn drop(&mut self) {
        // SAFETY: delete encoder before deleting metadata block that it references.
        unsafe {
            if !self.finished {
                let _ = FLAC__stream_encoder_finish(self.encoder);
            }
            FLAC__stream_encoder_delete(self.encoder);
            if !self.metadata.is_null() {
                FLAC__metadata_object_delete(self.metadata);
            }
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::f64::consts::PI;

    #[test]
    fn encodes_valid_384khz_flac_with_tags_and_compression_level() {
        let dir = tempfile::tempdir().expect("tempdir");
        let path_lvl5 = dir.path().join("test_384k_lvl5.flac");
        let path_lvl0 = dir.path().join("test_384k_lvl0.flac");
        let sr = 384_000u32;
        let frames = sr / 4; // 0.25 s = 96_000 frames
                             // Complex multi-tone + pseudo-noise waveform where level 5 clearly beats level 0
        let mut lcg = 0x1234_5678u32;
        let samples: Vec<i32> = (0..frames)
            .map(|i| {
                lcg = lcg.wrapping_mul(1_664_525).wrapping_add(1_013_904_223);
                let noise = ((lcg >> 22) as i32) - 512;
                let tone =
                    ((2.0 * PI * 440.0 * f64::from(i) / f64::from(sr)).sin() * 12000.0) as i32;
                let overtone =
                    ((2.0 * PI * 3700.0 * f64::from(i) / f64::from(sr)).sin() * 4000.0) as i32;
                tone + overtone + noise
            })
            .collect();

        let tags = [
            ("SILVASONIC_STREAM", "raw"),
            ("SILVASONIC_RUN_ID", "deadbeef"),
        ];

        let mut enc5 = FlacEncoder::create(&path_lvl5, sr, 1, 16, 5, u64::from(frames), &tags)
            .expect("create encoder lvl 5");
        enc5.write_interleaved(&samples).expect("write");
        let written = enc5.finish().expect("finish");
        assert_eq!(written, u64::from(frames));

        let mut enc0 = FlacEncoder::create(&path_lvl0, sr, 1, 16, 0, u64::from(frames), &tags)
            .expect("create encoder lvl 0");
        enc0.write_interleaved(&samples).expect("write lvl 0");
        enc0.finish().expect("finish lvl 0");

        let data5 = std::fs::read(&path_lvl5).expect("read flac lvl 5");
        let data0 = std::fs::read(&path_lvl0).expect("read flac lvl 0");
        assert_eq!(&data5[0..4], b"fLaC");
        assert!(data5.len() < (frames as usize) * 2);
        // Level 5 must compress measurably better than level 0
        assert!(
            data5.len() < data0.len(),
            "expected lvl5 ({}) < lvl0 ({})",
            data5.len(),
            data0.len()
        );
        // Vorbis comments must actually be written into the FLAC metadata block
        assert!(
            data5
                .windows(b"SILVASONIC_STREAM=raw".len())
                .any(|w| w == b"SILVASONIC_STREAM=raw"),
            "missing SILVASONIC_STREAM Vorbis tag"
        );
        assert!(
            data5
                .windows(b"SILVASONIC_RUN_ID=deadbeef".len())
                .any(|w| w == b"SILVASONIC_RUN_ID=deadbeef"),
            "missing SILVASONIC_RUN_ID Vorbis tag"
        );
    }

    #[test]
    fn encoder_create_cleans_up_on_invalid_params_or_path() {
        let dir = tempfile::tempdir().expect("tempdir");
        // Invalid channel count (0) is rejected by libFLAC at init_file
        let bad_ch = FlacEncoder::create(
            &dir.path().join("bad.flac"),
            48_000,
            0,
            16,
            5,
            0,
            &[("SILVASONIC_STREAM", "raw")],
        );
        assert!(bad_ch.is_err());

        // Non-existent directory fails init_file cleanly
        let bad_dir = FlacEncoder::create(
            &dir.path().join("no_such_dir/out.flac"),
            48_000,
            1,
            16,
            5,
            48_000,
            &[],
        );
        assert!(bad_dir.is_err());
    }
}
