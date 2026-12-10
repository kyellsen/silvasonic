# Contract: `segment-journal`

> **Status:** Normative (**TO-BE**, Stage 1–2) · **Version:** `1.0.0`
> **Source Model:** `silvasonic.core.schemas.segment_journal.SegmentJournalEntry`
> **JSON Schema:** [`contracts/segment-journal/schema.json`](https://github.com/kyellsen/silvasonic/blob/main/contracts/segment-journal/schema.json)
> **Authority:** [ADR-0042](../../adr/0042-native-units-rust-first.md) (D-8), [ADR-0011](../../adr/0011-audio-recording-strategy.md)

## 1. Purpose

**AS-IS:** The Processor Indexer scans `data/raw/` and `data/processed/` directories and opens every new audio file with `soundfile` to probe sample rate, channels, duration, and size, parsing timestamps and clock state from filenames.

**TO-BE:** When the Recorder promotes a finished segment into `data/<stream>/`, it appends one newline-terminated JSON object conforming to `segment-journal` beside the stream. The Processor Indexer tails the journal to ingest segments in O(1) without probing audio headers, while gaining exact frame counts, file SHA-256 checksums, and measured inter-segment gaps.

## 2. File Layout & Framing (TO-BE)

*   **Location:** One daily UTC JSON Lines (NDJSON) file per stream inside the microphone workspace:
    ```text
    <data_root>/recorder/<workspace_name>/data/<stream>/segments-YYYY-MM-DD.jsonl
    ```
    where `<stream>` is `raw` or `processed` and `YYYY-MM-DD` is the UTC date of `started_at`.
*   **Write order:**
    1. Recorder finishes writing the audio segment in `.buffer/<stream>/`, computes its SHA-256 digest while encoding/writing, and fsyncs the file.
    2. Recorder atomically renames the file into `data/<stream>/<name>` and fsyncs the target directory.
    3. Recorder appends one compact single-line JSON object + `\n` to `segments-YYYY-MM-DD.jsonl` using `O_APPEND`.
*   **Crash tolerance:** Because the audio file is promoted *before* the journal append, a power cut between steps 2 and 3 leaves a valid audio file in `data/<stream>/` without a journal line (picked up by the Indexer's fallback scan). A power cut mid-append leaves a trailing line without `\n`, which the Indexer ignores until completed or falls back to directory probing.
*   **Rotation & cleanup:** The Recorder rolls to a new file at UTC midnight. The Processor Janitor removes past-day journal files once all referenced segments have been indexed and aged out (see [ADR-0042 §5](../../adr/0042-native-units-rust-first.md#5-open-points)).

## 3. Semantics of Key Fields

*   **`name`**: Plain filename inside `data/<stream>/` ending in `.wav` or `.flac` (no directory separator), following [ADR-0011 §2](../../adr/0011-audio-recording-strategy.md).
*   **`stream`**: `"raw"` or `"processed"`. Both streams of a dual-stream segment carry the same `name` and `run_id`.
*   **`started_at`**: UTC RFC 3339 timestamp of the first audio sample frame.
*   **`sample_rate_hz`, `channels`, `frames`, `duration_s`**: Exact audio properties of this file (`duration_s = frames / sample_rate_hz`; `frames >= 1`, empty segments are never promoted).
*   **`size_bytes`, `sha256`**: Exact file byte length (`>= 1`) and 64-digit lowercase SHA-256 hex digest of the promoted file.
*   **`gap_before_s`**: Elapsed gap in seconds between the end of the previous promoted segment in the same `run_id` and this segment's start:
    *   `null` (or omitted): first segment of a new `run_id` (no predecessor in this run).
    *   `0.0`: contiguous with the preceding segment (zero frames lost).
    *   `> 0.0`: measured audio gap (e.g., ALSA xrun or ring-buffer overrun).
*   **`run_id`**: Recorder process run identifier (8 lowercase hex characters matching the filename `{run_id}`, or a lowercase UUID).
*   **`clock_synced`** (default `true`), **`sequence`** (optional `>= 0`), **`format`** (optional `"wav"` | `"flac"`): Explicit metadata so the Indexer does not rely on filename regexes.

## 4. Compatibility

Each line is an independent JSON object. Within major version `1`, new fields are optional with defaults; the Indexer ignores unknown fields and never drops a valid line because of an additive field.
