<script lang="ts">
// A detection in the inspector (web_interface_shell.md §4): what was heard,
// how sure the analyzer is, where and when, its review, and its clip. The
// spectrogram is drawn in the browser from the clip (ADR-0036), so both wait
// for the station to serve media.
import AudioLines from "@lucide/svelte/icons/audio-lines";
import Bird from "@lucide/svelte/icons/bird";
import Play from "@lucide/svelte/icons/play";
import TriangleAlert from "@lucide/svelte/icons/triangle-exclamation-point";
import { untrack } from "svelte";
import type { Schemas } from "#lib/api/client.ts";
import TimeExpansionPlayer from "#lib/audio/TimeExpansionPlayer.svelte";
import {
  type AudioHeader,
  detectionClipFocusSeconds,
  isUltrasonicRate,
  probeAudioHeader,
} from "#lib/audio/time-expansion.ts";
import EmptyState from "#lib/components/EmptyState.svelte";
import Facts from "#lib/components/Facts.svelte";
import { Button } from "#lib/components/ui/button/index.ts";
import { formatDuration } from "#lib/format/duration.ts";
import { formatConfidence } from "#lib/format/number.ts";
import { formatDateTimeFull } from "#lib/format/time.ts";
import { i18n } from "#lib/i18n/locale.svelte.ts";
import { analyzerLabel } from "#lib/labels.ts";
import { m } from "#lib/paraglide/messages.js";
import { range } from "#lib/range/range.svelte.ts";
import DetectionReviewPanel from "#lib/review/DetectionReviewPanel.svelte";
import { cachedSpeciesName, resolveSpeciesName } from "#lib/review/updates.svelte.ts";
import { detectionCaption } from "#lib/shell/held.ts";
import { SPECIES_PATH, speciesPath } from "#lib/shell/nav.ts";
import { player } from "#lib/shell/player.svelte.ts";
import { station } from "#lib/shell/station.svelte.ts";
import { speciesDisplayName } from "#lib/species/name.ts";
import DownloadLink from "#lib/timeline/DownloadLink.svelte";
import { MediaDownloader } from "#lib/timeline/download.svelte.ts";
import { page } from "$app/state";
import { detectionDetailRows } from "./detection-details.ts";

let { detection }: { detection: Schemas["Detection"] } = $props();

const downloader = new MediaDownloader();
let clipHeader = $state<AudioHeader | null>(null);

$effect(() => {
  const clipUrl = detection.clip_url;
  void detection.id;
  clipHeader = null;
  const controller = new AbortController();
  untrack(() => {
    downloader.reset();
    if (!clipUrl) return;
    void probeAudioHeader(clipUrl, { signal: controller.signal }).then((header) => {
      if (controller.signal.aborted) return;
      clipHeader = header && isUltrasonicRate(header.sampleRate) ? header : null;
    });
  });
  return () => {
    controller.abort();
    downloader.reset();
  };
});

let started = $derived(new Date(detection.started_at));
let seconds = $derived((new Date(detection.ended_at).getTime() - started.getTime()) / 1000);
let clipDurationS = $derived(
  clipHeader && clipHeader.durationS > 0 ? clipHeader.durationS : Math.max(0, seconds),
);
let clipFocusS = $derived(detectionClipFocusSeconds(detection, clipDurationS));
let microphone = $derived(station.microphoneName(detection.microphone_id));
let when = $derived(formatDateTimeFull(started, i18n.locale, range.zone));
let analysisDetails = $derived(detectionDetailRows(detection, i18n.locale));
let name = $derived(
  speciesDisplayName({
    ...detection,
    category: cachedSpeciesName(detection.species_id, i18n.locale)?.category,
  }),
);

// Resolve the species' category so biological species show italic scientific
// names (as primary or secondary) while sound classes never do, including
// translated sound classes whose common and scientific names differ.
$effect(() => {
  const id = detection.species_id;
  const locale = i18n.locale;
  const controller = new AbortController();
  untrack(() => {
    if (cachedSpeciesName(id, locale)?.category !== undefined) return;
    void resolveSpeciesName(id, locale, controller.signal);
  });
  return () => controller.abort();
});

function play(): void {
  if (!detection.clip_url) return;
  player.play({ ...detectionCaption(detection), src: detection.clip_url, detection });
}
</script>

<div class="space-y-4" data-testid="detection-details">
  <div>
    <h3 class="text-xl font-semibold" class:italic={name.scientificOnly}>{name.primary}</h3>
    <!-- A class without a common name is set once as its scientific name. -->
    {#if name.secondary}
      <p class="text-muted-foreground italic">{name.secondary}</p>
    {/if}
  </div>

  <div>
    <div class="flex items-baseline justify-between text-sm">
      <span class="text-muted-foreground">{m.detection_confidence()}</span>
      <span class="num font-medium">{formatConfidence(detection.confidence, i18n.locale)}</span>
    </div>
    <div class="mt-1 h-2 overflow-hidden rounded-full bg-muted">
      <div class="h-full rounded-full bg-primary" style:width="{detection.confidence * 100}%"></div>
    </div>
  </div>

  {#if detection.clip_url && !player.failedOn(detection.clip_url)}
    <div class="space-y-2">
      <div class="grid gap-2">
        <Button class="w-full" onclick={play}>
          <Play aria-hidden="true" />{m.detection_play()}
        </Button>
        {#if clipHeader}
          <TimeExpansionPlayer
            url={detection.clip_url}
            sampleRateHz={clipHeader.sampleRate}
            totalDurationS={clipDurationS}
            channels={clipHeader.channels}
            focusS={clipFocusS}
          />
        {/if}
        <DownloadLink
          {downloader}
          key="clip"
          url={detection.clip_url}
          label={m.detection_download_clip()}
          class="w-full"
          testid="detection-download-clip"
        />
      </div>
      {#if downloader.busy}
        <p
          class="text-xs text-muted-foreground"
          role="status"
          data-testid="detection-download-status"
        >
          {m.media_download_preparing()}
        </p>
      {/if}
      {#if downloader.error}
        <p class="text-sm text-danger-text" role="alert" data-testid="detection-download-error">
          {downloader.error}
        </p>
      {/if}
    </div>
  {:else}
    <EmptyState
      kind="unavailable"
      icon={AudioLines}
      title={m.detection_media_unavailable_title()}
      text={m.detection_media_unavailable_text()}
    />
  {/if}

  {#if detection.clock_synced === false}
    <p class="flex items-start gap-2 rounded-lg bg-warning-soft px-3 py-2 text-sm text-warning-text">
      <TriangleAlert class="mt-0.5 size-4 shrink-0" aria-hidden="true" />
      {m.detection_clock_unsynced()}
    </p>
  {/if}

  <DetectionReviewPanel {detection} />

  <Facts
    rows={[
      { term: m.detection_time(), value: when },
      { term: m.detection_duration(), value: formatDuration(seconds, i18n.locale) },
      { term: m.detection_microphone(), value: microphone },
      {
        term: m.detection_analyzer(),
        value: [analyzerLabel(detection.analyzer), detection.model_version]
          .filter(Boolean)
          .join(" "),
      },
    ]}
  />

  {#if analysisDetails.length > 0}
    <section data-testid="detection-analysis-details">
      <h4 class="mb-1 text-sm font-medium">{m.sd_detection_details_heading()}</h4>
      <Facts rows={analysisDetails} />
    </section>
  {/if}

  <!-- A species is a place: its page; not offered on that page itself. -->
  {#if !page.url.pathname.startsWith(`${SPECIES_PATH}/`)}
    <Button variant="outline" class="w-full" href={range.href(speciesPath(detection.species_id))}>
      <Bird aria-hidden="true" />{m.species_page_link()}
    </Button>
  {/if}
</div>
