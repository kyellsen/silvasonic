<script lang="ts">
// The page of a species (web_interface_shell.md §4: a species is a place):
// its portrait, what the station has heard of it since it listens, and, for
// the time range, its detections over time, by hour of day, and as a list.
// A detection opens in the inspector. The names and the description come from
// the API in the language of the interface.
import ArrowLeft from "@lucide/svelte/icons/arrow-left";
import ExternalLink from "@lucide/svelte/icons/external-link";
import { untrack } from "svelte";
import { api, call, type Schemas } from "#lib/api/client.ts";
import { Listing } from "#lib/api/listing.svelte.ts";
import { Query } from "#lib/api/query.svelte.ts";
import DetectionRow from "#lib/components/DetectionRow.svelte";
import Facts from "#lib/components/Facts.svelte";
import ListFooter from "#lib/components/ListFooter.svelte";
import PageHead from "#lib/components/PageHead.svelte";
import Panel from "#lib/components/Panel.svelte";
import QueryView from "#lib/components/QueryView.svelte";
import { Button } from "#lib/components/ui/button/index.ts";
import AnalyzerFilter from "#lib/discover/AnalyzerFilter.svelte";
import { discoverCategories } from "#lib/discover/categories.svelte.ts";
import ExportMenu from "#lib/discover/ExportMenu.svelte";
import { speciesListFilter } from "#lib/discover/export.ts";
import {
  analyzerOf,
  analyzerParam,
  categoryValidation,
  isSoundClassCategory,
  isUnvalidated,
  NO_FILTERS,
  withFilters,
} from "#lib/discover/filters.ts";
import GroupsFallbackNotice from "#lib/discover/GroupsFallbackNotice.svelte";
import StatsFilterBar from "#lib/discover/StatsFilterBar.svelte";
import {
  heatmapQuery,
  narrowSpeciesListFilter,
  resolveMicrophone,
  speciesAllTimeScopeNote,
  speciesGroupOf,
  statsConfidenceOf,
  statsPeriodScopes,
  timelineQuery,
} from "#lib/discover/stats-filter.ts";
import UnvalidatedNotice from "#lib/discover/UnvalidatedNotice.svelte";
import { formatConfidence, formatNumber } from "#lib/format/number.ts";
import { formatDateTime } from "#lib/format/time.ts";
import { i18n } from "#lib/i18n/locale.svelte.ts";
import { analyzerLabel, speciesCategoryLabel } from "#lib/labels.ts";
import HeatmapCard from "#lib/overview/HeatmapCard.svelte";
import TimelineCard from "#lib/overview/TimelineCard.svelte";
import { m } from "#lib/paraglide/messages.js";
import { range } from "#lib/range/range.svelte.ts";
import { rememberSpecies, subscribeDetectionUpdates } from "#lib/review/updates.svelte.ts";
import { type PeriodScope, selection } from "#lib/shell/selection.svelte.ts";
import { station } from "#lib/shell/station.svelte.ts";
import { speciesDisplayName } from "#lib/species/name.ts";
import { page } from "$app/state";

/** Detections per request; *Show more* reads the next ones. */
const PAGE_SIZE = 50;

const species = new Query<Schemas["Species"]>();
const timeline = new Query<Schemas["DetectionTimeline"]>();
const heatmap = new Query<Schemas["DetectionHeatmap"]>();
const listing = new Listing<Schemas["Detection"]>();
/** The station's settings, for where the confidence slider starts. */
const settings = new Query<Schemas["Settings"]>();
void settings.load((signal) => call(api.GET("/settings", { signal })));

let id = $derived(page.params.id ?? "");
let chosenAnalyzer = $derived(analyzerOf(page.url.searchParams));
let chosenMicrophone = $derived(
  resolveMicrophone(page.url.searchParams, station.microphones.state),
);
let microphonePending = $derived(chosenMicrophone.kind === "pending");
let activeMicId = $derived(chosenMicrophone.kind === "known" ? chosenMicrophone.id : null);
let chosenConfidence = $derived(statsConfidenceOf(page.url.searchParams));
let allTimeNote = $derived(
  speciesAllTimeScopeNote({ microphone: chosenMicrophone, confidence: chosenConfidence }),
);
let listFilter = $derived(
  narrowSpeciesListFilter(speciesListFilter(id, range.window, chosenAnalyzer), {
    microphone: chosenMicrophone,
    confidence: chosenConfidence,
  }),
);

$effect(() => {
  const species_id = id;
  const locale = i18n.locale;
  untrack(() => {
    void species
      .load((signal) =>
        call(api.GET("/species/{species_id}", { params: { path: { species_id } }, signal })),
      )
      .then(() => {
        if (species.state.kind === "ok") rememberSpecies([species.state.data], locale);
      });
  });
});

function loadRange(): void {
  const filter = narrowSpeciesListFilter(speciesListFilter(id, range.window, chosenAnalyzer), {
    microphone: chosenMicrophone,
    confidence: chosenConfidence,
  });
  const from = range.window.from.toISOString();
  const to = range.window.to.toISOString();
  const timezone = range.zone;
  const species_id = [id];
  const analyzer = analyzerParam(chosenAnalyzer);
  const microphone = chosenMicrophone;
  const minConfidence = chosenConfidence;
  void timeline.load((signal) =>
    call(
      api.GET("/stats/detections/timeline", {
        params: {
          query: timelineQuery({
            bucket: range.bucket,
            from,
            to,
            timezone,
            species_id,
            analyzer,
            microphone,
            confidence: minConfidence,
          }),
        },
        signal,
      }),
    ),
  );
  void heatmap.load((signal) =>
    call(
      api.GET("/stats/detections/heatmap", {
        params: {
          query: heatmapQuery({
            from,
            to,
            timezone,
            species_id,
            analyzer,
            microphone,
            confidence: minConfidence,
          }),
        },
        signal,
      }),
    ),
  );
  void listing.load((cursor, signal) =>
    call(
      api.GET("/detections", {
        params: { query: { ...filter, sort: "-started_at", limit: PAGE_SIZE, cursor } },
        signal,
      }),
    ),
  );
}

// Reads again when the species, range or filter changes; the clock alone does
// not, so that the list does not move under the reader. Waits while a UUID
// microphone filter checks against `GET /microphones` so no removed microphone
// id is ever sent.
$effect(() => {
  void id;
  void range.key;
  void chosenAnalyzer;
  void activeMicId;
  void chosenConfidence;
  if (microphonePending) return;
  untrack(loadRange);
});

let scope = $derived.by<PeriodScope[] | undefined>(() => {
  const scopes = statsPeriodScopes({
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
  });
  return scopes.length > 0 ? scopes : undefined;
});
let scopeKey = $derived(`${chosenAnalyzer ?? ""}|${activeMicId ?? ""}|${chosenConfidence ?? ""}`);
let shownScope = untrack(() => scopeKey);
$effect(() => {
  const now = scopeKey;
  untrack(() => {
    if (now === shownScope) return;
    shownScope = now;
    if (selection.current?.kind === "period") selection.clear();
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
  species.abort();
  timeline.abort();
  heatmap.abort();
  listing.abort();
  settings.abort();
});

/** Discover with this species and active filters, in the same range. Sound classes open under their own group. */
let inDiscover = $derived.by(() => {
  const category = species.data?.category ?? null;
  const group =
    category && isSoundClassCategory(category, discoverCategories.items)
      ? category
      : NO_FILTERS.group;
  const search = withFilters(page.url.searchParams, {
    ...NO_FILTERS,
    group,
    analyzer: chosenAnalyzer,
    species: id,
    microphone: activeMicId,
    confidence: chosenConfidence,
  }).toString();
  return `/discover?${search}`;
});

function when(time: string | null | undefined): string | null {
  return time ? formatDateTime(new Date(time), i18n.locale, range.zone) : null;
}
</script>

<a
  href={range.href("/discover")}
  class="mb-2 inline-flex min-h-9 items-center gap-1.5 rounded-md text-sm text-muted-foreground hover:text-foreground"
>
  <ArrowLeft class="size-4" aria-hidden="true" />{m.species_back()}
</a>

<QueryView
  state={species.state}
  lines={6}
  unavailable={{ title: m.species_unknown_title(), text: m.species_unknown_text() }}
>
  {#snippet children(data)}
    {@const isSoundClass = isSoundClassCategory(data.category, discoverCategories.items)}
    {@const name = speciesDisplayName({ ...data, soundClass: isSoundClass })}
    {@const unvalidated = isUnvalidated(categoryValidation(discoverCategories.items, data.category))}
    <PageHead title={name.primary} italic={name.scientificOnly}>
      {#if name.secondary}
        <p class="text-lg text-muted-foreground italic" data-testid="species-scientific">
          {name.secondary}
        </p>
      {/if}
    </PageHead>

    <GroupsFallbackNotice />
    <AnalyzerFilter class="mb-4" />
    <StatsFilterBar
      group={speciesGroupOf(data.category)}
      analyzer={chosenAnalyzer}
      settings={settings.data}
    />
    <UnvalidatedNotice show={unvalidated} />

    <div class="grid gap-3.5 lg:grid-cols-2">
      <Panel title={m.species_portrait()}>
        <div class="space-y-3" data-testid="species-portrait">
          {#if data.image_url}
            <figure>
              <img
                src={data.image_url}
                alt={name.primary}
                class="max-h-72 w-full rounded-lg object-cover"
                loading="lazy"
              />
              {#if data.image_attribution}
                <figcaption class="mt-1 text-xs text-muted-foreground">
                  {m.species_image_by({ attribution: data.image_attribution })}
                </figcaption>
              {/if}
            </figure>
          {/if}
          {#if data.description}
            <p class="text-base">{data.description}</p>
            {#if data.description_attribution}
              <p class="text-xs text-muted-foreground">
                {m.species_source({ source: data.description_attribution })}
              </p>
            {/if}
          {:else}
            <p class="text-sm text-muted-foreground">{m.species_no_description()}</p>
          {/if}
          {#if data.reference_url}
            <a
              href={data.reference_url}
              target="_blank"
              rel="noopener noreferrer"
              class="inline-flex min-h-9 items-center gap-1.5 text-sm font-medium text-primary hover:underline"
            >
              {m.species_read_more()}<ExternalLink class="size-4" aria-hidden="true" />
            </a>
          {/if}
        </div>
      </Panel>

      <Panel title={m.species_all_time()}>
        <div data-testid="species-stats">
          {#if !data.stats || data.stats.detection_count === 0}
            <p class="mb-2 text-sm text-muted-foreground">{m.species_never()}</p>
          {:else}
            <p class="num text-[1.75rem] leading-none font-semibold">
              {formatNumber(data.stats.detection_count, i18n.locale)}
            </p>
            <p class="mt-1 mb-2 text-sm text-muted-foreground">{m.overview_detections()}</p>
          {/if}
          {#if allTimeNote !== "none"}
            <p class="mb-2 text-xs text-muted-foreground" data-testid="species-stats-scope">
              {allTimeNote === "both"
                ? m.sf_all_microphones_and_confidence()
                : allTimeNote === "microphones"
                  ? m.sf_all_microphones()
                  : m.sf_all_confidence()}
            </p>
          {/if}
          <Facts
            rows={[
              {
                term: m.species_first_ever(),
                value: when(data.stats?.first_ever_detected_at ?? data.stats?.first_detected_at),
              },
              { term: m.species_last(), value: when(data.stats?.last_detected_at) },
              {
                term: m.species_max_confidence(),
                value:
                  data.stats?.max_confidence === null || data.stats?.max_confidence === undefined
                    ? null
                    : formatConfidence(data.stats.max_confidence, i18n.locale),
              },
              { term: m.species_category(), value: speciesCategoryLabel(data.category) },
              {
                term: m.species_analyzers(),
                value: (data.analyzers ?? []).map(analyzerLabel).join(", "),
              },
              { term: m.species_conservation(), value: data.conservation_status },
            ]}
          />
        </div>
      </Panel>

      <TimelineCard timeline={timeline.state} {scope} />
      <HeatmapCard heatmap={heatmap.state} {scope} />

      <Panel title={m.discover_detections()} follows="range" class="lg:col-span-2">
        {#snippet action()}
          <Button variant="outline" size="sm" href={inDiscover}>{m.species_in_discover()}</Button>
          <ExportMenu
            query={listFilter}
            note={m.species_export_note()}
            testid="species-export"
          />
        {/snippet}
        <QueryView state={listing.state} lines={6}>
          {#snippet children(shown)}
            {#if shown.items.length === 0}
              <p class="text-sm text-muted-foreground" data-testid="species-detections-none">
                {m.species_detections_none()}
              </p>
            {:else}
              <ul
                class="-mx-2 divide-y transition-opacity aria-busy:opacity-60"
                aria-busy={listing.busy}
                data-testid="species-detections"
              >
                {#each shown.items as detection (detection.id)}
                  <li><DetectionRow {detection} picture={false} soundClass={isSoundClass} /></li>
                {/each}
              </ul>
              <ListFooter {listing} {shown} failed={m.discover_more_failed()} />
            {/if}
          {/snippet}
        </QueryView>
      </Panel>
    </div>
  {/snippet}
</QueryView>
