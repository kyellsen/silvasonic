//! Pre-allocated wait-free SPSC ring buffer between capture and writer threads.
//!
//! Uses `i16` storage for `S16LE` (19.2 MB for 25 s @ 384 kHz mono) and `i32`
//! for `S24LE`/`S32LE`. Zero heap allocations occur after `new()`.

use std::sync::atomic::{AtomicU64, Ordering};
use std::sync::Arc;

use rtrb::{Consumer, Producer, RingBuffer};

use crate::config::SampleFormat;

/// Shared lock-free telemetry counters for a ring buffer instance.
#[derive(Debug, Default)]
pub struct RingMetrics {
    pub capacity_samples: usize,
    pub dropped_samples: AtomicU64,
    pub pushed_samples: AtomicU64,
}

impl RingMetrics {
    pub fn new(capacity_samples: usize) -> Arc<Self> {
        Arc::new(Self {
            capacity_samples,
            dropped_samples: AtomicU64::new(0),
            pushed_samples: AtomicU64::new(0),
        })
    }
}

pub enum SampleProducer {
    I16(Producer<i16>, Arc<RingMetrics>),
    I32(Producer<i32>, Arc<RingMetrics>),
}

pub enum SampleConsumer {
    I16(Consumer<i16>, Arc<RingMetrics>),
    I32(Consumer<i32>, Arc<RingMetrics>),
}

/// Allocate a new wait-free SPSC sample ring buffer with the given sample capacity.
pub fn create_sample_ring(
    format: SampleFormat,
    capacity_samples: usize,
) -> (SampleProducer, SampleConsumer) {
    let cap = capacity_samples.max(4096);
    let metrics = RingMetrics::new(cap);
    match format {
        SampleFormat::S16LE => {
            let (p, c) = RingBuffer::<i16>::new(cap);
            (
                SampleProducer::I16(p, Arc::clone(&metrics)),
                SampleConsumer::I16(c, metrics),
            )
        }
        SampleFormat::S24LE | SampleFormat::S32LE => {
            let (p, c) = RingBuffer::<i32>::new(cap);
            (
                SampleProducer::I32(p, Arc::clone(&metrics)),
                SampleConsumer::I32(c, metrics),
            )
        }
    }
}

impl SampleProducer {
    /// Push interleaved `i16` samples without blocking. Returns dropped sample count.
    pub fn push_i16(&mut self, samples: &[i16]) -> usize {
        match self {
            Self::I16(prod, metrics) => {
                let avail = prod.slots();
                let to_write = samples.len().min(avail);
                if to_write > 0 {
                    if let Ok(chunk) = prod.write_chunk_uninit(to_write) {
                        chunk.fill_from_iter(samples[..to_write].iter().copied());
                    }
                    metrics
                        .pushed_samples
                        .fetch_add(to_write as u64, Ordering::Relaxed);
                }
                let dropped = samples.len() - to_write;
                if dropped > 0 {
                    metrics
                        .dropped_samples
                        .fetch_add(dropped as u64, Ordering::Relaxed);
                }
                dropped
            }
            Self::I32(prod, metrics) => {
                let avail = prod.slots();
                let to_write = samples.len().min(avail);
                if to_write > 0 {
                    if let Ok(chunk) = prod.write_chunk_uninit(to_write) {
                        chunk.fill_from_iter(samples[..to_write].iter().map(|&s| i32::from(s)));
                    }
                    metrics
                        .pushed_samples
                        .fetch_add(to_write as u64, Ordering::Relaxed);
                }
                let dropped = samples.len() - to_write;
                if dropped > 0 {
                    metrics
                        .dropped_samples
                        .fetch_add(dropped as u64, Ordering::Relaxed);
                }
                dropped
            }
        }
    }

    /// Push interleaved `i32` samples without blocking. Returns dropped sample count.
    pub fn push_i32(&mut self, samples: &[i32]) -> usize {
        match self {
            Self::I32(prod, metrics) => {
                let avail = prod.slots();
                let to_write = samples.len().min(avail);
                if to_write > 0 {
                    if let Ok(chunk) = prod.write_chunk_uninit(to_write) {
                        chunk.fill_from_iter(samples[..to_write].iter().copied());
                    }
                    metrics
                        .pushed_samples
                        .fetch_add(to_write as u64, Ordering::Relaxed);
                }
                let dropped = samples.len() - to_write;
                if dropped > 0 {
                    metrics
                        .dropped_samples
                        .fetch_add(dropped as u64, Ordering::Relaxed);
                }
                dropped
            }
            Self::I16(prod, metrics) => {
                let avail = prod.slots();
                let to_write = samples.len().min(avail);
                if to_write > 0 {
                    if let Ok(chunk) = prod.write_chunk_uninit(to_write) {
                        chunk.fill_from_iter(
                            samples[..to_write]
                                .iter()
                                .map(|&s| s.clamp(i32::from(i16::MIN), i32::from(i16::MAX)) as i16),
                        );
                    }
                    metrics
                        .pushed_samples
                        .fetch_add(to_write as u64, Ordering::Relaxed);
                }
                let dropped = samples.len() - to_write;
                if dropped > 0 {
                    metrics
                        .dropped_samples
                        .fetch_add(dropped as u64, Ordering::Relaxed);
                }
                dropped
            }
        }
    }
}

impl SampleConsumer {
    /// Pop up to `max_samples` (rounded down to a multiple of `stride`) into `out` as `i32`.
    pub fn pop_into_i32(&mut self, out: &mut Vec<i32>, max_samples: usize, stride: usize) -> usize {
        out.clear();
        let stride = stride.max(1);
        match self {
            Self::I16(cons, _) => {
                let avail = cons.slots();
                let n = (avail.min(max_samples) / stride) * stride;
                if n == 0 {
                    return 0;
                }
                if let Ok(chunk) = cons.read_chunk(n) {
                    let (a, b) = chunk.as_slices();
                    out.reserve(n);
                    out.extend(a.iter().map(|&s| i32::from(s)));
                    out.extend(b.iter().map(|&s| i32::from(s)));
                    chunk.commit_all();
                }
                out.len()
            }
            Self::I32(cons, _) => {
                let avail = cons.slots();
                let n = (avail.min(max_samples) / stride) * stride;
                if n == 0 {
                    return 0;
                }
                if let Ok(chunk) = cons.read_chunk(n) {
                    let (a, b) = chunk.as_slices();
                    out.reserve(n);
                    out.extend_from_slice(a);
                    out.extend_from_slice(b);
                    chunk.commit_all();
                }
                out.len()
            }
        }
    }

    pub fn is_abandoned(&self) -> bool {
        match self {
            Self::I16(c, _) => c.is_abandoned(),
            Self::I32(c, _) => c.is_abandoned(),
        }
    }

    pub fn buffered_samples(&self) -> usize {
        match self {
            Self::I16(c, _) => c.slots(),
            Self::I32(c, _) => c.slots(),
        }
    }

    pub fn fill_percent(&self) -> f32 {
        let (slots, cap) = match self {
            Self::I16(c, m) => (c.slots(), m.capacity_samples),
            Self::I32(c, m) => (c.slots(), m.capacity_samples),
        };
        if cap == 0 {
            0.0
        } else {
            ((slots as f64 / cap as f64) * 100.0) as f32
        }
    }

    pub fn dropped_samples(&self) -> u64 {
        match self {
            Self::I16(_, m) | Self::I32(_, m) => m.dropped_samples.load(Ordering::Relaxed),
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn ring_overflow_tracks_dropped_samples_and_fill_percent() {
        let (mut prod, mut cons) = create_sample_ring(SampleFormat::S16LE, 4096);
        let chunk = vec![42i16; 3000];
        assert_eq!(prod.push_i16(&chunk), 0);
        assert!(cons.fill_percent() > 70.0 && cons.fill_percent() < 75.0);
        assert_eq!(cons.buffered_samples(), 3000);

        // Second push overflows: only 1096 slots left -> 1904 dropped
        let dropped = prod.push_i16(&chunk);
        assert_eq!(dropped, 1904);
        assert_eq!(cons.dropped_samples(), 1904);
        assert!((cons.fill_percent() - 100.0).abs() < 0.01);

        let mut out = Vec::new();
        let got = cons.pop_into_i32(&mut out, 4096, 1);
        assert_eq!(got, 4096);
        assert_eq!(cons.fill_percent(), 0.0);
    }

    #[test]
    fn ring_pop_respects_channel_stride_alignment() {
        let (mut prod, mut cons) = create_sample_ring(SampleFormat::S16LE, 4096);
        // Push 5 samples (2 full stereo frames + 1 odd sample)
        assert_eq!(prod.push_i16(&[10, 20, 30, 40, 50]), 0);
        let mut out = Vec::new();
        let got = cons.pop_into_i32(&mut out, 100, 2);
        assert_eq!(got, 4, "must round down to whole stereo frames");
        assert_eq!(out, vec![10, 20, 30, 40]);
        assert_eq!(cons.buffered_samples(), 1);
    }

    #[test]
    fn ring_push_i32_into_i16_clamps_saturation_without_wraparound() {
        let (mut prod, mut cons) = create_sample_ring(SampleFormat::S16LE, 4096);
        assert_eq!(prod.push_i32(&[100_000, -100_000, 1234, -5678]), 0);
        let mut out = Vec::new();
        cons.pop_into_i32(&mut out, 10, 1);
        assert_eq!(out, vec![32767, -32768, 1234, -5678]);
    }

    #[test]
    fn ring_i32_variant_preserves_24bit_and_32bit_and_detects_abandon() {
        let (mut prod, mut cons) = create_sample_ring(SampleFormat::S24LE, 4096);
        assert!(!cons.is_abandoned());
        assert_eq!(
            prod.push_i32(&[8_388_607, -8_388_608, i32::MAX, i32::MIN]),
            0
        );
        assert_eq!(prod.push_i16(&[-100, 200]), 0);
        let mut out = Vec::new();
        assert_eq!(cons.pop_into_i32(&mut out, 10, 2), 6);
        assert_eq!(
            out,
            vec![8_388_607, -8_388_608, i32::MAX, i32::MIN, -100, 200]
        );

        drop(prod);
        assert!(cons.is_abandoned());
    }
}
