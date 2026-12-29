<script lang="ts">
// Discover › Statistics (web_interface_shell.md §8): the figures of the group
// over the time range — how much was heard, the most heard and the rarest
// species, detections over time and by hour of day, how sure the analyzers
// were, and the heat map. The species lists come from the detections; the
// tiles and charts from the hourly counts (detection_rollups), which keep
// detections rejected in review later and outlast detection retention; a note
// under the lists says so. A bar of the timeline and an hour of the heat map
// open in the inspector.
//
// "All" means the animal species: sound classes such as engines or speech
// are no species (filters.ts, speciesCategories).
import { untrack } from "svelte";
import { api, call, type Schemas } from "#lib/api/client.ts";
import { Query, type Request } from "#lib/api/query.svelte.ts";
import QueryView from "#lib/components/QueryView.svelte";
import AnalyzerFilter from "#lib/discover/AnalyzerFilter.svelte";
import ConfidenceCard from "#lib/discover/ConfidenceCard.svelte";
import { discoverCategories } from "#lib/discover/categories.svelte.ts";
import DiscoverHead from "#lib/discover/DiscoverHead.svelte";
import {
  analyzerOf,
  analyzerParam,
  categoryValidation,
  type Group,
  groupLabel,
  groupOf,
  isSoundClassCategory,
  isUnvalidated,
  speciesCategories,
  withGroup,
} from "#lib/discover/filters.ts";
import { newSpeciesHref } from "#lib/discover/grid.ts";
import HourProfileCard from "#lib/discover/HourProfileCard.svelte";
import RarestSpecies from "#lib/discover/RarestSpecies.svelte";
import StatsFilterBar from "#lib/discover/StatsFilterBar.svelte";
import {
  confidenceQuery,
  heatmapQuery,
  resolveMicrophone,
  statisticsUnfilteredNotes,
  statsConfidenceOf,
  statsPeriodScopes,
  statsSpeciesQuery,
  summaryQuery,
  timelineQuery,
} from "#lib/discover/stats-filter.ts";
import UnvalidatedNotice from "#lib/discover/UnvalidatedNotice.svelte";
import { formatConfidence, formatNumber } from "#lib/format/number.ts";
import { i18n } from "#lib/i18n/locale.svelte.ts";
import { analyzerLabel } from "#lib/labels.ts";
import HeatmapCard from "#lib/overview/HeatmapCard.svelte";
import { ReadPace } from "#lib/overview/refresh.ts";
import Tile from "#lib/overview/Tile.svelte";
import TimelineCard from "#lib/overview/TimelineCard.svelte";
import TopSpecies from "#lib/overview/TopSpecies.svelte";
import { m } from "#lib/paraglide/messages.js";
import { range } from "#lib/range/range.svelte.ts";
import { type PeriodScope, selection } from "#lib/shell/selection.svelte.ts";
import { station } from "#lib/shell/station.svelte.ts";
import { page } from "$app/state";

/** How many species each list shows. */
const LIST_SIZE = 10;

const summary = new Query<Schemas["StatsSummary"]>();
const top = new Query<Schemas["SpeciesPage"]>();
const rarest = new Query<Schemas["SpeciesPage"]>();
const timeline = new Query<Schemas["DetectionTimeline"]>();
const heatmap = new Query<Schemas["DetectionHeatmap"]>();
const confidence = new Query<Schemas["DetectionConfidence"]>();
/** The station's settings, for where the confidence slider starts. */
const settings = new Query<Schemas["Settings"]>();
void settings.load((signal) => call(api.GET("/settings", { signal })));

const QUERIES = [summary, top, rarest, timeline, heatmap, confidence, settings];

let group = $derived(groupOf(page.url.searchParams));
let chosenAnalyzer = $derived(analyzerOf(page.url.searchParams));
let chosenMicrophone = $derived(
  resolveMicrophone(page.url.searchParams, station.microphones.state),
);
let microphonePending = $derived(chosenMicrophone.kind === "pending");
let activeMicId = $derived(chosenMicrophone.kind === "known" ? chosenMicrophone.id : null);
let chosenConfidence = $derived(statsConfidenceOf(page.url.searchParams));
let unfilteredNotes = $derived(
  statisticsUnfilteredNotes({ microphone: chosenMicrophone, confidence: chosenConfidence }),
);
let categories = $derived(speciesCategories(group, discoverCategories.items));
let categoriesKey = $derived(categories.join(","));
let isSoundClass = $derived(
  group !== "all" && isSoundClassCategory(group, discoverCategories.items),
);
let unvalidated = $derived(
  isUnvalidated(categoryValidation(discoverCategories.items, group === "all" ? null : group)),
);

let loadedSummaryKey = "";
let loadedConfidenceKey = "";

/**
 * Reads the cards: `anew` for another window, group or filter, updating only
 * the queries whose inputs changed (a read still under way is called off);
 * `again` for the same one as the clock ticks, the cards from the hourly counts
 * only (a card whose read is still under way is skipped).
 */
function load(
  how: "anew" | "again",
  { loadSummary, loadConfidence }: { loadSummary: boolean; loadConfidence: boolean },
): void {
  const from = range.window.from.toISOString();
  const to = range.window.to.toISOString();
  const timezone = range.zone;
  const category = categories;
  const analyzer = analyzerParam(chosenAnalyzer);
  const microphone = chosenMicrophone;
  const minConfidence = chosenConfidence;
  function read<T>(query: Query<T>, request: Request<T>): void {
    void (how === "anew" ? query.load(request) : query.refresh(request));
  }
  function species(sort: "-detection_count" | "detection_count"): Request<Schemas["SpeciesPage"]> {
    return (signal) =>
      call(
        api.GET("/species", {
          params: {
            query: statsSpeciesQuery({
              from,
              to,
              category,
              analyzer,
              confidence: minConfidence,
              sort,
              limit: LIST_SIZE,
            }),
          },
          signal,
        }),
      );
  }
  if (how === "again" || loadSummary) {
    read(summary, (signal) =>
      call(
        api.GET("/stats/summary", {
          params: {
            query: summaryQuery({ from, to, category, analyzer, confidence: minConfidence }),
          },
          signal,
        }),
      ),
    );
  }
  // The species lists group the detections themselves, which costs the
  // station more than a chart from the hourly counts: they are read for a
  // new window, group, analyzer or confidence only, never as the clock ticks.
  if (how === "anew" && loadSummary) {
    void top.load(species("-detection_count"));
    void rarest.load(species("detection_count"));
  }
  read(timeline, (signal) =>
    call(
      api.GET("/stats/detections/timeline", {
        params: {
          query: timelineQuery({
            bucket: range.bucket,
            from,
            to,
            timezone,
            category,
            analyzer,
            microphone,
            confidence: minConfidence,
          }),
        },
        signal,
      }),
    ),
  );
  read(heatmap, (signal) =>
    call(
      api.GET("/stats/detections/heatmap", {
        params: {
          query: heatmapQuery({
            from,
            to,
            timezone,
            category,
            analyzer,
            microphone,
            confidence: minConfidence,
          }),
        },
        signal,
      }),
    ),
  );
  if (how === "again" || loadConfidence) {
    read(confidence, (signal) =>
      call(
        api.GET("/stats/detections/confidence", {
          params: {
            query: confidenceQuery({
              from,
              to,
              category,
              analyzer,
              microphone,
            }),
          },
          signal,
        }),
      ),
    );
  }
}

const pace = new ReadPace();

// Reads anew when the range, group or filter changes; as the clock ticks, the
// same again once the pause of its bucket has passed (overview/refresh.ts)
// and only while the page can be seen. Waits while a UUID microphone filter
// checks against `GET /microphones` so no removed microphone id is ever sent.
$effect(() => {
  const baseKey = `${range.key}|${group}|${categoriesKey}|${chosenAnalyzer ?? ""}`;
  const summaryKey = `${baseKey}|${chosenConfidence ?? ""}`;
  const confidenceKey = `${baseKey}|${activeMicId ?? ""}`;
  const fullKey = `${summaryKey}|${activeMicId ?? ""}`;
  const pending = microphonePending;
  const now = range.now.getTime();
  if (pending) return;
  untrack(() => {
    const how = pace.next(fullKey, range.bucket, now, document.visibilityState === "visible");
    if (!how) return;
    const loadSummary = summaryKey !== loadedSummaryKey;
    const loadConfidence = confidenceKey !== loadedConfidenceKey;
    if (how === "anew") {
      loadedSummaryKey = summaryKey;
      loadedConfidenceKey = confidenceKey;
    }
    load(how, { loadSummary, loadConfidence });
  });
});

// A bar or a cell opens with the group, analyzer, microphone and confidence its
// counts are of. Another filter makes the period on screen one of another count: it closes.
let scope = $derived<PeriodScope[]>(
  statsPeriodScopes({
    group: { term: m.discover_group(), value: groupLabel(group) },
    analyzer:
      chosenAnalyzer !== null
        ? { term: m.discover_analyzer(), value: analyzerLabel(chosenAnalyzer) }
        : null,
    microphone: chosenMicrophone,
    microphoneTerm: m.detection_microphone(),
    confidence: chosenConfidence,
    confidenceTerm: m.discover_confidence(),
    confidenceValue: (value) =>
      m.discover_confidence_min({ value: formatConfidence(value, i18n.locale) }),
  }),
);
let scopeKey = $derived(
  `${group}|${chosenAnalyzer ?? ""}|${activeMicId ?? ""}|${chosenConfidence ?? ""}`,
);
let shownScope = untrack(() => scopeKey);
$effect(() => {
  const now = scopeKey;
  untrack(() => {
    if (now === shownScope) return;
    shownScope = now;
    if (selection.current?.kind === "period") selection.clear();
  });
});

// Leaving the page calls off what is still on its way.
$effect(() => () => {
  for (const query of QUERIES) query.abort();
});

function hrefOf(chosen: Group): string {
  const search = withGroup(page.url.searchParams, chosen).toString();
  return `${page.url.pathname}${search === "" ? "" : `?${search}`}`;
}

let speciesNewHref = $derived.by(() => {
  const base = new URL(newSpeciesHref(page.url.searchParams), "http://localhost");
  const search = withGroup(base.searchParams, group).toString();
  return `${base.pathname}${search === "" ? "" : `?${search}`}`;
});

const NUMBER = "num text-[1.75rem] leading-none font-semibold";
const SUB = "text-sm text-muted-foreground";
</script>

<DiscoverHead {hrefOf} />

<AnalyzerFilter class="mb-4" />

<StatsFilterBar {group} analyzer={chosenAnalyzer} settings={settings.data} />

<UnvalidatedNotice show={unvalidated} />

<div class="min-w-0 space-y-7" data-testid="discover-statistics">
  <div class="grid gap-3.5 {isSoundClass ? 'grid-cols-1' : 'grid-cols-2'}">
    <Tile label={m.overview_detections()} follows="range" testid="statistics-detections">
      <QueryView state={summary.state} lines={2}>
        {#snippet children(data)}
          <p class={NUMBER}>{formatNumber(data.detection_count, i18n.locale)}</p>
          {#if chosenAnalyzer !== null}
            <p class={SUB}>{analyzerLabel(chosenAnalyzer)}</p>
          {/if}
          {#if unfilteredNotes.allMicrophones}
            <p class="text-xs text-muted-foreground" data-testid="statistics-detections-all-mics">
              {m.sf_all_microphones()}
            </p>
          {/if}
        {/snippet}
      </QueryView>
    </Tile>
    {#if !isSoundClass}
      <Tile label={m.overview_species()} follows="range" testid="statistics-species">
        <QueryView state={summary.state} lines={2}>
          {#snippet children(data)}
            <p class={NUMBER}>{formatNumber(data.species_count, i18n.locale)}</p>
            <a
              href={speciesNewHref}
              class="inline-flex min-w-11 items-center gap-1 self-start rounded-sm text-sm text-muted-foreground underline underline-offset-4 hover:text-foreground focus-visible:ring-2 focus-visible:ring-ring focus-visible:outline-none"
              aria-label={m.ov_new_species_link({
                count: formatNumber(data.new_species_count, i18n.locale),
              })}
              data-testid="new-species-link"
            >
              {m.overview_new_species()}: <span class="num">{formatNumber(data.new_species_count, i18n.locale)}</span>
            </a>
            {#if unfilteredNotes.allMicrophones}
              <p class="text-xs text-muted-foreground" data-testid="statistics-species-all-mics">
                {m.sf_all_microphones()}
              </p>
            {/if}
          {/snippet}
        </QueryView>
      </Tile>
    {/if}
  </div>
  <div class="min-w-0 space-y-2">
    <div class="grid gap-3.5 lg:grid-cols-2">
      <div class="min-w-0 space-y-1.5">
        <TopSpecies species={top.state} analyzer={chosenAnalyzer} />
        {#if unfilteredNotes.allMicrophones}
          <p class="text-xs text-muted-foreground" data-testid="statistics-top-all-mics">
            {m.sf_all_microphones()}
          </p>
        {/if}
      </div>
      <div class="min-w-0 space-y-1.5">
        <RarestSpecies species={rarest.state} top={top.state} analyzer={chosenAnalyzer} />
        {#if unfilteredNotes.allMicrophones}
          <p class="text-xs text-muted-foreground" data-testid="statistics-rarest-all-mics">
            {m.sf_all_microphones()}
          </p>
        {/if}
      </div>
    </div>
    <p class="text-xs text-muted-foreground" data-testid="statistics-counts-note">{m.discover_counts_note()}</p>
  </div>
  <TimelineCard timeline={timeline.state} {scope} />
  <div class="grid gap-3.5 lg:grid-cols-2">
    <HourProfileCard heatmap={heatmap.state} />
    <div class="min-w-0 space-y-1.5">
      <ConfidenceCard confidence={confidence.state} />
      {#if unfilteredNotes.allConfidence}
        <p class="text-xs text-muted-foreground" data-testid="statistics-confidence-all-levels">
          {m.sf_confidence_all_levels()}
        </p>
      {/if}
    </div>
  </div>
  <HeatmapCard heatmap={heatmap.state} {scope} />
</div>
