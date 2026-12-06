<script lang="ts">
// A recording as a row of a list: when it started and how long it is, at
// which microphone, and what stands out about it. A row is a thing: it opens
// in the inspector, where it is heard and its spectrogram shows.
import type { Schemas } from "#lib/api/client.ts";
import { formatDuration, formatSampleRate } from "#lib/format/duration.ts";
import { formatNumber } from "#lib/format/number.ts";
import { formatDateTime, formatDateTimeExact, formatTimeExact } from "#lib/format/time.ts";
import { i18n } from "#lib/i18n/locale.svelte.ts";
import { deletionLabel } from "#lib/labels.ts";
import { m } from "#lib/paraglide/messages.js";
import { range } from "#lib/range/range.svelte.ts";
import { selection } from "#lib/shell/selection.svelte.ts";
import { station } from "#lib/shell/station.svelte.ts";
import { audioGone } from "#lib/timeline/audio.ts";

let {
  recording,
  deletion = false,
}: {
  recording: Schemas["Recording"];
  /** A row of the deleted recordings: always dated, with when and by what it was deleted. */
  deletion?: boolean;
} = $props();

/** Within a day the time is enough; a longer range needs the date. */
let withDate = $derived(
  deletion || range.window.to.getTime() - range.window.from.getTime() > 24 * 3_600_000,
);
let started = $derived(new Date(recording.started_at));
// To the second: a station records in short segments.
let when = $derived(
  withDate
    ? formatDateTimeExact(started, i18n.locale, range.zone)
    : formatTimeExact(started, i18n.locale, range.zone),
);
let microphone = $derived(station.microphoneName(recording.microphone_id));
/** The bat analysis heard ultrasound, whether or not it named a species. */
let ultrasound = $derived(recording.analysis.bats?.activity === true);
let selected = $derived(selection.key === `recording:${recording.id}`);
</script>

<button
  type="button"
  class="flex min-h-14 w-full items-center gap-3 rounded-lg px-2 py-2 text-left hover:bg-muted aria-pressed:bg-primary-soft"
  aria-pressed={selected}
  data-recording={recording.id}
  onclick={() => selection.select({ kind: "recording", recording })}
>
  <span class="min-w-0 flex-1">
    <span class="num block truncate text-base font-medium">
      {when}
      <span class="ml-1.5 text-sm font-normal text-muted-foreground">
        {formatDuration(recording.duration_s, i18n.locale)}
      </span>
    </span>
    <span class="num block truncate text-sm text-muted-foreground">
      {#if microphone}{microphone}{" · "}{/if}{formatSampleRate(
        recording.sample_rate_hz,
        i18n.locale,
      )}
    </span>
  </span>
  <span class="shrink-0 text-right text-sm">
    {#if ultrasound}
      <span class="block text-info-text" data-testid="recording-ultrasound">
        {m.recording_ultrasound()}
      </span>
    {/if}
    {#if recording.detection_count > 0}
      <span class="num block">
        {m.recording_detections({ count: formatNumber(recording.detection_count, i18n.locale) })}
      </span>
    {/if}
    {#if deletion && recording.deleted_at}
      <span class="num block">
        {m.deleted_at({
          time: formatDateTime(new Date(recording.deleted_at), i18n.locale, range.zone),
        })}
      </span>
      {#if recording.deletion_reason}
        <span class="block text-muted-foreground">{deletionLabel(recording.deletion_reason)}</span>
      {/if}
    {:else if audioGone(recording)}
      <span class="block text-muted-foreground">
        {audioGone(recording) === "missing" ? m.recording_missing() : m.recording_deleted()}
      </span>
    {/if}
    {#if !recording.clock_synced}
      <span class="block text-warning-text">{m.recording_unsynced()}</span>
    {/if}
  </span>
</button>
