mod common;

use silvasonic_dsp::{
    F_MAX, F_MIN, FRAME_S, HOP, LOG_FLOOR, N_FFT, N_FFT_BINS, N_MELS, SAMPLE_RATE, STEP_FRAMES,
    WINDOW_FRAMES, frame_count, hz_to_mel, mel_filterbank, mel_frequencies, mel_power, mel_to_hz,
    normalize, segment, window_starts,
};

#[test]
fn mel_scale_and_filterbank_match_python_golden() {
    let suite = common::load_golden_suite();

    assert!((hz_to_mel(0.0) - 0.0).abs() < 1e-12);
    assert!((hz_to_mel(200.0) - 3.0).abs() < 1e-12);
    assert!((hz_to_mel(1000.0) - 15.0).abs() < 1e-12);
    assert!((hz_to_mel(6400.0) - 42.0).abs() < 1e-12);
    for hz in [50.0, 999.0, 1000.0, 9000.0, 40_000.0, 150_000.0] {
        let rt = mel_to_hz(hz_to_mel(hz));
        assert!((rt - hz).abs() <= 1e-12 * hz.max(1.0));
    }

    let freqs_128 = mel_frequencies(N_MELS);
    assert_eq!(freqs_128.len(), suite.filterbank.mel_frequencies_128.len());
    for (got, expected) in freqs_128.iter().zip(&suite.filterbank.mel_frequencies_128) {
        assert!(
            (got - expected).abs() <= 1e-9 * expected.abs().max(1.0),
            "mel_frequencies(128) mismatch: got {got}, expected {expected}"
        );
    }

    let edges = mel_frequencies(N_MELS + 2);
    assert!((edges[0] - F_MIN).abs() < 1e-9);
    assert!((edges[N_MELS + 1] - F_MAX).abs() < 1e-9);
    for (got, expected) in edges.iter().zip(&suite.filterbank.mel_edges_130) {
        assert!((got - expected).abs() <= 1e-9 * expected.abs().max(1.0));
    }

    let fb = mel_filterbank();
    assert_eq!(fb.len(), N_MELS * N_FFT_BINS);
    for m in 0..N_MELS {
        let sum: f32 = fb[m * N_FFT_BINS..(m + 1) * N_FFT_BINS].iter().sum();
        let exp = suite.filterbank.row_sums[m];
        assert!(
            (sum - exp).abs() <= 1e-6 * exp.max(1e-12),
            "filterbank row {m} sum: got {sum}, expected {exp}"
        );
    }
    for &(m, j, exp) in &suite.filterbank.sampled_weights {
        let got = fb[m * N_FFT_BINS + j];
        assert!(
            (got - exp).abs() <= 1e-7 * exp.max(1e-12),
            "filterbank[{m}, {j}]: got {got}, expected {exp}"
        );
    }
}

#[test]
fn frame_count_and_window_starts_match_python() {
    assert_eq!(frame_count(0), 1);
    assert_eq!(frame_count(HOP - 1), 1);
    assert_eq!(frame_count(HOP), 2);
    assert_eq!(frame_count(10 * SAMPLE_RATE as usize), 5001);
    assert!((FRAME_S - 0.002).abs() < 1e-12);
    assert!((WINDOW_FRAMES as f64 * FRAME_S - 1.024).abs() < 1e-12);
    assert!((STEP_FRAMES as f64 * FRAME_S - 0.5).abs() < 1e-12);

    let starts = window_starts(5001, STEP_FRAMES).expect("valid step");
    assert_eq!(starts.len(), 19);
    assert_eq!(&starts[..3], &[0, 250, 500]);
    assert_eq!(&starts[starts.len() - 2..], &[4250, 4489]);

    for n_frames in [513, 700, 1012, 1013, 5001, 30_001] {
        let ws = window_starts(n_frames, STEP_FRAMES).expect("valid step");
        assert_eq!(ws[ws.len() - 1] + WINDOW_FRAMES, n_frames);
    }
    assert_eq!(
        window_starts(WINDOW_FRAMES + 2 * STEP_FRAMES, STEP_FRAMES).expect("valid"),
        vec![0, 250, 500]
    );
    assert_eq!(window_starts(1, STEP_FRAMES).expect("valid"), vec![0]);
    assert_eq!(
        window_starts(WINDOW_FRAMES, STEP_FRAMES).expect("valid"),
        vec![0]
    );
}

#[test]
fn golden_cases_mel_power_and_segments_match_python() {
    let suite = common::load_golden_suite();
    let mut max_rel_err = 0.0_f64;
    let mut max_seg_err = 0.0_f64;

    for case in &suite.cases {
        let samples = common::build_case_samples(&case.name);
        assert_eq!(samples.len(), case.n_samples, "case {}", case.name);

        // Verify reconstructed input samples match Python's samples.
        for &(idx, expected) in &case.input_checks {
            let diff = (samples[idx] - expected).abs();
            assert!(
                diff <= 1e-6,
                "case {} input[{idx}] mismatch: got {}, expected {}",
                case.name,
                samples[idx],
                expected
            );
        }

        let mel = mel_power(&samples).expect("mel_power succeeds");
        assert_eq!(mel.n_frames(), case.n_frames, "case {}", case.name);
        assert_eq!(mel.n_mels(), N_MELS);
        assert_eq!(
            window_starts(mel.n_frames(), STEP_FRAMES).expect("starts"),
            case.window_starts,
            "case {}",
            case.name
        );

        // Check mel power cells: relative error <= 1e-4 for every cell above LOG_FLOOR.
        for &(f, b, expected) in &case.mel_cells {
            let got = mel.get(f, b).expect("in-bounds mel cell");
            if expected > LOG_FLOOR {
                let rel = (f64::from(got) - f64::from(expected)).abs() / f64::from(expected);
                max_rel_err = max_rel_err.max(rel);
                assert!(
                    rel <= 1e-4,
                    "case {} mel[{f}, {b}] rel err {rel:.3e} > 1e-4 (got {got}, expected {expected})",
                    case.name
                );
            } else {
                // Below LOG_FLOOR (1e-6), absolute difference stays tiny as well.
                let abs_diff = (f64::from(got) - f64::from(expected)).abs();
                assert!(
                    abs_diff <= 1e-9 + 1e-3 * f64::from(expected),
                    "case {} mel[{f}, {b}] below floor mismatch: got {got}, expected {expected}",
                    case.name
                );
            }
        }

        // Check segment normalisation against Python golden.
        let seg = segment(&mel, case.segment_start).expect("segment succeeds");
        assert_eq!(seg.len(), WINDOW_FRAMES * N_MELS);

        for b in 0..N_MELS {
            let mean: f64 = (0..WINDOW_FRAMES)
                .map(|f| f64::from(seg[f * N_MELS + b]))
                .sum::<f64>()
                / (WINDOW_FRAMES as f64);
            let diff = (mean - f64::from(case.segment_bin_mean[b])).abs();
            max_seg_err = max_seg_err.max(diff);
            assert!(
                diff <= 1e-4,
                "case {} segment bin mean[{b}] diff {diff:.3e} (got {mean}, expected {})",
                case.name,
                case.segment_bin_mean[b]
            );
        }

        for &(f, b, expected) in &case.segment_cells {
            let got = seg[f * N_MELS + b];
            let diff = (f64::from(got) - f64::from(expected)).abs();
            max_seg_err = max_seg_err.max(diff);
            assert!(
                diff <= 1e-4,
                "case {} segment[{f}, {b}] diff {diff:.3e} (got {got}, expected {expected})",
                case.name
            );
        }
    }

    println!(
        "golden_spectrogram_max_errors: mel_rel={max_rel_err:.3e}, segment_abs={max_seg_err:.3e}"
    );
    assert!(max_rel_err <= 1e-4, "max mel rel err {max_rel_err:.3e}");
    assert!(max_seg_err <= 1e-4, "max segment err {max_seg_err:.3e}");
}

#[test]
fn reference_flac_segment_matches_original_bsgbat_golden_json() {
    let golden = common::load_reference_golden_json();
    let samples = common::read_reference_flac();
    let mel = mel_power(&samples).expect("mel_power on reference FLAC");
    let seg = segment(&mel, golden.segment_start_frame).expect("segment");

    // Python's test_golden.py checks against librosa original with atol=1e-5.
    let atol = 1e-5_f64;

    let mut max_bin_mean_err = 0.0_f64;
    let mut max_frame_mean_err = 0.0_f64;
    let mut max_cell_err = 0.0_f64;

    for (b, &expected) in golden.segment_bin_mean.iter().enumerate() {
        let mean: f64 = (0..WINDOW_FRAMES)
            .map(|f| f64::from(seg[f * N_MELS + b]))
            .sum::<f64>()
            / (WINDOW_FRAMES as f64);
        let err = (mean - f64::from(expected)).abs();
        max_bin_mean_err = max_bin_mean_err.max(err);
        assert!(
            err <= atol,
            "reference bin mean[{b}]: got {mean}, expected {expected}"
        );
    }

    for (f, &expected) in golden.segment_frame_mean.iter().enumerate() {
        let mean: f64 = (0..N_MELS)
            .map(|b| f64::from(seg[f * N_MELS + b]))
            .sum::<f64>()
            / (N_MELS as f64);
        let err = (mean - f64::from(expected)).abs();
        max_frame_mean_err = max_frame_mean_err.max(err);
        assert!(
            err <= atol,
            "reference frame mean[{f}]: got {mean}, expected {expected}"
        );
    }

    for &(f, b, expected) in &golden.segment_cells {
        let got = seg[f * N_MELS + b];
        let err = (f64::from(got) - f64::from(expected)).abs();
        max_cell_err = max_cell_err.max(err);
        assert!(
            err <= atol,
            "reference segment[{f}, {b}]: got {got}, expected {expected}"
        );
    }
    println!(
        "reference_bsgbat_segment_max_errors: bin_mean={max_bin_mean_err:.3e}, frame_mean={max_frame_mean_err:.3e}, cells={max_cell_err:.3e}"
    );
}

#[test]
fn click_is_centred_on_its_frame_and_normalize_silence_gives_zeros() {
    let mut samples = vec![0.0_f32; SAMPLE_RATE as usize / 4];
    samples[10 * HOP] = 1.0_f32;
    let mel = mel_power(&samples).expect("mel_power");
    let peak_frame = (0..mel.n_frames())
        .max_by(|&a, &b| {
            let sa: f32 = mel.frame(a).unwrap().iter().sum();
            let sb: f32 = mel.frame(b).unwrap().iter().sum();
            sa.total_cmp(&sb)
        })
        .expect("at least one frame");
    assert_eq!(peak_frame, 10);

    // Silence normalisation yields zeros (no NaN).
    let silent = vec![LOG_FLOOR.log10(); WINDOW_FRAMES * N_MELS];
    let norm = normalize(&silent, WINDOW_FRAMES, N_MELS).expect("normalize silence");
    assert_eq!(norm.len(), WINDOW_FRAMES * N_MELS);
    assert!(norm.iter().all(|&v| v == 0.0));
    assert_eq!(N_FFT, 1024);
}
