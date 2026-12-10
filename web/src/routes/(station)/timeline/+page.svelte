<script lang="ts">
// Timeline (web_interface_shell.md §8): what the station recorded in the time
// range. On top how much of every hour or day each microphone covered, with
// its gaps; under it the recordings, narrowed by a microphone and by whether
// an analyzer found something. A recording opens in the inspector, where it
// is heard and its spectrogram shows. The filters are in the address
// (lib/timeline/filters.ts).
import { untrack } from "svelte";
import { api, call, type Schemas } from "#lib/api/client.ts";
import { Listing } from "#lib/api/listing.svelte.ts";
import { Query } from "#lib/api/query.svelte.ts";
import ListFooter from "#lib/components/ListFooter.svelte";
import PageHead from "#lib/components/PageHead.svelte";
import Panel from "#lib/components/Panel.svelte";
import QueryView from "#lib/components/QueryView.svelte";
import SelectField from "#lib/components/SelectField.svelte";
import { Button } from "#lib/components/ui/button/index.ts";
import { m } from "#lib/paraglide/messages.js";
import { range } from "#lib/range/range.svelte.ts";
import { station } from "#lib/shell/station.svelte.ts";
import CoverageCard, { type CoverageAsk } from "#lib/timeline/CoverageCard.svelte";
import {
  DURATIONS,
  type DurationFilter,
  type Filters,
  matchesDuration,
  NO_FILTERS,
  narrows,
  parseFilters,
  requestFiltersKey,
  SORT_PARAM,
  SORTS,
  type Sort,
  STATES,
  type StateFilter,
  stateQueryParams,
  withFilters,
} from "#lib/timeline/filters.ts";
import RecordingRow from "#lib/timeline/RecordingRow.svelte";
import { goto } from "$app/navigation";
import { page } from "$app/state";

/** Recordings per request; *Show more* reads the next ones. */
const PAGE_SIZE = 50;

const SORT_LABELS: Record<Sort, () => string> = {
  newest: () => m.list_sort_newest(),
  oldest: () => m.list_sort_oldest(),
};

const DURATION_LABELS: Record<DurationFilter, () => string> = {
  short: () => m.timeline_duration_short(),
  standard: () => m.timeline_duration_standard(),
  long: () => m.timeline_duration_long(),
};

const STATE_LABELS: Record<StateFilter, () => string> = {
  all: () => m.timeline_state_all(),
  uploaded: () => m.timeline_state_uploaded(),
  not_uploaded: () => m.timeline_state_not_uploaded(),
  deleted: () => m.timeline_state_deleted(),
  with_deleted: () => m.timeline_state_with_deleted(),
  unsynced: () => m.timeline_state_unsynced(),
};

const coverage = new Query<Schemas["RecordingCoverage"]>();
const listing = new Listing<Schemas["Recording"]>();
/** The question the coverage answer on screen belongs to. */
let asked = $state.raw<CoverageAsk | null>(null);
let coverageRuns = 0;

let filters = $derived(parseFilters(page.url.searchParams));
let requestKey = $derived(requestFiltersKey(filters));

async function loadCoverage(): Promise<void> {
  const run = ++coverageRuns;
  const ask: CoverageAsk = {
    window: range.window,
    bucket: range.bucket === "hour" ? "hour" : "day",
    zone: range.zone,
  };
  await coverage.load(() =>
    call(
      api.GET("/stats/recordings/coverage", {
        params: {
          query: {
            bucket: ask.bucket,
            from: ask.window.from.toISOString(),
            to: ask.window.to.toISOString(),
            timezone: ask.zone,
          },
        },
      }),
    ),
  );
  if (run === coverageRuns) asked = ask;
}

function loadRecordings(): void {
  const chosen = filters;
  const from = range.window.from.toISOString();
  const to = range.window.to.toISOString();
  void listing.load((cursor, signal) =>
    call(
      api.GET("/recordings", {
        params: {
          query: {
            from,
            to,
            microphone_id: chosen.microphone ?? undefined,
            has_detections: chosen.detections ? true : undefined,
            activity: chosen.ultrasound ? ["bats"] : undefined,
            ...stateQueryParams(chosen.state),
            sort: SORT_PARAM[chosen.sort],
            limit: PAGE_SIZE,
            cursor,
          },
        },
        signal,
      }),
    ),
  );
}

// The coverage follows the range and the station's zone; the list the range
// and the filters. The clock alone reloads neither: rows already read would
// move under the reader.
$effect(() => {
  void range.key;
  void range.zone;
  untrack(() => void loadCoverage());
});
$effect(() => {
  void range.key;
  void requestKey;
  untrack(loadRecordings);
});

// Leaving the page calls off the list's request still under way.
$effect(() => () => listing.abort());

function hrefOf(change: Partial<Filters>): string {
  const search = withFilters(page.url.searchParams, { ...filters, ...change }).toString();
  return `${page.url.pathname}${search === "" ? "" : `?${search}`}`;
}

function set(change: Partial<Filters>): void {
  // Scroll position and focus stay where they are: the page is the same.
  void goto(hrefOf(change), { reset: false });
}

let microphoneOptions = $derived.by(() => {
  const options = (station.microphones.data?.items ?? []).map((item) => ({
    value: item.id,
    label: item.name,
  }));
  const chosen = filters.microphone;
  // The chosen value stays on offer even where the station no longer lists it.
  if (chosen === null || options.some((option) => option.value === chosen)) return options;
  return [{ value: chosen, label: chosen }, ...options];
});
let sortOptions = $derived(SORTS.map((sort) => ({ value: sort, label: SORT_LABELS[sort]() })));
let durationOptions = $derived(
  DURATIONS.map((duration) => ({ value: duration, label: DURATION_LABELS[duration]() })),
);
let stateOptions = $derived(
  STATES.map((state) => ({ value: state, label: STATE_LABELS[state]() })),
);
</script>

<PageHead title={m.nav_timeline()} />

<div class="space-y-5">
  <CoverageCard coverage={coverage.state} {asked} />

  <search>
    <form
      aria-label={m.timeline_filters()}
      class="grid grid-cols-2 items-end gap-3 lg:grid-cols-4"
      onsubmit={(event) => event.preventDefault()}
      data-testid="timeline-filters"
    >
      <SelectField
        label={m.detection_microphone()}
        value={filters.microphone ?? ""}
        none={m.discover_microphone_all()}
        options={microphoneOptions}
        onchange={(value) => set({ microphone: value === "" ? null : value })}
        testid="filter-microphone"
      />
      <SelectField
        label={m.timeline_duration()}
        value={filters.duration ?? ""}
        none={m.timeline_duration_all()}
        options={durationOptions}
        onchange={(value) => set({ duration: value === "" ? null : (value as DurationFilter) })}
        testid="filter-duration"
      />
      <SelectField
        label={m.timeline_state()}
        value={filters.state}
        options={stateOptions}
        onchange={(value) => set({ state: value as StateFilter })}
        testid="filter-state"
      />
      <SelectField
        label={m.list_sort()}
        value={filters.sort}
        options={sortOptions}
        onchange={(value) => set({ sort: value as Sort })}
        testid="filter-sort"
      />
      <label class="col-span-2 flex min-h-11 items-center gap-2.5 text-base">
        <input
          type="checkbox"
          class="size-5 accent-primary"
          checked={filters.detections}
          onchange={(event) => set({ detections: event.currentTarget.checked })}
          data-testid="filter-detections"
        />
        {m.timeline_only_detections()}
      </label>
      <label class="col-span-2 flex min-h-11 items-center gap-2.5 text-base">
        <input
          type="checkbox"
          class="size-5 accent-primary"
          checked={filters.ultrasound}
          onchange={(event) => set({ ultrasound: event.currentTarget.checked })}
          data-testid="filter-ultrasound"
        />
        {m.timeline_only_activity()}
      </label>
    </form>
  </search>

  <Panel title={m.timeline_recordings()} follows="range">
    {#snippet action()}
      {#if narrows(filters)}
        <Button variant="outline" size="sm" href={hrefOf({ ...NO_FILTERS, sort: filters.sort })}>
          {m.discover_reset()}
        </Button>
      {/if}
    {/snippet}
    <QueryView state={listing.state} lines={8}>
      {#snippet children(shown)}
        {@const visibleItems = shown.items.filter((item) =>
          matchesDuration(item.duration_s, filters.duration),
        )}
        {#if visibleItems.length === 0}
          <p class="text-sm text-muted-foreground" data-testid="timeline-none">
            {#if shown.next !== null}
              {m.timeline_none_filtered_more()}
            {:else if narrows(filters)}
              {m.timeline_none_filtered()}
            {:else}
              {m.timeline_none()}
            {/if}
          </p>
        {:else}
          <ul
            class="-mx-2 divide-y transition-opacity aria-busy:opacity-60"
            aria-busy={listing.busy}
            data-testid="timeline-recordings"
          >
            {#each visibleItems as recording (recording.id)}
              <li><RecordingRow {recording} deletion={filters.state === "deleted"} /></li>
            {/each}
          </ul>
        {/if}
        {#if visibleItems.length > 0 || shown.next !== null}
          <ListFooter
            {listing}
            {shown}
            visibleCount={visibleItems.length}
            failed={m.timeline_more_failed()}
          />
        {/if}
      {/snippet}
    </QueryView>
  </Panel>
</div>
