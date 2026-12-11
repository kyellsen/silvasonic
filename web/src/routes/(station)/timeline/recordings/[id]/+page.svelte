<script lang="ts">
// The page of a recording, a place inside Timeline: its waveform with the
// detections marked as stretches of it, its spectrogram below on the same
// time axis, and its detections as a list. The waveform plays the recording
// from where it is clicked, through the app's one player; a marked stretch
// or a row of the list opens its detection in the inspector. The recording
// is heard and drawn in the standard format where the station keeps it
// (lib/timeline/audio.ts); without audio the page says why.
import ArrowLeft from "@lucide/svelte/icons/arrow-left";
import Play from "@lucide/svelte/icons/play";
import { untrack } from "svelte";
import { api, call, type Schemas } from "#lib/api/client.ts";
import { Listing } from "#lib/api/listing.svelte.ts";
import { Query } from "#lib/api/query.svelte.ts";
import DetectionRow from "#lib/components/DetectionRow.svelte";
import EmptyState from "#lib/components/EmptyState.svelte";
import Facts from "#lib/components/Facts.svelte";
import ListFooter from "#lib/components/ListFooter.svelte";
import PageHead from "#lib/components/PageHead.svelte";
import Panel from "#lib/components/Panel.svelte";
import QueryView from "#lib/components/QueryView.svelte";
import { Button } from "#lib/components/ui/button/index.ts";
import ExportMenu from "#lib/discover/ExportMenu.svelte";
import { recordingListFilter } from "#lib/discover/export.ts";
import { formatBytes } from "#lib/format/bytes.ts";
import { formatDuration, formatSampleRate } from "#lib/format/duration.ts";
import { formatDateTimeFull } from "#lib/format/time.ts";
import { i18n } from "#lib/i18n/locale.svelte.ts";
import { m } from "#lib/paraglide/messages.js";
import { range } from "#lib/range/range.svelte.ts";
import { subscribeDetectionUpdates } from "#lib/review/updates.svelte.ts";
import { recordingCaption } from "#lib/shell/held.ts";
import { player } from "#lib/shell/player.svelte.ts";
import { selection } from "#lib/shell/selection.svelte.ts";
import { station } from "#lib/shell/station.svelte.ts";
import Spectrogram from "#lib/spectrogram/Spectrogram.svelte";
import {
  audioGone,
  audioOf,
  downloadableStreams,
  recordingDownloadFilename,
} from "#lib/timeline/audio.ts";
import DownloadLink from "#lib/timeline/DownloadLink.svelte";
import { MediaDownloader } from "#lib/timeline/download.svelte.ts";
import { WAVEFORM_MAX_BYTES, waveformPlan } from "#lib/waveform/plan.ts";
import { stretchesOf } from "#lib/waveform/regions.ts";
import Waveform from "#lib/waveform/Waveform.svelte";
import { page } from "$app/state";

/** Detections per request; a segment of a few seconds rarely holds more. */
const PAGE_SIZE = 100;

const recording = new Query<Schemas["Recording"]>();
const listing = new Listing<Schemas["Detection"]>();
const downloader = new MediaDownloader();

let id = $derived(page.params.id ?? "");

$effect(() => {
  const recording_id = id;
  const filter = recordingListFilter(recording_id);
  untrack(() => {
    downloader.reset();
    void recording.load((signal) =>
      call(api.GET("/recordings/{recording_id}", { params: { path: { recording_id } }, signal })),
    );
    void listing.load((cursor, signal) =>
      call(
        api.GET("/detections", {
          params: { query: { ...filter, sort: "started_at", limit: PAGE_SIZE, cursor } },
          signal,
        }),
      ),
    );
  });
});

// Keep loaded detections synchronized with review answers from the inspector.
$effect(() =>
  subscribeDetectionUpdates((updated) => {
    listing.replace((item) => item.id === updated.id, updated);
  }),
);

// Leaving the page calls off the requests still under way.
$effect(() => () => {
  recording.abort();
  listing.abort();
  downloader.reset();
});

let detections = $derived(listing.state.kind === "ok" ? listing.state.data.items : []);
let picked = $derived(
  selection.current?.kind === "detection" ? selection.current.detection.id : null,
);

/**
 * Plays the recording from a place, in seconds. While its file is the one
 * the player has, the playback moves there, even before the file is read,
 * and starts again if it was paused.
 */
function listen(data: Schemas["Recording"], src: string, from: number): void {
  if (player.track?.src === src && !player.failed) {
    player.seekTo(from);
    if (player.paused) player.toggle();
    return;
  }
  player.play({ ...recordingCaption(data), src, detection: null, recording: data }, from);
}

function pick(detection: Schemas["Detection"]): void {
  selection.select({ kind: "detection", detection });
}
</script>

<a
  href={range.href("/timeline")}
  class="mb-2 inline-flex min-h-9 items-center gap-1.5 rounded-md text-sm text-muted-foreground hover:text-foreground"
>
  <ArrowLeft class="size-4" aria-hidden="true" />{m.recording_back()}
</a>

<QueryView
  state={recording.state}
  lines={6}
  unavailable={{ title: m.recording_unknown_title(), text: m.recording_unknown_text() }}
>
  {#snippet children(data)}
    {@const src = audioOf(data)}
    {@const gone = audioGone(data)}
    {@const streams = downloadableStreams(data)}
    {@const microphoneName = station.microphoneName(data.microphone_id)}
    <PageHead title={formatDateTimeFull(new Date(data.started_at), i18n.locale, range.zone)}>
      {#if microphoneName}
        <p class="text-lg text-muted-foreground">{microphoneName}</p>
      {/if}
    </PageHead>

    <div class="grid gap-3.5" data-testid="recording-page">
      <Panel title={m.recording_sound()}>
        {#if src}
          {@const plan = waveformPlan(data, src)}
          <div class="space-y-4">
            <div class="space-y-2">
              <div class="flex flex-wrap items-center gap-2">
                <Button onclick={() => listen(data, src, 0)}>
                  <Play aria-hidden="true" />{m.recording_play()}
                </Button>
                {#each streams as stream (stream.kind)}
                  <DownloadLink
                    {downloader}
                    key={stream.kind}
                    url={stream.url}
                    id={data.id}
                    fallbackName={recordingDownloadFilename(data, stream.kind, microphoneName)}
                    label={stream.kind === "raw"
                      ? m.recording_download_raw()
                      : m.recording_download_processed()}
                    testid={`recording-download-${stream.kind}`}
                  />
                {/each}
              </div>
              {#if downloader.busy}
                <p
                  class="text-xs text-muted-foreground"
                  role="status"
                  data-testid="recording-download-status"
                >
                  {m.media_download_preparing()}
                </p>
              {/if}
              {#if downloader.error}
                <p
                  class="text-sm text-danger-text"
                  role="alert"
                  data-testid="recording-download-error"
                >
                  {downloader.error}
                </p>
              {/if}
            </div>
            <!-- Indented by the spectrogram's frequency axis, so both share one time axis. -->
            <div class="ml-[2.375rem]">
              {#if plan.kind === "draw"}
                <Waveform
                  recording={data}
                  {src}
                  sampleRate={plan.rate}
                  stretches={stretchesOf(detections, data)}
                  selected={picked}
                  onplay={(from) => listen(data, src, from)}
                  onpick={pick}
                />
                {#if plan.ultrasound}
                  <p class="mt-1 text-xs text-muted-foreground" data-testid="waveform-ultrasound">
                    {m.waveform_ultrasound()}
                  </p>
                {/if}
              {:else}
                <p class="text-sm text-muted-foreground" data-testid="waveform-skipped">
                  {plan.reason === "too_large"
                    ? m.waveform_too_large({ size: formatBytes(WAVEFORM_MAX_BYTES, i18n.locale) })
                    : m.waveform_no_length()}
                </p>
              {/if}
            </div>
            {#key data.id}<Spectrogram recording={data} height={240} />{/key}
          </div>
        {:else}
          <EmptyState
            kind="empty"
            title={gone === "missing" ? m.recording_missing() : m.recording_deleted()}
            text={gone === "missing" ? m.recording_missing_text() : m.recording_deleted_text()}
          />
        {/if}
      </Panel>

      <div class="grid gap-3.5 lg:grid-cols-2">
        <Panel title={m.recording_page_detections()}>
          {#snippet action()}
            <ExportMenu
              query={recordingListFilter(data.id)}
              note={m.recording_export_note()}
              testid="recording-export"
            />
          {/snippet}
          <QueryView state={listing.state} lines={3}>
            {#snippet children(rows)}
              {#if rows.items.length === 0}
                <p class="text-sm text-muted-foreground" data-testid="recording-page-none">
                  {m.recording_page_detections_none()}
                </p>
              {:else}
                <ul class="-mx-2 divide-y" data-testid="recording-page-detections">
                  {#each rows.items as detection (detection.id)}
                    <li><DetectionRow {detection} /></li>
                  {/each}
                </ul>
                <ListFooter {listing} shown={rows} failed={m.recording_page_more_failed()} />
              {/if}
            {/snippet}
          </QueryView>
        </Panel>

        <Panel title={m.recording_page_facts()}>
          <Facts
            rows={[
              { term: m.recording_page_duration(), value: formatDuration(data.duration_s, i18n.locale) },
              {
                term: m.recording_page_rate_raw(),
                value: formatSampleRate(data.raw.sample_rate_hz, i18n.locale),
              },
              {
                term: m.recording_page_rate_processed(),
                value: data.processed
                  ? formatSampleRate(data.processed.sample_rate_hz, i18n.locale)
                  : null,
              },
            ]}
          />
        </Panel>
      </div>
    </div>
  {/snippet}
</QueryView>
