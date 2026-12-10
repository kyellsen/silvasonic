mod common;

use silvasonic_dsp::{
    F_MIN, LEVEL_FLOOR_DB, LOG_FLOOR, MIN_BINS, MIN_FRAMES, MelSpectrogram, N_MELS, SILENT_POWER,
    STEP_FRAMES, SUSTAINED_FRAMES, TRIGGER_RULE, WINDOW_FRAMES, active_windows, averaged_floor,
    background, band_start, frame_levels, mel_frequencies, mel_power, noise_floor, periodicity,
    plain_floor, sounding, window_levels, window_starts,
};

#[test]
fn golden_cases_trigger_levels_and_decisions_match_python() {
    let suite = common::load_golden_suite();
    let mut max_frame_db_err = 0.0_f64;
    let mut max_window_db_err = 0.0_f64;
    let mut max_periodicity_err = 0.0_f64;
    let mut max_bg_rel_err = 0.0_f64;

    for case in &suite.cases {
        let samples = common::build_case_samples(&case.name);
        let mel = mel_power(&samples).expect("mel_power");

        // Check noise_floor, plain_floor, averaged_floor samples on full mel.
        let nf = noise_floor(&mel).expect("noise_floor");
        let pf = plain_floor(&mel).expect("plain_floor");
        let af = averaged_floor(&mel).expect("averaged_floor");
        for (idx, &bin) in [0_usize, 31, 63, 95, 127].iter().enumerate() {
            for (label, got, exp) in [
                ("noise_floor", nf[bin], case.noise_floor_sample[idx]),
                ("plain_floor", pf[bin], case.plain_floor_sample[idx]),
                ("averaged_floor", af[bin], case.averaged_floor_sample[idx]),
            ] {
                if exp == 0.0 {
                    assert_eq!(
                        got, 0.0,
                        "case {} {label}[{bin}] expected exact 0.0, got {got}",
                        case.name
                    );
                } else if exp > LOG_FLOOR {
                    let rel = (f64::from(got) - f64::from(exp)).abs() / f64::from(exp);
                    assert!(
                        rel <= 1e-4,
                        "case {} {label}[{bin}] rel err {rel:.3e} (got {got}, exp {exp})",
                        case.name
                    );
                } else {
                    assert!(
                        got >= 0.0,
                        "case {} {label}[{bin}] negative floor power: {got}",
                        case.name
                    );
                    let abs_diff = (f64::from(got) - f64::from(exp)).abs();
                    assert!(
                        abs_diff <= 1e-9 + 1e-3 * f64::from(exp),
                        "case {} {label}[{bin}] below-floor mismatch: got {got}, exp {exp} (abs diff {abs_diff:.3e})",
                        case.name
                    );
                }
            }
        }

        // Check periodicity on the peak bin.
        let peak_bin = case.peak_bin_periodicity.bin;
        let col: Vec<f32> = (0..mel.n_frames())
            .map(|f| mel.get(f, peak_bin).unwrap())
            .collect();
        let got_per =
            periodicity(&col, case.peak_bin_periodicity.plain_floor).expect("periodicity");
        let per_err = (got_per - case.peak_bin_periodicity.periodicity).abs();
        max_periodicity_err = max_periodicity_err.max(per_err);
        assert!(
            per_err <= 1e-4,
            "case {} periodicity mismatch: got {got_per}, exp {}",
            case.name,
            case.peak_bin_periodicity.periodicity
        );

        // Check every trigger evaluation (min_frequency_hz / threshold_db).
        let starts = window_starts(mel.n_frames(), STEP_FRAMES).expect("window_starts");
        assert_eq!(starts, case.window_starts);

        for trig in &case.triggers {
            let start_bin = band_start(trig.min_frequency_hz).expect("band_start");
            assert_eq!(start_bin, trig.band_start, "case {}", case.name);

            // Check background(band) directly against Python.
            let n_band = N_MELS - start_bin;
            let mut band_data = Vec::with_capacity(mel.n_frames() * n_band);
            for f in 0..mel.n_frames() {
                band_data.extend_from_slice(&mel.frame(f).unwrap()[start_bin..]);
            }
            let band = MelSpectrogram::new(band_data, mel.n_frames(), n_band).expect("band");
            let (bg_floor, bg_held) = background(&band).expect("background");
            assert_eq!(bg_floor.len(), trig.background_floor.len());
            assert_eq!(bg_held.len(), trig.background_held.len());
            for (b, (&got, &exp)) in bg_floor.iter().zip(&trig.background_floor).enumerate() {
                let rel = (f64::from(got) - f64::from(exp)).abs() / f64::from(exp).max(1e-12);
                max_bg_rel_err = max_bg_rel_err.max(rel);
                assert!(
                    rel <= 1e-4,
                    "case {} bg_floor[{b}] rel err {rel:.3e} (got {got}, exp {exp})",
                    case.name
                );
            }
            for (b, (&got, &exp)) in bg_held.iter().zip(&trig.background_held).enumerate() {
                let rel = (f64::from(got) - f64::from(exp)).abs() / f64::from(exp).max(1e-12);
                max_bg_rel_err = max_bg_rel_err.max(rel);
                assert!(
                    rel <= 1e-4,
                    "case {} bg_held[{b}] rel err {rel:.3e} (got {got}, exp {exp})",
                    case.name
                );
            }

            // Check every frame level within 0.02 dB.
            let f_levels = frame_levels(&mel, trig.min_frequency_hz).expect("frame_levels");
            assert_eq!(f_levels.len(), trig.frame_levels_db.len());
            for (f, (&got, &exp)) in f_levels.iter().zip(&trig.frame_levels_db).enumerate() {
                let diff = (f64::from(got) - f64::from(exp)).abs();
                max_frame_db_err = max_frame_db_err.max(diff);
                assert!(
                    diff <= 0.02,
                    "case {} frame_levels[{f}] diff {diff:.5} dB > 0.02 (got {got}, exp {exp})",
                    case.name
                );
            }

            // Check every window level within 0.02 dB.
            let w_levels = window_levels(&f_levels, &starts).expect("window_levels");
            assert_eq!(w_levels.len(), trig.window_levels_db.len());
            for (w, (&got, &exp)) in w_levels.iter().zip(&trig.window_levels_db).enumerate() {
                let diff = (got - exp).abs();
                max_window_db_err = max_window_db_err.max(diff);
                assert!(
                    diff <= 0.02,
                    "case {} window_levels[{w}] diff {diff:.5} dB > 0.02 (got {got}, exp {exp})",
                    case.name
                );
            }

            // Active window decisions must be identical for every golden case.
            let active = active_windows(&w_levels, trig.threshold_db).expect("active_windows");
            assert_eq!(
                active, trig.active_windows,
                "case {} min_hz={} active_windows mismatch",
                case.name, trig.min_frequency_hz
            );
        }
    }

    println!(
        "golden_trigger_max_errors: frame_db={max_frame_db_err:.6}, window_db={max_window_db_err:.6}, bg_rel={max_bg_rel_err:.3e}, periodicity={max_periodicity_err:.3e}"
    );
    assert!(max_frame_db_err <= 0.02);
    assert!(max_window_db_err <= 0.02);
    assert!(max_periodicity_err <= 1e-4);
}

#[test]
fn reference_flac_trigger_matches_original_golden_json() {
    let golden = common::load_reference_golden_json();
    let samples = common::read_reference_flac();
    let mel = mel_power(&samples).expect("mel_power");
    let starts = window_starts(mel.n_frames(), STEP_FRAMES).expect("window_starts");
    assert_eq!(starts, golden.trigger_window_starts);

    let f_levels = frame_levels(&mel, 15_000.0).expect("frame_levels");
    let w_levels = window_levels(&f_levels, &starts).expect("window_levels");
    assert_eq!(w_levels.len(), golden.trigger_levels_db.len());
    for (i, (&got, &exp)) in w_levels.iter().zip(&golden.trigger_levels_db).enumerate() {
        assert!(
            (got - exp).abs() <= 1e-3,
            "reference trigger_levels_db[{i}]: got {got}, exp {exp}"
        );
    }
    assert!(
        active_windows(&w_levels, 23.0)
            .expect("active")
            .into_iter()
            .all(|x| x)
    );
    assert_eq!(TRIGGER_RULE, 3);
}

#[test]
fn synthetic_unit_properties_match_python_test_trigger() {
    // Band start edge cases.
    assert_eq!(band_start(F_MIN).unwrap(), 0);
    assert_eq!(band_start(0.0).unwrap(), 0);
    let centres = &mel_frequencies(N_MELS + 2)[1..=N_MELS];
    let b20 = band_start(20_000.0).unwrap();
    assert!(centres[b20] >= 20_000.0);
    assert!(centres[b20 - 1] < 20_000.0);
    assert_eq!(band_start(1e9).unwrap(), N_MELS - MIN_BINS);

    // Sounding leaves out frames below SILENT_POWER, keeps all frames when all silent.
    let mut data = vec![1.0_f32; 100 * N_MELS];
    for f in 10..20 {
        data[f * N_MELS..(f + 1) * N_MELS].fill(0.0);
    }
    data[30 * N_MELS..31 * N_MELS].fill(SILENT_POWER / 2.0);
    let mel = MelSpectrogram::new(data, 100, N_MELS).unwrap();
    assert_eq!(sounding(&mel).unwrap().n_frames(), 89);

    let zeros = MelSpectrogram::new(vec![0.0_f32; 50 * N_MELS], 50, N_MELS).unwrap();
    assert_eq!(sounding(&zeros).unwrap().n_frames(), 50);
    let z_levels = frame_levels(&zeros, F_MIN).unwrap();
    assert!(z_levels.iter().all(|&v| f64::from(v) == LEVEL_FLOOR_DB));

    // Frame level: requires MIN_BINS (2) hot cells; weaker of two sets level.
    let mut flat = vec![1.0_f32; 100 * N_MELS];
    flat[20 * N_MELS + 3] = 1000.0;
    let m1 = MelSpectrogram::new(flat.clone(), 100, N_MELS).unwrap();
    assert!(frame_levels(&m1, F_MIN).unwrap()[20].abs() < 1e-4);

    flat[20 * N_MELS + 9] = 10.0;
    let m2 = MelSpectrogram::new(flat, 100, N_MELS).unwrap();
    assert!((frame_levels(&m2, F_MIN).unwrap()[20] - 10.0).abs() < 1e-4);

    // Pulse train sustained limit (test_over_a_pulse_train_a_run_counts_by_its_rise_above_the_train).
    let mut train = vec![1.0_f32; 300 * N_MELS];
    for f in 0..300 {
        if f % 5 < 2 {
            train[f * N_MELS + 3] = 1000.0;
            train[f * N_MELS + 4] = 1000.0;
        }
    }
    for f in 100..(100 + SUSTAINED_FRAMES) {
        train[f * N_MELS + 3] = 1000.0;
        train[f * N_MELS + 4] = 1000.0;
    }
    let m_train = MelSpectrogram::new(train, 300, N_MELS).unwrap();
    let lv = frame_levels(&m_train, F_MIN).unwrap();
    for &x in &lv[100..100 + SUSTAINED_FRAMES] {
        assert!((x - 3.97).abs() < 0.02, "sustained over train: {x}");
    }
    assert!((lv[50] - 3.97).abs() < 0.02);
    assert!(lv[52].abs() < 1e-3);

    // Window levels: requires MIN_FRAMES (2) frames; single frame or short window.
    let mut fl = vec![0.0_f32; 2000];
    fl[700] = 30.0;
    fl[705] = 18.0;
    let starts = window_starts(2000, STEP_FRAMES).unwrap();
    let wl = window_levels(&fl, &starts).unwrap();
    for (&s, &l) in starts.iter().zip(&wl) {
        let holds_both = s <= 700 && s + WINDOW_FRAMES > 705;
        let expected = if holds_both { 18.0 } else { 0.0 };
        assert!((l - expected).abs() < 1e-6);
    }
    assert_eq!(
        window_levels(&[50.0_f32], &[0]).unwrap(),
        vec![LEVEL_FLOOR_DB]
    );
    assert_eq!(
        active_windows(&[15.9, 16.0, 16.1, LEVEL_FLOOR_DB], 16.0).unwrap(),
        vec![false, true, true, false]
    );
    assert_eq!(MIN_FRAMES, 2);
}
