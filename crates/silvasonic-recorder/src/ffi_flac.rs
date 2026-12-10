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
union FlacFrameNumber {
    frame_number: u32,
    sample_number: u64,
}

/// Exact prefix of C `FLAC__Frame` (`FLAC__FrameHeader` sits at offset 0).
#[repr(C)]
#[allow(dead_code)]
struct FlacFrameHeader {
    blocksize: c_uint,
    sample_rate: c_uint,
    channels: c_uint,
    channel_assignment: c_int,
    bits_per_sample: c_uint,
    number_type: c_int,
    number: FlacFrameNumber,
    crc: u8,
}

const FLAC_FRAME_NUMBER_TYPE_FRAME_NUMBER: c_int = 0;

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
const FLAC_DECODER_READ_STATUS_CONTINUE: c_int = 0;
const FLAC_DECODER_READ_STATUS_END_OF_STREAM: c_int = 1;
const FLAC_DECODER_READ_STATUS_ABORT: c_int = 2;
const FLAC_DECODER_SEEK_STATUS_OK: c_int = 0;
const FLAC_DECODER_SEEK_STATUS_ERROR: c_int = 1;
const FLAC_DECODER_TELL_STATUS_OK: c_int = 0;
const FLAC_DECODER_TELL_STATUS_ERROR: c_int = 1;
const FLAC_DECODER_LENGTH_STATUS_OK: c_int = 0;
const FLAC_DECODER_LENGTH_STATUS_ERROR: c_int = 1;
const FLAC_DECODER_STATE_END_OF_STREAM: c_int = 4;
const FLAC_DECODER_STATE_ABORTED: c_int = 7;
const FLAC_DECODER_STATE_MEMORY_ALLOCATION_ERROR: c_int = 8;
const FLAC_DECODER_ERROR_STATUS_LOST_SYNC: c_int = 0;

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

type FlacDecoderReadCb = extern "C" fn(
    decoder: *const FlacStreamDecoder,
    buffer: *mut u8,
    bytes: *mut usize,
    client_data: *mut c_void,
) -> c_int;

type FlacDecoderSeekCb = extern "C" fn(
    decoder: *const FlacStreamDecoder,
    absolute_byte_offset: u64,
    client_data: *mut c_void,
) -> c_int;

type FlacDecoderTellCb = extern "C" fn(
    decoder: *const FlacStreamDecoder,
    absolute_byte_offset: *mut u64,
    client_data: *mut c_void,
) -> c_int;

type FlacDecoderLengthCb = extern "C" fn(
    decoder: *const FlacStreamDecoder,
    stream_length: *mut u64,
    client_data: *mut c_void,
) -> c_int;

type FlacDecoderEofCb =
    extern "C" fn(decoder: *const FlacStreamDecoder, client_data: *mut c_void) -> c_int;

type FlacDecoderWriteCb = extern "C" fn(
    decoder: *const FlacStreamDecoder,
    frame: *const FlacFrameHeader,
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
    fn FLAC__stream_decoder_init_stream(
        decoder: *mut FlacStreamDecoder,
        read_callback: FlacDecoderReadCb,
        seek_callback: Option<FlacDecoderSeekCb>,
        tell_callback: Option<FlacDecoderTellCb>,
        length_callback: Option<FlacDecoderLengthCb>,
        eof_callback: Option<FlacDecoderEofCb>,
        write_callback: FlacDecoderWriteCb,
        metadata_callback: Option<FlacDecoderMetadataCb>,
        error_callback: FlacDecoderErrorCb,
        client_data: *mut c_void,
    ) -> c_int;
    fn FLAC__stream_decoder_process_until_end_of_stream(decoder: *mut FlacStreamDecoder) -> c_int;
    fn FLAC__stream_decoder_finish(decoder: *mut FlacStreamDecoder) -> c_int;
    fn FLAC__stream_decoder_get_state(decoder: *const FlacStreamDecoder) -> c_int;
    fn FLAC__stream_decoder_get_resolved_state_string(
        decoder: *const FlacStreamDecoder,
    ) -> *const c_char;
    fn FLAC__stream_decoder_get_decode_position(
        decoder: *const FlacStreamDecoder,
        position: *mut u64,
    ) -> c_int;
}

pub(crate) trait ReadSeek: Read + Seek {}
impl<T: Read + Seek> ReadSeek for T {}

pub(crate) type ReaderOpener = dyn Fn(&Path) -> std::io::Result<Box<dyn ReadSeek>>;

pub(crate) fn open_file_reader(path: &Path) -> std::io::Result<Box<dyn ReadSeek>> {
    Ok(Box::new(File::open(path)?))
}

struct FlacReadSource {
    reader: Box<dyn ReadSeek>,
    stream_len: Option<u64>,
    eof: bool,
    last_io_error: Option<std::io::Error>,
}

impl FlacReadSource {
    fn new(reader: Box<dyn ReadSeek>) -> Self {
        Self {
            reader,
            stream_len: None,
            eof: false,
            last_io_error: None,
        }
    }
}

struct DecoderClient<S> {
    source: FlacReadSource,
    inner: S,
}

extern "C" fn decoder_read_cb<S>(
    _decoder: *const FlacStreamDecoder,
    buffer: *mut u8,
    bytes: *mut usize,
    client_data: *mut c_void,
) -> c_int {
    // SAFETY: `buffer` has capacity `*bytes` and `client_data` points to pinned `DecoderClient<S>`.
    unsafe {
        let client = &mut *(client_data as *mut DecoderClient<S>);
        let req = *bytes;
        if req == 0 {
            return FLAC_DECODER_READ_STATUS_ABORT;
        }
        let slice = std::slice::from_raw_parts_mut(buffer, req);
        loop {
            match client.source.reader.read(slice) {
                Ok(0) => {
                    *bytes = 0;
                    client.source.eof = true;
                    return FLAC_DECODER_READ_STATUS_END_OF_STREAM;
                }
                Ok(n) => {
                    *bytes = n;
                    return FLAC_DECODER_READ_STATUS_CONTINUE;
                }
                Err(ref e) if e.kind() == std::io::ErrorKind::Interrupted => continue,
                Err(err) => {
                    *bytes = 0;
                    client.source.last_io_error = Some(err);
                    return FLAC_DECODER_READ_STATUS_ABORT;
                }
            }
        }
    }
}

extern "C" fn decoder_seek_cb<S>(
    _decoder: *const FlacStreamDecoder,
    absolute_byte_offset: u64,
    client_data: *mut c_void,
) -> c_int {
    // SAFETY: `client_data` points to pinned `DecoderClient<S>`.
    unsafe {
        let client = &mut *(client_data as *mut DecoderClient<S>);
        match client
            .source
            .reader
            .seek(SeekFrom::Start(absolute_byte_offset))
        {
            Ok(_) => {
                client.source.eof = false;
                FLAC_DECODER_SEEK_STATUS_OK
            }
            Err(err) => {
                client.source.last_io_error = Some(err);
                FLAC_DECODER_SEEK_STATUS_ERROR
            }
        }
    }
}

extern "C" fn decoder_tell_cb<S>(
    _decoder: *const FlacStreamDecoder,
    absolute_byte_offset: *mut u64,
    client_data: *mut c_void,
) -> c_int {
    // SAFETY: `client_data` and `absolute_byte_offset` are valid pointers.
    unsafe {
        let client = &mut *(client_data as *mut DecoderClient<S>);
        match client.source.reader.stream_position() {
            Ok(pos) => {
                *absolute_byte_offset = pos;
                FLAC_DECODER_TELL_STATUS_OK
            }
            Err(err) => {
                client.source.last_io_error = Some(err);
                FLAC_DECODER_TELL_STATUS_ERROR
            }
        }
    }
}

extern "C" fn decoder_length_cb<S>(
    _decoder: *const FlacStreamDecoder,
    stream_length: *mut u64,
    client_data: *mut c_void,
) -> c_int {
    // SAFETY: `client_data` and `stream_length` are valid pointers.
    unsafe {
        let client = &mut *(client_data as *mut DecoderClient<S>);
        if let Some(len) = client.source.stream_len {
            *stream_length = len;
            return FLAC_DECODER_LENGTH_STATUS_OK;
        }
        match client.source.reader.stream_position().and_then(|pos| {
            let len = client.source.reader.seek(SeekFrom::End(0))?;
            client.source.reader.seek(SeekFrom::Start(pos))?;
            Ok(len)
        }) {
            Ok(len) => {
                client.source.stream_len = Some(len);
                *stream_length = len;
                FLAC_DECODER_LENGTH_STATUS_OK
            }
            Err(err) => {
                client.source.last_io_error = Some(err);
                FLAC_DECODER_LENGTH_STATUS_ERROR
            }
        }
    }
}

extern "C" fn decoder_eof_cb<S>(
    _decoder: *const FlacStreamDecoder,
    client_data: *mut c_void,
) -> c_int {
    // SAFETY: `client_data` points to pinned `DecoderClient<S>`.
    unsafe {
        let client = &*(client_data as *const DecoderClient<S>);
        c_int::from(client.source.eof)
    }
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

/// Vorbis comment tag written on rescued FLAC files when interior frames were
/// replaced with zeros to preserve the recording timeline (C-1 / M-2).
pub const RESCUED_REPLACED_FRAMES_TAG: &str = "SILVASONIC_RESCUED_REPLACED_FRAMES";

/// Vorbis comment tag written on rescued FLAC files when audio at the tail was
/// lost (an undecodable last frame, or a finished/marked file shorter than its
/// `STREAMINFO.total_samples`). Holds a positive frame count or `"unknown"` —
/// never `"0"` (M-2).
pub const RESCUED_DROPPED_TAIL_FRAMES_TAG: &str = "SILVASONIC_RESCUED_DROPPED_TAIL_FRAMES";

/// Vorbis comment tag written on cleanly cut unfinished orphans whose stream
/// simply ended at EOF without corruption (Outcome 1 of M-2, not counted as damage).
pub const RESCUED_TAIL_TAG: &str = "SILVASONIC_RESCUED_TAIL";

/// Vorbis comment tag written on rescued FLAC files whose `STREAMINFO` audio
/// parameters disagreed with decoded frame headers and were repaired from the
/// frame headers (L-1).
pub const RESCUED_HEADER_REPAIRED_TAG: &str = "SILVASONIC_RESCUED_HEADER_REPAIRED";

/// Parsed FLAC STREAMINFO + Vorbis comments (pure Rust, RFC 9639).
#[derive(Debug, Clone)]
pub struct FlacHeaderInfo {
    pub sample_rate_hz: u32,
    pub channels: u32,
    pub bits_per_sample: u32,
    pub min_blocksize: u16,
    pub max_blocksize: u16,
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

    fn frame_start_sample(&self, hdr: &FlacFrameHeader) -> u64 {
        // SAFETY: `hdr.number_type` discriminates the C union per `FLAC/format.h`.
        unsafe {
            if hdr.number_type == FLAC_FRAME_NUMBER_TYPE_FRAME_NUMBER {
                let fixed_bs = if self.min_blocksize == self.max_blocksize && self.min_blocksize > 0
                {
                    u64::from(self.min_blocksize)
                } else {
                    u64::from(hdr.blocksize)
                };
                u64::from(hdr.number.frame_number).saturating_mul(fixed_bs)
            } else {
                hdr.number.sample_number
            }
        }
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
    let mut file = open_file_reader(path).map_err(|e| format!("open {}: {e}", path.display()))?;
    parse_flac_header_from_reader(file.as_mut(), path)
}

pub(crate) fn parse_flac_header_from_reader(
    file: &mut dyn Read,
    path: &Path,
) -> Result<Option<FlacHeaderInfo>, String> {
    let mut magic = [0u8; 4];
    match file.read_exact(&mut magic) {
        Ok(()) => {}
        Err(e) if e.kind() == std::io::ErrorKind::UnexpectedEof => return Ok(None),
        Err(e) => return Err(format!("read {}: {e}", path.display())),
    }
    if &magic != b"fLaC" {
        return Ok(None);
    }

    struct ParsedStreamInfo {
        sample_rate_hz: u32,
        channels: u32,
        bits_per_sample: u32,
        min_blocksize: u16,
        max_blocksize: u16,
        total_samples: u64,
        md5: [u8; 16],
    }

    let mut streaminfo: Option<ParsedStreamInfo> = None;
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
            let min_blocksize = u16::from_be_bytes([payload[0], payload[1]]);
            let max_blocksize = u16::from_be_bytes([payload[2], payload[3]]);
            let sample_rate_hz = (u32::from(payload[10]) << 12)
                | (u32::from(payload[11]) << 4)
                | (u32::from(payload[12]) >> 4);
            let channels = ((u32::from(payload[12]) >> 1) & 0x07) + 1;
            let bits_per_sample =
                (((u32::from(payload[12]) & 0x01) << 4) | (u32::from(payload[13]) >> 4)) + 1;
            let total_samples = ((u64::from(payload[13]) & 0x0F) << 32)
                | u64::from(u32::from_be_bytes([
                    payload[14],
                    payload[15],
                    payload[16],
                    payload[17],
                ]));
            let mut md5 = [0u8; 16];
            md5.copy_from_slice(&payload[18..34]);
            streaminfo = Some(ParsedStreamInfo {
                sample_rate_hz,
                channels,
                bits_per_sample,
                min_blocksize,
                max_blocksize,
                total_samples,
                md5,
            });
        } else if block_type == 4 && len >= 8 {
            parse_vorbis_comment_block(&payload, &mut tags);
        }

        if is_last {
            break;
        }
    }

    let Some(si) = streaminfo else {
        return Ok(None);
    };
    if si.sample_rate_hz == 0
        || !(1..=8).contains(&si.channels)
        || !(4..=32).contains(&si.bits_per_sample)
    {
        return Ok(None);
    }
    Ok(Some(FlacHeaderInfo {
        sample_rate_hz: si.sample_rate_hz,
        channels: si.channels,
        bits_per_sample: si.bits_per_sample,
        min_blocksize: si.min_blocksize,
        max_blocksize: si.max_blocksize,
        total_samples: si.total_samples,
        md5: si.md5,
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

/// Quantified audio lost at the tail of a rescued FLAC segment (M-2).
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum TailLoss {
    /// Exact number of frames lost at the end (always > 0).
    Exact(u64),
    /// Tail audio could not be kept (e.g. corrupt last frame on an unfinished
    /// orphan whose final frame length cannot be known); tagged `"unknown"`, never `"0"`.
    Unknown,
}

impl TailLoss {
    pub fn frames(self) -> Option<u64> {
        match self {
            TailLoss::Exact(n) => Some(n),
            TailLoss::Unknown => None,
        }
    }

    pub fn tag_value(self) -> String {
        match self {
            TailLoss::Exact(n) => n.to_string(),
            TailLoss::Unknown => "unknown".to_string(),
        }
    }
}

/// Damage summary observed while rescuing a partial or corrupted FLAC stream (C-1 / L-1 / M-2).
#[derive(Debug, Clone, Copy, Default, PartialEq, Eq)]
pub struct FlacRescueDamage {
    /// Number of decoder error callbacks fired on interior or corrupt-tail audio
    /// (excludes clean EOF mid-frame cuts on unfinished orphans).
    pub decode_errors: u64,
    /// Number of audio frames filled with zeros inside the recording timeline
    /// (covering both sample-number gaps filled directly by us and synthetic silent
    /// frames inserted by `libFLAC >= 1.5` during error recovery).
    pub replaced_frames: u64,
    /// Audio dropped at the end (undecodable last frame, or finished/marked file
    /// shorter than `STREAMINFO.total_samples`). Never `Some(TailLoss::Exact(0))`.
    pub dropped_tail: Option<TailLoss>,
    /// True when an unfinished orphan was cleanly cut at EOF (possibly mid-frame)
    /// without corruption — Outcome 1 of M-2, NOT counted as damage.
    pub clean_tail_cut: bool,
    /// True when `STREAMINFO` sample rate, channel count, or bit depth disagreed
    /// with the first decodable frame header and was repaired from the frames (L-1).
    pub header_mismatch: bool,
}

impl FlacRescueDamage {
    pub fn is_damaged(&self) -> bool {
        self.decode_errors > 0
            || self.replaced_frames > 0
            || self.dropped_tail.is_some()
            || self.header_mismatch
    }
}

/// Outcome of verifying or rescuing a buffered FLAC file on startup.
#[derive(Debug)]
pub enum FlacRescueResult {
    /// Source file is already a complete, MD5-verified FLAC stream.
    AlreadyValid { info: FlacHeaderInfo, frames: u64 },
    /// Partial/unfinished FLAC had decodable frames re-encoded into `dst_path`
    /// with exact `STREAMINFO.total_samples` and a valid 128-bit PCM MD5.
    Reencoded {
        info: FlacHeaderInfo,
        frames: u64,
        damage: FlacRescueDamage,
    },
    /// Not a FLAC file, or contains zero decodable audio frames.
    Unrecoverable,
}

/// Pure-Rust timeline-preserving state machine for FLAC rescue (C-1).
///
/// Works identically across both `libFLAC <= 1.4` (which skips corrupt stretches
/// and jumps `frame->header.number`) and `libFLAC >= 1.5` (which resyncs to the
/// next frame and emits synthetic all-zero fill frames while `decode_position`
/// stays frozen at the resynced frame's byte offset).
#[derive(Debug, Default)]
pub(crate) struct RescueStreamAssembler {
    expected_next_sample: u64,
    interior_decode_errors: u64,
    trailing_errors: u64,
    trailing_corrupt_frame: bool,
    last_good_frame_end_pos: Option<u64>,
    replaced_frames: u64,
    in_error_recovery: bool,
    pending_zero: Option<(u64, u64)>,
    max_gap_frames: u64,
}

impl RescueStreamAssembler {
    pub(crate) fn new(max_gap_frames: u64) -> Self {
        Self {
            max_gap_frames,
            ..Self::default()
        }
    }

    #[cfg(test)]
    pub(crate) fn on_error(&mut self) {
        self.on_error_with_status(FLAC_DECODER_ERROR_STATUS_LOST_SYNC);
    }

    pub(crate) fn on_error_with_status(&mut self, status: c_int) {
        self.trailing_errors = self.trailing_errors.saturating_add(1);
        self.in_error_recovery = true;
        // Any error other than `LOST_SYNC` (e.g. `FRAME_CRC_MISMATCH`, `BAD_HEADER`,
        // `UNPARSEABLE_STREAM`, `BAD_METADATA`) proves bitstream corruption rather than
        // a clean EOF mid-frame cut.
        if status != FLAC_DECODER_ERROR_STATUS_LOST_SYNC {
            self.trailing_corrupt_frame = true;
        }
    }

    pub(crate) fn mark_trailing_corrupt(&mut self) {
        self.trailing_corrupt_frame = true;
    }

    pub(crate) fn last_good_frame_end_pos(&self) -> Option<u64> {
        self.last_good_frame_end_pos
    }

    pub(crate) fn has_unclassified_trailing_error(&self) -> bool {
        self.trailing_errors > 0 && !self.trailing_corrupt_frame
    }

    /// Process one decoded frame and return the number of missing zero frames
    /// the caller must emit BEFORE writing this frame to keep the timeline aligned.
    pub(crate) fn on_frame(
        &mut self,
        start_sample: u64,
        blocksize: u64,
        decode_pos: Option<u64>,
        all_zero: bool,
    ) -> Result<u64, String> {
        if self.trailing_errors > 0 {
            self.interior_decode_errors = self
                .interior_decode_errors
                .saturating_add(self.trailing_errors);
            self.trailing_errors = 0;
            self.trailing_corrupt_frame = false;
        }
        if decode_pos.is_some() {
            self.last_good_frame_end_pos = decode_pos;
        }
        if let Some((prev_pos, prev_blk)) = self.pending_zero.take() {
            // A real FLAC frame consumes bytes from the bitstream, so `decode_pos`
            // strictly advances. libFLAC >= 1.5 emits synthetic silent fill frames
            // back-to-back with `decode_pos` frozen at the resynced frame's offset.
            if decode_pos == Some(prev_pos) {
                self.replaced_frames = self.replaced_frames.saturating_add(prev_blk);
            }
        }

        let gap = if start_sample > self.expected_next_sample {
            let g = start_sample - self.expected_next_sample;
            if g > self.max_gap_frames {
                return Err(format!(
                    "FLAC rescue gap {g} frames exceeds safety cap {}",
                    self.max_gap_frames
                ));
            }
            self.replaced_frames = self.replaced_frames.saturating_add(g);
            g
        } else {
            0
        };

        self.expected_next_sample = self
            .expected_next_sample
            .saturating_add(gap)
            .saturating_add(blocksize);

        if self.in_error_recovery && all_zero {
            if let Some(pos) = decode_pos {
                self.pending_zero = Some((pos, blocksize));
            }
        } else {
            self.in_error_recovery = false;
        }
        Ok(gap)
    }

    pub(crate) fn total_frames(&self) -> u64 {
        self.expected_next_sample
    }

    #[cfg(test)]
    pub(crate) fn damage(&self) -> FlacRescueDamage {
        self.finalize_damage(self.expected_next_sample, [0u8; 16], false, false)
    }

    pub(crate) fn finalize_damage(
        &self,
        expected_total_samples: u64,
        orig_md5: [u8; 16],
        is_finished_target: bool,
        header_mismatch: bool,
    ) -> FlacRescueDamage {
        let decoded_frames = self.expected_next_sample;
        let is_expected_complete = is_finished_target || orig_md5 != [0u8; 16];
        let mut decode_errors = self.interior_decode_errors;
        let mut dropped_tail: Option<TailLoss> = None;
        let mut clean_tail_cut = false;

        if is_expected_complete {
            if expected_total_samples > decoded_frames {
                dropped_tail = Some(TailLoss::Exact(expected_total_samples - decoded_frames));
                decode_errors = decode_errors.saturating_add(self.trailing_errors);
            } else if self.trailing_corrupt_frame || self.trailing_errors > 0 {
                dropped_tail = Some(TailLoss::Unknown);
                decode_errors = decode_errors.saturating_add(self.trailing_errors);
            }
        } else if self.trailing_corrupt_frame {
            dropped_tail = Some(TailLoss::Unknown);
            decode_errors = decode_errors.saturating_add(self.trailing_errors);
        } else if self.trailing_errors > 0
            || (expected_total_samples > 0 && decoded_frames < expected_total_samples)
        {
            clean_tail_cut = true;
        }

        FlacRescueDamage {
            decode_errors,
            replaced_frames: self.replaced_frames,
            dropped_tail,
            clean_tail_cut,
            header_mismatch,
        }
    }
}

pub(crate) fn build_rescue_tags(
    base_tags: &[(String, String)],
    damage: FlacRescueDamage,
) -> Vec<(String, String)> {
    let mut out: Vec<(String, String)> = base_tags
        .iter()
        .filter(|(k, _)| {
            !k.eq_ignore_ascii_case(RESCUED_REPLACED_FRAMES_TAG)
                && !k.eq_ignore_ascii_case(RESCUED_DROPPED_TAIL_FRAMES_TAG)
                && !k.eq_ignore_ascii_case(RESCUED_TAIL_TAG)
                && !k.eq_ignore_ascii_case(RESCUED_HEADER_REPAIRED_TAG)
        })
        .cloned()
        .collect();
    if damage.replaced_frames > 0 {
        out.push((
            RESCUED_REPLACED_FRAMES_TAG.to_string(),
            damage.replaced_frames.to_string(),
        ));
    }
    if let Some(loss) = damage.dropped_tail {
        out.push((
            RESCUED_DROPPED_TAIL_FRAMES_TAG.to_string(),
            loss.tag_value(),
        ));
    }
    if damage.header_mismatch {
        out.push((RESCUED_HEADER_REPAIRED_TAG.to_string(), "true".to_string()));
    }
    if !damage.is_damaged() && damage.clean_tail_cut {
        out.push((RESCUED_TAIL_TAG.to_string(), "truncated".to_string()));
    }
    out
}

pub(crate) fn write_zero_frames(
    enc: &mut FlacEncoder,
    mut frames: u64,
    channels: usize,
    zero_buf: &mut Vec<i32>,
) -> Result<(), String> {
    const CHUNK_FRAMES: usize = 4096;
    while frames > 0 {
        let n = (frames.min(CHUNK_FRAMES as u64)) as usize;
        let needed = n * channels;
        if zero_buf.len() != needed {
            zero_buf.resize(needed, 0);
        }
        enc.write_interleaved(zero_buf)?;
        frames -= n as u64;
    }
    Ok(())
}

struct VerifyDecodeState {
    expected_sample_rate: u32,
    expected_channels: u32,
    expected_bits_per_sample: u32,
    frames: u64,
    had_error: bool,
    header_mismatch: bool,
}

extern "C" fn verify_write_cb(
    _decoder: *const FlacStreamDecoder,
    frame: *const FlacFrameHeader,
    _buffer: *const *const i32,
    client_data: *mut c_void,
) -> c_int {
    // SAFETY: `frame` and `client_data` are valid pointers supplied by libFLAC / caller.
    unsafe {
        let client = &mut *(client_data as *mut DecoderClient<VerifyDecodeState>);
        let state = &mut client.inner;
        let hdr = &*frame;
        if hdr.sample_rate != state.expected_sample_rate
            || hdr.channels != state.expected_channels
            || hdr.bits_per_sample != state.expected_bits_per_sample
        {
            state.header_mismatch = true;
        }
        state.frames = state.frames.saturating_add(u64::from(hdr.blocksize));
    }
    FLAC_DECODER_WRITE_STATUS_CONTINUE
}

extern "C" fn verify_error_cb(
    _decoder: *const FlacStreamDecoder,
    _status: c_int,
    client_data: *mut c_void,
) {
    // SAFETY: `client_data` points to caller's `DecoderClient<VerifyDecodeState>`.
    unsafe {
        let client = &mut *(client_data as *mut DecoderClient<VerifyDecodeState>);
        client.inner.had_error = true;
    }
}

fn verify_complete_flac(
    path: &Path,
    info: &FlacHeaderInfo,
    open_reader: &ReaderOpener,
) -> Result<Option<u64>, String> {
    let reader = open_reader(path).map_err(|e| format!("open {}: {e}", path.display()))?;
    let mut client = DecoderClient {
        source: FlacReadSource::new(reader),
        inner: VerifyDecodeState {
            expected_sample_rate: info.sample_rate_hz,
            expected_channels: info.channels,
            expected_bits_per_sample: info.bits_per_sample,
            frames: 0,
            had_error: false,
            header_mismatch: false,
        },
    };
    // SAFETY: standard libFLAC stream decoder lifecycle on stack-pinned `client`.
    unsafe {
        let dec = FLAC__stream_decoder_new();
        if dec.is_null() {
            return Err("FLAC__stream_decoder_new returned null".to_string());
        }
        if FLAC__stream_decoder_set_md5_checking(dec, 1) == 0 {
            FLAC__stream_decoder_delete(dec);
            return Err("FLAC set_md5_checking(1) failed".to_string());
        }
        let status = FLAC__stream_decoder_init_stream(
            dec,
            decoder_read_cb::<VerifyDecodeState>,
            Some(decoder_seek_cb::<VerifyDecodeState>),
            Some(decoder_tell_cb::<VerifyDecodeState>),
            Some(decoder_length_cb::<VerifyDecodeState>),
            Some(decoder_eof_cb::<VerifyDecodeState>),
            verify_write_cb,
            None,
            verify_error_cb,
            (&mut client as *mut DecoderClient<VerifyDecodeState>) as *mut c_void,
        );
        if status != FLAC_DECODER_INIT_STATUS_OK {
            FLAC__stream_decoder_delete(dec);
            if let Some(io_err) = client.source.last_io_error {
                return Err(format!(
                    "FLAC verify init I/O error for {}: {io_err}",
                    path.display()
                ));
            }
            return Err(format!(
                "FLAC verify init failed (status={status}) for {}",
                path.display()
            ));
        }
        let proc_ok = FLAC__stream_decoder_process_until_end_of_stream(dec) != 0;
        let end_state = FLAC__stream_decoder_get_state(dec);
        let state_str = CStr::from_ptr(FLAC__stream_decoder_get_resolved_state_string(dec))
            .to_string_lossy()
            .into_owned();
        let finish_ok = FLAC__stream_decoder_finish(dec) != 0;
        FLAC__stream_decoder_delete(dec);

        if let Some(io_err) = client.source.last_io_error {
            return Err(format!(
                "FLAC verify read I/O error for {}: {io_err}",
                path.display()
            ));
        }
        if end_state == FLAC_DECODER_STATE_ABORTED
            || end_state == FLAC_DECODER_STATE_MEMORY_ALLOCATION_ERROR
        {
            return Err(format!(
                "FLAC verify aborted (state={state_str}) for {}",
                path.display()
            ));
        }
        if proc_ok
            && finish_ok
            && end_state == FLAC_DECODER_STATE_END_OF_STREAM
            && !client.inner.had_error
            && !client.inner.header_mismatch
            && client.inner.frames == info.total_samples
            && client.inner.frames > 0
        {
            Ok(Some(client.inner.frames))
        } else {
            Ok(None)
        }
    }
}

/// Check whether all decoded samples in `buffer` are zero.
///
/// # Safety
/// `buffer` must point to `channels` valid channel buffers, each of length `blocksize`.
unsafe fn decoded_frame_all_zero(
    buffer: *const *const i32,
    channels: usize,
    blocksize: usize,
) -> bool {
    for c in 0..channels {
        let chan_ptr = *buffer.add(c);
        let slice = std::slice::from_raw_parts(chan_ptr, blocksize);
        if slice.iter().any(|&s| s != 0) {
            return false;
        }
    }
    true
}

/// Read `libFLAC`'s current byte offset in the input stream, if available.
///
/// # Safety
/// `decoder` must be a valid initialized `FLAC__StreamDecoder`.
unsafe fn decoder_position(decoder: *const FlacStreamDecoder) -> Option<u64> {
    let mut pos: u64 = 0;
    if FLAC__stream_decoder_get_decode_position(decoder, &mut pos) != 0 {
        Some(pos)
    } else {
        None
    }
}

struct InspectDecodeState<'a> {
    info: &'a FlacHeaderInfo,
    assembler: RescueStreamAssembler,
    effective_format: Option<(u32, u32, u32)>,
    header_mismatch: bool,
    corrupt_abort: bool,
}

extern "C" fn inspect_write_cb(
    decoder: *const FlacStreamDecoder,
    frame: *const FlacFrameHeader,
    buffer: *const *const i32,
    client_data: *mut c_void,
) -> c_int {
    // SAFETY: `frame`, `buffer`, `decoder`, and `client_data` are valid for this callback.
    unsafe {
        let client = &mut *(client_data as *mut DecoderClient<InspectDecodeState<'_>>);
        let state = &mut client.inner;
        let hdr = &*frame;
        let blocksize = hdr.blocksize as usize;
        let channels = hdr.channels as usize;
        if blocksize == 0
            || hdr.sample_rate == 0
            || !(1..=8).contains(&hdr.channels)
            || !(4..=32).contains(&hdr.bits_per_sample)
        {
            state.corrupt_abort = true;
            return FLAC_DECODER_WRITE_STATUS_ABORT;
        }
        if let Some((sr, ch, bps)) = state.effective_format {
            if hdr.sample_rate != sr || hdr.channels != ch || hdr.bits_per_sample != bps {
                state.corrupt_abort = true;
                return FLAC_DECODER_WRITE_STATUS_ABORT;
            }
        } else {
            state.effective_format = Some((hdr.sample_rate, hdr.channels, hdr.bits_per_sample));
            if hdr.sample_rate != state.info.sample_rate_hz
                || hdr.channels != state.info.channels
                || hdr.bits_per_sample != state.info.bits_per_sample
            {
                state.header_mismatch = true;
            }
        }
        let start_sample = state.info.frame_start_sample(hdr);
        let pos = decoder_position(decoder);
        let all_zero = decoded_frame_all_zero(buffer, channels, blocksize);
        if state
            .assembler
            .on_frame(start_sample, blocksize as u64, pos, all_zero)
            .is_err()
        {
            state.corrupt_abort = true;
            return FLAC_DECODER_WRITE_STATUS_ABORT;
        }
    }
    FLAC_DECODER_WRITE_STATUS_CONTINUE
}

extern "C" fn inspect_error_cb(
    _decoder: *const FlacStreamDecoder,
    status: c_int,
    client_data: *mut c_void,
) {
    // SAFETY: `client_data` points to caller's `DecoderClient<InspectDecodeState>`.
    unsafe {
        let client = &mut *(client_data as *mut DecoderClient<InspectDecodeState<'_>>);
        client.inner.assembler.on_error_with_status(status);
    }
}

struct ReencodeDecodeState<'a> {
    info: &'a FlacHeaderInfo,
    assembler: RescueStreamAssembler,
    encoder: FlacEncoder,
    interleaved: Vec<i32>,
    zero_buf: Vec<i32>,
    encode_err: Option<String>,
}

extern "C" fn reencode_write_cb(
    decoder: *const FlacStreamDecoder,
    frame: *const FlacFrameHeader,
    buffer: *const *const i32,
    client_data: *mut c_void,
) -> c_int {
    // SAFETY: `frame`, `buffer`, `decoder`, and `client_data` are valid pointers for this callback.
    unsafe {
        let client = &mut *(client_data as *mut DecoderClient<ReencodeDecodeState<'_>>);
        let state = &mut client.inner;
        let hdr = &*frame;
        let blocksize = hdr.blocksize as usize;
        let channels = hdr.channels as usize;
        if blocksize == 0 || channels != state.info.channels as usize {
            return FLAC_DECODER_WRITE_STATUS_ABORT;
        }

        let start_sample = state.info.frame_start_sample(hdr);
        let pos = decoder_position(decoder);
        let all_zero = decoded_frame_all_zero(buffer, channels, blocksize);
        let gap = match state
            .assembler
            .on_frame(start_sample, blocksize as u64, pos, all_zero)
        {
            Ok(g) => g,
            Err(err) => {
                state.encode_err = Some(err);
                return FLAC_DECODER_WRITE_STATUS_ABORT;
            }
        };

        if gap > 0 {
            if let Err(err) =
                write_zero_frames(&mut state.encoder, gap, channels, &mut state.zero_buf)
            {
                state.encode_err = Some(err);
                return FLAC_DECODER_WRITE_STATUS_ABORT;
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

        if let Err(err) = state.encoder.write_interleaved(&state.interleaved) {
            state.encode_err = Some(err);
            return FLAC_DECODER_WRITE_STATUS_ABORT;
        }
    }
    FLAC_DECODER_WRITE_STATUS_CONTINUE
}

extern "C" fn reencode_error_cb(
    _decoder: *const FlacStreamDecoder,
    status: c_int,
    client_data: *mut c_void,
) {
    // SAFETY: `client_data` points to caller's `DecoderClient<ReencodeDecodeState>`.
    unsafe {
        let client = &mut *(client_data as *mut DecoderClient<ReencodeDecodeState<'_>>);
        client.inner.assembler.on_error_with_status(status);
    }
}

/// Inspect a FLAC file; if already complete and MD5-valid, report `AlreadyValid`.
/// Otherwise decode every valid frame, fill any sample-number gaps with exact
/// zero stretches to preserve the recording timeline, classify clean tail cuts vs
/// interior damage vs dropped tail audio (C-1 / L-1 / M-2), and re-encode into
/// `dst_path` with exact `STREAMINFO.total_samples` and a valid MD5.
pub fn verify_or_rescue_flac(
    src_path: &Path,
    dst_path: &Path,
    compression_level: u32,
) -> Result<FlacRescueResult, String> {
    verify_or_rescue_flac_with_opener(
        src_path,
        dst_path,
        compression_level,
        false,
        &open_file_reader,
    )
}

/// Like [`verify_or_rescue_flac`], for a finished, promoted file marked in
/// `.buffer/pending_sync/` where `STREAMINFO.total_samples` records the expected
/// completed length and any shortfall is counted as dropped tail audio (M-2).
pub fn verify_or_rescue_marked_flac(
    src_path: &Path,
    dst_path: &Path,
    compression_level: u32,
) -> Result<FlacRescueResult, String> {
    verify_or_rescue_flac_with_opener(
        src_path,
        dst_path,
        compression_level,
        true,
        &open_file_reader,
    )
}

pub(crate) fn verify_or_rescue_flac_with_opener(
    src_path: &Path,
    dst_path: &Path,
    compression_level: u32,
    is_finished_target: bool,
    open_reader: &ReaderOpener,
) -> Result<FlacRescueResult, String> {
    let mut hdr_reader =
        open_reader(src_path).map_err(|e| format!("open {}: {e}", src_path.display()))?;
    let Some(info) = parse_flac_header_from_reader(hdr_reader.as_mut(), src_path)? else {
        return Ok(FlacRescueResult::Unrecoverable);
    };
    drop(hdr_reader);

    if info.total_samples > 0 && info.md5 != [0u8; 16] {
        if let Some(frames) = verify_complete_flac(src_path, &info, open_reader)? {
            return Ok(FlacRescueResult::AlreadyValid { info, frames });
        }
    }

    let max_gap_frames = info
        .total_samples
        .max(u64::from(info.sample_rate_hz).saturating_mul(3600));

    // Pass 1: inspect total timeline length and damage (errors + replaced frames)
    // in O(1) RAM before creating the output encoder so Vorbis tags are exact.
    let inspect_reader =
        open_reader(src_path).map_err(|e| format!("open {}: {e}", src_path.display()))?;
    let mut inspect_client = DecoderClient {
        source: FlacReadSource::new(inspect_reader),
        inner: InspectDecodeState {
            info: &info,
            assembler: RescueStreamAssembler::new(max_gap_frames),
            effective_format: None,
            header_mismatch: false,
            corrupt_abort: false,
        },
    };
    let (inspect_proc_ok, inspect_end_state, inspect_state_str) =
        // SAFETY: stack-pinned callback state for synchronous decode.
        unsafe {
            let dec = FLAC__stream_decoder_new();
            if dec.is_null() {
                return Err("FLAC__stream_decoder_new returned null".to_string());
            }
            if FLAC__stream_decoder_set_md5_checking(dec, 0) == 0 {
                FLAC__stream_decoder_delete(dec);
                return Err("FLAC set_md5_checking(0) failed".to_string());
            }
            let status = FLAC__stream_decoder_init_stream(
                dec,
                decoder_read_cb::<InspectDecodeState<'_>>,
                Some(decoder_seek_cb::<InspectDecodeState<'_>>),
                Some(decoder_tell_cb::<InspectDecodeState<'_>>),
                Some(decoder_length_cb::<InspectDecodeState<'_>>),
                Some(decoder_eof_cb::<InspectDecodeState<'_>>),
                inspect_write_cb,
                None,
                inspect_error_cb,
                (&mut inspect_client as *mut DecoderClient<InspectDecodeState<'_>>) as *mut c_void,
            );
            if status != FLAC_DECODER_INIT_STATUS_OK {
                FLAC__stream_decoder_delete(dec);
                if let Some(io_err) = inspect_client.source.last_io_error {
                    return Err(format!(
                        "FLAC inspect init I/O error for {}: {io_err}",
                        src_path.display()
                    ));
                }
                return Err(format!(
                    "FLAC decoder init failed (status={status}) for {}",
                    src_path.display()
                ));
            }
            let proc_ok = FLAC__stream_decoder_process_until_end_of_stream(dec) != 0;
            let end_state = FLAC__stream_decoder_get_state(dec);
            let state_str = CStr::from_ptr(FLAC__stream_decoder_get_resolved_state_string(dec))
                .to_string_lossy()
                .into_owned();
            let _ = FLAC__stream_decoder_finish(dec);
            FLAC__stream_decoder_delete(dec);
            (proc_ok, end_state, state_str)
        };

    if let Some(io_err) = inspect_client.source.last_io_error {
        return Err(format!(
            "FLAC inspect read I/O error for {}: {io_err}",
            src_path.display()
        ));
    }
    if inspect_client.inner.corrupt_abort {
        return Ok(FlacRescueResult::Unrecoverable);
    }
    if !inspect_proc_ok || inspect_end_state != FLAC_DECODER_STATE_END_OF_STREAM {
        return Err(format!(
            "FLAC inspect ended unexpectedly (proc_ok={inspect_proc_ok}, state={inspect_state_str}) for {}",
            src_path.display()
        ));
    }
    if inspect_client.inner.assembler.total_frames() == 0 {
        return Ok(FlacRescueResult::Unrecoverable);
    }

    // For an unfinished orphan whose only trailing error was `LOST_SYNC`, inspect the
    // bytes right after the last valid frame: a clean mid-frame EOF cut begins with a valid
    // FLAC frame sync (`0xFF 0xF8` / `0xFF 0xF9`, or a 1-byte `0xFF` cut); non-sync
    // bytes (e.g. a wiped/corrupt last frame) indicate lost tail audio (M-2).
    if !is_finished_target
        && info.md5 == [0u8; 16]
        && inspect_client
            .inner
            .assembler
            .has_unclassified_trailing_error()
    {
        if let Some(pos) = inspect_client.inner.assembler.last_good_frame_end_pos() {
            inspect_client
                .source
                .reader
                .seek(SeekFrom::Start(pos))
                .map_err(|err| {
                    format!(
                        "FLAC inspect tail-check seek I/O error for {}: {err}",
                        src_path.display()
                    )
                })?;
            let mut prefix = [0u8; 2];
            let mut read_n = 0usize;
            while read_n < 2 {
                match inspect_client.source.reader.read(&mut prefix[read_n..]) {
                    Ok(0) => break,
                    Ok(n) => read_n += n,
                    Err(ref e) if e.kind() == std::io::ErrorKind::Interrupted => continue,
                    Err(err) => {
                        return Err(format!(
                            "FLAC inspect tail-check read I/O error for {}: {err}",
                            src_path.display()
                        ));
                    }
                }
            }
            let valid_truncated_sync = match read_n {
                0 => true,
                1 => prefix[0] == 0xFF,
                _ => prefix[0] == 0xFF && (prefix[1] & 0xFE) == 0xF8,
            };
            if !valid_truncated_sync {
                inspect_client.inner.assembler.mark_trailing_corrupt();
            }
        }
    }

    let planned_frames = inspect_client.inner.assembler.total_frames();
    let damage = inspect_client.inner.assembler.finalize_damage(
        info.total_samples,
        info.md5,
        is_finished_target,
        inspect_client.inner.header_mismatch,
    );
    let effective_format = inspect_client.inner.effective_format;
    drop(inspect_client);

    let mut eff_info = info;
    if let Some((sr, ch, bps)) = effective_format {
        eff_info.sample_rate_hz = sr;
        eff_info.channels = ch;
        eff_info.bits_per_sample = bps;
    }
    let rescue_tags = build_rescue_tags(&eff_info.tags, damage);
    let tag_refs: Vec<(&str, &str)> = rescue_tags
        .iter()
        .map(|(k, v)| (k.as_str(), v.as_str()))
        .collect();

    // Pass 2: stream decoded frames + any missing gap zeros directly into `dst_path`.
    let encoder = FlacEncoder::create(
        dst_path,
        eff_info.sample_rate_hz,
        eff_info.channels,
        eff_info.bits_per_sample,
        compression_level,
        planned_frames,
        &tag_refs,
    )?;

    let reencode_reader = match open_reader(src_path) {
        Ok(r) => r,
        Err(e) => {
            drop(encoder);
            let _ = std::fs::remove_file(dst_path);
            return Err(format!("open {}: {e}", src_path.display()));
        }
    };
    let mut reencode_client = DecoderClient {
        source: FlacReadSource::new(reencode_reader),
        inner: ReencodeDecodeState {
            info: &eff_info,
            assembler: RescueStreamAssembler::new(max_gap_frames),
            encoder,
            interleaved: Vec::new(),
            zero_buf: Vec::new(),
            encode_err: None,
        },
    };

    let (reenc_proc_ok, reenc_end_state, reenc_state_str, reenc_finish_ok) =
        // SAFETY: stack-pinned callback state for synchronous decode.
        unsafe {
            let dec = FLAC__stream_decoder_new();
            if dec.is_null() {
                drop(reencode_client.inner.encoder);
                let _ = std::fs::remove_file(dst_path);
                return Err("FLAC__stream_decoder_new returned null".to_string());
            }
            if FLAC__stream_decoder_set_md5_checking(dec, 0) == 0 {
                FLAC__stream_decoder_delete(dec);
                drop(reencode_client.inner.encoder);
                let _ = std::fs::remove_file(dst_path);
                return Err("FLAC set_md5_checking(0) failed".to_string());
            }
            let status = FLAC__stream_decoder_init_stream(
                dec,
                decoder_read_cb::<ReencodeDecodeState<'_>>,
                Some(decoder_seek_cb::<ReencodeDecodeState<'_>>),
                Some(decoder_tell_cb::<ReencodeDecodeState<'_>>),
                Some(decoder_length_cb::<ReencodeDecodeState<'_>>),
                Some(decoder_eof_cb::<ReencodeDecodeState<'_>>),
                reencode_write_cb,
                None,
                reencode_error_cb,
                (&mut reencode_client as *mut DecoderClient<ReencodeDecodeState<'_>>)
                    as *mut c_void,
            );
            if status != FLAC_DECODER_INIT_STATUS_OK {
                FLAC__stream_decoder_delete(dec);
                drop(reencode_client.inner.encoder);
                let _ = std::fs::remove_file(dst_path);
                if let Some(io_err) = reencode_client.source.last_io_error {
                    return Err(format!(
                        "FLAC rescue init I/O error for {}: {io_err}",
                        src_path.display()
                    ));
                }
                return Err(format!(
                    "FLAC decoder init failed (status={status}) for {}",
                    src_path.display()
                ));
            }
            let proc_ok = FLAC__stream_decoder_process_until_end_of_stream(dec) != 0;
            let end_state = FLAC__stream_decoder_get_state(dec);
            let state_str = CStr::from_ptr(FLAC__stream_decoder_get_resolved_state_string(dec))
                .to_string_lossy()
                .into_owned();
            let finish_ok = FLAC__stream_decoder_finish(dec) != 0;
            FLAC__stream_decoder_delete(dec);
            (proc_ok, end_state, state_str, finish_ok)
        };

    if let Some(io_err) = reencode_client.source.last_io_error {
        drop(reencode_client.inner.encoder);
        let _ = std::fs::remove_file(dst_path);
        return Err(format!(
            "FLAC rescue read I/O error for {}: {io_err}",
            src_path.display()
        ));
    }
    if let Some(err) = reencode_client.inner.encode_err {
        drop(reencode_client.inner.encoder);
        let _ = std::fs::remove_file(dst_path);
        return Err(err);
    }
    if !reenc_proc_ok || !reenc_finish_ok || reenc_end_state != FLAC_DECODER_STATE_END_OF_STREAM {
        drop(reencode_client.inner.encoder);
        let _ = std::fs::remove_file(dst_path);
        return Err(format!(
            "FLAC rescue ended unexpectedly (proc_ok={reenc_proc_ok}, finish_ok={reenc_finish_ok}, state={reenc_state_str}) for {}",
            src_path.display()
        ));
    }

    let written = match reencode_client.inner.encoder.finish() {
        Ok(n) => n,
        Err(err) => {
            let _ = std::fs::remove_file(dst_path);
            return Err(err);
        }
    };
    if written == 0 || written != planned_frames {
        let _ = std::fs::remove_file(dst_path);
        return Err(format!(
            "FLAC rescue incomplete for {}: wrote {written} frames, planned {planned_frames}",
            src_path.display()
        ));
    }

    Ok(FlacRescueResult::Reencoded {
        info: eff_info,
        frames: written,
        damage,
    })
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
            FlacRescueResult::Reencoded { info, frames, .. } => {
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

    #[test]
    fn c1_frame_header_c_abi_layout_matches_libflac() {
        assert_eq!(std::mem::size_of::<FlacFrameHeader>(), 40);
        assert_eq!(std::mem::offset_of!(FlacFrameHeader, blocksize), 0);
        assert_eq!(std::mem::offset_of!(FlacFrameHeader, sample_rate), 4);
        assert_eq!(std::mem::offset_of!(FlacFrameHeader, channels), 8);
        assert_eq!(
            std::mem::offset_of!(FlacFrameHeader, channel_assignment),
            12
        );
        assert_eq!(std::mem::offset_of!(FlacFrameHeader, bits_per_sample), 16);
        assert_eq!(std::mem::offset_of!(FlacFrameHeader, number_type), 20);
        assert_eq!(std::mem::offset_of!(FlacFrameHeader, number), 24);
        assert_eq!(std::mem::offset_of!(FlacFrameHeader, crc), 32);
    }

    #[test]
    fn c1_forced_skipping_libflac_path_zero_fills_gap_and_keeps_timeline() {
        // Simulates a `libFLAC <= 1.4` decoder that skips damaged mid-file frames and
        // jumps `frame.header.number` forward rather than emitting synthetic zeros (C-1).
        let dir = tempfile::tempdir().expect("tempdir");
        let dst = dir.path().join("rescued_skipping.flac");
        let sr = 48_000u32;
        let blocksize = 4096usize;
        let total_frames = 480_000usize; // 10 s
        let orig: Vec<i32> = (0..total_frames)
            .map(|i| ((2.0 * PI * 440.0 * (i as f64) / f64::from(sr)).sin() * 16_000.0) as i32)
            .collect();

        // Simulate missing frames #45..#88 (44 * 4096 = 180_224 frames).
        let hole_start = 45 * blocksize; // 184_320
        let hole_end = 89 * blocksize; // 364_544
        let expected_gap = (hole_end - hole_start) as u64; // 180_224

        let mut frames_in: Vec<(u64, &[i32])> = Vec::new();
        let mut pos = 0usize;
        while pos < total_frames {
            let end = (pos + blocksize).min(total_frames);
            if pos < hole_start || pos >= hole_end {
                frames_in.push((pos as u64, &orig[pos..end]));
            }
            pos = end;
        }

        // Pass 1: inspect skipping stream.
        let mut insp = RescueStreamAssembler::new(total_frames as u64);
        let mut fake_byte_pos = 4096u64;
        for &(start, slice) in &frames_in {
            if start == hole_end as u64 {
                insp.on_error();
            }
            fake_byte_pos += 1500;
            insp.on_frame(start, slice.len() as u64, Some(fake_byte_pos), false)
                .expect("inspect frame");
        }
        let damage = insp.damage();
        assert_eq!(insp.total_frames(), total_frames as u64);
        assert_eq!(damage.decode_errors, 1);
        assert_eq!(damage.replaced_frames, expected_gap);
        assert!(damage.is_damaged());

        // Pass 2: encode via the same helper path (`build_rescue_tags` + `write_zero_frames`).
        let base_tags = vec![
            ("SILVASONIC_STREAM".to_string(), "raw".to_string()),
            ("SILVASONIC_RUN_ID".to_string(), "cafebabe".to_string()),
        ];
        let tags = build_rescue_tags(&base_tags, damage);
        let tag_refs: Vec<(&str, &str)> =
            tags.iter().map(|(k, v)| (k.as_str(), v.as_str())).collect();
        let mut enc =
            FlacEncoder::create(&dst, sr, 1, 16, 5, insp.total_frames(), &tag_refs).unwrap();
        let mut enc_asm = RescueStreamAssembler::new(total_frames as u64);
        let mut zero_buf = Vec::new();
        fake_byte_pos = 4096;
        for &(start, slice) in &frames_in {
            if start == hole_end as u64 {
                enc_asm.on_error();
            }
            fake_byte_pos += 1500;
            let gap = enc_asm
                .on_frame(start, slice.len() as u64, Some(fake_byte_pos), false)
                .unwrap();
            if gap > 0 {
                write_zero_frames(&mut enc, gap, 1, &mut zero_buf).unwrap();
            }
            enc.write_interleaved(slice).unwrap();
        }
        let written = enc.finish().unwrap();
        assert_eq!(written, total_frames as u64);

        // Verify MD5-valid complete FLAC with exact Vorbis comment tag and aligned timeline.
        let hdr = parse_flac_header(&dst).expect("parse rescued header");
        assert_eq!(hdr.total_samples, total_frames as u64);
        assert_eq!(
            hdr.tag(RESCUED_REPLACED_FRAMES_TAG),
            Some(expected_gap.to_string().as_str())
        );
        assert_eq!(
            verify_complete_flac(&dst, &hdr, &open_file_reader).unwrap(),
            Some(total_frames as u64)
        );

        // Decode with `flac -d -c` or our own verifier? Use libFLAC via `verify_or_rescue_flac`
        // and check sample-for-sample via `flac` if present, plus direct decode check.
        let decoded = decode_pcm_for_test(&dst);
        assert_eq!(decoded.len(), total_frames);
        assert_eq!(&decoded[..hole_start], &orig[..hole_start]);
        assert!(
            decoded[hole_start..hole_end].iter().all(|&s| s == 0),
            "filled gap must be exact zeros"
        );
        assert_eq!(&decoded[hole_end..], &orig[hole_end..]);
    }

    #[test]
    fn c1_filling_libflac_handles_corrupt_hole_clean_rescue_and_real_silent_frame() {
        // 1. State machine: genuine silent frame right after a hole on filling libFLAC
        //    must NOT be miscounted as replaced because `decode_pos` advances on the next frame.
        let mut asm = RescueStreamAssembler::new(480_000);
        assert_eq!(asm.on_frame(0, 4096, Some(10_000), false).unwrap(), 0);
        asm.on_error();
        // Two synthetic zero frames frozen at pos=20_000, followed by a REAL silent frame at
        // pos=20_000, followed by a real non-silent frame at pos=20_120.
        assert_eq!(asm.on_frame(4096, 4096, Some(20_000), true).unwrap(), 0);
        assert_eq!(asm.on_frame(8192, 4096, Some(20_000), true).unwrap(), 0);
        assert_eq!(asm.on_frame(12_288, 4096, Some(20_000), true).unwrap(), 0);
        assert_eq!(asm.on_frame(16_384, 4096, Some(20_120), false).unwrap(), 0);
        assert_eq!(asm.damage().decode_errors, 1);
        assert_eq!(
            asm.damage().replaced_frames,
            8192,
            "only the 2 synthetic frozen-pos frames must be counted, not the real silent frame"
        );

        // 2. Real `verify_or_rescue_flac` with 64 KiB 0xAA mid-file corruption AND clean rescue.
        let dir = tempfile::tempdir().expect("tempdir");
        let sr = 48_000u32;
        let total_frames = 480_000u64;
        let orig: Vec<i32> = (0..total_frames)
            .map(|i| ((2.0 * PI * 660.0 * (i as f64) / f64::from(sr)).sin() * 14_000.0) as i32)
            .collect();
        let src_ok = dir.path().join("orig.flac");
        let mut enc = FlacEncoder::create(
            &src_ok,
            sr,
            1,
            16,
            5,
            total_frames,
            &[("SILVASONIC_RUN_ID", "11223344")],
        )
        .unwrap();
        enc.write_interleaved(&orig).unwrap();
        enc.finish().unwrap();

        let mut corrupted = std::fs::read(&src_ok).unwrap();
        let off = ((corrupted.len() * 4 / 10) / 4096) * 4096;
        corrupted[off..off + 65_536].fill(0xAA);
        let src_bad = dir.path().join("bad_mid.part.flac");
        let dst_bad = dir.path().join("bad_mid_rescued.flac");
        std::fs::write(&src_bad, &corrupted).unwrap();

        match verify_or_rescue_flac(&src_bad, &dst_bad, 5).expect("rescue bad_mid") {
            FlacRescueResult::Reencoded { frames, damage, .. } => {
                assert_eq!(frames, total_frames);
                assert!(damage.is_damaged());
                assert!(damage.decode_errors >= 1);
                assert!(damage.replaced_frames >= 100_000);
                let hdr = parse_flac_header(&dst_bad).unwrap();
                assert_eq!(
                    hdr.tag(RESCUED_REPLACED_FRAMES_TAG),
                    Some(damage.replaced_frames.to_string().as_str())
                );
            }
            other => panic!("expected Reencoded, got {other:?}"),
        }

        // Clean 0-error rescue (MD5 zeroed, zero decode errors): no damage, no tag.
        let mut clean = std::fs::read(&src_ok).unwrap();
        clean[26..42].fill(0);
        let src_clean = dir.path().join("clean_unfin.part.flac");
        let dst_clean = dir.path().join("clean_rescued.flac");
        std::fs::write(&src_clean, &clean).unwrap();
        match verify_or_rescue_flac(&src_clean, &dst_clean, 5).expect("rescue clean") {
            FlacRescueResult::Reencoded { frames, damage, .. } => {
                assert_eq!(frames, total_frames);
                assert!(!damage.is_damaged());
                assert_eq!(damage.decode_errors, 0);
                assert_eq!(damage.replaced_frames, 0);
                let hdr = parse_flac_header(&dst_clean).unwrap();
                assert!(hdr.tag(RESCUED_REPLACED_FRAMES_TAG).is_none());
            }
            other => panic!("expected clean Reencoded, got {other:?}"),
        }
    }

    fn decode_pcm_for_test(path: &Path) -> Vec<i32> {
        struct CollectState {
            samples: Vec<i32>,
        }
        extern "C" fn collect_write(
            _dec: *const FlacStreamDecoder,
            frame: *const FlacFrameHeader,
            buffer: *const *const i32,
            client_data: *mut c_void,
        ) -> c_int {
            unsafe {
                let client = &mut *(client_data as *mut DecoderClient<CollectState>);
                let st = &mut client.inner;
                let hdr = &*frame;
                let bs = hdr.blocksize as usize;
                let ch = hdr.channels as usize;
                for i in 0..bs {
                    for c in 0..ch {
                        st.samples.push(*(*buffer.add(c)).add(i));
                    }
                }
            }
            FLAC_DECODER_WRITE_STATUS_CONTINUE
        }
        extern "C" fn collect_err(
            _dec: *const FlacStreamDecoder,
            _status: c_int,
            _client_data: *mut c_void,
        ) {
        }

        let reader = open_file_reader(path).unwrap();
        let mut client = DecoderClient {
            source: FlacReadSource::new(reader),
            inner: CollectState {
                samples: Vec::new(),
            },
        };
        unsafe {
            let dec = FLAC__stream_decoder_new();
            let _ = FLAC__stream_decoder_set_md5_checking(dec, 1);
            let status = FLAC__stream_decoder_init_stream(
                dec,
                decoder_read_cb::<CollectState>,
                Some(decoder_seek_cb::<CollectState>),
                Some(decoder_tell_cb::<CollectState>),
                Some(decoder_length_cb::<CollectState>),
                Some(decoder_eof_cb::<CollectState>),
                collect_write,
                None,
                collect_err,
                (&mut client as *mut DecoderClient<CollectState>) as *mut c_void,
            );
            assert_eq!(status, FLAC_DECODER_INIT_STATUS_OK);
            assert_ne!(FLAC__stream_decoder_process_until_end_of_stream(dec), 0);
            assert_ne!(FLAC__stream_decoder_finish(dec), 0);
            FLAC__stream_decoder_delete(dec);
        }
        client.inner.samples
    }

    #[test]
    fn l1_flipped_streaminfo_sample_rate_and_bps_rejected_and_repaired_from_frames() {
        let dir = tempfile::tempdir().expect("tempdir");
        let orig = dir.path().join("orig.flac");
        let sr = 48_000u32;
        let frames = 48_000u64;
        let samples: Vec<i32> = (0..frames)
            .map(|i| ((2.0 * PI * 440.0 * (i as f64) / f64::from(sr)).sin() * 12_000.0) as i32)
            .collect();
        {
            let mut enc = FlacEncoder::create(
                &orig,
                sr,
                1,
                16,
                5,
                frames,
                &[("SILVASONIC_RUN_ID", "11223344")],
            )
            .unwrap();
            enc.write_interleaved(&samples).unwrap();
            enc.finish().unwrap();
        }
        let orig_bytes = std::fs::read(&orig).unwrap();

        // Case A: bit flip in STREAMINFO sample rate (48000 -> 43904 Hz).
        let mut bad_sr_bytes = orig_bytes.clone();
        bad_sr_bytes[8 + 11] ^= 0x10;
        let bad_sr = dir.path().join("bad_sr.flac");
        let dst_sr = dir.path().join("repaired_sr.flac");
        std::fs::write(&bad_sr, &bad_sr_bytes).unwrap();
        let corrupt_hdr = parse_flac_header(&bad_sr).expect("corrupt header parses");
        assert_ne!(corrupt_hdr.sample_rate_hz, sr);

        match verify_or_rescue_flac(&bad_sr, &dst_sr, 5).expect("rescue bad sr") {
            FlacRescueResult::Reencoded {
                info,
                frames: got_frames,
                damage,
            } => {
                assert_eq!(got_frames, frames);
                assert_eq!(info.sample_rate_hz, sr);
                assert_eq!(info.bits_per_sample, 16);
                assert!(
                    damage.is_damaged(),
                    "STREAMINFO sample-rate mismatch must be flagged as damage"
                );
            }
            other => panic!("flipped STREAMINFO sample rate must be re-encoded, got {other:?}"),
        }
        let fixed_sr = parse_flac_header(&dst_sr).expect("repaired header");
        assert_eq!(fixed_sr.sample_rate_hz, sr);
        assert_eq!(fixed_sr.bits_per_sample, 16);
        assert_eq!(fixed_sr.total_samples, frames);
        assert_eq!(fixed_sr.tag(RESCUED_HEADER_REPAIRED_TAG), Some("true"));
        assert!(fixed_sr.tag(RESCUED_REPLACED_FRAMES_TAG).is_none());
        assert_eq!(decode_pcm_for_test(&dst_sr), samples);
        assert!(matches!(
            verify_or_rescue_flac(&dst_sr, &dir.path().join("check_sr.tmp"), 5).unwrap(),
            FlacRescueResult::AlreadyValid { .. }
        ));

        // Case B: bit flip in STREAMINFO bits-per-sample (16 -> 14 bit).
        let mut bad_bps_bytes = orig_bytes;
        bad_bps_bytes[8 + 13] ^= 0x20;
        let bad_bps = dir.path().join("bad_bps.flac");
        let dst_bps = dir.path().join("repaired_bps.flac");
        std::fs::write(&bad_bps, &bad_bps_bytes).unwrap();
        let corrupt_bps = parse_flac_header(&bad_bps).expect("corrupt bps header parses");
        assert_ne!(corrupt_bps.bits_per_sample, 16);

        match verify_or_rescue_flac(&bad_bps, &dst_bps, 5).expect("rescue bad bps") {
            FlacRescueResult::Reencoded {
                info,
                frames: got_frames,
                damage,
            } => {
                assert_eq!(got_frames, frames);
                assert_eq!(info.sample_rate_hz, sr);
                assert_eq!(info.bits_per_sample, 16);
                assert!(
                    damage.is_damaged(),
                    "STREAMINFO bps mismatch must be flagged as damage"
                );
            }
            other => panic!("flipped STREAMINFO bps must be re-encoded, got {other:?}"),
        }
        let fixed_bps = parse_flac_header(&dst_bps).expect("repaired bps header");
        assert_eq!(fixed_bps.sample_rate_hz, sr);
        assert_eq!(fixed_bps.bits_per_sample, 16);
        assert_eq!(decode_pcm_for_test(&dst_bps), samples);
        assert!(matches!(
            verify_or_rescue_flac(&dst_bps, &dir.path().join("check_bps.tmp"), 5).unwrap(),
            FlacRescueResult::AlreadyValid { .. }
        ));
    }

    #[test]
    fn t1_real_rescue_preserves_sample_exact_positions_on_first_and_middle_frame_damage() {
        let dir = tempfile::tempdir().expect("tempdir");
        let sr = 48_000u32;
        let total_frames = 192_000usize; // 4 s = 46 * 4096 + 3584

        // Position-checkable signal: every sample carries a non-zero frame-unique ramp + click
        // so shifting the timeline by even 1 sample or 1 block (4096/8192 frames) is caught.
        let orig: Vec<i32> = (0..total_frames)
            .map(|i| {
                let frame_idx = (i / 4096) as i32;
                let in_frame = (i % 4096) as i32;
                let click = if in_frame == 128 { 18_000 } else { 0 };
                let ramp = ((i % 251) as i32) * 37 - 4_600 + frame_idx * 97;
                let val = (ramp + click).clamp(-30_000, 30_000);
                if val == 0 {
                    1
                } else {
                    val
                }
            })
            .collect();

        let src_ok = dir.path().join("ramp_orig.flac");
        {
            let mut enc = FlacEncoder::create(
                &src_ok,
                sr,
                1,
                16,
                5,
                total_frames as u64,
                &[("SILVASONIC_RUN_ID", "778899aa")],
            )
            .unwrap();
            enc.write_interleaved(&orig).unwrap();
            enc.finish().unwrap();
        }
        let orig_bytes = std::fs::read(&src_ok).unwrap();

        // 1. Damaged FIRST frames: zero 2000 bytes right at the first frame sync (`0xFF 0xF8`).
        //    Through the REAL `verify_or_rescue_flac` path, Pass 2 MUST emit leading zero fill
        //    so every surviving sample lands at its exact original index (catches M2 mutation).
        let first_sync = (8..orig_bytes.len() - 1)
            .find(|&i| orig_bytes[i] == 0xFF && (orig_bytes[i + 1] & 0xFE) == 0xF8)
            .expect("find first FLAC frame sync");
        let mut first_damaged = orig_bytes.clone();
        first_damaged[first_sync..first_sync + 2000].fill(0);
        let src_first = dir.path().join("first_damaged.part.flac");
        let dst_first = dir.path().join("first_rescued.flac");
        std::fs::write(&src_first, &first_damaged).unwrap();

        match verify_or_rescue_flac(&src_first, &dst_first, 5).expect("rescue first-frame damage") {
            FlacRescueResult::Reencoded { frames, damage, .. } => {
                assert_eq!(frames, total_frames as u64);
                assert!(damage.is_damaged());
                assert!(
                    damage.replaced_frames >= 4096,
                    "expected >= 1 block replaced, got {}",
                    damage.replaced_frames
                );
                let hdr = parse_flac_header(&dst_first).unwrap();
                assert_eq!(hdr.total_samples, total_frames as u64);
                assert_eq!(
                    hdr.tag(RESCUED_REPLACED_FRAMES_TAG),
                    Some(damage.replaced_frames.to_string().as_str())
                );
                let dec = decode_pcm_for_test(&dst_first);
                assert_eq!(dec.len(), total_frames);
                let rep = damage.replaced_frames as usize;
                assert!(
                    dec[..rep].iter().all(|&s| s == 0),
                    "leading replaced stretch [0..{rep}) must be exact zeros"
                );
                assert_eq!(
                    &dec[rep..],
                    &orig[rep..],
                    "every surviving sample after damaged first frames must sit at its exact original index"
                );
            }
            other => panic!("expected Reencoded for first-frame damage, got {other:?}"),
        }

        // 2. Damaged MIDDLE frames: zero a 4 KiB stretch in the middle of the audio payload.
        let mut mid_damaged = orig_bytes;
        let mid_off = (mid_damaged.len() / 2) & !4095;
        mid_damaged[mid_off..mid_off + 4096].fill(0);
        let src_mid = dir.path().join("mid_damaged.part.flac");
        let dst_mid = dir.path().join("mid_rescued.flac");
        std::fs::write(&src_mid, &mid_damaged).unwrap();

        match verify_or_rescue_flac(&src_mid, &dst_mid, 5).expect("rescue mid-frame damage") {
            FlacRescueResult::Reencoded { frames, damage, .. } => {
                assert_eq!(frames, total_frames as u64);
                assert!(damage.is_damaged());
                assert!(damage.replaced_frames >= 4096);
                let hdr = parse_flac_header(&dst_mid).unwrap();
                assert_eq!(hdr.total_samples, total_frames as u64);
                assert_eq!(
                    hdr.tag(RESCUED_REPLACED_FRAMES_TAG),
                    Some(damage.replaced_frames.to_string().as_str())
                );
                let dec = decode_pcm_for_test(&dst_mid);
                assert_eq!(dec.len(), total_frames);
                // First block and last block must match original sample-for-sample.
                assert_eq!(&dec[..4096], &orig[..4096]);
                assert_eq!(
                    &dec[total_frames - 4096..],
                    &orig[total_frames - 4096..],
                    "post-hole audio must remain aligned at exact original indices"
                );
                // Every sample across the entire file must be either exact original or zero,
                // and total zeroed samples must exactly equal `damage.replaced_frames`.
                let mut zeroed = 0u64;
                let mut wrong_nonzero = 0u64;
                for i in 0..total_frames {
                    if dec[i] != orig[i] {
                        if dec[i] == 0 {
                            zeroed += 1;
                        } else {
                            wrong_nonzero += 1;
                        }
                    }
                }
                assert_eq!(
                    wrong_nonzero, 0,
                    "no surviving sample may be corrupted or shifted"
                );
                assert_eq!(
                    zeroed, damage.replaced_frames,
                    "actual zero-filled frame count must match reported replaced_frames"
                );
            }
            other => panic!("expected Reencoded for middle-frame damage, got {other:?}"),
        }
    }

    #[test]
    fn rev4_f5_tail_check_seek_io_error_fails_rescue_instead_of_classifying_clean_cut() {
        use std::sync::atomic::{AtomicBool, Ordering};
        use std::sync::Arc;

        struct TailSeekEioReader {
            inner: std::io::Cursor<Vec<u8>>,
            hit_eof: bool,
            post_eof_start_seeks: usize,
            fail_on_seek_idx: Option<usize>,
            observed_seeks: Arc<std::sync::atomic::AtomicUsize>,
            failed_tail_seek: Arc<AtomicBool>,
        }

        impl Read for TailSeekEioReader {
            fn read(&mut self, buf: &mut [u8]) -> std::io::Result<usize> {
                let n = self.inner.read(buf)?;
                if n == 0 {
                    self.hit_eof = true;
                }
                Ok(n)
            }
        }

        impl Seek for TailSeekEioReader {
            fn seek(&mut self, pos: SeekFrom) -> std::io::Result<u64> {
                let len = self.inner.get_ref().len() as u64;
                if self.hit_eof && matches!(pos, SeekFrom::Start(off) if off < len) {
                    let idx = self.post_eof_start_seeks;
                    self.post_eof_start_seeks += 1;
                    self.observed_seeks
                        .store(self.post_eof_start_seeks, Ordering::SeqCst);
                    if self.fail_on_seek_idx == Some(idx) {
                        self.failed_tail_seek.store(true, Ordering::SeqCst);
                        return Err(std::io::Error::from_raw_os_error(libc::EIO));
                    }
                }
                self.inner.seek(pos)
            }
        }

        let dir = tempfile::tempdir().unwrap();
        let src = dir.path().join("unfinished.part.flac");
        let dst_probe = dir.path().join("probe.flac.tmp");
        let dst = dir.path().join("rescued.flac.tmp");

        let sr = 48_000u32;
        let total_frames = 96_000usize;
        let samples: Vec<i32> = (0..total_frames)
            .map(|i| ((i as f64 * 0.0576).sin() * 12_000.0) as i32)
            .collect();
        let mut enc = FlacEncoder::create(&src, sr, 1, 16, 5, total_frames as u64, &[]).unwrap();
        enc.write_interleaved(&samples).unwrap();
        enc.finish().unwrap();

        // Simulate an unfinished `.part.flac` cut mid-frame (md5 == 0, trailing LOST_SYNC).
        let mut bytes = std::fs::read(&src).unwrap();
        bytes[26..42].fill(0);
        let cut = bytes.len() * 7 / 10 + 13;
        bytes.truncate(cut);
        std::fs::write(&src, &bytes).unwrap();

        // Dry run to count post-EOF backward seeks on Pass 1 (open #1); the last one is
        // deterministically the post-Pass-1 tail-check `seek(SeekFrom::Start(pos))` regardless
        // of how many internal seeks libFLAC performs before END_OF_STREAM.
        let probe_opens = Arc::new(std::sync::atomic::AtomicUsize::new(0));
        let pass1_seeks = Arc::new(std::sync::atomic::AtomicUsize::new(0));
        let dummy_flag = Arc::new(AtomicBool::new(false));
        let probe_bytes = bytes.clone();
        let probe_opens_cl = Arc::clone(&probe_opens);
        let pass1_seeks_cl = Arc::clone(&pass1_seeks);
        let probe_opener = move |_p: &Path| -> std::io::Result<Box<dyn ReadSeek>> {
            let open_n = probe_opens_cl.fetch_add(1, Ordering::SeqCst);
            Ok(Box::new(TailSeekEioReader {
                inner: std::io::Cursor::new(probe_bytes.clone()),
                hit_eof: false,
                post_eof_start_seeks: 0,
                fail_on_seek_idx: None,
                observed_seeks: if open_n == 1 {
                    Arc::clone(&pass1_seeks_cl)
                } else {
                    Arc::new(std::sync::atomic::AtomicUsize::new(0))
                },
                failed_tail_seek: Arc::clone(&dummy_flag),
            }))
        };
        let probe_res =
            verify_or_rescue_flac_with_opener(&src, &dst_probe, 5, false, &probe_opener)
                .expect("baseline probe must succeed");
        assert!(matches!(probe_res, FlacRescueResult::Reencoded { .. }));
        let total_pass1_seeks = pass1_seeks.load(Ordering::SeqCst);
        assert!(
            total_pass1_seeks >= 1,
            "Pass 1 must perform the tail-check backward seek"
        );
        let tail_seek_idx = total_pass1_seeks - 1;

        // Real test: inject EIO specifically on that post-Pass-1 tail-check seek().
        let opens = Arc::new(std::sync::atomic::AtomicUsize::new(0));
        let failed_tail_seek = Arc::new(AtomicBool::new(false));
        let flag = Arc::clone(&failed_tail_seek);
        let opens_cl = Arc::clone(&opens);
        let raw_bytes = bytes.clone();
        let opener = move |_p: &Path| -> std::io::Result<Box<dyn ReadSeek>> {
            let open_n = opens_cl.fetch_add(1, Ordering::SeqCst);
            Ok(Box::new(TailSeekEioReader {
                inner: std::io::Cursor::new(raw_bytes.clone()),
                hit_eof: false,
                post_eof_start_seeks: 0,
                fail_on_seek_idx: if open_n == 1 {
                    Some(tail_seek_idx)
                } else {
                    None
                },
                observed_seeks: Arc::new(std::sync::atomic::AtomicUsize::new(0)),
                failed_tail_seek: Arc::clone(&flag),
            }))
        };

        let res = verify_or_rescue_flac_with_opener(&src, &dst, 5, false, &opener);
        assert!(
            failed_tail_seek.load(Ordering::SeqCst),
            "test must exercise the post-Pass-1 tail-check seek()"
        );
        let err = res.expect_err(
            "seek() EIO during unfinished-orphan tail check must fail rescue as an I/O error (F5)",
        );
        assert!(
            err.contains("tail-check seek"),
            "expected tail-check seek error, got: {err}"
        );
        assert!(
            !dst.exists(),
            "no rescued output file may remain after tail-check seek I/O error"
        );
    }
}
