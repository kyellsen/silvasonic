# ADR-0045: One Language per Building Block — Rust Kernels Where the Station Computes

> **Status:** Amended by [ADR-0042](0042-native-units-rust-first.md) and [ADR-0051](0051-rust-recorder-and-flac-first-storage.md) • **Date:** 2026-12-02 (accepted by Kyell on 2026-12-02)
>
> **Amended 2026-12-10 / 2026-12-11 ([ADR-0042](0042-native-units-rust-first.md) B-12, [ADR-0051](0051-rust-recorder-and-flac-first-storage.md)):** The admission rule of §2 (when a building block may move to Rust) **stays in force**; the earlier exclusions (keeping the superseded [ADR-0024](0024-ffmpeg-audio-engine.md) capture engine and keeping all Rust in one crate / one wheel) are replaced by [ADR-0042](0042-native-units-rust-first.md) and [ADR-0051](0051-rust-recorder-and-flac-first-storage.md) (standalone native Rust Recorder binary, Rust crates where the admission rule is met, and a later Rust network helper strictly for security so no interpreter runs as root).
>
> **Amended 2026-12-25 ([ADR-0059](0059-station-services-to-rust.md)):** the admission rule of §2 holds for kernels inside a Python program. A whole station service moves to Rust under the conditions of ADR-0059 §2.1 instead.

## 1. Context & Problem

*(Historical context at 2026-12-02, prior to [ADR-0042](0042-native-units-rust-first.md) and [ADR-0051](0051-rust-recorder-and-flac-first-storage.md):)* Silvasonic used Python, the external capture engine of [ADR-0024](0024-ffmpeg-audio-engine.md), and C++ runtimes. Rust had appeared in the records twice, both times as a "no":

*   [ADR-0024](0024-ffmpeg-audio-engine.md) (since superseded by [ADR-0051](0051-rust-recorder-and-flac-first-storage.md)) had rejected a Rust capture CLI to avoid a second code base.
*   An analysis on 2026-11-10 ("container or a Rust binary for edge devices", recorded in no ADR) concluded: no Rust before v1.0.0. Its lasting result was fewer processes (status without Redis, [ADR-0041](0041-service-status-and-logs-without-redis.md); systemd as supervisor, ADR-0042), not a change of language.

On 2026-12-02 Kyell asked for Rust kernels here as in Arbosphere, the sister product of the same family, where computation happens, to optimise performance on the station now and on a server later. Arbosphere fixed its rule on 2026-11-17 (ADR "One language per building block" in its repository): a block lives in one language, whole; Rust for the bytes of file formats and for arithmetic that must give the same numbers outside Python; Python for everything that a numeric library already does natively or that talks to a database, a network or a store.

Where the station's time goes decides where Rust can help:

*   **Capture and resampling** *(amended 2026-12-10 / 2026-12-11 by [ADR-0042](0042-native-units-rust-first.md) and [ADR-0051](0051-rust-recorder-and-flac-first-storage.md)):* At 2026-12-02 capture ran via [ADR-0024](0024-ffmpeg-audio-engine.md)'s C subprocess (noting §3.7 of [prior_art_2026_11.md](../development/research/prior_art_2026_11.md)). It has since moved to the standalone native Rust Recorder binary (`crates/silvasonic-recorder`, linked against `alsa-lib`, `libsoxr`, and `libFLAC`).
*   **Model inference** runs in ONNX Runtime or LiteRT (C++). A Rust caller adds nothing to the time spent inside the model.
*   **Arrays, audio files and the database** run in NumPy, libsndfile and SQLite (C).
*   **What is left in Python** is orchestration, I/O and a few loops over samples. Today that is little. It grows with the features the roadmap plans: spectrograms of recordings up to 384 kHz for the web interface (v0.11.0), an ultrasonic activity trigger and band levels for the bat worker (v0.15.0), sound levels and acoustic indices (v1.2.0). Each of these runs over millions of samples per segment, and some of them must give the same picture on the station, on a server and in the browser.

On a Raspberry Pi the larger cost is often not compute but memory per process: each Python service holds 60–95 MB after its imports (measured on a laptop on 2026-11-09). A Rust kernel inside a Python service does not lower that; fewer processes do (ADR-0041, ADR-0042).

## 2. Decision

**We chose:** one language per building block, with Rust for the signal kernels (and, as amended by [ADR-0042](0042-native-units-rust-first.md) and [ADR-0051](0051-rust-recorder-and-flac-first-storage.md), for the standalone Recorder binary and later the root network helper) and Python plus the native C/C++ model runtimes for everything else.

| Building block | Language | Because |
| --- | --- | --- |
| Capture, resampling, and FLAC encoding (Recorder) | Rust binary (`alsa-lib`, `libsoxr`, `libFLAC`) | Amended 2026-12-10/11 by [ADR-0042](0042-native-units-rust-first.md) and [ADR-0051](0051-rust-recorder-and-flac-first-storage.md), superseding [ADR-0024](0024-ffmpeg-audio-engine.md) |
| Model inference | ONNX Runtime or LiteRT, driven by Python | the runtime is native; the worker prepares windows and stores results |
| Signal kernels: spectrogram tiles, band and sound levels, activity triggers, acoustic indices | Rust | loops over samples at up to 384 kHz; the same numbers on the station, on a server and in the browser |
| Services, database, Station API, orchestration, upload | Python | the time goes to I/O, SQLite and native libraries; the data model stays in one place |
| Web interface | TypeScript ([ADR-0036](0036-svelte-spa-frontend.md)) | calls a Rust kernel as WebAssembly where it must compute in the browser |

*   **A block lives in one language, whole.** No function exists in both languages. A Python version is allowed once, at the move, as the source of golden values, and leaves with the move. A kernel is proven by reference cases from outside the code: published test vectors, a calibrator recording, a known signal.
*   **A block moves to Rust by an admission rule**, never by opinion. One of these must hold:
    1.  It is a loop over samples or bytes that no library runs natively.
    2.  It misses a time or memory budget on the reference station after its Python version was vectorised and streamed. The budget and the measurement are written down; an estimate is not enough.
    3.  The same result is needed outside Python: in the browser, on a server, on a device.
    4.  It removes a fragile native dependency, for instance a package without wheels for the station's Python on aarch64.
*   **All Rust lives in one crate and ships as one wheel**, `silvasonic-kernel`, imported as `silvasonic.kernel` ([ADR-0010](0010-naming-conventions.md)), built with maturin and PyO3 as an abi3 wheel. The Python surface takes and returns NumPy arrays. The same crate builds to WebAssembly once the web interface needs a kernel in the browser.
*   **The toolchain follows the house rules.** It is pinned in `rust-toolchain.toml`, and `rustup` comes from the machine catalogue, never from a hand install. The gate runs `cargo fmt --check`, `cargo clippy` and `cargo test` next to the Python checks. Station images get the wheel from a builder stage; no Rust toolchain runs on the station.
*   **Nothing is admitted by this ADR itself.** The first candidates, each to be measured on the Raspberry Pi 5 when its milestone builds it:
    *   spectrogram tiles of recordings above 48 kHz for `/recordings/{recording_id}/spectrogram` (v0.11.0), which browsers cannot draw from the audio at 384 kHz;
    *   the ultrasonic activity trigger and band levels of the bat worker (v0.15.0);
    *   sound levels and acoustic indices (v1.2.0).

## 3. Options Considered

*   **No Rust before v1.0.0** (the position of 2026-11-10): Rejected for kernels. The kernels the roadmap needs before v1.0.0 (spectrograms, the bat trigger) are exactly the loops over samples where Rust gains, and a kernel written in Python first would be written twice.
*   **Rust for the Recorder's capture:** Rejected, as in ADR-0024.
*   **Services in Rust:** Rejected. Their time goes to I/O and SQLite, and the data model would need bindings in two languages.
*   **The language chosen per function, wherever it runs fastest:** Rejected. Nobody would know where a formula lives without looking.
*   **A kernel crate per feature:** Rejected. Each crate pays the PyO3 coupling, the build and the wheel matrix again; one crate pays them once.

## 4. Consequences

*   **Positive:**
    *   One kernel serves the station, a fleet server and the browser, with the same numbers.
    *   A kernel uses all four cores of the Pi 5 without the GIL, beside a Recorder that keeps its own process.
    *   The admission rule keeps Rust where it measurably pays and out of the rest.
*   **Negative:**
    *   A second toolchain in the gate, in CI and in the image builds, including aarch64 wheels.
    *   PyO3 ties the crate to the Python versions it supports; abi3 limits that to the floor version.
    *   A kernel cannot be stepped into from a Python debugger, and Python's tools for uncertainty or symbolic maths do not reach into it.
    *   One more language to review in a one-person project.
*   **Wrong if:** an admitted kernel shows no measured gain over vectorised NumPy on the Pi 5; the WebAssembly build drifts from the native one beyond the tolerance of its reference cases; or the toolchain holds up releases.
*   **When the first kernel is admitted:** `AGENTS.md` §5 gains a row for the crate, and the Copier template's Rust layout is checked first, so the crate follows the house's own pattern.
