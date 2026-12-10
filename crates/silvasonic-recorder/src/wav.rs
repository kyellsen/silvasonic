//! Pure-Rust RIFF/WAVE writer (for `--format wav` compatibility) and WAV reader
//! (for `--mock-file` CI fixtures).

use std::fs::File;
use std::io::{BufWriter, Read, Seek, SeekFrom, Write};
use std::path::Path;

use crate::config::SampleFormat;

/// Finalized RIFF/WAVE PCM writer.
pub struct WavWriter {
    writer: BufWriter<File>,
    channels: u16,
    bits_per_sample: u16,
    bytes_per_sample: usize,
    frames_written: u64,
    finished: bool,
}

impl WavWriter {
    pub fn create(
        path: &Path,
        sample_rate_hz: u32,
        channels: u32,
        format: SampleFormat,
    ) -> Result<Self, String> {
        let file = File::create(path)
            .map_err(|e| format!("failed to create WAV {}: {e}", path.display()))?;
        let mut writer = BufWriter::new(file);
        let ch = channels as u16;
        let bps = format.wav_bits_per_sample();
        let bytes_per_sample = usize::from(bps / 8);
        let block_align = ch * (bps / 8);
        let byte_rate = sample_rate_hz * u32::from(block_align);

        // Write 44-byte RIFF/WAVE header with placeholder sizes (patched on finish)
        writer.write_all(b"RIFF").map_err(|e| e.to_string())?;
        writer
            .write_all(&0u32.to_le_bytes())
            .map_err(|e| e.to_string())?;
        writer.write_all(b"WAVE").map_err(|e| e.to_string())?;
        writer.write_all(b"fmt ").map_err(|e| e.to_string())?;
        writer
            .write_all(&16u32.to_le_bytes())
            .map_err(|e| e.to_string())?;
        writer
            .write_all(&1u16.to_le_bytes())
            .map_err(|e| e.to_string())?; // PCM
        writer
            .write_all(&ch.to_le_bytes())
            .map_err(|e| e.to_string())?;
        writer
            .write_all(&sample_rate_hz.to_le_bytes())
            .map_err(|e| e.to_string())?;
        writer
            .write_all(&byte_rate.to_le_bytes())
            .map_err(|e| e.to_string())?;
        writer
            .write_all(&block_align.to_le_bytes())
            .map_err(|e| e.to_string())?;
        writer
            .write_all(&bps.to_le_bytes())
            .map_err(|e| e.to_string())?;
        writer.write_all(b"data").map_err(|e| e.to_string())?;
        writer
            .write_all(&0u32.to_le_bytes())
            .map_err(|e| e.to_string())?;

        Ok(Self {
            writer,
            channels: ch,
            bits_per_sample: bps,
            bytes_per_sample,
            frames_written: 0,
            finished: false,
        })
    }

    pub fn write_interleaved(&mut self, samples: &[i32]) -> Result<(), String> {
        if samples.is_empty() {
            return Ok(());
        }
        match self.bits_per_sample {
            16 => {
                for &s in samples {
                    let v = s.clamp(i32::from(i16::MIN), i32::from(i16::MAX)) as i16;
                    self.writer
                        .write_all(&v.to_le_bytes())
                        .map_err(|e| e.to_string())?;
                }
            }
            24 => {
                for &s in samples {
                    let b = s.to_le_bytes();
                    self.writer.write_all(&b[0..3]).map_err(|e| e.to_string())?;
                }
            }
            32 => {
                for &s in samples {
                    self.writer
                        .write_all(&s.to_le_bytes())
                        .map_err(|e| e.to_string())?;
                }
            }
            other => return Err(format!("unsupported WAV bit depth: {other}")),
        }
        self.frames_written += (samples.len() / usize::from(self.channels)) as u64;
        Ok(())
    }

    pub fn finish(mut self) -> Result<u64, String> {
        self.finished = true;
        self.writer.flush().map_err(|e| e.to_string())?;
        let data_bytes =
            self.frames_written * u64::from(self.channels) * (self.bytes_per_sample as u64);
        let data_u32 = u32::try_from(data_bytes).unwrap_or(u32::MAX);
        let riff_u32 = data_u32.saturating_add(36);
        let file = self.writer.get_mut();
        file.seek(SeekFrom::Start(4)).map_err(|e| e.to_string())?;
        file.write_all(&riff_u32.to_le_bytes())
            .map_err(|e| e.to_string())?;
        file.seek(SeekFrom::Start(40)).map_err(|e| e.to_string())?;
        file.write_all(&data_u32.to_le_bytes())
            .map_err(|e| e.to_string())?;
        file.flush().map_err(|e| e.to_string())?;
        Ok(self.frames_written)
    }

    pub fn frames_written(&self) -> u64 {
        self.frames_written
    }
}

/// Decoded PCM audio loaded from a WAV file (used by `MockFileSource`).
pub struct WavData {
    pub sample_rate_hz: u32,
    pub channels: u32,
    pub bits_per_sample: u16,
    pub samples: Vec<i32>,
}

/// Read an uncompressed PCM RIFF/WAVE file into interleaved `i32` samples.
pub fn read_wav_file(path: &Path) -> Result<WavData, String> {
    let mut file =
        File::open(path).map_err(|e| format!("failed to open WAV {}: {e}", path.display()))?;
    let mut buf = Vec::new();
    file.read_to_end(&mut buf).map_err(|e| e.to_string())?;
    if buf.len() < 44 || &buf[0..4] != b"RIFF" || &buf[8..12] != b"WAVE" {
        return Err(format!("{} is not a valid RIFF/WAVE file", path.display()));
    }

    let mut offset = 12usize;
    let mut sample_rate_hz = 0u32;
    let mut channels = 0u32;
    let mut bits_per_sample = 0u16;
    let mut data_slice: Option<&[u8]> = None;

    while offset + 8 <= buf.len() {
        let id = &buf[offset..offset + 4];
        let size = u32::from_le_bytes(buf[offset + 4..offset + 8].try_into().unwrap()) as usize;
        let body_start = offset + 8;
        let body_end = (body_start + size).min(buf.len());
        if id == b"fmt " && body_end - body_start >= 16 {
            let fmt = &buf[body_start..body_end];
            let audio_fmt = u16::from_le_bytes([fmt[0], fmt[1]]);
            if audio_fmt != 1 {
                return Err(format!(
                    "unsupported WAV audio format: {audio_fmt} (PCM=1 only)"
                ));
            }
            channels = u32::from(u16::from_le_bytes([fmt[2], fmt[3]]));
            sample_rate_hz = u32::from_le_bytes([fmt[4], fmt[5], fmt[6], fmt[7]]);
            bits_per_sample = u16::from_le_bytes([fmt[14], fmt[15]]);
        } else if id == b"data" {
            data_slice = Some(&buf[body_start..body_end]);
        }
        offset = body_start + size + (size & 1);
    }

    let raw = data_slice.ok_or_else(|| format!("{} has no data chunk", path.display()))?;
    if sample_rate_hz == 0 || channels == 0 || bits_per_sample == 0 {
        return Err(format!("{} missing fmt chunk", path.display()));
    }

    let samples = match bits_per_sample {
        16 => raw
            .chunks_exact(2)
            .map(|c| i32::from(i16::from_le_bytes([c[0], c[1]])))
            .collect(),
        24 => raw
            .chunks_exact(3)
            .map(|c| {
                let sign = if c[2] & 0x80 != 0 { 0xFF } else { 0x00 };
                i32::from_le_bytes([c[0], c[1], c[2], sign])
            })
            .collect(),
        32 => raw
            .chunks_exact(4)
            .map(|c| i32::from_le_bytes([c[0], c[1], c[2], c[3]]))
            .collect(),
        other => return Err(format!("unsupported WAV bit depth: {other}")),
    };

    Ok(WavData {
        sample_rate_hz,
        channels,
        bits_per_sample,
        samples,
    })
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn wav_16bit_roundtrip_is_little_endian_and_bit_exact() {
        let tmp = tempfile::tempdir().unwrap();
        let path = tmp.path().join("s16.wav");
        let input = vec![0, 1, -1, 0x1234, -0x1234, 32767, -32768];
        let mut w = WavWriter::create(&path, 48_000, 1, SampleFormat::S16LE).unwrap();
        w.write_interleaved(&input).unwrap();
        assert_eq!(w.finish().unwrap(), input.len() as u64);

        // Verify exact little-endian byte order for 0x1234 at sample index 3 (offset 44 + 6)
        let bytes = std::fs::read(&path).unwrap();
        assert_eq!(&bytes[44 + 6..44 + 8], &[0x34, 0x12]);

        let decoded = read_wav_file(&path).unwrap();
        assert_eq!(decoded.sample_rate_hz, 48_000);
        assert_eq!(decoded.channels, 1);
        assert_eq!(decoded.bits_per_sample, 16);
        assert_eq!(decoded.samples, input);
    }

    #[test]
    fn wav_24bit_and_32bit_roundtrip_preserve_negative_sign_extension() {
        let tmp = tempfile::tempdir().unwrap();

        let p24 = tmp.path().join("s24.wav");
        let in24 = vec![0, 1, -1, 8_388_607, -8_388_608, -123_456];
        let mut w24 = WavWriter::create(&p24, 384_000, 1, SampleFormat::S24LE).unwrap();
        w24.write_interleaved(&in24).unwrap();
        w24.finish().unwrap();
        let d24 = read_wav_file(&p24).unwrap();
        assert_eq!(d24.bits_per_sample, 24);
        assert_eq!(d24.samples, in24);

        let p32 = tmp.path().join("s32.wav");
        let in32 = vec![0, 256, -256, i32::MAX, i32::MIN];
        let mut w32 = WavWriter::create(&p32, 48_000, 1, SampleFormat::S32LE).unwrap();
        w32.write_interleaved(&in32).unwrap();
        w32.finish().unwrap();
        let d32 = read_wav_file(&p32).unwrap();
        assert_eq!(d32.bits_per_sample, 32);
        assert_eq!(d32.samples, in32);
    }

    #[test]
    fn read_wav_rejects_non_pcm_audio_format_and_malformed_headers() {
        let tmp = tempfile::tempdir().unwrap();
        let p = tmp.path().join("float.wav");
        let mut w = WavWriter::create(&p, 48_000, 1, SampleFormat::S16LE).unwrap();
        w.write_interleaved(&[100, -100]).unwrap();
        w.finish().unwrap();

        // Patch audio_format field (offset 20..22) from 1 (PCM) to 3 (IEEE float)
        let mut bytes = std::fs::read(&p).unwrap();
        bytes[20..22].copy_from_slice(&3u16.to_le_bytes());
        std::fs::write(&p, &bytes).unwrap();
        let err = read_wav_file(&p).err().expect("non-PCM WAV must fail");
        assert!(err.contains("unsupported WAV audio format"), "err={err}");

        let bad = tmp.path().join("bad.wav");
        std::fs::write(&bad, b"NOT_A_WAV").unwrap();
        assert!(read_wav_file(&bad).is_err());
    }
}
