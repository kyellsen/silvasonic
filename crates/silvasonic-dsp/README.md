# silvasonic-dsp

> **Status:** partial

## Overview

**AS-IS:** `silvasonic-dsp` is a standalone, pure-Rust library crate (`#![forbid(unsafe_code)]`, no I/O, no PyO3) implementing the signal processing kernels used by the bat analysis worker (`services/bats`):

- The 384 kHz centred STFT and Slaney log-mel spectrogram (`mel_power`, streaming `MelStream`, `mel_power_stream`, `frame_count`, `window_starts`, `normalize`, `segment`, and mel scale / filterbank helpers).
- The rule-3 ultrasonic activity trigger (`band_start`, `sounding`, `noise_floor`, `plain_floor`, `averaged_floor`, `periodicity`, `background`, `frame_levels`, `window_levels`, `active_windows`).
- A standalone example (`examples/segment.rs`) that reads a 16-bit PCM WAV file, computes the spectrogram and trigger, and prints timing and results as a single JSON line.

It currently stands outside any Cargo workspace (empty `[workspace]` table and its own `Cargo.lock`) and is verified against the Python reference implementation and the committed BSG-BAT golden fixtures; the Python bat worker still executes its NumPy implementation.

**TO-BE:**

- Join the repository's root Cargo workspace once that workspace is introduced.
- Serve as the shared signal kernel under the PyO3 wheel of [ADR-0045](../../docs/adr/0045-rust-signal-kernels.md) (`silvasonic-kernel`), which becomes a thin Python/NumPy binding layer over `silvasonic-dsp` in a later package.
- Be linked directly by the Rust Recorder when the Recorder needs signal kernels without Python overhead.
- Replace the Python NumPy spectrogram and trigger in `services/bats` once the binding package is wired in.

## Array Layout & Precision

- **Audio samples:** `&[f32]` mono audio at `SAMPLE_RATE` (`384_000` Hz), scaled to `[-1.0, 1.0]` for 16-bit PCM (`sample / 32768.0`).
- **Mel spectrogram (`MelSpectrogram`):** Row-major contiguous `Vec<f32>` of shape `(n_frames, n_mels)` where index `(frame, bin)` is `data[frame * n_mels + bin]`.
- **Model input (`segment`):** Row-major contiguous `Vec<f32>` of shape `(WINDOW_FRAMES, N_MELS)` (`512 × 128 = 65_536` elements).
- **Numerics:** The Hann window, mel scale, STFT (`realfft`), running block sums in `averaged_floor`, and `periodicity` autocorrelation compute in `f64`; STFT spectra, filterbank weights, mel power, normalised segments, and `frame_levels` use `f32`, matching the NumPy reference implementation.
- **Safety:** Public entry points never panic on empty inputs, inputs shorter than one frame, non-finite values (`NaN`, `±inf`), or invalid parameters; they return a documented result or `DspError`.

## Development

Run tests, linter, and format check from the repository root:

```bash
cargo test --manifest-path crates/silvasonic-dsp/Cargo.toml
cargo clippy --manifest-path crates/silvasonic-dsp/Cargo.toml --all-targets -- -D warnings
cargo fmt --manifest-path crates/silvasonic-dsp/Cargo.toml --check
```

Run the standalone WAV example (release build):

```bash
cargo run --release --manifest-path crates/silvasonic-dsp/Cargo.toml --example segment -- path/to/recording.wav
```
