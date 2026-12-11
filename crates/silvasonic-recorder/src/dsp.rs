//! Audio DSP helpers: channel downmix, gain scaling, and 48 kHz resampling.

use crate::config::{SampleFormat, PROCESSED_SAMPLE_RATE_HZ};
use crate::ffi_soxr::SoxrResampler;

/// Select/downmix `capture_channels` interleaved samples down to `output_channels`.
///
/// For single-capsule stereo-ALSA microphones (e.g. RØDE NT-USB: `capture=2`,
/// `output=1`), takes channel 0 bit-exactly without averaging noise or -6 dB
/// attenuation if the unused channel is silent.
pub fn select_channels(
    input: &[i32],
    capture_channels: usize,
    output_channels: usize,
    out: &mut Vec<i32>,
) {
    out.clear();
    if capture_channels == output_channels {
        out.extend_from_slice(input);
        return;
    }
    let frames = input.len() / capture_channels;
    out.reserve(frames * output_channels);
    for frame in input.chunks_exact(capture_channels) {
        out.extend_from_slice(&frame[..output_channels.min(capture_channels)]);
    }
}

/// Processed-stream DSP chain: gain (`gain_db`) + optional `libsoxr` 48 kHz resampling.
pub struct ProcessedDsp {
    gain_linear: f32,
    input_scale: f32,
    resampler: Option<SoxrResampler>,
    f32_in: Vec<f32>,
    f32_out: Vec<f32>,
}

impl ProcessedDsp {
    pub fn new(
        input_rate_hz: u32,
        channels: u32,
        input_format: SampleFormat,
        gain_db: f64,
    ) -> Result<Self, String> {
        let gain_linear = 10.0f64.powf(gain_db / 20.0) as f32;
        let input_scale = match input_format {
            SampleFormat::S16LE => 1.0 / 32768.0,
            SampleFormat::S24LE => 1.0 / 8_388_608.0,
            SampleFormat::S32LE => 1.0 / 2_147_483_648.0,
        };
        let resampler = if input_rate_hz != PROCESSED_SAMPLE_RATE_HZ {
            Some(SoxrResampler::new(
                input_rate_hz,
                PROCESSED_SAMPLE_RATE_HZ,
                channels,
            )?)
        } else {
            None
        };
        Ok(Self {
            gain_linear,
            input_scale,
            resampler,
            f32_in: Vec::new(),
            f32_out: Vec::new(),
        })
    }

    /// Process interleaved `i32` samples into 16-bit (`i32` in `[-32768, 32767]`) 48 kHz samples.
    pub fn process(&mut self, samples: &[i32], out: &mut Vec<i32>) -> Result<(), String> {
        out.clear();
        if samples.is_empty() {
            return Ok(());
        }
        self.f32_in.clear();
        self.f32_in.reserve(samples.len());
        let factor = self.input_scale * self.gain_linear;
        for &s in samples {
            self.f32_in.push((s as f32) * factor);
        }

        if let Some(ref mut resampler) = self.resampler {
            self.f32_out.clear();
            resampler.process(&self.f32_in, &mut self.f32_out)?;
            float_to_i16_as_i32(&self.f32_out, out);
        } else {
            float_to_i16_as_i32(&self.f32_in, out);
        }
        Ok(())
    }

    /// Flush remaining samples from the resampler at clean shutdown.
    pub fn flush(&mut self, out: &mut Vec<i32>) -> Result<(), String> {
        out.clear();
        if let Some(ref mut resampler) = self.resampler {
            self.f32_out.clear();
            resampler.flush(&mut self.f32_out)?;
            float_to_i16_as_i32(&self.f32_out, out);
        }
        Ok(())
    }
}

fn float_to_i16_as_i32(input: &[f32], out: &mut Vec<i32>) {
    out.reserve(input.len());
    for &x in input {
        let scaled = (x * 32768.0).round().clamp(-32768.0, 32767.0) as i32;
        out.push(scaled);
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn downmix_takes_channel_zero_bit_exact() {
        let stereo = vec![100, -999, 200, -888, -300, 777];
        let mut mono = Vec::new();
        select_channels(&stereo, 2, 1, &mut mono);
        assert_eq!(mono, vec![100, 200, -300]);
    }

    #[test]
    fn gain_db_uses_amplitude_20_log10_and_clamps_i16() {
        // +6.0206 dB ~= 2.0x amplitude (NOT 4.0x which /10 would produce)
        let mut dsp = ProcessedDsp::new(48_000, 1, SampleFormat::S16LE, 6.0206).unwrap();
        let mut out = Vec::new();
        dsp.process(&[1000, -1000, 25_000, -25_000], &mut out)
            .unwrap();
        assert!((out[0] - 2000).abs() <= 2, "got {}", out[0]);
        assert!((out[1] + 2000).abs() <= 2, "got {}", out[1]);
        // Must clamp cleanly to [-32768, 32767] instead of overflowing
        assert_eq!(out[2], 32767);
        assert_eq!(out[3], -32768);

        // +12 dB ~= 3.981x amplitude
        let mut dsp12 = ProcessedDsp::new(48_000, 1, SampleFormat::S16LE, 12.0).unwrap();
        dsp12.process(&[1000], &mut out).unwrap();
        assert!((out[0] - 3981).abs() <= 2, "expected ~3981, got {}", out[0]);
    }

    #[test]
    fn scales_s24le_and_s32le_inputs_accurately_to_i16() {
        let mut out = Vec::new();

        // Quarter-scale 24-bit (+2^21 = 2_097_152) -> quarter-scale 16-bit (+8192)
        let mut dsp24 = ProcessedDsp::new(48_000, 1, SampleFormat::S24LE, 0.0).unwrap();
        dsp24.process(&[2_097_152, -2_097_152], &mut out).unwrap();
        assert_eq!(out, vec![8192, -8192]);

        // Quarter-scale 32-bit (+2^29 = 536_870_912) -> quarter-scale 16-bit (+8192)
        let mut dsp32 = ProcessedDsp::new(48_000, 1, SampleFormat::S32LE, 0.0).unwrap();
        dsp32
            .process(&[536_870_912, -536_870_912], &mut out)
            .unwrap();
        assert_eq!(out, vec![8192, -8192]);
    }
}
