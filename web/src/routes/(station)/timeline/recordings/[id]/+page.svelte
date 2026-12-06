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
import { formatDuration, formatSampleRate } from "#lib/format/duration.ts";
import { formatDateTimeFull } from "#lib/format/time.ts";
import { i18n } from "#lib/i18n/locale.svelte.ts";
import { m } from "#lib/paraglide/messages.js";
import { range } from "#lib/range/range.svelte.ts";
import { recordingCaption } from "#lib/shell/held.ts";
import { player } from "#lib/shell/player.svelte.ts";
import { selection } from "#lib/shell/selection.svelte.ts";
import { station } from "#lib/shell/station.svelte.ts";
import Spectrogram from "#lib/spectrogram/Spectrogram.svelte";
import { audioGone, audioOf } from "#lib/timeline/audio.ts";
import { stretchesOf } from "#lib/waveform/regions.ts";
import Waveform from "#lib/waveform/Waveform.svelte";
import { page } from "$app/state";

/** Detections per request; a segment of a few seconds rarely holds more. */
const PAGE_SIZE = 100;

const recording = new Query<Schemas["Recording"]>();
const listing = new Listing<Schemas["Detection"]>();

let id = $derived(page.params.id ?? "");

$effect(() => {
  const recording_id = id;
  untrack(() => {
    void recording.load((signal) =>
      call(api.GET("/recordings/{recording_id}", { params: { path: { recording_id } }, signal })),
    );
    void listing.load((cursor, signal) =>
      call(
        api.GET("/detections", {
          params: { query: { recording_id, sort: "started_at", limit: PAGE_SIZE, cursor } },
          signal,
        }),
      ),
    );
  });
});

// Leaving the page calls off the requests still under way.
$effect(() => () => {
  recording.abort();
  listing.abort();
});

let detections = $derived(listing.state.kind === "ok" ? listing.state.data.items : []);
let picked = $derived(
  selection.current?.kind === "detection" ? selection.current.detection.id : null,
);

/** The rate of the file a recording is heard in: the standard format's, else the raw one's. */
function rateOf(data: Schemas["Recording"], src: string): number {
  return data.processed?.audio_url === src
    ? data.processed.sample_rate_hz
    : data.raw.sample_rate_hz;
}

function listen(data: Schemas["Recording"], src: string, from: number): void {
  if (player.track?.src === src && !player.failed) {
    player.seek(from / data.duration_s);
    if (!player.playing) player.toggle();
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
    <PageHead title={formatDateTimeFull(new Date(data.started_at), i18n.locale, range.zone)}>
      {#if station.microphoneName(data.microphone_id)}
        <p class="text-lg text-muted-foreground">{station.microphoneName(data.microphone_id)}</p>
      {/if}
    </PageHead>

    <div class="grid gap-3.5" data-testid="recording-page">
      <Panel title={m.recording_sound()}>
        {#if src}
          <div class="space-y-4">
            <Button onclick={() => listen(data, src, 0)}>
              <Play aria-hidden="true" />{m.recording_play()}
            </Button>
            <!-- Indented by the spectrogram's frequency axis, so both share one time axis. -->
            <div class="ml-[2.375rem]">
              <Waveform
                recording={data}
              {src}
              sampleRate={rateOf(data, src)}
              stretches={stretchesOf(detections, data)}
              selected={picked}
              onplay={(from) => listen(data, src, from)}
                onpick={pick}
              />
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
