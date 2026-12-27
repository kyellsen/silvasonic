# Contract: `segment-journal`

> **Status:** Normative (**AS-IS**) · **Version:** `1.1.0`
> **Source Model:** `silvasonic.core.schemas.segment_journal.SegmentJournalEntry`
> **JSON Schema:** [`contracts/segment-journal/schema.json`](https://github.com/kyellsen/silvasonic/blob/main/contracts/segment-journal/schema.json)
> **Name Vectors:** [`contracts/segment-journal/examples/segment_name_vectors.json`](https://github.com/kyellsen/silvasonic/blob/main/contracts/segment-journal/examples/segment_name_vectors.json)
> **Authority:** [ADR-0042](../../adr/0042-native-units-rust-first.md) (D-8, B-2, B-7), [ADR-0011](../../adr/0011-audio-recording-strategy.md)

## 1. Purpose

**AS-IS:** The Processor Indexer scans `data/raw/` and `data/processed/` directories and opens every new audio file with `soundfile` to probe sample rate, channels, duration, and size, parsing timestamps and clock state from filenames.

**TO-BE:** One journal per microphone records **one JSON line per promoted segment** after every enabled stream of that segment has been promoted into `data/<stream>/`. One journal line corresponds to **exactly one `recordings` row** in SQLite. The Processor Indexer tails the journal to ingest segments without probing audio headers, while gaining exact frame counts, per-file SHA-256 checksums, and integer capture-frame gaps.

## 2. File Layout, Framing & Crash Rules (TO-BE, B-7)

*   **Location:** One daily UTC JSON Lines (NDJSON) file per microphone workspace, **not** inside `data/<stream>/`:
    ```text
    <data_root>/recorder/<workspace_name>/journal/segments-YYYY-MM-DD.jsonl
    ```
    where `YYYY-MM-DD` is the UTC date of `started_at`.
*   **Write order (file before line):**
    1. Recorder finishes writing each enabled stream (`raw`, and `processed` if enabled) in `.buffer/<stream>/`, computing each file's SHA-256 digest while encoding, and fsyncs the audio files.
    2. Recorder atomically renames every enabled stream file into `data/<stream>/<name>` and fsyncs the target directories.
    3. Recorder appends **one** compact single-line JSON object + `\n` to `journal/segments-YYYY-MM-DD.jsonl` using `O_APPEND`. **No `fsync` is performed per journal line** (B-7).
*   **Crash & rescue rules (B-7):**
    *   Because all audio files are promoted *before* the journal line is appended, a power cut after step 2 leaves valid audio files in `data/<stream>/` without a journal line.
    *   On process start (or on a live config reload switching to a different workspace), after capture delivers its first frames and the first watchdog ping is sent, the Recorder runs `.buffer/` orphan rescue and then journal completion sequentially off the capture path on one low-priority background thread (`silva-rescue`). Completion adds missing journal lines only for (a) the run named by the journal's last valid complete line (looking at most one daily journal file further back across UTC midnight when the newest file holds no complete prior-run line) and (b) any runs whose `.buffer/` orphans that workspace entry's rescue pass just promoted: every promoted file in `data/raw/` carrying one of those `run_id`s whose stem is not yet present in that UTC day's journal (covering trailing post-crash segments, middle holes left by a failed `fsync`, and runs whose sync was blocked before any journal line was written), plus any paired `data/processed/` file. No other file gets a journal line—not files of unrelated runs, already-journaled segments, or unrescued legacy files in a workspace without a journal yet—and an in-process reload within the same workspace reads no journal and lists no directory.
    *   **Known limit (crash on segment 0 after rename):** If a crash occurs in the short window after segment 0 of a new run is renamed into `data/` and before its journal line is appended, nothing remains in `.buffer/` and the journal's last complete line still names an older run, so subsequent starts leave segment 0 without a journal line (counted in `verify`'s `unjournaled_files`). No audio is lost; the file stays intact in `data/` and is covered by the directory fallback below.
    *   A trailing incomplete line without `\n` is ignored by the Indexer and trimmed back to the last complete line under the journal lock before any live or completion append so subsequent lines are never glued onto a crash fragment.
    *   **Authority split:** The `data/<stream>/` directory stays the truth for file existence; the journal is the truth for segment metadata (with directory header probing remaining as fallback for unjournaled legacy files).
*   **Rotation & cleanup:** The Recorder rolls to a new file at UTC midnight. Past-day journal pruning by the Processor Janitor is tracked in [ADR-0042 §5](../../adr/0042-native-units-rust-first.md#5-open-points).

## 3. Segment Name Grammar & Vectors (B-7)

Taken directly from [ADR-0011](../../adr/0011-audio-recording-strategy.md) and the Processor Indexer (`services/processor/src/silvasonic/processor/indexer.py`), extended for `.flac` alongside `.wav` (B-1, [ADR-0051](../../adr/0051-rust-recorder-and-flac-first-storage.md)):

```abnf
segment-stem     = utc-timestamp "_" duration-s "s_" run-id "_" sequence [ "_unsynced" ]
segment-filename = segment-stem "." ( "flac" / "wav" )

utc-timestamp    = 4DIGIT "-" 2DIGIT "-" 2DIGIT "T" 2DIGIT "-" 2DIGIT "-" 2DIGIT "Z"
duration-s       = %x31-39 *DIGIT       ; positive integer nominal seconds, no leading zero
run-id           = 8( DIGIT / %x61-66 ) ; 8 lowercase hex digits
sequence         = 8DIGIT               ; zero-padded 8-digit decimal counter
```

Regex patterns (ASCII `[0-9]` only, portable across Python, Rust `regex`, and JSON Schema ECMA-262):

*   **Segment stem (`segment`):** `^[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}-[0-9]{2}-[0-9]{2}Z_[1-9][0-9]*s_[0-9a-f]{8}_[0-9]{8}(?:_unsynced)?$`
*   **Promoted filename (`files.<stream>.name`):** `^[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}-[0-9]{2}-[0-9]{2}Z_[1-9][0-9]*s_[0-9a-f]{8}_[0-9]{8}(?:_unsynced)?\.(?:flac|wav)$`

Both streams of a dual-stream segment carry the exact same `segment` stem and filename (including `_unsynced` when `clock_synced` is `false`). Shared parse/produce vectors live in [`contracts/segment-journal/examples/segment_name_vectors.json`](https://github.com/kyellsen/silvasonic/blob/main/contracts/segment-journal/examples/segment_name_vectors.json), verified against the live Python Indexer and Recorder parsers.

## 4. Semantics of Key Fields (B-7)

*   **`v`** (optional integer `>= 1`, default `1`): Major version of the journal line format (absent means `1`). Readers refuse only `v > 1`.
*   **`segment`**: Canonical segment stem matching the grammar above (no `.flac`/`.wav` extension, no directory prefix).
*   **`run_id`**: 8-character lowercase hex Recorder process run identifier matching `{run_id}` in `segment`.
*   **`sequence`**: Zero-based integer sequence counter (`>= 0`) matching `{seq:08d}` in `segment`.
*   **`started_at`**: UTC RFC 3339 microsecond timestamp of the first audio sample frame in this segment.
    *   **Accuracy & monotonicity:** For a synchronised run (`clock_synced: true`) on a device within `±1,000 ppm` of its nominal sample rate, the Recorder maps actual written frames to `CLOCK_MONOTONIC` with a per-session second-order loop (scaled by `segment_duration_s`) and adds the live `CLOCK_REALTIME - CLOCK_MONOTONIC` offset beside it ([ADR-0051](../../adr/0051-rust-recorder-and-flac-first-storage.md)). `started_at` stays within `±50 ms` of the true capture start after settling (`10 minutes` on `10 s` segments; `max(10 minutes, 10 segments)` on longer segments, verified up to `300 s`; `±100 ms` during initial lock on `10 s` segments) and is strictly increasing across segments of a run except at a genuine backward step of the wall clock (`>= 1 ms`). Late segment-0 or post-XRUN anchors and persistent monotonic clock slews (3+ consecutive positive residuals) recover via bounded phase-only pull-in without disturbing the learned rate; where xruns interrupt the start-up itself, the settling time counts from the last of them.
    *   **What readers may rely on:** Because stored frame counts and `sample_rate_hz` remain nominal (no resampling), a contiguous pair of segments in one rate-tracked run has its paper end (`started_at + frames / sample_rate_hz`) within `±20 ms` of the next segment's `started_at` for `10 s` segments, scaling up to `±2 ms/s` of segment duration for longer segments (`±240 ms` at `120 s`, `±600 ms` at `300 s`) — overlapping slightly when the microphone runs faster than nominal (accepted by the Indexer's same-run `clock_reanchor` boundary check, which uses the same `max(20 ms, 2 ms/s)` tolerance) and sitting slightly before it when slower. Historical journals from release 0.9.6 and earlier, legacy filename fallbacks, and devices beyond `±1,000 ppm` may still exhibit up to `±2 s` `wall_drift` steps; readers must therefore keep their wider tolerances (`1 s` in BirdNET, `2 s` in coverage, `2.5 s` in `verify`).
*   **`clock_synced`**: Boolean indicating whether the host system clock was synchronised (`adjtimex`) at segment start (`false` corresponds to the `_unsynced` suffix).
*   **`frames_lost_before`** (integer `>= 0`): Whole audio frames lost at the capture sample rate between the end of the preceding segment in this run and this segment's start (`0` when contiguous or at the start of a run; `> 0` after ALSA xruns or ring-buffer overruns). Gaps are **never** expressed in floating-point seconds, and **`duration_s` is omitted** (exact duration is `frames / sample_rate_hz`).
*   **`files`**: Object keyed by stream name:
    *   `raw` (**required**, [ADR-0011](../../adr/0011-audio-recording-strategy.md)): `SegmentFileEntry` for `data/raw/<name>`.
    *   `processed` (optional / nullable): `SegmentFileEntry` for `data/processed/<name>` when enabled.
    *   Each `SegmentFileEntry` carries `name` (filename with `.flac` or `.wav`), `sample_rate_hz` (`>= 1`), `channels` (`>= 1`), `frames` (`>= 1`), `size_bytes` (`>= 1`, empty files are never promoted), and `sha256` (64 lowercase hex digits).
*   **`clock_reanchor`** (optional / nullable object, added in `1.1.0`): Emitted **once per run** on the first synchronised entry (`clock_synced: true`) of a run that started with one or more unsynchronised (`clock_synced: false`) segments (for example, on a Raspberry Pi 5 without an RTC battery after a power cut before NTP synchronises). Omitted when a run starts already synchronised, on every subsequent segment of the run, or whenever the `at_sequence` entry was not appended live (for example, a power cut before append or a failed `fsync` on `at_sequence` under ADR-0051 R5, where startup journal completion backfills from disk without `clock_reanchor`).
    *   `run_id`: 8-character lowercase hex run identifier; **cross-field rule:** must equal the enclosing entry's `run_id`.
    *   `at_sequence`: integer `>= 1`; **cross-field rule:** must equal the enclosing entry's `sequence`. Every unsynced segment of `run_id` with `sequence < at_sequence` was recorded before NTP synchronisation.
    *   `offset_s`: finite signed number of seconds (`reanchored_time - expected_unsynced_time`, positive when the unsynced clock was behind real UTC, negative when ahead; excludes any audio lost immediately before `at_sequence` and any short-segment deficit of `at_sequence - 1`). Adding `offset_s` to each earlier unsynced segment's `started_at` recovers its corrected UTC timestamp.
    *   **Cross-field rule:** `clock_reanchor` is only valid when the enclosing entry has `clock_synced: true`.

## 5. Compatibility (B-2)

Each line is an independent JSON object. Within major version `1`, readers in both Python and Rust ignore unknown fields at every level (`SegmentJournalEntry`, `files`, each `SegmentFileEntry`, and `clock_reanchor`), tolerate the absence of `clock_reanchor` in pre-`1.1.0` journals, and refuse only `v > 1`. Both languages validate `valid_unknown_top_level_field.json` and `valid_unknown_nested_field.json`.
