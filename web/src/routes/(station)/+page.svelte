<script lang="ts">
// Overview (web_interface_shell.md §8; *Today* on a phone): the headline
// numbers, the newest detections, the species heard most, and the timeline
// and heat map from the rollups. Every card follows the time range or says
// *Now*. Everything is read through /api/v1 and nothing else (ADR-0032).
import CloudOff from "@lucide/svelte/icons/cloud-off";
import Hourglass from "@lucide/svelte/icons/hourglass";
import Info from "@lucide/svelte/icons/info";
import TriangleAlert from "@lucide/svelte/icons/triangle-exclamation-point";
import { untrack } from "svelte";
import { api, call, isCalm, isTransient, type Schemas } from "#lib/api/client.ts";
import { Query, type Request } from "#lib/api/query.svelte.ts";
import PageHead from "#lib/components/PageHead.svelte";
import StaleLine from "#lib/components/StaleLine.svelte";
import AnalyzerFilter from "#lib/discover/AnalyzerFilter.svelte";
import { analyzerOf, analyzerParam } from "#lib/discover/filters.ts";
import { problemText } from "#lib/i18n/locale.svelte.ts";
import { ANIMAL_CATEGORIES, analyzerLabel } from "#lib/labels.ts";
import AlertsStrip from "#lib/overview/AlertsStrip.svelte";
import { notifyOverviewRecovered } from "#lib/overview/alerts.ts";
import Glance from "#lib/overview/Glance.svelte";
import HeatmapCard from "#lib/overview/HeatmapCard.svelte";
import LatestDetections from "#lib/overview/LatestDetections.svelte";
import { ReadPace } from "#lib/overview/refresh.ts";
import TimelineCard from "#lib/overview/TimelineCard.svelte";
import TopSpecies from "#lib/overview/TopSpecies.svelte";
import {
  EdgeCooldown,
  hasFreshLiveState,
  hasResolvedOverviewState,
  hasStuckLiveState,
  isOverviewUnreachable,
} from "#lib/overview/unreachable.ts";
import { m } from "#lib/paraglide/messages.js";
import { range } from "#lib/range/range.svelte.ts";
import { subscribeDetectionUpdates } from "#lib/review/updates.svelte.ts";
import { type PeriodScope, selection } from "#lib/shell/selection.svelte.ts";
import { REFRESH_MS, station } from "#lib/shell/station.svelte.ts";
import { viewport } from "#lib/shell/viewport.svelte.ts";
import { page } from "$app/state";

const summary = new Query<Schemas["StatsSummary"]>();
const latest = new Query<Schemas["DetectionPage"]>();
const species = new Query<Schemas["SpeciesPage"]>();
const timeline = new Query<Schemas["DetectionTimeline"]>();
const heatmap = new Query<Schemas["DetectionHeatmap"]>();
const coverage = new Query<Schemas["RecordingCoverage"]>();
const storage = new Query<Schemas["Storage"]>({ within: REFRESH_MS });
const alerts = new Query<Schemas["AlertPage"]>({ within: REFRESH_MS });

const QUERIES = [summary, latest, species, timeline, heatmap, coverage, storage, alerts];
let needsLiveRecheck = false;
let chosenAnalyzer = $derived(analyzerOf(page.url.searchParams));

/**
 * Reads every card: `anew` for another window or analyzer (a read still under
 * way is called off), `again` for the same window (a card whose read is still
 * under way is skipped, so a slow answer never piles up requests on the station).
 */
function load(how: "anew" | "again"): void {
  if (how === "anew") needsLiveRecheck = true;
  const from = range.window.from.toISOString();
  const to = range.window.to.toISOString();
  const timezone = range.zone;
  const analyzer = analyzerParam(chosenAnalyzer);
  // Detections and species of animal species only: sound classes such as
  // engines or speech are no species (ANIMAL_CATEGORIES), so the charts count
  // what *All* counts on Discover › Statistics. The latest detections stay
  // unfiltered by category so sound classes such as engines or voices still
  // show on the front page (unlike Discover › Detections at *All*, which shows
  // animal species only); the recording figures do not depend on a species.
  const category = [...ANIMAL_CATEGORIES];
  function read<T>(query: Query<T>, request: Request<T>): void {
    void (how === "anew" ? query.load(request) : query.refresh(request));
  }
  read(summary, (signal) =>
    call(api.GET("/stats/summary", { params: { query: { from, to, category } }, signal })),
  );
  read(latest, (signal) =>
    call(
      api.GET("/detections", {
        params: { query: { from, to, analyzer, limit: 8, sort: "-started_at" } },
        signal,
      }),
    ),
  );
  read(species, (signal) =>
    call(
      api.GET("/species", {
        params: { query: { from, to, category, analyzer, limit: 6, sort: "-detection_count" } },
        signal,
      }),
    ),
  );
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
  if (coverage.state.kind !== "unavailable") {
    read(coverage, (signal) =>
      call(
        api.GET("/stats/recordings/coverage", {
          params: {
            query: { bucket: range.bucket === "hour" ? "hour" : "day", from, to, timezone },
          },
          signal,
        }),
      ),
    );
  }
  read(storage, (signal) => call(api.GET("/storage", { signal })));
  if (alerts.state.kind !== "unavailable") {
    read(alerts, (signal) =>
      call(api.GET("/alerts", { params: { query: { state: ["active"] } }, signal })),
    );
  }
}

const pace = new ReadPace();

// Reads anew when the range or analyzer changes. As the clock ticks it reads the same
// window again once the pause of its bucket has passed (overview/refresh.ts),
// and only while the page can be seen; the cards keep their last answer on
// screen meanwhile.
$effect(() => {
  const key = `${range.key}|${chosenAnalyzer ?? ""}`;
  const now = range.now.getTime();
  untrack(() => {
    const how = pace.next(key, range.bucket, now, document.visibilityState === "visible");
    if (how) {
      load(how);
      if (showUnreachable && hasStuckLiveState([station.status.state, station.sync.state])) {
        void station.refresh();
      }
    }
  });
});

let scope = $derived<PeriodScope | undefined>(
  chosenAnalyzer !== null
    ? { term: m.discover_analyzer(), value: analyzerLabel(chosenAnalyzer) }
    : undefined,
);
let shownAnalyzer = untrack(() => chosenAnalyzer);
$effect(() => {
  const now = chosenAnalyzer;
  untrack(() => {
    if (now === shownAnalyzer) return;
    shownAnalyzer = now;
    if (selection.current?.kind === "period") selection.clear();
  });
});

// Keep latest detections synchronized with review answers from the inspector.
$effect(() =>
  subscribeDetectionUpdates((updated) => {
    latest.patch((current) => ({
      ...current,
      items: current.items.map((item) => (item.id === updated.id ? updated : item)),
    }));
  }),
);

let pageStates = $derived([
  summary.state,
  latest.state,
  species.state,
  timeline.state,
  heatmap.state,
  coverage.state,
  storage.state,
  alerts.state,
]);
let liveStates = $derived([station.status.state, station.sync.state]);
let pageUnreachable = $derived(isOverviewUnreachable(pageStates));
let allUnreachable = $derived(isOverviewUnreachable(pageStates, liveStates));
let anyResolved = $derived(hasResolvedOverviewState(pageStates));
let liveRecovered = $derived(hasFreshLiveState(liveStates));

// Keep the single unreachable notice calm while automatic retries are in flight,
// clearing it only once a page-owned Overview query answers again.
let showUnreachable = $state(false);
$effect(() => {
  if (allUnreachable) showUnreachable = true;
  else if (anyResolved) showUnreachable = false;
});

// If every page-owned Overview query failed as unreachable after a fresh load
// while the shell's live singletons still hold an unrefreshed answer from an
// earlier view, re-verify them once. This effect reads only `pageUnreachable`
// (never `station.status` or `station.sync`, which `station.refresh()` writes)
// and enforces a minimum REFRESH_MS cooldown so it can never storm.
const liveRecheck = new EdgeCooldown(REFRESH_MS);
$effect(() => {
  const active = pageUnreachable;
  untrack(() => {
    const hasUnverifiedLive =
      (station.status.state.kind === "ok" && station.status.state.stale === undefined) ||
      (station.sync.state.kind === "ok" && station.sync.state.stale === undefined);
    if (
      !liveRecheck.trigger(
        active,
        Date.now(),
        needsLiveRecheck && !showUnreachable && hasUnverifiedLive,
      )
    ) {
      return;
    }
    needsLiveRecheck = false;
    void station.refresh();
  });
});

// If the shell's live singletons transition from not-ok to ok while Overview
// is unreachable (e.g. out-of-phase 30 s timers after navigating from another
// page), retry Overview's own queries once. This effect reads only
// `liveRecovered` (never `pageStates` or `showUnreachable`, which `load`
// writes) and enforces a minimum REFRESH_MS cooldown.
const recoveryRetry = new EdgeCooldown(REFRESH_MS);
$effect(() => {
  const recovered = liveRecovered;
  untrack(() => {
    if (!recoveryRetry.trigger(recovered, Date.now(), showUnreachable)) return;
    load("again");
  });
});

// When Overview exits its whole-page unreachable notice, tell the header bell
// to refresh immediately and, as a bounded safety net, refresh any live
// singletons that are still stuck unreachable. Reads only `showUnreachable`,
// never the live queries that `station.refresh()` writes.
const liveAfterRecovery = new EdgeCooldown(REFRESH_MS);
let wasUnreachable = false;
$effect(() => {
  const unreachable = showUnreachable;
  untrack(() => {
    const exited = wasUnreachable && !unreachable;
    wasUnreachable = unreachable;
    const stuckLive =
      !station.status.pending &&
      !station.sync.pending &&
      hasStuckLiveState([station.status.state, station.sync.state]);
    const refreshLive = liveAfterRecovery.trigger(!unreachable, Date.now(), exited && stuckLive);
    if (!exited) return;
    notifyOverviewRecovered();
    if (refreshLive) void station.refresh();
  });
});

// Keep storage and open alerts refreshed alongside live status so stale
// detection never leaves an old green state mark on screen when the station
// stops answering; while the whole page is unreachable, retry every overview
// query so it recovers by itself on any range.
$effect(() => {
  const timer = setInterval(() => {
    if (document.visibilityState !== "visible") return;
    if (showUnreachable) {
      load("again");
      if (hasStuckLiveState([station.status.state, station.sync.state])) {
        void station.refresh();
      }
      return;
    }
    void storage.refresh((signal) => call(api.GET("/storage", { signal })));
    if (alerts.state.kind !== "unavailable") {
      void alerts.refresh((signal) =>
        call(api.GET("/alerts", { params: { query: { state: ["active"] } }, signal })),
      );
    }
  }, REFRESH_MS);
  return () => clearInterval(timer);
});

// Leaving the page calls off what is still on its way.
$effect(() => () => {
  for (const query of QUERIES) query.abort();
});

let name = $derived(station.identity.data?.name ?? null);
// On a phone the page is the "Today" tab, and says so while the range is
// today; over any other range it is the overview of that range.
let today = $derived(range.choice.kind === "preset" && range.choice.preset === "today");
</script>

<PageHead title={viewport.wide || !today ? m.nav_overview() : m.nav_today()}>
  {#if name && viewport.wide}<p class="text-muted-foreground">{name}</p>{/if}
</PageHead>

{#if showUnreachable}
  <section
    role="alert"
    data-testid="overview-unreachable"
    class="flex items-start gap-3 rounded-xl bg-card p-5 text-card-foreground ring-1 ring-warning/60"
  >
    <CloudOff class="mt-0.5 size-5 shrink-0 text-warning-text" aria-hidden="true" />
    <div class="min-w-0 space-y-1">
      <h2 class="text-base font-semibold">{m.overview_unreachable_title()}</h2>
      <p class="text-sm text-muted-foreground">{m.state_unreachable()}</p>
    </div>
  </section>
{:else}
  <AnalyzerFilter class="mb-4" />
  <div class="space-y-4 sm:space-y-7">
    {#if alerts.state.kind === "ok" && alerts.state.data.items.length > 0}
      <AlertsStrip alerts={alerts.state.data.items} stale={alerts.state.stale ?? null} />
    {:else if alerts.state.kind === "ok" && alerts.state.stale}
      <section
        aria-labelledby="overview-alerts-stale-title"
        data-testid="overview-alerts-stale"
        class="rounded-xl bg-card px-3.5 py-2.5 text-card-foreground ring-1 ring-warning/60 sm:p-4"
      >
        <div class="mb-1.5 flex items-center justify-between gap-2">
          <h2 id="overview-alerts-stale-title" class="text-sm font-semibold sm:text-base">
            {m.alerts_title()}
          </h2>
          <a
            href={range.href("/station/diagnostics")}
            class="shrink-0 rounded-md px-1.5 py-0.5 text-xs font-medium underline-offset-4 hover:underline sm:text-sm"
          >
            {m.station_tab_diagnostics()}
          </a>
        </div>
        <StaleLine stale={alerts.state.stale} />
        <p class="text-xs text-muted-foreground sm:text-sm">{m.notifications_none()}</p>
      </section>
    {:else if alerts.state.kind === "problem" && isTransient(alerts.state.problem)}
      <section
        role="status"
        data-testid="query-busy"
        class="flex items-start justify-between gap-3 rounded-xl bg-card px-3.5 py-2.5 text-card-foreground ring-1 ring-foreground/10 sm:p-4"
      >
        <div class="flex min-w-0 items-start gap-2.5">
          <Hourglass class="mt-0.5 size-4 shrink-0 text-muted-foreground" aria-hidden="true" />
          <div class="min-w-0">
            <h2 class="text-sm font-semibold sm:text-base">{m.alerts_title()}</h2>
            <p class="text-xs text-muted-foreground sm:text-sm">{m.state_busy()}</p>
          </div>
        </div>
        <a
          href={range.href("/station/diagnostics")}
          class="shrink-0 rounded-md px-1.5 py-0.5 text-xs font-medium underline-offset-4 hover:underline sm:text-sm"
        >
          {m.station_tab_diagnostics()}
        </a>
      </section>
    {:else if alerts.state.kind === "problem" && isCalm(alerts.state.problem)}
      <section
        role="status"
        data-testid="query-calm"
        class="flex items-start justify-between gap-3 rounded-xl bg-card px-3.5 py-2.5 text-card-foreground ring-1 ring-foreground/10 sm:p-4"
      >
        <div class="flex min-w-0 items-start gap-2.5">
          <Info class="mt-0.5 size-4 shrink-0 text-muted-foreground" aria-hidden="true" />
          <div class="min-w-0">
            <h2 class="text-sm font-semibold sm:text-base">{m.alerts_title()}</h2>
            <p class="text-xs text-muted-foreground sm:text-sm">
              {problemText(alerts.state.problem)}
            </p>
          </div>
        </div>
        <a
          href={range.href("/station/diagnostics")}
          class="shrink-0 rounded-md px-1.5 py-0.5 text-xs font-medium underline-offset-4 hover:underline sm:text-sm"
        >
          {m.station_tab_diagnostics()}
        </a>
      </section>
    {:else if alerts.state.kind === "problem" || alerts.state.kind === "unreachable"}
      <section
        role="alert"
        data-testid="overview-alerts-error"
        class="flex items-start justify-between gap-3 rounded-xl bg-card px-3.5 py-2.5 text-card-foreground ring-1 sm:p-4 {alerts
          .state.kind === 'unreachable'
          ? 'ring-warning/60'
          : 'ring-destructive/50'}"
      >
        <div class="flex min-w-0 items-start gap-2.5">
          {#if alerts.state.kind === "unreachable"}
            <CloudOff class="mt-0.5 size-4 shrink-0 text-warning-text" aria-hidden="true" />
          {:else}
            <TriangleAlert class="mt-0.5 size-4 shrink-0 text-danger-text" aria-hidden="true" />
          {/if}
          <div class="min-w-0">
            <h2 class="text-sm font-semibold sm:text-base">{m.alerts_title()}</h2>
            <p class="text-xs text-muted-foreground sm:text-sm">
              {alerts.state.kind === "problem"
                ? problemText(alerts.state.problem)
                : m.state_unreachable()}
            </p>
          </div>
        </div>
        <a
          href={range.href("/station/diagnostics")}
          class="shrink-0 rounded-md px-1.5 py-0.5 text-xs font-medium underline-offset-4 hover:underline sm:text-sm"
        >
          {m.station_tab_diagnostics()}
        </a>
      </section>
    {/if}
    <Glance
      summary={summary.state}
      storage={storage.state}
      analyzer={chosenAnalyzer}
      timeline={timeline.state}
    />
    <div class="grid gap-3.5 lg:grid-cols-2">
      <LatestDetections detections={latest.state} />
      <TopSpecies species={species.state} analyzer={chosenAnalyzer} />
    </div>
    <TimelineCard timeline={timeline.state} coverage={coverage.state} {scope} />
    <HeatmapCard heatmap={heatmap.state} {scope} />
  </div>
{/if}
