<script lang="ts">
// A recording in the inspector (web_interface_shell.md §4): when, at which
// microphone, what the analyzers made of it; listening and the spectrogram.
// A segment is heard in the standard format (48 kHz) where the station keeps
// one; the spectrogram is of the raw stream, with the ultrasound, while that
// file is there.
import AudioLines from "@lucide/svelte/icons/audio-lines";
import Play from "@lucide/svelte/icons/play";
import TriangleAlert from "@lucide/svelte/icons/triangle-exclamation-point";
import { untrack } from "svelte";
import { api, call, type Schemas } from "#lib/api/client.ts";
import { Query } from "#lib/api/query.svelte.ts";
import TimeExpansionPlayer from "#lib/audio/TimeExpansionPlayer.svelte";
import {
  computeTimeExpansionWindow,
  isUltrasonicRate,
  recordingFocusSeconds,
} from "#lib/audio/time-expansion.ts";
import EmptyState from "#lib/components/EmptyState.svelte";
import Facts from "#lib/components/Facts.svelte";
import { Button } from "#lib/components/ui/button/index.ts";
import { formatBytes } from "#lib/format/bytes.ts";
import { formatDuration, formatSampleRate } from "#lib/format/duration.ts";
import { formatNumber } from "#lib/format/number.ts";
import { formatDateTime, formatDateTimeFull } from "#lib/format/time.ts";
import { i18n } from "#lib/i18n/locale.svelte.ts";
import { analysisStateLabel, analyzerLabel, deletionLabel } from "#lib/labels.ts";
import { m } from "#lib/paraglide/messages.js";
import { range } from "#lib/range/range.svelte.ts";
import { recordingCaption } from "#lib/shell/held.ts";
import { recordingPath } from "#lib/shell/nav.ts";
import { player } from "#lib/shell/player.svelte.ts";
import { station } from "#lib/shell/station.svelte.ts";
import Spectrogram from "#lib/spectrogram/Spectrogram.svelte";
import { audioGone, audioOf, downloadableStreams } from "#lib/timeline/audio.ts";
import DownloadLink from "#lib/timeline/DownloadLink.svelte";
import { MediaDownloader } from "#lib/timeline/download.svelte.ts";
import {
  fetchRecordingDetections,
  INSPECTOR_MAX_DETECTIONS,
  type RecordingDetections,
} from "./detections.ts";

let { recording }: { recording: Schemas["Recording"] } = $props();

const downloader = new MediaDownloader();
const detectionsQuery = new Query<RecordingDetections>();
let selectedPositionS = $state<number | null>(null);

$effect(() => {
  const id = recording.id;
  const hasDetections = recording.detection_count > 0 && audioOf(recording) !== null;
  selectedPositionS = null;
  untrack(() => {
    downloader.reset();
    if (hasDetections) {
      void detectionsQuery.load((signal) =>
        fetchRecordingDetections(
          id,
          (cursor, limit, pageSignal) =>
            call(
              api.GET("/detections", {
                params: { query: { recording_id: id, sort: "started_at", limit, cursor } },
                signal: pageSignal,
              }),
            ),
          signal,
        ),
      );
    } else {
      detectionsQuery.abort();
    }
  });
  return () => {
    downloader.reset();
    detectionsQuery.abort();
  };
});

let detectionsForRecording = $derived(
  detectionsQuery.state.kind === "ok" &&
    detectionsQuery.state.data.recordingId === recording.id &&
    recording.detection_count > 0
    ? detectionsQuery.state.data
    : null,
);
let detections = $derived(detectionsForRecording?.items ?? []);
let detectionsTruncated = $derived(detectionsForRecording?.truncated ?? false);

let microphone = $derived(station.microphoneName(recording.microphone_id));
let when = $derived(formatDateTimeFull(new Date(recording.started_at), i18n.locale, range.zone));
/** The file to listen to: the standard format where there is one, else the raw one (lib/timeline/audio.ts). */
let audio = $derived(audioOf(recording));
let gone = $derived(audioGone(recording));
let streams = $derived(downloadableStreams(recording));
let rawAudioUrl = $derived(
  recording.raw.available &&
    recording.raw.audio_url &&
    isUltrasonicRate(recording.raw.sample_rate_hz)
    ? recording.raw.audio_url
    : null,
);
let focusS = $derived(recordingFocusSeconds(recording, detections, selectedPositionS));
let timeExpansionWindow = $derived(
  rawAudioUrl
    ? computeTimeExpansionWindow({
        totalDurationS: recording.duration_s,
        sampleRateHz: recording.raw.sample_rate_hz,
        channels: recording.channels ?? 1,
        focusS,
      })
    : null,
);

function play(): void {
  if (!audio) return;
  player.play({ ...recordingCaption(recording), src: audio, detection: null, recording });
}

let analysis = $derived(
  Object.entries(recording.analysis).flatMap(([analyzer, state]) => [
    {
      term: analyzerLabel(analyzer),
      value:
        typeof state.detection_count === "number"
          ? m.recording_analysis_detections({
              state: analysisStateLabel(state.state),
              count: formatNumber(state.detection_count, i18n.locale),
            })
          : [analysisStateLabel(state.state), state.reason].filter(Boolean).join(" · "),
    },
    // Whether the analyzer's trigger fired; null where it has none or is not done.
    {
      term: m.recording_activity_term({ analyzer: analyzerLabel(analyzer) }),
      value:
        state.activity === true
          ? m.recording_activity_fired()
          : state.activity === false
            ? m.recording_activity_quiet()
            : null,
    },
  ]),
);
</script>

<div class="@container space-y-4" data-testid="recording-details">
  <div>
    <h3 class="num text-xl font-semibold">{when}</h3>
    {#if microphone}<p class="text-muted-foreground">{microphone}</p>{/if}
  </div>

  <div class="grid gap-2 @[24rem]:grid-cols-2">
    {#if audio}
      <Button onclick={play}>
        <Play aria-hidden="true" />{m.recording_play()}
      </Button>
    {/if}
    <Button
      variant="outline"
      href={recordingPath(recording.id)}
      class={audio ? "" : "@[24rem]:col-span-2"}
    >
      <AudioLines aria-hidden="true" />{m.recording_open()}
    </Button>
  </div>

  {#if rawAudioUrl}
    <TimeExpansionPlayer
      url={rawAudioUrl}
      sampleRateHz={recording.raw.sample_rate_hz}
      totalDurationS={recording.duration_s}
      channels={recording.channels ?? 1}
      {focusS}
      onFocusChange={(seconds) => {
        selectedPositionS = seconds;
      }}
    />
  {/if}

  {#if streams.length > 0}
    <div class="space-y-2">
      <div class="grid gap-2">
        {#each streams as stream (stream.kind)}
          <DownloadLink
            {downloader}
            key={stream.kind}
            url={stream.url}
            label={stream.kind === "raw"
              ? m.recording_download_raw()
              : m.recording_download_processed()}
            class="w-full"
            testid={`recording-download-${stream.kind}`}
          />
        {/each}
      </div>
      {#if downloader.busy}
        <p class="text-xs text-muted-foreground" role="status" data-testid="recording-download-status">
          {m.media_download_preparing()}
        </p>
      {/if}
      {#if downloader.error}
        <p class="text-sm text-danger-text" role="alert" data-testid="recording-download-error">
          {downloader.error}
        </p>
      {/if}
    </div>
  {/if}

  {#if audio}
    {#key recording.id}
      <Spectrogram
        {recording}
        {detections}
        onselect={rawAudioUrl
          ? (seconds) => {
              selectedPositionS = seconds;
            }
          : undefined}
        highlightWindow={timeExpansionWindow?.windowed
          ? { startS: timeExpansionWindow.startS, endS: timeExpansionWindow.endS }
          : null}
      />
    {/key}
    {#if detectionsTruncated}
      <p class="text-xs text-muted-foreground" data-testid="recording-detections-capped">
        {m.recording_inspector_detections_capped({
          limit: formatNumber(INSPECTOR_MAX_DETECTIONS, i18n.locale),
        })}
      </p>
    {/if}
  {:else}
    <EmptyState
      kind="empty"
      title={gone === "missing" ? m.recording_missing() : m.recording_deleted()}
      text={gone === "missing" ? m.recording_missing_text() : m.recording_deleted_text()}
    />
  {/if}

  {#if !recording.clock_synced}
    <p class="flex items-start gap-2 rounded-lg bg-warning-soft px-3 py-2 text-sm text-warning-text">
      <TriangleAlert class="mt-0.5 size-4 shrink-0" aria-hidden="true" />
      {m.detection_clock_unsynced()}
    </p>
  {/if}

  <Facts
    rows={[
      { term: m.detection_duration(), value: formatDuration(recording.duration_s, i18n.locale) },
      {
        term: m.microphone_sample_rate(),
        value: formatSampleRate(recording.sample_rate_hz, i18n.locale),
      },
      {
        term: m.recording_channels(),
        value:
          recording.channels === undefined ? null : formatNumber(recording.channels, i18n.locale),
      },
      { term: m.recording_size_raw(), value: formatBytes(recording.raw.size_bytes, i18n.locale) },
      {
        term: m.recording_size_processed(),
        value: recording.processed
          ? formatBytes(recording.processed.size_bytes, i18n.locale)
          : null,
      },
      ...analysis,
      // Audio found missing was not deleted by anyone: the date says when it was found.
      {
        term: recording.deletion_reason === "missing" ? m.recording_missing_at() : m.recording_deleted_at(),
        value: recording.deleted_at
          ? formatDateTime(new Date(recording.deleted_at), i18n.locale, range.zone)
          : null,
      },
      {
        term: m.recording_deletion_reason(),
        value:
          recording.deletion_reason && recording.deletion_reason !== "missing"
            ? deletionLabel(recording.deletion_reason)
            : null,
      },
    ]}
  />
</div>
