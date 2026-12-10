mod common;

use silvasonic_dsp::{
    DspError, F_MIN, GROUP_SAMPLES, HOP, LEVEL_FLOOR_DB, MelSpectrogram, MelStream, N_FFT, N_MELS,
    STEP_FRAMES, WINDOW_FRAMES, active_windows, averaged_floor, background, band_start,
    frame_count, frame_levels, hz_to_mel, mel_frequencies, mel_power, mel_power_stream, mel_to_hz,
    noise_floor, normalize, periodicity, plain_floor, segment, sounding, window_levels,
    window_starts,
};

#[test]
fn empty_inputs_have_documented_results_and_never_panic() {
    let mel = mel_power(&[]).expect("empty mel_power succeeds");
    assert_eq!(mel.n_frames(), 1);
    assert_eq!(mel.n_mels(), N_MELS);
    assert!(mel.as_slice().iter().all(|&v| v == 0.0));

    let (stream_mel, n_samples) =
        mel_power_stream(std::iter::empty::<&[f32]>()).expect("empty stream");
    assert_eq!(n_samples, 0);
    assert_eq!(stream_mel, mel);

    let mut s = MelStream::new();
    s.add(&[]).expect("empty block");
    assert_eq!(s.n_samples(), 0);
    assert_eq!(s.finish().expect("finish empty"), mel);

    assert!(mel_frequencies(0).is_empty());
    assert_eq!(mel_frequencies(1).len(), 1);
    assert_eq!(window_starts(0, STEP_FRAMES).expect("0 frames"), vec![0]);
    assert!(normalize(&[], 0, N_MELS).expect("empty norm").is_empty());
    assert!(normalize(&[], 0, 0).expect("0x0 norm").is_empty());

    let empty_mel = MelSpectrogram::new(Vec::new(), 0, N_MELS).expect("0-frame mel");
    assert!(empty_mel.is_empty());
    assert!(empty_mel.frame(0).is_none());
    assert!(empty_mel.get(0, 0).is_none());
    assert!(sounding(&empty_mel).expect("sounding empty").is_empty());
    assert!(
        frame_levels(&empty_mel, 15_000.0)
            .expect("frame_levels empty")
            .is_empty()
    );
    let empty_seg = segment(&empty_mel, 0).expect("segment on 0-frame mel");
    assert_eq!(empty_seg.len(), WINDOW_FRAMES * N_MELS);
    assert!(empty_seg.iter().all(|&v| v == 0.0));

    assert!(matches!(
        noise_floor(&empty_mel),
        Err(DspError::InvalidParameter(_))
    ));
    assert!(matches!(
        plain_floor(&empty_mel),
        Err(DspError::InvalidParameter(_))
    ));
    assert!(matches!(
        averaged_floor(&empty_mel),
        Err(DspError::InvalidParameter(_))
    ));
    assert!(matches!(
        background(&empty_mel),
        Err(DspError::InvalidParameter(_))
    ));

    assert_eq!(periodicity(&[], 0.0).expect("empty periodicity"), -1.0);
    assert_eq!(
        window_levels(&[], &[0]).expect("empty window_levels"),
        vec![LEVEL_FLOOR_DB]
    );
    assert!(window_levels(&[], &[]).expect("no starts").is_empty());
    assert!(
        active_windows(&[], 23.0)
            .expect("empty active_windows")
            .is_empty()
    );
}

#[test]
fn short_inputs_and_border_lengths_never_panic() {
    let lengths = [
        1,
        10,
        500,
        N_FFT / 2 - 1,
        N_FFT / 2,
        N_FFT / 2 + 1,
        HOP - 1,
        HOP,
        HOP + 1,
        N_FFT - 1,
        N_FFT,
        N_FFT + 1,
    ];
    for len in lengths {
        let samples = common::lcg_noise(len, len as u64 + 100, 0.01);
        let mel = mel_power(&samples).expect("short mel_power");
        assert_eq!(mel.n_frames(), frame_count(len));

        let seg = segment(&mel, 0).expect("short segment");
        assert_eq!(seg.len(), WINDOW_FRAMES * N_MELS);
        assert!(seg.iter().all(|v| v.is_finite()));

        // Start well past the end zero-pads to silence -> all zeros, never panics.
        let past_end = segment(&mel, 10_000).expect("past-end segment");
        assert!(past_end.iter().all(|&v| v == 0.0));

        let fl = frame_levels(&mel, 15_000.0).expect("short frame_levels");
        assert_eq!(fl.len(), mel.n_frames());
        let starts = window_starts(mel.n_frames(), STEP_FRAMES).expect("starts");
        let wl = window_levels(&fl, &starts).expect("short window_levels");
        if mel.n_frames() < 2 {
            assert_eq!(wl, vec![LEVEL_FLOOR_DB]);
        }
        // Out-of-bounds and saturating window starts never panic.
        let oob = window_levels(&fl, &[10_000, usize::MAX]).expect("oob starts");
        assert_eq!(oob, vec![LEVEL_FLOOR_DB, LEVEL_FLOOR_DB]);
    }

    // Fewer frames than FLOOR_BLOCK_FRAMES: averaged_floor equals column mean.
    let small_data: Vec<f32> = (0..(5 * N_MELS)).map(|i| (i as f32) * 0.01 + 1.0).collect();
    let small = MelSpectrogram::new(small_data.clone(), 5, N_MELS).unwrap();
    let af = averaged_floor(&small).unwrap();
    for b in 0..N_MELS {
        let mean = (0..5).map(|f| small_data[f * N_MELS + b]).sum::<f32>() / 5.0;
        assert!((af[b] - mean).abs() < 1e-5);
    }

    // Periodicity on too-short columns returns -1.0 without panicking.
    for n in 0..22 {
        let col = vec![1.0_f32; n];
        assert_eq!(periodicity(&col, 1.0).unwrap(), -1.0);
    }
}

#[test]
fn non_finite_inputs_and_overflow_return_typed_errors() {
    for bad in [f32::NAN, f32::INFINITY, f32::NEG_INFINITY] {
        let mut samples = vec![0.0_f32; 2048];
        samples[123] = bad;
        assert_eq!(mel_power(&samples), Err(DspError::NonFiniteInput));
        assert_eq!(
            mel_power_stream([&[0.0_f32; 10][..], &samples[..]]),
            Err(DspError::NonFiniteInput)
        );

        // Stream rejects non-finite block without corrupting existing state.
        let good_a = common::lcg_noise(2000, 77, 0.01);
        let good_b = common::lcg_noise(2000, 78, 0.01);
        let mut stream = MelStream::new();
        stream.add(&good_a).unwrap();
        let samples_before = stream.n_samples();
        let pending_before = stream.pending_len();
        assert_eq!(stream.add(&samples), Err(DspError::NonFiniteInput));
        assert_eq!(stream.n_samples(), samples_before);
        assert_eq!(stream.pending_len(), pending_before);
        stream.add(&good_b).unwrap();
        let combined: Vec<f32> = good_a.iter().chain(&good_b).copied().collect();
        assert_eq!(stream.finish().unwrap(), mel_power(&combined).unwrap());

        // normalize
        let mut log_mel = vec![-3.0_f32; 4 * N_MELS];
        log_mel[5] = bad;
        assert_eq!(
            normalize(&log_mel, 4, N_MELS),
            Err(DspError::NonFiniteInput)
        );

        // MelSpectrogram-taking functions
        let mut mel_data = vec![1.0_f32; 30 * N_MELS];
        mel_data[10 * N_MELS + 40] = bad;
        let bad_mel = MelSpectrogram::new(mel_data, 30, N_MELS).unwrap();
        assert!(!bad_mel.is_finite());
        assert_eq!(segment(&bad_mel, 0), Err(DspError::NonFiniteInput));
        assert_eq!(sounding(&bad_mel), Err(DspError::NonFiniteInput));
        assert_eq!(noise_floor(&bad_mel), Err(DspError::NonFiniteInput));
        assert_eq!(plain_floor(&bad_mel), Err(DspError::NonFiniteInput));
        assert_eq!(averaged_floor(&bad_mel), Err(DspError::NonFiniteInput));
        assert_eq!(background(&bad_mel), Err(DspError::NonFiniteInput));
        assert_eq!(
            frame_levels(&bad_mel, 15_000.0),
            Err(DspError::NonFiniteInput)
        );

        // periodicity, window_levels, active_windows
        let mut col = vec![1.0_f32; 50];
        col[25] = bad;
        assert_eq!(periodicity(&col, 1.0), Err(DspError::NonFiniteInput));
        assert_eq!(
            window_levels(&[0.0, bad, 1.0], &[0]),
            Err(DspError::NonFiniteInput)
        );
        assert_eq!(
            active_windows(&[0.0, f64::from(bad)], 23.0),
            Err(DspError::NonFiniteInput)
        );
    }

    // Non-finite scalar parameters.
    for bad_f64 in [f64::NAN, f64::INFINITY, f64::NEG_INFINITY] {
        assert!(matches!(
            band_start(bad_f64),
            Err(DspError::InvalidParameter(_))
        ));
        assert!(matches!(
            periodicity(&[1.0_f32; 30], bad_f64),
            Err(DspError::InvalidParameter(_))
        ));
        assert!(matches!(
            active_windows(&[10.0, 25.0], bad_f64),
            Err(DspError::InvalidParameter(_))
        ));
        let ok_mel = MelSpectrogram::new(vec![1.0_f32; 30 * N_MELS], 30, N_MELS).unwrap();
        assert!(matches!(
            frame_levels(&ok_mel, bad_f64),
            Err(DspError::InvalidParameter(_))
        ));
    }

    // Overflow in power / ratio / negative mel power in segment.
    let huge = vec![1e30_f32; 2048];
    assert_eq!(mel_power(&huge), Err(DspError::NonFiniteOutput));

    let neg_mel = MelSpectrogram::new(vec![-1.0_f32; 10 * N_MELS], 10, N_MELS).unwrap();
    assert_eq!(segment(&neg_mel, 0), Err(DspError::NonFiniteOutput));

    let mut overflow_mel = vec![1e-5_f32; 30 * N_MELS];
    overflow_mel[20 * N_MELS + 50] = f32::MAX;
    let ov = MelSpectrogram::new(overflow_mel, 30, N_MELS).unwrap();
    assert_eq!(frame_levels(&ov, F_MIN), Err(DspError::NonFiniteOutput));
}

#[test]
fn invalid_shapes_and_parameters_return_typed_errors() {
    assert_eq!(
        MelSpectrogram::new(vec![0.0; 10], 2, 6),
        Err(DspError::ShapeMismatch {
            expected: 12,
            actual: 10
        })
    );
    assert!(matches!(
        MelSpectrogram::new(Vec::new(), usize::MAX, 2),
        Err(DspError::InvalidParameter(_))
    ));
    assert!(matches!(
        window_starts(1000, 0),
        Err(DspError::InvalidParameter(_))
    ));
    assert_eq!(
        normalize(&[0.0; 10], 2, 6),
        Err(DspError::ShapeMismatch {
            expected: 12,
            actual: 10
        })
    );

    let wrong_bins = MelSpectrogram::new(vec![1.0_f32; 20 * 64], 20, 64).unwrap();
    assert_eq!(
        segment(&wrong_bins, 0),
        Err(DspError::ShapeMismatch {
            expected: N_MELS,
            actual: 64
        })
    );
    assert_eq!(
        frame_levels(&wrong_bins, 15_000.0),
        Err(DspError::ShapeMismatch {
            expected: N_MELS,
            actual: 64
        })
    );
}

#[test]
fn streaming_random_block_sizes_match_one_call_and_keep_bounded_buffer() {
    let samples = common::build_case_samples("downward_sweeps_80_to_35khz");
    let expected = mel_power(&samples).expect("one-call mel_power");

    // Fixed-seed LCG generating random block sizes including 0, tiny, frame-border, and large.
    let mut rng_state = 0x517cc1b727220a95_u64;
    let mut next_u64 = || -> u64 {
        rng_state = rng_state
            .wrapping_mul(6364136223846793005)
            .wrapping_add(1442695040888963407);
        rng_state
    };

    let mut stream = MelStream::new();
    let initial_cap = stream.pending_capacity();
    assert!(initial_cap <= N_FFT + N_FFT / 2);

    let mut offset = 0_usize;
    let mut blocks_pushed = 0_usize;
    while offset < samples.len() {
        let r = (next_u64() >> 32) as usize;
        let block_len = match r % 10 {
            0 => 0,                   // empty block
            1 => 1 + (r % 16),        // tiny block (1..16 samples)
            2 => HOP - 1 + (r % 3),   // around HOP
            3 => N_FFT - 1 + (r % 3), // around N_FFT
            4..=7 => 1 + (r % 4096),  // medium block
            _ => 4096 + (r % 45_000), // large block
        };
        let end = (offset + block_len).min(samples.len());
        stream.add(&samples[offset..end]).expect("stream add");

        // Invariant: internal pending sample buffer never holds >= N_FFT samples and
        // never grows its allocation regardless of total audio streamed.
        assert!(
            stream.pending_len() < N_FFT,
            "pending_len {} >= N_FFT after block #{blocks_pushed}",
            stream.pending_len()
        );
        assert_eq!(
            stream.pending_capacity(),
            initial_cap,
            "pending buffer grew unexpectedly"
        );
        offset = end;
        blocks_pushed += 1;
    }

    assert!(blocks_pushed > 50);
    assert_eq!(stream.n_samples(), samples.len());
    let streamed = stream.finish().expect("stream finish");
    assert_eq!(streamed.as_slice(), expected.as_slice());
}

#[test]
fn streaming_edge_chunk_sizes_and_group_borders_match_one_call() {
    // Test lengths around GROUP_SAMPLES boundaries (as in Python's test_spectrogram.py).
    let border_lengths = [
        GROUP_SAMPLES - 257,
        GROUP_SAMPLES - 256,
        GROUP_SAMPLES - 255,
        GROUP_SAMPLES - 1,
        GROUP_SAMPLES,
        GROUP_SAMPLES + 1,
    ];
    for len in border_lengths {
        let samples = common::lcg_noise(len, len as u64, 0.01);
        let expected = mel_power(&samples).unwrap();
        let (streamed, n) = mel_power_stream(samples.chunks(1000)).unwrap();
        assert_eq!(n, len);
        assert_eq!(streamed.as_slice(), expected.as_slice());
    }

    // Tiny 7-sample blocks on the reference FLAC.
    let flac = common::read_reference_flac();
    let expected = mel_power(&flac).unwrap();
    let head = 7 * 3000;
    let blocks = flac[..head].chunks(7).chain(std::iter::once(&flac[head..]));
    let (streamed, n) = mel_power_stream(blocks).unwrap();
    assert_eq!(n, flac.len());
    assert_eq!(streamed.as_slice(), expected.as_slice());
}

#[test]
fn with_capacity_samples_handles_extreme_hints_without_panicking() {
    let samples = common::lcg_noise(4096, 99, 0.01);
    let expected = mel_power(&samples).unwrap();

    for hint in [0, 1, 4096, 10_000_000, usize::MAX / 2, usize::MAX] {
        let mut stream = MelStream::with_capacity_samples(hint);
        stream.add(&samples).unwrap();
        let mel = stream.finish().unwrap();
        assert_eq!(mel.as_slice(), expected.as_slice());
    }
}

#[test]
fn mel_stream_rolls_back_state_on_non_finite_output() {
    let good_a = common::lcg_noise(2000, 101, 0.01);
    let expected = mel_power(&good_a).unwrap();

    // Case A: block overflows on its first straddling frame.
    let huge = vec![1e30_f32; 2048];
    let mut stream = MelStream::new();
    stream.add(&good_a).unwrap();
    let pending_before = stream.pending_len();
    assert_eq!(stream.add(&huge), Err(DspError::NonFiniteOutput));
    assert_eq!(stream.n_samples(), good_a.len());
    assert_eq!(stream.pending_len(), pending_before);
    let mel = stream.finish().unwrap();
    assert!(mel.is_finite());
    assert_eq!(mel.n_frames(), frame_count(good_a.len()));
    assert_eq!(mel, expected);

    // Case B: block completes several finite frames before overflowing on a later frame.
    let mut mixed = common::lcg_noise(3000, 102, 0.01);
    mixed.extend(std::iter::repeat_n(1e30_f32, 2048));
    let mut stream2 = MelStream::new();
    stream2.add(&good_a).unwrap();
    let pending_before2 = stream2.pending_len();
    assert_eq!(stream2.add(&mixed), Err(DspError::NonFiniteOutput));
    assert_eq!(stream2.n_samples(), good_a.len());
    assert_eq!(stream2.pending_len(), pending_before2);
    let mel2 = stream2.finish().unwrap();
    assert!(mel2.is_finite());
    assert_eq!(mel2.n_frames(), frame_count(good_a.len()));
    assert_eq!(mel2, expected);
}

#[test]
fn plain_floor_rejects_overflow_on_extreme_negative_power() {
    let neg_extreme = MelSpectrogram::new(vec![-1e38_f32; 30 * N_MELS], 30, N_MELS).unwrap();
    assert_eq!(plain_floor(&neg_extreme), Err(DspError::NonFiniteOutput));
}

#[test]
fn mel_scale_propagates_non_finite_ieee754_without_panicking() {
    assert!(hz_to_mel(f64::NAN).is_nan());
    assert_eq!(hz_to_mel(f64::INFINITY), f64::INFINITY);
    assert_eq!(hz_to_mel(f64::NEG_INFINITY), f64::NEG_INFINITY);

    assert!(mel_to_hz(f64::NAN).is_nan());
    assert_eq!(mel_to_hz(f64::INFINITY), f64::INFINITY);
    assert_eq!(mel_to_hz(f64::NEG_INFINITY), f64::NEG_INFINITY);
}
