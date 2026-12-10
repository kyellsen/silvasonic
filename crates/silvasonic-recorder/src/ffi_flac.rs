//! Thin safe FFI wrapper around Xiph `libFLAC` for per-segment FLAC encoding.
//!
//! Opens a fresh `FLAC__StreamEncoder` per segment so every file gets an exact
//! `STREAMINFO.total_samples`, a valid 128-bit PCM MD5 checksum, and Vorbis
//! comment provenance tags.

use std::ffi::{CStr, CString};
use std::fs::File;
use std::io::{Read, Seek, SeekFrom, Write};
use std::os::raw::{c_char, c_int, c_uint, c_void};
use std::path::Path;
use std::ptr;

#[repr(C)]
struct FlacStreamEncoder {
    _private: [u8; 0],
}

#[repr(C)]
struct FlacStreamDecoder {
    _private: [u8; 0],
}

#[repr(C)]
struct FlacFrameHeaderPrefix {
    blocksize: c_uint,
    sample_rate: c_uint,
    channels: c_uint,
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
const FLAC_ENCODER_WRITE_STATUS_OK: c_int = 0;
const FLAC_ENCODER_WRITE_STATUS_FATAL_ERROR: c_int = 1;
const FLAC_ENCODER_SEEK_STATUS_OK: c_int = 0;
const FLAC_ENCODER_SEEK_STATUS_ERROR: c_int = 1;
const FLAC_ENCODER_TELL_STATUS_OK: c_int = 0;
const FLAC_ENCODER_TELL_STATUS_ERROR: c_int = 1;
const FLAC_DECODER_INIT_STATUS_OK: c_int = 0;
const FLAC_DECODER_WRITE_STATUS_CONTINUE: c_int = 0;
const FLAC_DECODER_WRITE_STATUS_ABORT: c_int = 1;

type FlacEncoderWriteCb = extern "C" fn(
    encoder: *const FlacStreamEncoder,
    buffer: *const u8,
    bytes: usize,
    samples: u32,
    current_frame: u32,
    client_data: *mut c_void,
) -> c_int;

type FlacEncoderSeekCb = extern "C" fn(
    encoder: *const FlacStreamEncoder,
    absolute_byte_offset: u64,
    client_data: *mut c_void,
) -> c_int;

type FlacEncoderTellCb = extern "C" fn(
    encoder: *const FlacStreamEncoder,
    absolute_byte_offset: *mut u64,
    client_data: *mut c_void,
) -> c_int;

type FlacEncoderMetadataCb = extern "C" fn(
    encoder: *const FlacStreamEncoder,
    metadata: *const FlacStreamMetadata,
    client_data: *mut c_void,
);

type FlacDecoderWriteCb = extern "C" fn(
    decoder: *const FlacStreamDecoder,
    frame: *const FlacFrameHeaderPrefix,
    buffer: *const *const i32,
    client_data: *mut c_void,
) -> c_int;

type FlacDecoderMetadataCb = extern "C" fn(
    decoder: *const FlacStreamDecoder,
    metadata: *const FlacStreamMetadata,
    client_data: *mut c_void,
);

type FlacDecoderErrorCb =
    extern "C" fn(decoder: *const FlacStreamDecoder, status: c_int, client_data: *mut c_void);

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
    fn FLAC__stream_encoder_init_stream(
        encoder: *mut FlacStreamEncoder,
        write_callback: FlacEncoderWriteCb,
        seek_callback: Option<FlacEncoderSeekCb>,
        tell_callback: Option<FlacEncoderTellCb>,
        metadata_callback: Option<FlacEncoderMetadataCb>,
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

    fn FLAC__stream_decoder_new() -> *mut FlacStreamDecoder;
    fn FLAC__stream_decoder_delete(decoder: *mut FlacStreamDecoder);
    fn FLAC__stream_decoder_set_md5_checking(
        decoder: *mut FlacStreamDecoder,
        value: c_int,
    ) -> c_int;
    fn FLAC__stream_decoder_init_file(
        decoder: *mut FlacStreamDecoder,
        filename: *const c_char,
        write_callback: FlacDecoderWriteCb,
        metadata_callback: Option<FlacDecoderMetadataCb>,
        error_callback: FlacDecoderErrorCb,
        client_data: *mut c_void,
    ) -> c_int;
    fn FLAC__stream_decoder_process_until_end_of_stream(decoder: *mut FlacStreamDecoder) -> c_int;
    fn FLAC__stream_decoder_finish(decoder: *mut FlacStreamDecoder) -> c_int;
}

trait WriteSeek: Write + Seek + Send {}
impl<T: Write + Seek + Send> WriteSeek for T {}

struct FlacWriteSink {
    writer: Box<dyn WriteSeek>,
    last_io_error: Option<std::io::Error>,
}

extern "C" fn encoder_write_cb(
    _encoder: *const FlacStreamEncoder,
    buffer: *const u8,
    bytes: usize,
    _samples: u32,
    _current_frame: u32,
    client_data: *mut c_void,
) -> c_int {
    // SAFETY: `buffer` holds `bytes` initialized bytes and `client_data` points to pinned `FlacWriteSink`.
    unsafe {
        let sink = &mut *(client_data as *mut FlacWriteSink);
        let data = if bytes == 0 {
            &[]
        } else {
            std::slice::from_raw_parts(buffer, bytes)
        };
        match sink.writer.write_all(data) {
            Ok(()) => FLAC_ENCODER_WRITE_STATUS_OK,
            Err(err) => {
                sink.last_io_error = Some(err);
                FLAC_ENCODER_WRITE_STATUS_FATAL_ERROR
            }
        }
    }
}

extern "C" fn encoder_seek_cb(
    _encoder: *const FlacStreamEncoder,
    absolute_byte_offset: u64,
    client_data: *mut c_void,
) -> c_int {
    // SAFETY: `client_data` points to pinned `FlacWriteSink`.
    unsafe {
        let sink = &mut *(client_data as *mut FlacWriteSink);
        if let Err(err) = sink.writer.flush() {
            sink.last_io_error = Some(err);
            return FLAC_ENCODER_SEEK_STATUS_ERROR;
        }
        match sink.writer.seek(SeekFrom::Start(absolute_byte_offset)) {
            Ok(_) => FLAC_ENCODER_SEEK_STATUS_OK,
            Err(err) => {
                sink.last_io_error = Some(err);
                FLAC_ENCODER_SEEK_STATUS_ERROR
            }
        }
    }
}

extern "C" fn encoder_tell_cb(
    _encoder: *const FlacStreamEncoder,
    absolute_byte_offset: *mut u64,
    client_data: *mut c_void,
) -> c_int {
    // SAFETY: `client_data` points to pinned `FlacWriteSink` and `absolute_byte_offset` is valid.
    unsafe {
        let sink = &mut *(client_data as *mut FlacWriteSink);
        match sink.writer.stream_position() {
            Ok(pos) => {
                *absolute_byte_offset = pos;
                FLAC_ENCODER_TELL_STATUS_OK
            }
            Err(err) => {
                sink.last_io_error = Some(err);
                FLAC_ENCODER_TELL_STATUS_ERROR
            }
        }
    }
}

/// Per-segment native FLAC encoder backed by `libFLAC` via `init_stream` over a
/// Rust `File`, so every write/seek/flush error (including during `finish()`)
/// surfaces its real OS error instead of being hidden by stdio `fclose` (A1-F9).
pub struct FlacEncoder {
    encoder: *mut FlacStreamEncoder,
    metadata: *mut FlacStreamMetadata,
    /// Heap-allocated callback state owned as a raw pointer (`Box::into_raw`) so
    /// no live `Box` (`noalias`) coexists with libFLAC's `client_data` pointer (rev1-F5).
    sink: *mut FlacWriteSink,
    channels: u32,
    frames_written: u64,
    finished: bool,
}

// SAFETY: `FlacEncoder` owns its `libFLAC` pointers and heap-allocated `FlacWriteSink`
// exclusively (`WriteSeek: Send`) and is only used from one thread at a time.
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
        let file = File::create(path)
            .map_err(|e| format!("failed to create FLAC {}: {e}", path.display()))?;
        let res = Self::create_with_writer(
            Box::new(file),
            &path.display().to_string(),
            sample_rate_hz,
            channels,
            bits_per_sample,
            compression_level,
            total_samples_estimate,
            tags,
        );
        if res.is_err() {
            let _ = std::fs::remove_file(path);
        }
        res
    }

    #[allow(clippy::too_many_arguments)]
    fn create_with_writer(
        writer: Box<dyn WriteSeek>,
        label: &str,
        sample_rate_hz: u32,
        channels: u32,
        bits_per_sample: u32,
        compression_level: u32,
        total_samples_estimate: u64,
        tags: &[(&str, &str)],
    ) -> Result<Self, String> {
        let sink_ptr: *mut FlacWriteSink = Box::into_raw(Box::new(FlacWriteSink {
            writer,
            last_io_error: None,
        }));

        // SAFETY: libFLAC C API called with valid pointers and checked return codes.
        // `sink_ptr` is kept strictly as a raw pointer (never re-boxed until Drop/error
        // after `FLAC__stream_encoder_delete`) so no `Box` aliasing UB can occur.
        unsafe {
            let encoder = FLAC__stream_encoder_new();
            if encoder.is_null() {
                drop(Box::from_raw(sink_ptr));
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

                let init_status = FLAC__stream_encoder_init_stream(
                    encoder,
                    encoder_write_cb,
                    Some(encoder_seek_cb),
                    Some(encoder_tell_cb),
                    None,
                    sink_ptr as *mut c_void,
                );
                if init_status != FLAC_INIT_STATUS_OK {
                    if let Some(io_err) = (*sink_ptr).last_io_error.take() {
                        return Err(format!("FLAC init_stream I/O error for {label}: {io_err}"));
                    }
                    let state =
                        CStr::from_ptr(FLAC__stream_encoder_get_resolved_state_string(encoder))
                            .to_string_lossy()
                            .into_owned();
                    return Err(format!(
                        "FLAC init_stream failed (status={init_status}, state={state}) for {label}"
                    ));
                }
                Ok(())
            };

            if let Err(err) = setup() {
                FLAC__stream_encoder_delete(encoder);
                if !metadata.is_null() {
                    FLAC__metadata_object_delete(metadata);
                }
                drop(Box::from_raw(sink_ptr));
                return Err(err);
            }

            Ok(Self {
                encoder,
                metadata,
                sink: sink_ptr,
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
        // SAFETY: `samples` holds `frames * channels` initialized `i32` values;
        // `self.sink` is accessed only after the synchronous C call returns.
        let ok = unsafe {
            FLAC__stream_encoder_process_interleaved(self.encoder, samples.as_ptr(), frames)
        };
        if let Some(io_err) = unsafe { (*self.sink).last_io_error.take() } {
            return Err(format!("FLAC write I/O error: {io_err}"));
        }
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

    /// Flush encoder, seek back to finalize `STREAMINFO.total_samples` + MD5, and flush the file.
    pub fn finish(mut self) -> Result<u64, String> {
        self.finished = true;
        // SAFETY: encoder is initialized and valid; `self.sink` stays alive until after
        // `FLAC__stream_encoder_delete` in Drop, and is dereferenced only after C returns.
        let ok = unsafe { FLAC__stream_encoder_finish(self.encoder) };
        if let Some(io_err) = unsafe { (*self.sink).last_io_error.take() } {
            return Err(format!("FLAC finish I/O error: {io_err}"));
        }
        if ok == 0 {
            let state = unsafe {
                CStr::from_ptr(FLAC__stream_encoder_get_resolved_state_string(self.encoder))
                    .to_string_lossy()
                    .into_owned()
            };
            return Err(format!("FLAC finish failed: {state}"));
        }
        unsafe { (*self.sink).writer.flush() }
            .map_err(|e| format!("FLAC finish flush failed: {e}"))?;
        Ok(self.frames_written)
    }

    pub fn frames_written(&self) -> u64 {
        self.frames_written
    }
}

impl Drop for FlacEncoder {
    fn drop(&mut self) {
        // SAFETY: finish and delete encoder BEFORE deleting metadata and freeing `self.sink`.
        unsafe {
            if !self.finished {
                let _ = FLAC__stream_encoder_finish(self.encoder);
            }
            FLAC__stream_encoder_delete(self.encoder);
            if !self.metadata.is_null() {
                FLAC__metadata_object_delete(self.metadata);
            }
            if !self.sink.is_null() {
                drop(Box::from_raw(self.sink));
                self.sink = ptr::null_mut();
            }
        }
    }
}

/// Parsed FLAC STREAMINFO + Vorbis comments (pure Rust, RFC 9639).
#[derive(Debug, Clone)]
pub struct FlacHeaderInfo {
    pub sample_rate_hz: u32,
    pub channels: u32,
    pub bits_per_sample: u32,
    pub total_samples: u64,
    pub md5: [u8; 16],
    pub tags: Vec<(String, String)>,
}

impl FlacHeaderInfo {
    pub fn tag(&self, key: &str) -> Option<&str> {
        self.tags
            .iter()
            .find(|(k, _)| k.eq_ignore_ascii_case(key))
            .map(|(_, v)| v.as_str())
    }
}

/// Parse STREAMINFO and VORBIS_COMMENT metadata blocks from a FLAC file without
/// relying on C struct layouts. Works on truncated / unfinished FLAC files.
pub fn parse_flac_header(path: &Path) -> Option<FlacHeaderInfo> {
    parse_flac_header_result(path).ok().flatten()
}

/// Like [`parse_flac_header`], distinguishing real I/O errors (`Err`) from
/// malformed/truncated non-FLAC headers (`Ok(None)`) so rescue never discards
/// recoverable orphans on transient storage errors (C-3).
pub fn parse_flac_header_result(path: &Path) -> Result<Option<FlacHeaderInfo>, String> {
    let mut file = File::open(path).map_err(|e| format!("open {}: {e}", path.display()))?;
    let mut magic = [0u8; 4];
    match file.read_exact(&mut magic) {
        Ok(()) => {}
        Err(e) if e.kind() == std::io::ErrorKind::UnexpectedEof => return Ok(None),
        Err(e) => return Err(format!("read {}: {e}", path.display())),
    }
    if &magic != b"fLaC" {
        return Ok(None);
    }

    let mut streaminfo: Option<(u32, u32, u32, u64, [u8; 16])> = None;
    let mut tags: Vec<(String, String)> = Vec::new();
    let mut total_meta_bytes: usize = 0;

    for _ in 0..256 {
        let mut hdr = [0u8; 4];
        match file.read_exact(&mut hdr) {
            Ok(()) => {}
            Err(e) if e.kind() == std::io::ErrorKind::UnexpectedEof => break,
            Err(e) => return Err(format!("read {}: {e}", path.display())),
        }
        let is_last = (hdr[0] & 0x80) != 0;
        let block_type = hdr[0] & 0x7F;
        let len = ((hdr[1] as usize) << 16) | ((hdr[2] as usize) << 8) | (hdr[3] as usize);
        total_meta_bytes = total_meta_bytes.saturating_add(len);
        if total_meta_bytes > 4 * 1024 * 1024 {
            break;
        }

        let mut payload = vec![0u8; len];
        match file.read_exact(&mut payload) {
            Ok(()) => {}
            Err(e) if e.kind() == std::io::ErrorKind::UnexpectedEof => break,
            Err(e) => return Err(format!("read {}: {e}", path.display())),
        }

        if block_type == 0 && len == 34 {
            let sr = (u32::from(payload[10]) << 12)
                | (u32::from(payload[11]) << 4)
                | (u32::from(payload[12]) >> 4);
            let ch = ((u32::from(payload[12]) >> 1) & 0x07) + 1;
            let bps = (((u32::from(payload[12]) & 0x01) << 4) | (u32::from(payload[13]) >> 4)) + 1;
            let total = ((u64::from(payload[13]) & 0x0F) << 32)
                | u64::from(u32::from_be_bytes([
                    payload[14],
                    payload[15],
                    payload[16],
                    payload[17],
                ]));
            let mut md5 = [0u8; 16];
            md5.copy_from_slice(&payload[18..34]);
            streaminfo = Some((sr, ch, bps, total, md5));
        } else if block_type == 4 && len >= 8 {
            parse_vorbis_comment_block(&payload, &mut tags);
        }

        if is_last {
            break;
        }
    }

    let Some((sample_rate_hz, channels, bits_per_sample, total_samples, md5)) = streaminfo else {
        return Ok(None);
    };
    if sample_rate_hz == 0 || !(1..=8).contains(&channels) || !(4..=32).contains(&bits_per_sample) {
        return Ok(None);
    }
    Ok(Some(FlacHeaderInfo {
        sample_rate_hz,
        channels,
        bits_per_sample,
        total_samples,
        md5,
        tags,
    }))
}

fn parse_vorbis_comment_block(payload: &[u8], out: &mut Vec<(String, String)>) {
    if payload.len() < 4 {
        return;
    }
    let vendor_len = u32::from_le_bytes(payload[0..4].try_into().unwrap()) as usize;
    let mut pos = match 4usize.checked_add(vendor_len) {
        Some(p) if p + 4 <= payload.len() => p,
        _ => return,
    };
    let count = u32::from_le_bytes(payload[pos..pos + 4].try_into().unwrap()) as usize;
    pos += 4;
    for _ in 0..count.min(256) {
        if pos + 4 > payload.len() {
            break;
        }
        let item_len = u32::from_le_bytes(payload[pos..pos + 4].try_into().unwrap()) as usize;
        pos += 4;
        if pos.saturating_add(item_len) > payload.len() {
            break;
        }
        if let Ok(entry) = std::str::from_utf8(&payload[pos..pos + item_len]) {
            if let Some((k, v)) = entry.split_once('=') {
                out.push((k.to_string(), v.to_string()));
            }
        }
        pos += item_len;
    }
}

/// Outcome of verifying or rescuing a buffered FLAC file on startup.
#[derive(Debug)]
pub enum FlacRescueResult {
    /// Source file is already a complete, MD5-verified FLAC stream.
    AlreadyValid { info: FlacHeaderInfo, frames: u64 },
    /// Partial/unfinished FLAC had decodable frames re-encoded into `dst_path`
    /// with exact `STREAMINFO.total_samples` and a valid 128-bit PCM MD5.
    Reencoded { info: FlacHeaderInfo, frames: u64 },
    /// Not a FLAC file, or contains zero decodable audio frames.
    Unrecoverable,
}

struct VerifyDecodeState {
    frames: u64,
    had_error: bool,
}

extern "C" fn verify_write_cb(
    _decoder: *const FlacStreamDecoder,
    frame: *const FlacFrameHeaderPrefix,
    _buffer: *const *const i32,
    client_data: *mut c_void,
) -> c_int {
    // SAFETY: `frame` and `client_data` are valid pointers supplied by libFLAC / caller.
    unsafe {
        let state = &mut *(client_data as *mut VerifyDecodeState);
        let hdr = &*frame;
        state.frames = state.frames.saturating_add(u64::from(hdr.blocksize));
    }
    FLAC_DECODER_WRITE_STATUS_CONTINUE
}

extern "C" fn verify_error_cb(
    _decoder: *const FlacStreamDecoder,
    _status: c_int,
    client_data: *mut c_void,
) {
    // SAFETY: `client_data` points to caller's `VerifyDecodeState`.
    unsafe {
        let state = &mut *(client_data as *mut VerifyDecodeState);
        state.had_error = true;
    }
}

fn verify_complete_flac(path: &Path, expected_frames: u64) -> Option<u64> {
    let c_path = CString::new(path.to_string_lossy().as_bytes()).ok()?;
    let mut state = VerifyDecodeState {
        frames: 0,
        had_error: false,
    };
    // SAFETY: standard libFLAC stream decoder lifecycle on stack-pinned `state`.
    unsafe {
        let dec = FLAC__stream_decoder_new();
        if dec.is_null() {
            return None;
        }
        let _ = FLAC__stream_decoder_set_md5_checking(dec, 1);
        let status = FLAC__stream_decoder_init_file(
            dec,
            c_path.as_ptr(),
            verify_write_cb,
            None,
            verify_error_cb,
            (&mut state as *mut VerifyDecodeState) as *mut c_void,
        );
        if status != FLAC_DECODER_INIT_STATUS_OK {
            FLAC__stream_decoder_delete(dec);
            return None;
        }
        let proc_ok = FLAC__stream_decoder_process_until_end_of_stream(dec) != 0;
        let finish_ok = FLAC__stream_decoder_finish(dec) != 0;
        FLAC__stream_decoder_delete(dec);
        if proc_ok
            && finish_ok
            && !state.had_error
            && state.frames == expected_frames
            && state.frames > 0
        {
            Some(state.frames)
        } else {
            None
        }
    }
}

struct ReencodeDecodeState<'a> {
    dst_path: &'a Path,
    info: &'a FlacHeaderInfo,
    compression_level: u32,
    encoder: Option<FlacEncoder>,
    interleaved: Vec<i32>,
    frames: u64,
    encode_err: Option<String>,
}

extern "C" fn reencode_write_cb(
    _decoder: *const FlacStreamDecoder,
    frame: *const FlacFrameHeaderPrefix,
    buffer: *const *const i32,
    client_data: *mut c_void,
) -> c_int {
    // SAFETY: `frame`, `buffer`, and `client_data` are valid pointers for this callback.
    unsafe {
        let state = &mut *(client_data as *mut ReencodeDecodeState<'_>);
        let hdr = &*frame;
        let blocksize = hdr.blocksize as usize;
        let channels = hdr.channels as usize;
        if blocksize == 0 || channels != state.info.channels as usize {
            return FLAC_DECODER_WRITE_STATUS_ABORT;
        }

        if state.encoder.is_none() {
            let tag_refs: Vec<(&str, &str)> = state
                .info
                .tags
                .iter()
                .map(|(k, v)| (k.as_str(), v.as_str()))
                .collect();
            match FlacEncoder::create(
                state.dst_path,
                state.info.sample_rate_hz,
                state.info.channels,
                state.info.bits_per_sample,
                state.compression_level,
                0,
                &tag_refs,
            ) {
                Ok(enc) => state.encoder = Some(enc),
                Err(err) => {
                    state.encode_err = Some(err);
                    return FLAC_DECODER_WRITE_STATUS_ABORT;
                }
            }
        }

        state.interleaved.clear();
        state.interleaved.reserve(blocksize * channels);
        for i in 0..blocksize {
            for c in 0..channels {
                let chan_ptr = *buffer.add(c);
                state.interleaved.push(*chan_ptr.add(i));
            }
        }

        if let Some(ref mut enc) = state.encoder {
            if let Err(err) = enc.write_interleaved(&state.interleaved) {
                state.encode_err = Some(err);
                return FLAC_DECODER_WRITE_STATUS_ABORT;
            }
        }
        state.frames = state.frames.saturating_add(blocksize as u64);
    }
    FLAC_DECODER_WRITE_STATUS_CONTINUE
}

extern "C" fn reencode_error_cb(
    _decoder: *const FlacStreamDecoder,
    _status: c_int,
    _client_data: *mut c_void,
) {
    // Truncated trailing frames in a killed `.part.flac` trigger decode errors at EOF;
    // keep all valid frames decoded so far.
}

/// Inspect a FLAC file; if already complete and MD5-valid, report `AlreadyValid`.
/// Otherwise decode every valid frame and re-encode into `dst_path` as a finalized
/// FLAC file with exact `STREAMINFO.total_samples`, valid MD5, and preserved tags.
pub fn verify_or_rescue_flac(
    src_path: &Path,
    dst_path: &Path,
    compression_level: u32,
) -> Result<FlacRescueResult, String> {
    let Some(info) = parse_flac_header_result(src_path)? else {
        return Ok(FlacRescueResult::Unrecoverable);
    };

    if info.total_samples > 0 && info.md5 != [0u8; 16] {
        if let Some(frames) = verify_complete_flac(src_path, info.total_samples) {
            return Ok(FlacRescueResult::AlreadyValid { info, frames });
        }
    }

    let c_path = CString::new(src_path.to_string_lossy().as_bytes())
        .map_err(|_| format!("invalid path for FLAC rescue: {}", src_path.display()))?;

    let mut state = ReencodeDecodeState {
        dst_path,
        info: &info,
        compression_level,
        encoder: None,
        interleaved: Vec::new(),
        frames: 0,
        encode_err: None,
    };

    // SAFETY: valid C path and stack-pinned callback state for synchronous decode.
    unsafe {
        let dec = FLAC__stream_decoder_new();
        if dec.is_null() {
            return Err("FLAC__stream_decoder_new returned null".to_string());
        }
        let _ = FLAC__stream_decoder_set_md5_checking(dec, 0);
        let status = FLAC__stream_decoder_init_file(
            dec,
            c_path.as_ptr(),
            reencode_write_cb,
            None,
            reencode_error_cb,
            (&mut state as *mut ReencodeDecodeState<'_>) as *mut c_void,
        );
        if status != FLAC_DECODER_INIT_STATUS_OK {
            FLAC__stream_decoder_delete(dec);
            return Ok(FlacRescueResult::Unrecoverable);
        }
        let _ = FLAC__stream_decoder_process_until_end_of_stream(dec);
        let _ = FLAC__stream_decoder_finish(dec);
        FLAC__stream_decoder_delete(dec);
    }

    if let Some(err) = state.encode_err {
        drop(state.encoder);
        let _ = std::fs::remove_file(dst_path);
        return Err(err);
    }

    if let Some(encoder) = state.encoder.take() {
        if state.frames > 0 {
            let written = encoder.finish()?;
            return Ok(FlacRescueResult::Reencoded {
                info,
                frames: written,
            });
        }
        drop(encoder);
        let _ = std::fs::remove_file(dst_path);
    }

    Ok(FlacRescueResult::Unrecoverable)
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

    #[test]
    fn verify_or_rescue_handles_already_valid_and_killed_stereo_24bit() {
        let dir = tempfile::tempdir().expect("tempdir");
        let valid_path = dir.path().join("valid.flac");
        let valid_tmp = dir.path().join("valid_rescue.tmp");
        let tags = [
            ("SILVASONIC_STREAM", "raw"),
            ("SILVASONIC_STARTED_AT", "2025-12-09T20:00:00.000000Z"),
        ];
        let mut enc = FlacEncoder::create(&valid_path, 48_000, 2, 24, 5, 16_384, &tags).unwrap();
        let stereo_samples: Vec<i32> = (0..16_384 * 2)
            .map(|i| if i % 2 == 0 { 100_000 } else { -200_000 })
            .collect();
        enc.write_interleaved(&stereo_samples).unwrap();
        enc.finish().unwrap();

        let res = verify_or_rescue_flac(&valid_path, &valid_tmp, 5).expect("verify valid");
        match res {
            FlacRescueResult::AlreadyValid { info, frames } => {
                assert_eq!(frames, 16_384);
                assert_eq!(info.channels, 2);
                assert_eq!(info.bits_per_sample, 24);
                assert_eq!(
                    info.tag("SILVASONIC_STARTED_AT"),
                    Some("2025-12-09T20:00:00.000000Z")
                );
            }
            other => panic!("expected AlreadyValid, got {other:?}"),
        }
        assert!(!valid_tmp.exists());

        // Killed mid-write stereo 24-bit file -> re-encoded cleanly
        let partial = dir.path().join("partial.part.flac");
        let rescued = dir.path().join("rescued.flac");
        let mut enc2 = FlacEncoder::create(&partial, 48_000, 2, 24, 5, 480_000, &tags).unwrap();
        let many: Vec<i32> = (0..65_536 * 2).map(|i| (i * 37) % 1_000_000).collect();
        enc2.write_interleaved(&many).unwrap();
        std::mem::forget(enc2);

        let res2 = verify_or_rescue_flac(&partial, &rescued, 5).expect("rescue partial");
        match res2 {
            FlacRescueResult::Reencoded { info, frames } => {
                assert!(frames > 40_000, "got frames={frames}");
                assert_eq!(info.channels, 2);
                assert_eq!(info.bits_per_sample, 24);
            }
            other => panic!("expected Reencoded, got {other:?}"),
        }
        // The rescued file must now verify as AlreadyValid!
        let check_tmp = dir.path().join("check.tmp");
        assert!(matches!(
            verify_or_rescue_flac(&rescued, &check_tmp, 5).unwrap(),
            FlacRescueResult::AlreadyValid { .. }
        ));
    }

    struct FailOnSeekOrFlush {
        buf: std::io::Cursor<Vec<u8>>,
        fail_seek: bool,
        fail_flush: bool,
    }

    impl Write for FailOnSeekOrFlush {
        fn write(&mut self, data: &[u8]) -> std::io::Result<usize> {
            self.buf.write(data)
        }
        fn flush(&mut self) -> std::io::Result<()> {
            if self.fail_flush {
                return Err(std::io::Error::other("injected ENOSPC on flush"));
            }
            self.buf.flush()
        }
    }

    impl Seek for FailOnSeekOrFlush {
        fn seek(&mut self, pos: SeekFrom) -> std::io::Result<u64> {
            if self.fail_seek && matches!(pos, SeekFrom::Start(_)) {
                return Err(std::io::Error::other("injected EIO on STREAMINFO seek"));
            }
            self.buf.seek(pos)
        }
    }

    #[test]
    fn finish_surfaces_seek_and_flush_errors() {
        // 1. Seek failure during STREAMINFO rewrite in finish()
        let sink1 = FailOnSeekOrFlush {
            buf: std::io::Cursor::new(Vec::new()),
            fail_seek: true,
            fail_flush: false,
        };
        let mut enc1 =
            FlacEncoder::create_with_writer(Box::new(sink1), "mem1", 48_000, 1, 16, 5, 1024, &[])
                .expect("create");
        enc1.write_interleaved(&vec![100i32; 1024]).expect("write");
        let err1 = enc1
            .finish()
            .expect_err("seek error during finish must fail");
        assert!(err1.contains("STREAMINFO seek"), "err1={err1}");

        // 2. Final flush error after encoder finishes
        let sink2 = FailOnSeekOrFlush {
            buf: std::io::Cursor::new(Vec::new()),
            fail_seek: false,
            fail_flush: true,
        };
        let mut enc2 =
            FlacEncoder::create_with_writer(Box::new(sink2), "mem2", 48_000, 1, 16, 5, 1024, &[])
                .expect("create");
        enc2.write_interleaved(&vec![100i32; 1024]).expect("write");
        let err2 = enc2
            .finish()
            .expect_err("flush error during finish must fail");
        assert!(err2.contains("ENOSPC on flush"), "err2={err2}");
    }

    struct DropTrackingWriter {
        buf: std::sync::Arc<std::sync::Mutex<std::io::Cursor<Vec<u8>>>>,
        fail_writes: bool,
        dropped: std::sync::Arc<std::sync::atomic::AtomicBool>,
    }

    impl Drop for DropTrackingWriter {
        fn drop(&mut self) {
            self.dropped
                .store(true, std::sync::atomic::Ordering::SeqCst);
        }
    }

    impl Write for DropTrackingWriter {
        fn write(&mut self, data: &[u8]) -> std::io::Result<usize> {
            if self.fail_writes {
                return Err(std::io::Error::other("injected write error during init"));
            }
            self.buf.lock().unwrap().write(data)
        }
        fn flush(&mut self) -> std::io::Result<()> {
            self.buf.lock().unwrap().flush()
        }
    }

    impl Seek for DropTrackingWriter {
        fn seek(&mut self, pos: SeekFrom) -> std::io::Result<u64> {
            self.buf.lock().unwrap().seek(pos)
        }
    }

    #[test]
    fn f5_flac_encoder_owns_sink_as_raw_pointer_without_box_aliasing_or_leaks() {
        use std::sync::atomic::{AtomicBool, Ordering};
        use std::sync::{Arc, Mutex};

        // 1. FlacEncoder must store `sink` as `*mut FlacWriteSink` (created via
        //    `Box::into_raw`), never `Box<FlacWriteSink>` (which asserts `noalias`
        //    and causes aliasing UB while libFLAC holds `client_data`).
        let dropped_ok = Arc::new(AtomicBool::new(false));
        let buf_ok = Arc::new(Mutex::new(std::io::Cursor::new(Vec::new())));
        let writer_ok = DropTrackingWriter {
            buf: Arc::clone(&buf_ok),
            fail_writes: false,
            dropped: Arc::clone(&dropped_ok),
        };
        let mut enc = FlacEncoder::create_with_writer(
            Box::new(writer_ok),
            "raw_ptr_ok",
            48_000,
            1,
            16,
            5,
            1024,
            &[],
        )
        .expect("create encoder");

        let sink_type = std::any::type_name_of_val(&enc.sink);
        assert!(
            sink_type.starts_with("*mut "),
            "FlacEncoder.sink must be `*mut FlacWriteSink` (via Box::into_raw), not `{sink_type}`"
        );
        enc.write_interleaved(&vec![42i32; 512]).expect("write");
        assert!(!dropped_ok.load(Ordering::SeqCst));
        assert_eq!(enc.finish().expect("finish"), 512);
        assert!(
            dropped_ok.load(Ordering::SeqCst),
            "FlacWriteSink must be freed on Drop after finish"
        );
        // Verify libFLAC genuinely exercised write/tell/seek callbacks through FlacEncoder
        // to seek back and finalize exact STREAMINFO total_samples + non-zero MD5.
        let tmp = tempfile::tempdir().unwrap();
        let out_path = tmp.path().join("raw_ptr_ok.flac");
        std::fs::write(&out_path, buf_ok.lock().unwrap().get_ref()).unwrap();
        let hdr = parse_flac_header(&out_path).expect("valid finalized FLAC header");
        assert_eq!(hdr.total_samples, 512);
        assert_eq!(hdr.sample_rate_hz, 48_000);
        assert_ne!(
            hdr.md5, [0u8; 16],
            "seek_cb/tell_cb must rewrite STREAMINFO MD5 on finish"
        );

        // 2. Setup/init_stream failure must free `sink` cleanly without leaking.
        let dropped_err = Arc::new(AtomicBool::new(false));
        let writer_err = DropTrackingWriter {
            buf: Arc::new(Mutex::new(std::io::Cursor::new(Vec::new()))),
            fail_writes: true,
            dropped: Arc::clone(&dropped_err),
        };
        let err = FlacEncoder::create_with_writer(
            Box::new(writer_err),
            "raw_ptr_err",
            48_000,
            1,
            16,
            5,
            1024,
            &[],
        )
        .err()
        .expect("write failure during init_stream must return Err");
        assert!(err.contains("injected write error"), "err={err}");
        assert!(
            dropped_err.load(Ordering::SeqCst),
            "FlacWriteSink must be freed on init_stream error path"
        );

        // 3. Dropping an open FlacEncoder mid-segment without calling finish()
        //    (abort/error path) must finish/delete the C encoder and free `sink`
        //    via Box::from_raw without leaking or double-freeing.
        let dropped_abort = Arc::new(AtomicBool::new(false));
        let writer_abort = DropTrackingWriter {
            buf: Arc::new(Mutex::new(std::io::Cursor::new(Vec::new()))),
            fail_writes: false,
            dropped: Arc::clone(&dropped_abort),
        };
        {
            let mut enc_abort = FlacEncoder::create_with_writer(
                Box::new(writer_abort),
                "raw_ptr_abort",
                48_000,
                1,
                16,
                5,
                1024,
                &[],
            )
            .expect("create encoder for drop-without-finish");
            enc_abort
                .write_interleaved(&vec![7i32; 512])
                .expect("write mid-segment");
            assert!(!dropped_abort.load(Ordering::SeqCst));
        }
        assert!(
            dropped_abort.load(Ordering::SeqCst),
            "FlacWriteSink must be freed when FlacEncoder is dropped without finish()"
        );
    }
}
