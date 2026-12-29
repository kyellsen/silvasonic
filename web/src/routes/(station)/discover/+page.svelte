<script lang="ts">
// Discover (web_interface_shell.md §8), its first tab: the detections of the
// time range as a list, narrowed by the animal group, a species, a microphone,
// review state (hiding rejected by default) and a least confidence, in the
// chosen order. A row opens in the inspector, with its clip and review actions.
// Users who may review can also select several detections and confirm or reject
// them together. The filters are in the address (lib/discover/filters.ts).
//
// The animal group is a species category (`category` of `GET /detections`).
// The species filter offers the species of the group detected in the range.
import Eye from "@lucide/svelte/icons/eye";
import { untrack } from "svelte";
import { SvelteSet } from "svelte/reactivity";
import { api, call, type Schemas } from "#lib/api/client.ts";
import { Listing } from "#lib/api/listing.svelte.ts";
import { Query } from "#lib/api/query.svelte.ts";
import { auth } from "#lib/auth/session.svelte.ts";
import ConfirmDialog, { type Question } from "#lib/components/ConfirmDialog.svelte";
import DetectionRow from "#lib/components/DetectionRow.svelte";
import ListFooter from "#lib/components/ListFooter.svelte";
import Panel from "#lib/components/Panel.svelte";
import QueryView from "#lib/components/QueryView.svelte";
import SelectField from "#lib/components/SelectField.svelte";
import { Button } from "#lib/components/ui/button/index.ts";
import AnalyzerFilter from "#lib/discover/AnalyzerFilter.svelte";
import ConfidenceSlider from "#lib/discover/ConfidenceSlider.svelte";
import { discoverCategories } from "#lib/discover/categories.svelte.ts";
import DiscoverHead from "#lib/discover/DiscoverHead.svelte";
import ExportMenu from "#lib/discover/ExportMenu.svelte";
import { discoverListFilter } from "#lib/discover/export.ts";
import {
  analyzerParam,
  categoryValidation,
  confidenceFloor,
  type Filters,
  filtersKey,
  isSoundClassCategory,
  isUnvalidated,
  NO_FILTERS,
  narrows,
  parseFilters,
  REVIEW_FILTERS,
  type ReviewFilter,
  SORT_PARAM,
  SORTS,
  type Sort,
  soundClassRedirectGroup,
  speciesCategories,
  withFilters,
} from "#lib/discover/filters.ts";
import UnvalidatedNotice from "#lib/discover/UnvalidatedNotice.svelte";
import { i18n } from "#lib/i18n/locale.svelte.ts";
import { m } from "#lib/paraglide/messages.js";
import { range } from "#lib/range/range.svelte.ts";
import BulkReviewBar, { type BulkNotice } from "#lib/review/BulkReviewBar.svelte";
import {
  type BulkAction,
  type BulkProgress,
  bulkNeedsConfirmation,
  runBulkReview,
} from "#lib/review/bulk.ts";
import {
  buildReviewPatch,
  bulkFailureText,
  reviewProblemText,
  submitDetectionReview,
} from "#lib/review/review.ts";
import {
  publishDetectionUpdate,
  rememberSpecies,
  resolveSpeciesName,
  subscribeDetectionUpdates,
} from "#lib/review/updates.svelte.ts";
import { station } from "#lib/shell/station.svelte.ts";
import { goto } from "$app/navigation";
import { page } from "$app/state";

/** Detections per request; *Show more* reads the next ones. */
const PAGE_SIZE = 50;
/** The most species one request returns; a group with more is cut there. */
const SPECIES_LIMIT = 500;

interface Option {
  value: string;
  label: string;
}

const SORT_LABELS: Record<Sort, () => string> = {
  newest: () => m.list_sort_newest(),
  oldest: () => m.list_sort_oldest(),
  confidence: () => m.discover_sort_confidence(),
};

const REVIEW_LABELS: Record<ReviewFilter, () => string> = {
  active: () => m.discover_review_hide_rejected(),
  all: () => m.discover_review_all(),
  unreviewed: () => m.review_unreviewed(),
  confirmed: () => m.review_confirmed(),
  rejected: () => m.review_rejected(),
};

const species = new Query<Schemas["SpeciesPage"]>();
/** The station's settings, for where the confidence slider starts. */
const settings = new Query<Schemas["Settings"]>();
void settings.load((signal) => call(api.GET("/settings", { signal })));
const listing = new Listing<Schemas["Detection"]>();
/** The range and group the species were read for. */
let speciesFor = "";

let canReview = $derived(auth.can("operator") && (!auth.active || auth.session !== null));
let filters = $derived(parseFilters(page.url.searchParams));
/** Where the confidence slider starts: the analyzers' least confidence today. */
let floor = $derived(confidenceFloor(settings.data ?? null, filters.group, filters.analyzer));
/** The least confidence asked for, also one below the floor (an older link). */
let least = $derived(filters.confidence);
let categories = $derived(speciesCategories(filters.group, discoverCategories.items));
let categoriesKey = $derived(categories.join(","));
let soundClassGroup = $derived(
  filters.group !== "all" && isSoundClassCategory(filters.group, discoverCategories.items),
);
let unvalidated = $derived(
  isUnvalidated(
    categoryValidation(discoverCategories.items, filters.group === "all" ? null : filters.group),
  ),
);
let key = $derived(filtersKey(filters));

// Bulk selection and sequential runner state.
const selectedIds = new SvelteSet<string>();
let bulkRunning = $state(false);
let bulkProgress = $state<BulkProgress | null>(null);
let bulkNotice = $state<BulkNotice | null>(null);
let bulkController: AbortController | null = null;
let question = $state<Question | null>(null);

let loadedItems = $derived(listing.state.kind === "ok" ? listing.state.data.items : []);
let loadedSelectedIds = $derived(
  loadedItems.filter((item) => selectedIds.has(item.id)).map((item) => item.id),
);
let selectedCount = $derived(loadedSelectedIds.length);
let allSelected = $derived(loadedItems.length > 0 && selectedCount === loadedItems.length);
let someSelected = $derived(selectedCount > 0);

/** The species of the group detected in the range, for the species filter; read once per range, group and analyzer. */
function loadSpecies(
  from: string,
  to: string,
  chosen: Filters,
  category: Schemas["SpeciesCategory"][],
): void {
  const analyzer = analyzerParam(chosen.analyzer);
  const wanted = `${from}/${to}/${chosen.group}/${chosen.analyzer ?? ""}/${category.join(",")}`;
  if (wanted === speciesFor) return;
  speciesFor = wanted;
  const locale = i18n.locale;
  void species
    .load(() =>
      call(
        api.GET("/species", {
          params: {
            query: {
              from,
              to,
              category,
              analyzer,
              sort: "name",
              limit: SPECIES_LIMIT,
            },
          },
        }),
      ),
    )
    .then(() => {
      if (species.state.kind === "ok") {
        rememberSpecies(species.state.data.items, locale);
      } else if (speciesFor === wanted) {
        // A failed read is asked for again with the next change.
        speciesFor = "";
      }
    });
}

function load(): void {
  const chosen = filters;
  const from = range.window.from.toISOString();
  const to = range.window.to.toISOString();
  const category = categories;
  const filter = discoverListFilter(chosen, range.window, discoverCategories.items);
  bulkController?.abort();
  selectedIds.clear();
  bulkNotice = null;
  bulkProgress = null;
  loadSpecies(from, to, chosen, category);
  void listing.load((cursor, signal) =>
    call(
      api.GET("/detections", {
        params: {
          query: {
            ...filter,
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

// Reads again when the range or a filter changes. The clock alone does not
// reload the list: rows already read would move under the reader.
$effect(() => {
  void range.key;
  void key;
  void categoriesKey;
  untrack(load);
});

// Older links (`/discover?species=engine`) arrive at `group=all`, where animal
// categories exclude sound classes. When the animal species list lacks the
// requested id, resolve its category and open it under its own group.
$effect(() => {
  if (filters.group !== "all" || !filters.species) return;
  if (species.state.kind !== "ok") return;
  const targetId = filters.species;
  if (species.state.data.items.some((item) => item.id === targetId)) return;
  const locale = i18n.locale;
  const knownCategories = discoverCategories.items;
  const controller = new AbortController();
  void resolveSpeciesName(targetId, locale, controller.signal).then((resolved) => {
    if (controller.signal.aborted) return;
    const targetGroup = soundClassRedirectGroup(filters.group, resolved?.category, knownCategories);
    if (targetGroup && filters.species === targetId) {
      void goto(hrefOf({ group: targetGroup }), { replaceState: true, reset: false });
    }
  });
  return () => controller.abort();
});

// Keep loaded rows synchronized with single or bulk review answers from the server.
$effect(() =>
  subscribeDetectionUpdates((updated) => {
    listing.replace((item) => item.id === updated.id, updated);
  }),
);

// Leaving the page calls off the requests still under way.
$effect(() => () => {
  bulkController?.abort();
  listing.abort();
  settings.abort();
});

function hrefOf(change: Partial<Filters>): string {
  const search = withFilters(page.url.searchParams, { ...filters, ...change }).toString();
  return `${page.url.pathname}${search === "" ? "" : `?${search}`}`;
}

function set(change: Partial<Filters>): void {
  // Scroll position and focus stay where they are: the page is the same.
  void goto(hrefOf(change), { reset: false });
}

function toggleSelect(id: string): void {
  if (selectedIds.has(id)) selectedIds.delete(id);
  else selectedIds.add(id);
}

function toggleSelectAll(): void {
  if (allSelected) {
    selectedIds.clear();
    return;
  }
  for (const item of loadedItems) selectedIds.add(item.id);
}

function clearSelection(): void {
  selectedIds.clear();
}

function requestBulk(action: BulkAction): void {
  if (bulkRunning) return;
  const ids = [...loadedSelectedIds];
  if (ids.length === 0) return;
  if (bulkNeedsConfirmation(action, ids.length)) {
    question = {
      title: m.review_bulk_reject_confirm_title({ count: String(ids.length) }),
      text: [m.review_bulk_reject_confirm_text({ count: String(ids.length) })],
      action: m.review_bulk_reject_confirm_action({ count: String(ids.length) }),
      destructive: true,
      run: () => executeBulk(action, ids),
    };
    return;
  }
  void executeBulk(action, ids);
}

async function executeBulk(action: BulkAction, ids: string[]): Promise<void> {
  if (bulkRunning || ids.length === 0) return;
  bulkController?.abort();
  const controller = new AbortController();
  bulkController = controller;
  bulkRunning = true;
  bulkNotice = null;
  bulkProgress = { done: 0, total: ids.length };

  const patch =
    action === "confirm"
      ? buildReviewPatch({ kind: "confirm" })
      : buildReviewPatch({ kind: "reject" });

  const outcome = await runBulkReview(
    ids,
    (id, signal) => submitDetectionReview(id, patch, signal),
    {
      onProgress: (progress) => {
        bulkProgress = progress;
      },
      onUpdated: (updated) => {
        selectedIds.delete(updated.id);
        publishDetectionUpdate(updated);
      },
    },
    controller.signal,
  );

  if (bulkController === controller) bulkController = null;
  bulkRunning = false;
  bulkProgress = null;

  if (outcome.kind === "completed") {
    bulkNotice = {
      tone: "done",
      text:
        action === "confirm"
          ? m.review_bulk_done_confirmed({
              done: String(outcome.done),
              total: String(outcome.total),
            })
          : m.review_bulk_done_rejected({
              done: String(outcome.done),
              total: String(outcome.total),
            }),
    };
    return;
  }
  if (outcome.kind === "failed") {
    const reason =
      outcome.reason.kind === "unreachable"
        ? m.state_unreachable()
        : reviewProblemText(outcome.reason.problem);
    if (outcome.reason.kind === "problem" && outcome.reason.problem.code === "writes_disabled") {
      void station.info.load(() => call(api.GET("/info")));
    }
    bulkNotice = {
      tone: "error",
      text: bulkFailureText({
        done: outcome.done,
        total: outcome.total,
        remaining: outcome.remaining,
        reason,
      }),
    };
  }
}

/** The options of a filter, with the chosen value even where the list lacks it. */
function withChosen(options: Option[], chosen: string | null): Option[] {
  if (chosen === null || options.some((option) => option.value === chosen)) return options;
  return [{ value: chosen, label: chosen }, ...options];
}

let speciesOptions = $derived(
  withChosen(
    (species.data?.items ?? []).map((item) => ({ value: item.id, label: item.common_name })),
    filters.species,
  ),
);
let microphoneOptions = $derived(
  withChosen(
    (station.microphones.data?.items ?? []).map((item) => ({ value: item.id, label: item.name })),
    filters.microphone,
  ),
);
let reviewOptions = $derived(
  REVIEW_FILTERS.map((value) => ({ value, label: REVIEW_LABELS[value]() })),
);
let sortOptions = $derived(SORTS.map((sort) => ({ value: sort, label: SORT_LABELS[sort]() })));
</script>

<!-- A species belongs to one group, so another group starts without one. -->
<DiscoverHead hrefOf={(group) => hrefOf({ group, species: null })} />

<AnalyzerFilter class="mb-4" />

<form
  aria-label={m.discover_filters()}
  class="mb-5 grid grid-cols-2 items-end gap-3 lg:grid-cols-3"
  onsubmit={(event) => event.preventDefault()}
  data-testid="discover-filters"
>
  <SelectField
    label={m.discover_species()}
    value={filters.species ?? ""}
    none={m.discover_species_all()}
    options={speciesOptions}
    onchange={(value) => set({ species: value === "" ? null : value })}
    testid="filter-species"
  />
  <SelectField
    label={m.detection_microphone()}
    value={filters.microphone ?? ""}
    none={m.discover_microphone_all()}
    options={microphoneOptions}
    onchange={(value) => set({ microphone: value === "" ? null : value })}
    testid="filter-microphone"
  />
  <SelectField
    label={m.detection_review()}
    value={filters.review}
    options={reviewOptions}
    onchange={(value) => set({ review: value as ReviewFilter })}
    testid="filter-review"
  />
  <SelectField
    label={m.list_sort()}
    value={filters.sort}
    options={sortOptions}
    onchange={(value) => set({ sort: value as Sort })}
    testid="filter-sort"
  />
  <div class="col-span-2">
    <ConfidenceSlider
      value={least}
      {floor}
      onchange={(value) => set({ confidence: value })}
      testid="filter-confidence"
    />
  </div>
</form>

<UnvalidatedNotice show={unvalidated} />

<Panel title={m.discover_detections()} follows="range">
  {#snippet action()}
    {#if narrows(filters)}
      <Button variant="outline" size="sm" href={hrefOf({ ...NO_FILTERS, sort: filters.sort })}>
        {m.discover_reset()}
      </Button>
    {/if}
    <!-- The export asks for what the list shows. -->
    <ExportMenu {filters} />
  {/snippet}

  {#if filters.review === "active"}
    <div
      class="mb-3 flex flex-wrap items-center justify-between gap-2 rounded-lg bg-muted/40 px-3 py-2 text-sm text-muted-foreground"
      data-testid="rejected-hidden-chip"
    >
      <span>{m.discover_review_rejected_hidden()}</span>
      <Button
        variant="outline"
        size="sm"
        class="min-h-8"
        onclick={() => set({ review: "all" })}
        data-testid="show-rejected-button"
      >
        <Eye class="size-3.5" aria-hidden="true" />{m.discover_review_show_rejected()}
      </Button>
    </div>
  {/if}

  <QueryView state={listing.state} lines={8}>
    {#snippet children(shown)}
      {#if shown.items.length === 0}
        <p class="text-sm text-muted-foreground" data-testid="discover-none">
          {narrows(filters) ? m.discover_none_filtered() : m.overview_latest_none()}
        </p>
      {:else}
        {#if canReview}
          <BulkReviewBar
            loadedCount={shown.items.length}
            {selectedCount}
            {allSelected}
            {someSelected}
            running={bulkRunning}
            progress={bulkProgress}
            ontoggleall={toggleSelectAll}
            onconfirm={() => requestBulk("confirm")}
            onreject={() => requestBulk("reject")}
            onclear={clearSelection}
          />
        {/if}
        {#if bulkNotice}
          <p
            class="mb-3 text-sm {bulkNotice.tone === 'error'
              ? 'text-danger-text'
              : 'text-muted-foreground'}"
            role={bulkNotice.tone === "error" ? "alert" : "status"}
            data-testid="bulk-review-status"
          >
            {bulkNotice.text}
          </p>
        {/if}
        <ul
          class="-mx-2 divide-y transition-opacity aria-busy:opacity-60"
          aria-busy={listing.busy}
          data-testid="discover-detections"
        >
          {#each shown.items as detection (detection.id)}
            <li class="flex items-center gap-1">
              {#if canReview}
                <label
                  class="flex size-11 shrink-0 cursor-pointer items-center justify-center rounded-md hover:bg-muted"
                >
                  <input
                    type="checkbox"
                    class="size-4 accent-primary"
                    checked={selectedIds.has(detection.id)}
                    disabled={bulkRunning}
                    aria-label={m.review_select_row({ species: detection.common_name })}
                    onchange={() => toggleSelect(detection.id)}
                    data-testid="select-detection"
                    data-detection-id={detection.id}
                  />
                </label>
              {/if}
              <div class="min-w-0 flex-1">
                <DetectionRow {detection} scientific soundClass={soundClassGroup} />
              </div>
            </li>
          {/each}
        </ul>
        <ListFooter {listing} {shown} failed={m.discover_more_failed()} />
      {/if}
    {/snippet}
  </QueryView>
</Panel>

<ConfirmDialog bind:question />
