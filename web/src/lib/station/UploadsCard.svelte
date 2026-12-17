<script lang="ts">
// Station › Storage and Sync: every attempt to upload a recording
// (`GET /sync/uploads`), newest first, 50 at a time, narrowed by outcome
// (`success`) and period (`from`, `to` — presets for the last hour and the
// last day, or free times). Both choices live in the address. The list is
// read when the page opens and when a filter changes, not on a timer: rows
// already read would move under the reader.
import { untrack } from "svelte";
import { api, call, type Schemas } from "#lib/api/client.ts";
import { Listing } from "#lib/api/listing.svelte.ts";
import ListFooter from "#lib/components/ListFooter.svelte";
import Panel from "#lib/components/Panel.svelte";
import QueryView from "#lib/components/QueryView.svelte";
import SelectField from "#lib/components/SelectField.svelte";
import { Button } from "#lib/components/ui/button/index.ts";
import { i18n } from "#lib/i18n/locale.svelte.ts";
import {
  type CustomDraft,
  type CustomPeriodError,
  customPeriodError,
  defaultCustomBounds,
  describePeriod,
  type PeriodChoice,
  parseCustomInputs,
  periodErrorText,
  periodKey,
  type ResolvedPeriod,
  resolvePeriod,
  syncCustomDraft,
} from "#lib/logs/window.ts";
import { m } from "#lib/paraglide/messages.js";
import { range } from "#lib/range/range.svelte.ts";
import ZoneNote from "#lib/range/ZoneNote.svelte";
import { station } from "#lib/shell/station.svelte.ts";
import { goto } from "$app/navigation";
import { page } from "$app/state";
import UploadRow from "./UploadRow.svelte";
import {
  buildUploadQuery,
  hasActiveUploadFilters,
  parseUploadFilters,
  UPLOAD_SHOWN,
  type UploadFilters,
  type UploadShown,
  uploadFiltersKey,
  withUploadFilters,
} from "./uploads-filter.ts";

const PAGE_SIZE = 50;

const INPUT =
  "mt-1 block h-11 w-full min-w-0 rounded-md border border-input bg-background px-3 text-base";
const MODE_BUTTON =
  "inline-flex min-h-9 items-center rounded-md border border-input px-3 text-sm hover:bg-muted aria-checked:border-primary aria-checked:bg-primary-soft aria-checked:font-medium aria-checked:text-primary-text";

const SHOWN_LABELS: Record<UploadShown, () => string> = {
  all: () => m.uploads_filter_all(),
  failed: () => m.uploads_filter_failed(),
  succeeded: () => m.uploads_filter_succeeded(),
};

const listing = new Listing<Schemas["Upload"]>();

let customOpen = $state(false);
let customDraft = $state<CustomDraft>({ from: "", to: "", invalid: false, syncedKey: "" });
let customError = $state<CustomPeriodError | null>(null);
let lastResolved = $state<ResolvedPeriod>({});

let filters = $derived(parseUploadFilters(page.url.searchParams));
let appliedPeriodKey = $derived(periodKey(filters.period));
let effectiveZone = $derived(filters.period.kind === "custom" ? range.zone : "UTC");
let zonePending = $derived(
  filters.period.kind === "custom" && station.identity.state.kind === "loading",
);
let periodError = $derived(zonePending ? null : customPeriodError(filters.period, effectiveZone));
let shownPeriodError = $derived<CustomPeriodError | null>(
  customDraft.invalid ? (customError ?? "invalid") : periodError,
);
let filterKey = $derived(
  `${uploadFiltersKey(filters)}|${effectiveZone}|${zonePending ? "pending" : "ready"}`,
);
let isFiltered = $derived(hasActiveUploadFilters(filters));
let periodLabel = $derived(describePeriod(filters.period, lastResolved, i18n.locale, range.zone));

// Keep custom time inputs synced only when the URL's own period changes,
// so edits in progress survive changing the outcome filter until Apply.
$effect(() => {
  void appliedPeriodKey;
  untrack(() => {
    const next = syncCustomDraft(customDraft, filters.period);
    if (next !== customDraft) {
      customDraft = next;
      customError = null;
    }
  });
});

function load(): void {
  if (zonePending) return;
  if (periodError !== null) {
    lastResolved = { invalid: periodError };
    listing.abort();
    return;
  }
  const now = new Date();
  lastResolved = resolvePeriod(filters.period, now, effectiveZone);
  const query = buildUploadQuery(filters, now, effectiveZone);
  void listing.load((cursor, signal) =>
    call(
      api.GET("/sync/uploads", {
        params: { query: { ...query, limit: PAGE_SIZE, cursor } },
        signal,
      }),
    ),
  );
}

$effect(() => {
  void filterKey;
  untrack(load);
});

// Leaving the page calls off the list's request still under way.
$effect(() => () => listing.abort());

function updateFilters(change: Partial<UploadFilters>): void {
  const params = withUploadFilters(page.url.searchParams, { ...filters, ...change });
  const search = params.toString();
  void goto(`${page.url.pathname}${search === "" ? "" : `?${search}`}`, { reset: false });
}

function show(value: string): void {
  updateFilters({ shown: value as UploadShown });
}

function choosePeriod(period: PeriodChoice): void {
  const samePreset =
    period.kind === "preset" &&
    filters.period.kind === "preset" &&
    filters.period.preset === period.preset;
  customOpen = false;
  customDraft.invalid = false;
  customError = null;
  if (samePreset) {
    load();
    return;
  }
  updateFilters({ period });
}

function openCustom(): void {
  if (customOpen || filters.period.kind === "custom") return;
  customOpen = true;
  customDraft.invalid = false;
  customError = null;
  if (customDraft.from === "" && customDraft.to === "") {
    const defaults = defaultCustomBounds(new Date(), range.zone);
    customDraft.from = defaults.from;
    customDraft.to = defaults.to;
  }
}

function applyCustom(event: SubmitEvent): void {
  event.preventDefault();
  const parsed = parseCustomInputs(customDraft.from, customDraft.to, range.zone);
  if (!parsed.ok) {
    customDraft.invalid = true;
    customError = parsed.reason;
    return;
  }
  customDraft.invalid = false;
  customError = null;
  customOpen = false;
  updateFilters({ period: parsed.choice });
}
</script>

<Panel title={m.uploads_title()} class="lg:col-span-2">
  <div class="mb-3 space-y-3">
    <div class="flex flex-wrap items-end gap-3">
      <div class="w-full max-w-xs">
        <SelectField
          label={m.uploads_filter()}
          value={filters.shown}
          options={UPLOAD_SHOWN.map((value) => ({ value, label: SHOWN_LABELS[value]() }))}
          onchange={show}
          testid="filter-uploads"
        />
      </div>
      <div>
        <span id="uploads-period-label" class="block text-sm text-muted-foreground">
          {m.sd_uploads_period()}
        </span>
        <div
          role="radiogroup"
          aria-labelledby="uploads-period-label"
          class="mt-1 flex flex-wrap gap-1.5"
          data-testid="uploads-period-modes"
        >
          <button
            type="button"
            role="radio"
            aria-checked={filters.period.kind === "none" && !customOpen}
            class={MODE_BUTTON}
            onclick={() => choosePeriod({ kind: "none" })}
            data-testid="uploads-period-all"
          >
            {m.sd_period_all()}
          </button>
          <button
            type="button"
            role="radio"
            aria-checked={filters.period.kind === "preset" && filters.period.preset === "1h" && !customOpen}
            class={MODE_BUTTON}
            onclick={() => choosePeriod({ kind: "preset", preset: "1h" })}
            data-testid="uploads-period-1h"
          >
            {m.sd_period_1h()}
          </button>
          <button
            type="button"
            role="radio"
            aria-checked={filters.period.kind === "preset" && filters.period.preset === "24h" && !customOpen}
            class={MODE_BUTTON}
            onclick={() => choosePeriod({ kind: "preset", preset: "24h" })}
            data-testid="uploads-period-24h"
          >
            {m.sd_period_24h()}
          </button>
          <button
            type="button"
            role="radio"
            aria-checked={customOpen || filters.period.kind === "custom"}
            class={MODE_BUTTON}
            onclick={openCustom}
            data-testid="uploads-period-custom"
          >
            {m.sd_period_custom()}
          </button>
        </div>
      </div>
    </div>

    {#if filters.period.kind === "preset" && !customOpen && periodLabel}
      <p class="text-sm text-muted-foreground" data-testid="uploads-period-window">
        {periodLabel}
      </p>
    {/if}

    {#if customOpen || filters.period.kind === "custom"}
      <form
        class="space-y-2 rounded-md border border-border bg-muted/20 p-3"
        onsubmit={applyCustom}
        novalidate
        data-testid="uploads-period-form"
      >
        <div class="grid gap-3 sm:grid-cols-[1fr_1fr_auto] sm:items-end">
          <label class="block min-w-0 text-sm">
            <span class="text-muted-foreground">{m.sd_period_from()}</span>
            <input
              type="datetime-local"
              bind:value={customDraft.from}
              aria-invalid={shownPeriodError !== null ? "true" : undefined}
              aria-describedby={shownPeriodError !== null ? "uploads-period-invalid" : undefined}
              class={INPUT}
              data-testid="uploads-from"
            />
          </label>
          <label class="block min-w-0 text-sm">
            <span class="text-muted-foreground">{m.sd_period_to()}</span>
            <input
              type="datetime-local"
              bind:value={customDraft.to}
              aria-invalid={shownPeriodError !== null ? "true" : undefined}
              aria-describedby={shownPeriodError !== null ? "uploads-period-invalid" : undefined}
              class={INPUT}
              data-testid="uploads-to"
            />
          </label>
          <Button type="submit" size="sm" class="h-11" data-testid="uploads-period-apply">
            {m.sd_period_apply()}
          </Button>
        </div>
        {#if shownPeriodError !== null}
          <p
            id="uploads-period-invalid"
            class="text-sm text-danger-text"
            role="alert"
            data-testid="uploads-period-invalid"
          >
            {periodErrorText(shownPeriodError, range.zone)}
          </p>
        {/if}
        <ZoneNote />
      </form>
    {/if}
  </div>

  {#if periodError === null}
  <QueryView state={listing.state} lines={4}>
    {#snippet children(rows)}
      {#if rows.items.length === 0}
        <p class="text-sm text-muted-foreground" data-testid="uploads-none">
          {isFiltered ? m.uploads_none_filtered() : m.uploads_none()}
        </p>
      {:else}
        <ul
          class="-mx-2 divide-y transition-opacity aria-busy:opacity-60"
          aria-busy={listing.busy}
          data-testid="uploads"
        >
          {#each rows.items as upload (upload.id)}
            <li><UploadRow {upload} /></li>
          {/each}
        </ul>
        <ListFooter {listing} shown={rows} failed={m.uploads_more_failed()} />
      {/if}
    {/snippet}
  </QueryView>
  {/if}
</Panel>
