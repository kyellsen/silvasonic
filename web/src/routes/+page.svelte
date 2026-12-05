<script lang="ts">
// Overview (web_interface_shell.md §8; *Today* on a phone): the headline
// numbers, the newest detections, the species heard most, and the timeline
// and heat map from the rollups. Every card follows the time range or says
// *Now*. Everything is read through /api/v1 and nothing else (ADR-0032).
import { untrack } from "svelte";
import { api, call, type Schemas } from "#lib/api/client.ts";
import { Query } from "#lib/api/query.svelte.ts";
import PageHead from "#lib/components/PageHead.svelte";
import { ANIMAL_CATEGORIES } from "#lib/labels.ts";
import Glance from "#lib/overview/Glance.svelte";
import HeatmapCard from "#lib/overview/HeatmapCard.svelte";
import LatestDetections from "#lib/overview/LatestDetections.svelte";
import TimelineCard from "#lib/overview/TimelineCard.svelte";
import TopSpecies from "#lib/overview/TopSpecies.svelte";
import { m } from "#lib/paraglide/messages.js";
import { range } from "#lib/range/range.svelte.ts";
import { station } from "#lib/shell/station.svelte.ts";
import { viewport } from "#lib/shell/viewport.svelte.ts";

/** The most species one page of `GET /species` holds. */
const SPECIES_PAGE = 500;

const summary = new Query<Schemas["StatsSummary"]>();
const latest = new Query<Schemas["DetectionPage"]>();
const species = new Query<Schemas["SpeciesPage"]>();
const timeline = new Query<Schemas["DetectionTimeline"]>();
const heatmap = new Query<Schemas["DetectionHeatmap"]>();
const coverage = new Query<Schemas["RecordingCoverage"]>();
const storage = new Query<Schemas["Storage"]>();

function load(): void {
  const from = range.window.from.toISOString();
  const to = range.window.to.toISOString();
  const timezone = range.zone;
  void summary.load(() => call(api.GET("/stats/summary", { params: { query: { from, to } } })));
  void latest.load(() =>
    call(
      api.GET("/detections", {
        params: { query: { from, to, limit: 8, sort: "-started_at" } },
      }),
    ),
  );
  // Animal species only, all of the range's in one page: the species tile
  // counts them, the list shows the first. Sound classes such as engines or
  // speech are no species (ANIMAL_CATEGORIES).
  void species.load(() =>
    call(
      api.GET("/species", {
        params: {
          query: {
            from,
            to,
            category: [...ANIMAL_CATEGORIES],
            limit: SPECIES_PAGE,
            sort: "-detection_count",
          },
        },
      }),
    ),
  );
  void timeline.load(() =>
    call(
      api.GET("/stats/detections/timeline", {
        params: { query: { bucket: range.bucket, from, to, timezone } },
      }),
    ),
  );
  void heatmap.load(() =>
    call(api.GET("/stats/detections/heatmap", { params: { query: { from, to, timezone } } })),
  );
  if (coverage.state.kind !== "unavailable") {
    void coverage.load(() =>
      call(
        api.GET("/stats/recordings/coverage", {
          params: {
            query: { bucket: range.bucket === "hour" ? "hour" : "day", from, to, timezone },
          },
        }),
      ),
    );
  }
  void storage.load(() => call(api.GET("/storage")));
}

// Reads again when the range changes and once a minute, as the clock ticks;
// the cards keep their last answer on screen meanwhile.
$effect(() => {
  void range.key;
  void range.now;
  untrack(load);
});

let name = $derived(station.identity.data?.name ?? null);
// On a phone the page is the "Today" tab, and says so while the range is
// today; over any other range it is the overview of that range.
let today = $derived(range.choice.kind === "preset" && range.choice.preset === "today");
</script>

<PageHead title={viewport.wide || !today ? m.nav_overview() : m.nav_today()}>
  {#if name && viewport.wide}<p class="text-muted-foreground">{name}</p>{/if}
</PageHead>

<div class="space-y-7">
  <Glance summary={summary.state} species={species.state} storage={storage.state} />
  <div class="grid gap-3.5 lg:grid-cols-2">
    <LatestDetections detections={latest.state} />
    <TopSpecies species={species.state} />
  </div>
  <TimelineCard timeline={timeline.state} coverage={coverage.state} />
  <HeatmapCard heatmap={heatmap.state} />
</div>
