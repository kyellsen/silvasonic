//! Pre-allocated wait-free SPSC ring buffer between capture and writer threads.
//!
//! Uses `i16` storage for `S16LE` (19.2 MB for 25 s @ 384 kHz mono) and `i32`
//! for `S24LE`/`S32LE`. Zero heap allocations occur after `new()`.

use std::sync::atomic::{AtomicBool, AtomicU64, AtomicU8, Ordering};
use std::sync::Arc;

use rtrb::{Consumer, Producer, RingBuffer};
use serde_json::json;

use crate::config::SampleFormat;
use crate::logging;

/// Reason for a discontinuity in the audio sample stream.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum GapKind {
    RingOverflow,
    AlsaXrun,
}

/// Sample-accurate gap marker passed lock-free from capture to writer alongside
/// the sample ring so segments are always cut at the exact discontinuity.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub struct GapEvent {
    /// Cumulative interleaved sample offset (of samples pushed into the ring) at
    /// which the gap occurred.
    pub at_sample: u64,
    /// Number of interleaved samples actually lost during the gap.
    pub lost_samples: u64,
    pub kind: GapKind,
}

/// Maximum queued gap events before coalescing / dropping extra markers.
const GAP_QUEUE_CAPACITY: usize = 4096;

/// Shared lock-free telemetry counters for a ring buffer instance.
#[derive(Debug, Default)]
pub struct RingMetrics {
    pub capacity_samples: usize,
    pub stride: usize,
    pub dropped_samples: AtomicU64,
    pub pushed_samples: AtomicU64,
    pub pending_gap_samples: AtomicU64,
    pub dropped_gap_markers: AtomicU64,
    drop_tail_gap_present: AtomicBool,
    drop_tail_gap_at_sample: AtomicU64,
    drop_tail_gap_lost_samples: AtomicU64,
    drop_tail_gap_kind: AtomicU8,
    consumer_dropped: AtomicBool,
    undelivered_gap_warnings: AtomicU64,
}

impl RingMetrics {
    pub fn new(capacity_samples: usize) -> Arc<Self> {
        Self::with_stride(capacity_samples, 1)
    }

    pub fn with_stride(capacity_samples: usize, stride: usize) -> Arc<Self> {
        Arc::new(Self {
            capacity_samples,
            stride: stride.max(1),
            dropped_samples: AtomicU64::new(0),
            pushed_samples: AtomicU64::new(0),
            pending_gap_samples: AtomicU64::new(0),
            dropped_gap_markers: AtomicU64::new(0),
            drop_tail_gap_present: AtomicBool::new(false),
            drop_tail_gap_at_sample: AtomicU64::new(0),
            drop_tail_gap_lost_samples: AtomicU64::new(0),
            drop_tail_gap_kind: AtomicU8::new(0),
            consumer_dropped: AtomicBool::new(false),
            undelivered_gap_warnings: AtomicU64::new(0),
        })
    }
}

enum ProducerSamples {
    I16(Producer<i16>),
    I32(Producer<i32>),
}

enum ConsumerSamples {
    I16(Consumer<i16>),
    I32(Consumer<i32>),
}

pub struct SampleProducer {
    samples: ProducerSamples,
    gaps: Producer<GapEvent>,
    metrics: Arc<RingMetrics>,
    stride: usize,
    pushed_samples: u64,
    pending_overflow: Option<GapEvent>,
    /// Single combined gap marker holding any gaps that could not be pushed
    /// while `self.gaps` was full; flushed as soon as a slot opens (C-4).
    coalesced_gap: Option<GapEvent>,
}

pub struct SampleConsumer {
    samples: ConsumerSamples,
    gaps: Consumer<GapEvent>,
    metrics: Arc<RingMetrics>,
}

/// Allocate a new wait-free SPSC sample ring buffer with the given sample capacity
/// and channel stride (`stride = 1`).
pub fn create_sample_ring(
    format: SampleFormat,
    capacity_samples: usize,
) -> (SampleProducer, SampleConsumer) {
    create_sample_ring_with_stride(format, capacity_samples, 1)
}

/// Allocate a new wait-free SPSC sample ring buffer with explicit channel stride so
/// ring overflows always align on whole audio frames.
pub fn create_sample_ring_with_stride(
    format: SampleFormat,
    capacity_samples: usize,
    stride: usize,
) -> (SampleProducer, SampleConsumer) {
    let stride = stride.max(1);
    let raw_cap = capacity_samples.max(4096);
    let cap = (raw_cap / stride).max(1) * stride;
    let metrics = RingMetrics::with_stride(cap, stride);
    let (gap_p, gap_c) = RingBuffer::<GapEvent>::new(GAP_QUEUE_CAPACITY);
    let (prod_s, cons_s) = match format {
        SampleFormat::S16LE => {
            let (p, c) = RingBuffer::<i16>::new(cap);
            (ProducerSamples::I16(p), ConsumerSamples::I16(c))
        }
        SampleFormat::S24LE | SampleFormat::S32LE => {
            let (p, c) = RingBuffer::<i32>::new(cap);
            (ProducerSamples::I32(p), ConsumerSamples::I32(c))
        }
    };
    (
        SampleProducer {
            samples: prod_s,
            gaps: gap_p,
            metrics: Arc::clone(&metrics),
            stride,
            pushed_samples: 0,
            pending_overflow: None,
            coalesced_gap: None,
        },
        SampleConsumer {
            samples: cons_s,
            gaps: gap_c,
            metrics,
        },
    )
}

fn sub_pending_gap_samples(counter: &AtomicU64, amount: u64) {
    let mut cur = counter.load(Ordering::Acquire);
    loop {
        let next = cur.saturating_sub(amount);
        match counter.compare_exchange_weak(cur, next, Ordering::AcqRel, Ordering::Acquire) {
            Ok(_) => break,
            Err(actual) => cur = actual,
        }
    }
}

impl SampleProducer {
    pub fn slots(&self) -> usize {
        match &self.samples {
            ProducerSamples::I16(p) => p.slots(),
            ProducerSamples::I32(p) => p.slots(),
        }
    }

    fn try_flush_coalesced(&mut self) -> bool {
        if let Some(ev) = self.coalesced_gap {
            if self.gaps.push(ev).is_ok() {
                self.coalesced_gap = None;
                true
            } else {
                false
            }
        } else {
            true
        }
    }

    fn push_or_coalesce_gap(&mut self, ev: GapEvent, already_counted_in_pending: bool) {
        if !already_counted_in_pending {
            self.metrics
                .pending_gap_samples
                .fetch_add(ev.lost_samples, Ordering::Release);
        }
        if self.try_flush_coalesced() {
            if self.gaps.push(ev).is_err() {
                self.metrics
                    .dropped_gap_markers
                    .fetch_add(1, Ordering::Relaxed);
                self.coalesced_gap = Some(ev);
            }
        } else {
            self.metrics
                .dropped_gap_markers
                .fetch_add(1, Ordering::Relaxed);
            if let Some(ref mut prev) = self.coalesced_gap {
                prev.lost_samples = prev.lost_samples.saturating_add(ev.lost_samples);
            } else {
                self.coalesced_gap = Some(ev);
            }
        }
    }

    fn emit_gap(&mut self, ev: GapEvent) {
        self.push_or_coalesce_gap(ev, false);
    }

    fn flush_pending_overflow(&mut self) {
        self.try_flush_coalesced();
        if let Some(ev) = self.pending_overflow.take() {
            // `ev.lost_samples` was already counted in `pending_gap_samples` on drop
            // so consumer lag sees unflushed overflow with zero flicker or double-count.
            self.push_or_coalesce_gap(ev, true);
        }
    }

    fn record_overflow_drop(&mut self, dropped: usize) {
        if dropped == 0 {
            return;
        }
        let dropped_u64 = dropped as u64;
        self.metrics
            .dropped_samples
            .fetch_add(dropped_u64, Ordering::Relaxed);
        let added = match self.pending_overflow {
            Some(ref mut ev) if ev.at_sample == self.pushed_samples => {
                let next = ev.lost_samples.saturating_add(dropped_u64);
                let delta = next - ev.lost_samples;
                ev.lost_samples = next;
                delta
            }
            _ => {
                self.flush_pending_overflow();
                self.pending_overflow = Some(GapEvent {
                    at_sample: self.pushed_samples,
                    lost_samples: dropped_u64,
                    kind: GapKind::RingOverflow,
                });
                dropped_u64
            }
        };
        if added > 0 {
            self.metrics
                .pending_gap_samples
                .fetch_add(added, Ordering::Release);
        }
    }

    /// Record an ALSA XRUN discontinuity at the exact current sample position.
    pub fn record_xrun(&mut self, lost_samples: u64) {
        self.flush_pending_overflow();
        self.emit_gap(GapEvent {
            at_sample: self.pushed_samples,
            lost_samples,
            kind: GapKind::AlsaXrun,
        });
    }

    /// Push interleaved `i16` samples without blocking. Returns dropped sample count.
    pub fn push_i16(&mut self, samples: &[i16]) -> usize {
        self.try_flush_coalesced();
        let avail = (self.slots() / self.stride) * self.stride;
        let to_write = samples.len().min(avail);
        if to_write > 0 {
            // Publish any prior ring-overflow marker BEFORE post-gap samples enter the ring.
            self.flush_pending_overflow();
            match &mut self.samples {
                ProducerSamples::I16(prod) => {
                    if let Ok(chunk) = prod.write_chunk_uninit(to_write) {
                        chunk.fill_from_iter(samples[..to_write].iter().copied());
                    }
                }
                ProducerSamples::I32(prod) => {
                    if let Ok(chunk) = prod.write_chunk_uninit(to_write) {
                        chunk.fill_from_iter(samples[..to_write].iter().map(|&s| i32::from(s)));
                    }
                }
            }
            self.pushed_samples += to_write as u64;
            self.metrics
                .pushed_samples
                .fetch_add(to_write as u64, Ordering::Relaxed);
        }
        let dropped = samples.len() - to_write;
        self.record_overflow_drop(dropped);
        dropped
    }

    /// Push interleaved `i32` samples without blocking. Returns dropped sample count.
    pub fn push_i32(&mut self, samples: &[i32]) -> usize {
        self.try_flush_coalesced();
        let avail = (self.slots() / self.stride) * self.stride;
        let to_write = samples.len().min(avail);
        if to_write > 0 {
            self.flush_pending_overflow();
            match &mut self.samples {
                ProducerSamples::I32(prod) => {
                    if let Ok(chunk) = prod.write_chunk_uninit(to_write) {
                        chunk.fill_from_iter(samples[..to_write].iter().copied());
                    }
                }
                ProducerSamples::I16(prod) => {
                    if let Ok(chunk) = prod.write_chunk_uninit(to_write) {
                        chunk.fill_from_iter(
                            samples[..to_write]
                                .iter()
                                .map(|&s| s.clamp(i32::from(i16::MIN), i32::from(i16::MAX)) as i16),
                        );
                    }
                }
            }
            self.pushed_samples += to_write as u64;
            self.metrics
                .pushed_samples
                .fetch_add(to_write as u64, Ordering::Relaxed);
        }
        let dropped = samples.len() - to_write;
        self.record_overflow_drop(dropped);
        dropped
    }
}

fn log_undelivered_coalesced_gap(metrics: &RingMetrics, ev: GapEvent) {
    let stride = metrics.stride.max(1) as u64;
    let lost_frames = ev.lost_samples / stride;
    metrics
        .undelivered_gap_warnings
        .fetch_add(1, Ordering::Relaxed);
    logging::warning(
        "ring.coalesced_gap_undelivered",
        &[
            ("at_sample", json!(ev.at_sample)),
            ("lost_samples", json!(ev.lost_samples)),
            ("lost_frames", json!(lost_frames)),
            (
                "kind",
                json!(match ev.kind {
                    GapKind::RingOverflow => "ring_overflow",
                    GapKind::AlsaXrun => "alsa_xrun",
                }),
            ),
        ],
    );
}

fn load_drop_tail_gap(metrics: &RingMetrics) -> GapEvent {
    let at_sample = metrics.drop_tail_gap_at_sample.load(Ordering::Relaxed);
    let lost_samples = metrics.drop_tail_gap_lost_samples.load(Ordering::Relaxed);
    let kind = match metrics.drop_tail_gap_kind.load(Ordering::Relaxed) {
        1 => GapKind::AlsaXrun,
        _ => GapKind::RingOverflow,
    };
    GapEvent {
        at_sample,
        lost_samples,
        kind,
    }
}

impl Drop for SampleProducer {
    fn drop(&mut self) {
        // Flush any trailing overflow or coalesced gap marker before `self.samples` drops.
        self.flush_pending_overflow();
        self.try_flush_coalesced();
        // L-2: if the gap queue is still full on drop, hand the coalesced gap to the
        // consumer via shared atomics; if the consumer is already gone, log a warning
        // with the exact frame/sample count so it is never lost silently.
        if let Some(ev) = self.coalesced_gap.take() {
            if self.metrics.consumer_dropped.load(Ordering::SeqCst) || self.gaps.is_abandoned() {
                log_undelivered_coalesced_gap(&self.metrics, ev);
            } else {
                self.metrics
                    .drop_tail_gap_at_sample
                    .store(ev.at_sample, Ordering::Relaxed);
                self.metrics
                    .drop_tail_gap_lost_samples
                    .store(ev.lost_samples, Ordering::Relaxed);
                self.metrics.drop_tail_gap_kind.store(
                    match ev.kind {
                        GapKind::RingOverflow => 0,
                        GapKind::AlsaXrun => 1,
                    },
                    Ordering::Relaxed,
                );
                self.metrics
                    .drop_tail_gap_present
                    .store(true, Ordering::SeqCst);
                if self.metrics.consumer_dropped.load(Ordering::SeqCst)
                    && self
                        .metrics
                        .drop_tail_gap_present
                        .swap(false, Ordering::SeqCst)
                {
                    log_undelivered_coalesced_gap(&self.metrics, ev);
                }
            }
        }
    }
}

impl Drop for SampleConsumer {
    fn drop(&mut self) {
        self.metrics.consumer_dropped.store(true, Ordering::SeqCst);
        if self
            .metrics
            .drop_tail_gap_present
            .swap(false, Ordering::SeqCst)
        {
            let ev = load_drop_tail_gap(&self.metrics);
            log_undelivered_coalesced_gap(&self.metrics, ev);
        }
    }
}

impl SampleConsumer {
    /// Pop up to `max_samples` (rounded down to a multiple of `stride`) into `out` as `i32`.
    pub fn pop_into_i32(&mut self, out: &mut Vec<i32>, max_samples: usize, stride: usize) -> usize {
        out.clear();
        let stride = stride.max(1);
        match &mut self.samples {
            ConsumerSamples::I16(cons) => {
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
            ConsumerSamples::I32(cons) => {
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

    pub fn pop_gap(&mut self) -> Option<GapEvent> {
        if let Ok(ev) = self.gaps.pop() {
            return Some(ev);
        }
        if self
            .metrics
            .drop_tail_gap_present
            .swap(false, Ordering::SeqCst)
        {
            return Some(load_drop_tail_gap(&self.metrics));
        }
        None
    }

    pub fn ack_gap_processed(&self, lost_samples: u64) {
        sub_pending_gap_samples(&self.metrics.pending_gap_samples, lost_samples);
    }

    pub fn pending_gap_samples(&self) -> u64 {
        self.metrics.pending_gap_samples.load(Ordering::Acquire)
    }

    pub fn is_abandoned(&self) -> bool {
        match &self.samples {
            ConsumerSamples::I16(c) => c.is_abandoned(),
            ConsumerSamples::I32(c) => c.is_abandoned(),
        }
    }

    pub fn buffered_samples(&self) -> usize {
        match &self.samples {
            ConsumerSamples::I16(c) => c.slots(),
            ConsumerSamples::I32(c) => c.slots(),
        }
    }

    pub fn fill_percent(&self) -> f32 {
        let slots = self.buffered_samples();
        let cap = self.metrics.capacity_samples;
        if cap == 0 {
            0.0
        } else {
            ((slots as f64 / cap as f64) * 100.0) as f32
        }
    }

    pub fn dropped_samples(&self) -> u64 {
        self.metrics.dropped_samples.load(Ordering::Relaxed)
    }

    /// Number of gap-marker pushes that hit a full gap queue and were coalesced (C-4).
    pub fn dropped_gap_markers(&self) -> u64 {
        self.metrics.dropped_gap_markers.load(Ordering::Relaxed)
    }

    /// Clone the shared lock-free telemetry handle for supervisor inspection.
    pub fn metrics(&self) -> Arc<RingMetrics> {
        Arc::clone(&self.metrics)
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

    #[test]
    fn rev2_f2_pending_gap_samples_includes_unflushed_ring_overflow() {
        let sr = 48_000usize;
        let (mut prod, mut cons) = create_sample_ring_with_stride(SampleFormat::S16LE, sr, 1);
        // Fill the 1 s ring completely (0 drops)
        assert_eq!(prod.push_i16(&vec![1i16; sr]), 0);
        assert_eq!(cons.pending_gap_samples(), 0);

        // Overflow 3 s (144_000 samples) while the consumer is stalled — no post-gap push yet.
        for _ in 0..3 {
            assert_eq!(prod.push_i16(&vec![2i16; sr]), sr);
        }
        assert_eq!(
            cons.pending_gap_samples(),
            (3 * sr) as u64,
            "unflushed pending_overflow must be visible in pending_gap_samples() immediately"
        );

        // Consumer frees space and producer pushes post-gap audio, flushing pending_overflow
        // into the gap queue. pending_gap_samples() must stay exact (no drop to 0, no double-count).
        let mut scratch = Vec::new();
        assert_eq!(cons.pop_into_i32(&mut scratch, 1024, 1), 1024);
        assert_eq!(prod.push_i16(&vec![3i16; 1024]), 0);
        assert_eq!(
            cons.pending_gap_samples(),
            (3 * sr) as u64,
            "flushing pending_overflow into gaps queue must neither drop nor double-count lag"
        );

        let gap = cons.pop_gap().expect("overflow GapEvent must be emitted");
        assert_eq!(gap.kind, GapKind::RingOverflow);
        assert_eq!(gap.lost_samples, (3 * sr) as u64);
        cons.ack_gap_processed(gap.lost_samples);
        assert_eq!(cons.pending_gap_samples(), 0);
    }

    #[test]
    fn c4_full_gap_queue_coalesces_overflowed_markers_and_pushes_combined_when_room_opens() {
        let (mut prod, mut cons) = create_sample_ring_with_stride(SampleFormat::S16LE, 8192, 1);

        // Fill the gap queue completely (GAP_QUEUE_CAPACITY = 4096).
        for _ in 0..GAP_QUEUE_CAPACITY {
            prod.record_xrun(10);
        }
        // Push 5 additional gap markers while the queue is full (5 * 100 = 500 lost samples).
        for _ in 0..5 {
            prod.record_xrun(100);
        }
        assert_eq!(
            cons.dropped_gap_markers(),
            5,
            "every failed gap-marker push must increment dropped_gap_markers"
        );

        // Drain the initial 4096 queued markers so room opens in the queue.
        let mut drained = 0usize;
        while let Some(ev) = cons.pop_gap() {
            cons.ack_gap_processed(ev.lost_samples);
            drained += 1;
        }
        assert_eq!(drained, GAP_QUEUE_CAPACITY);

        // Next producer operation must flush ONE combined marker for the 5 overflowed gaps.
        assert_eq!(prod.push_i16(&[1, 2, 3, 4]), 0);
        let combined = cons
            .pop_gap()
            .expect("full gap queue must push one combined marker once room opens");
        assert_eq!(
            combined.lost_samples, 500,
            "combined marker must conserve all lost samples from the 5 overflowed gaps"
        );
        assert!(
            cons.pop_gap().is_none(),
            "overflowed gaps must coalesce into a single combined marker"
        );
        cons.ack_gap_processed(combined.lost_samples);
        assert_eq!(cons.pending_gap_samples(), 0);
    }

    #[test]
    fn l2_coalesced_gap_on_full_queue_drop_is_delivered_to_consumer_not_lost() {
        let (mut prod, mut cons) = create_sample_ring_with_stride(SampleFormat::S16LE, 8192, 2);

        // Fill the gap queue completely (4096 slots), then coalesce 5 more gaps (5 * 200 = 1000 samples).
        for _ in 0..GAP_QUEUE_CAPACITY {
            prod.record_xrun(20);
        }
        for _ in 0..5 {
            prod.record_xrun(200);
        }
        assert_eq!(cons.dropped_gap_markers(), 5);

        // Drop producer while the gap queue is STILL full!
        drop(prod);
        assert!(cons.is_abandoned());

        // Consumer draining all gaps must still receive the 1000 coalesced samples (not silently lost).
        let mut total_lost = 0u64;
        let mut count = 0usize;
        while let Some(ev) = cons.pop_gap() {
            total_lost += ev.lost_samples;
            cons.ack_gap_processed(ev.lost_samples);
            count += 1;
        }
        assert_eq!(
            count,
            GAP_QUEUE_CAPACITY + 1,
            "consumer must receive all queued gaps plus the producer's drop-tail coalesced gap"
        );
        assert_eq!(
            total_lost,
            (GAP_QUEUE_CAPACITY as u64) * 20 + 1_000,
            "coalesced lost samples must never be lost silently on producer drop"
        );
        assert_eq!(cons.pending_gap_samples(), 0);
        assert_eq!(
            cons.metrics
                .undelivered_gap_warnings
                .load(Ordering::Relaxed),
            0
        );

        // Case 2: Consumer already dropped before producer drops -> warning logged with frame count.
        let (mut prod2, cons2) = create_sample_ring_with_stride(SampleFormat::S16LE, 8192, 2);
        let metrics2 = Arc::clone(&cons2.metrics);
        for _ in 0..GAP_QUEUE_CAPACITY {
            prod2.record_xrun(20);
        }
        prod2.record_xrun(400);
        drop(cons2);
        drop(prod2);
        assert_eq!(
            metrics2.undelivered_gap_warnings.load(Ordering::Relaxed),
            1,
            "coalesced gap on drop with consumer already gone must emit a warning"
        );

        // Case 3: Producer drops first, then consumer drops without draining -> warning logged.
        let (mut prod3, cons3) = create_sample_ring_with_stride(SampleFormat::S16LE, 8192, 2);
        let metrics3 = Arc::clone(&cons3.metrics);
        for _ in 0..GAP_QUEUE_CAPACITY {
            prod3.record_xrun(20);
        }
        prod3.record_xrun(600);
        drop(prod3);
        drop(cons3);
        assert_eq!(
            metrics3.undelivered_gap_warnings.load(Ordering::Relaxed),
            1,
            "undrained drop-tail coalesced gap must emit a warning when consumer drops"
        );
    }
}
