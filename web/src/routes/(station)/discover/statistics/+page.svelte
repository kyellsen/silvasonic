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
import HourProfileCard from "#lib/discover/HourProfileCard.svelte";
import RarestSpecies from "#lib/discover/RarestSpecies.svelte";
import { total } from "#lib/discover/stats.ts";
import UnvalidatedNotice from "#lib/discover/UnvalidatedNotice.svelte";
import { formatNumber } from "#lib/format/number.ts";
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
import { page } from "$app/state";

/** How many species each list shows. */
const LIST_SIZE = 10;

const summary = new Query<Schemas["StatsSummary"]>();
const top = new Query<Schemas["SpeciesPage"]>();
const rarest = new Query<Schemas["SpeciesPage"]>();
const timeline = new Query<Schemas["DetectionTimeline"]>();
const heatmap = new Query<Schemas["DetectionHeatmap"]>();
const confidence = new Query<Schemas["DetectionConfidence"]>();

const QUERIES = [summary, top, rarest, timeline, heatmap, confidence];

let group = $derived(groupOf(page.url.searchParams));
let chosenAnalyzer = $derived(analyzerOf(page.url.searchParams));
let categories = $derived(speciesCategories(group, discoverCategories.items));
let categoriesKey = $derived(categories.join(","));
let isSoundClass = $derived(
  group !== "all" && isSoundClassCategory(group, discoverCategories.items),
);
let unvalidated = $derived(
  isUnvalidated(categoryValidation(discoverCategories.items, group === "all" ? null : group)),
);

/**
 * Reads the cards: `anew` for another window or group, every card (a read
 * still under way is called off); `again` for the same one as the clock
 * ticks, the cards from the hourly counts only (a card whose read is still
 * under way is skipped).
 */
function load(how: "anew" | "again"): void {
  const from = range.window.from.toISOString();
  const to = range.window.to.toISOString();
  const timezone = range.zone;
  const category = categories;
  const analyzer = analyzerParam(chosenAnalyzer);
  function read<T>(query: Query<T>, request: Request<T>): void {
    void (how === "anew" ? query.load(request) : query.refresh(request));
  }
  function species(sort: "-detection_count" | "detection_count"): Request<Schemas["SpeciesPage"]> {
    return (signal) =>
      call(
        api.GET("/species", {
          params: { query: { from, to, category, analyzer, sort, limit: LIST_SIZE } },
          signal,
        }),
      );
  }
  if (!analyzer) {
    read(summary, (signal) =>
      call(api.GET("/stats/summary", { params: { query: { from, to, category } }, signal })),
    );
  } else {
    summary.abort();
  }
  // The species lists group the detections themselves, which costs the
  // station more than a chart from the hourly counts: they are read for a
  // new window, group or analyzer only, never as the clock ticks.
  if (how === "anew") {
    void top.load(species("-detection_count"));
    void rarest.load(species("detection_count"));
  }
  read(timeline, (signal) =>
    call(
      api.GET("/stats/detections/timeline", {
        params: { query: { bucket: range.bucket, from, to, timezone, category, analyzer } },
        signal,
      }),
    ),
  );
  read(heatmap, (signal) =>
    call(
      api.GET("/stats/detections/heatmap", {
        params: { query: { from, to, timezone, category, analyzer } },
        signal,
      }),
    ),
  );
  read(confidence, (signal) =>
    call(
      api.GET("/stats/detections/confidence", {
        params: { query: { from, to, category, analyzer } },
        signal,
      }),
    ),
  );
}

const pace = new ReadPace();

// Reads anew when the range, group or analyzer changes; as the clock ticks, the
// same again once the pause of its bucket has passed (overview/refresh.ts)
// and only while the page can be seen.
$effect(() => {
  const key = `${range.key}|${group}|${categoriesKey}|${chosenAnalyzer ?? ""}`;
  const now = range.now.getTime();
  untrack(() => {
    const how = pace.next(key, range.bucket, now, document.visibilityState === "visible");
    if (how) load(how);
  });
});

// A bar or a cell opens with the group (and analyzer) its counts are of.
// Another group or analyzer makes the period on screen one of another count: it closes.
let scope = $derived<PeriodScope[]>(
  chosenAnalyzer !== null
    ? [
        { term: m.discover_group(), value: groupLabel(group) },
        { term: m.discover_analyzer(), value: analyzerLabel(chosenAnalyzer) },
      ]
    : [{ term: m.discover_group(), value: groupLabel(group) }],
);
let shownScope = untrack(() => `${group}|${chosenAnalyzer ?? ""}`);
$effect(() => {
  const now = `${group}|${chosenAnalyzer ?? ""}`;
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

const NUMBER = "num text-[1.75rem] leading-none font-semibold";
const SUB = "text-sm text-muted-foreground";
</script>

<DiscoverHead {hrefOf} />

<AnalyzerFilter class="mb-4" />

<UnvalidatedNotice show={unvalidated} />

<div class="space-y-7" data-testid="discover-statistics">
  <div class="grid gap-3.5 {isSoundClass ? 'grid-cols-1' : 'grid-cols-2'}">
    <Tile label={m.overview_detections()} follows="range" testid="statistics-detections">
      {#if chosenAnalyzer !== null}
        <QueryView state={timeline.state} lines={2}>
          {#snippet children(data)}
            <p class={NUMBER}>{formatNumber(total(data.items), i18n.locale)}</p>
            <p class={SUB}>{analyzerLabel(chosenAnalyzer)}</p>
          {/snippet}
        </QueryView>
      {:else}
        <QueryView state={summary.state} lines={2}>
          {#snippet children(data)}
            <p class={NUMBER}>{formatNumber(data.detection_count, i18n.locale)}</p>
          {/snippet}
        </QueryView>
      {/if}
    </Tile>
    {#if !isSoundClass}
      <Tile label={m.overview_species()} follows="range" testid="statistics-species">
        {#if chosenAnalyzer !== null}
          <p class={SUB} data-testid="statistics-species-analyzer-note">
            {m.discover_analyzer_species_note()}
          </p>
        {:else}
          <QueryView state={summary.state} lines={2}>
            {#snippet children(data)}
              <p class={NUMBER}>{formatNumber(data.species_count, i18n.locale)}</p>
              <p class={SUB}>
                {m.overview_new_species()}: <span class="num">{formatNumber(data.new_species_count, i18n.locale)}</span>
              </p>
            {/snippet}
          </QueryView>
        {/if}
      </Tile>
    {/if}
  </div>
  <div class="space-y-2">
    <div class="grid gap-3.5 lg:grid-cols-2">
      <TopSpecies species={top.state} analyzer={chosenAnalyzer} />
      <RarestSpecies species={rarest.state} top={top.state} analyzer={chosenAnalyzer} />
    </div>
    <p class="text-xs text-muted-foreground" data-testid="statistics-counts-note">{m.discover_counts_note()}</p>
  </div>
  <TimelineCard timeline={timeline.state} {scope} />
  <div class="grid gap-3.5 lg:grid-cols-2">
    <HourProfileCard heatmap={heatmap.state} />
    <ConfidenceCard confidence={confidence.state} />
  </div>
  <HeatmapCard heatmap={heatmap.state} {scope} />
</div>
