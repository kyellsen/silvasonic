<script lang="ts">
// Station › Diagnostics: the log lines of the station's services as they are
// written (`GET /logs`, then `GET /logs/stream` in live mode) or from a past
// window (`GET /logs` with `from`/`to`, stopping the live tail), filtered by
// service, lowest level, text search (`q`) and window. Every filter lives in
// the address. Lines and their structured `fields` are shown strictly as text,
// never markup. Live mode follows only while its tab is visible.
import ChevronRight from "@lucide/svelte/icons/chevron-right";
import X from "@lucide/svelte/icons/x";
import { onMount, untrack } from "svelte";
import EmptyState from "#lib/components/EmptyState.svelte";
import Panel from "#lib/components/Panel.svelte";
import SelectField from "#lib/components/SelectField.svelte";
import StateDot from "#lib/components/StateDot.svelte";
import { Button } from "#lib/components/ui/button/index.ts";
import { formatNumber } from "#lib/format/number.ts";
import { formatDateTimeExact, formatTimeExact } from "#lib/format/time.ts";
import { i18n, problemText } from "#lib/i18n/locale.svelte.ts";
import { analyzerLabel, componentKindLabel, type Tone } from "#lib/labels.ts";
import { LiveLogs, type LogLevel } from "#lib/logs/live.svelte.ts";
import {
  buildLogQuery,
  type CustomDraft,
  type CustomPeriodError,
  customPeriodError,
  defaultCustomBounds,
  describeLogFilters,
  describePeriod,
  LOG_LEVELS,
  LOG_SEARCH_MAX,
  type LogFilters,
  logFieldEntries,
  logFiltersKey,
  type PeriodChoice,
  parseCustomInputs,
  parseLogFilters,
  periodErrorText,
  periodKey,
  type ResolvedPeriod,
  shouldShowLogEmpty,
  syncCustomDraft,
  withLogFilters,
} from "#lib/logs/window.ts";
import { m } from "#lib/paraglide/messages.js";
import { range } from "#lib/range/range.svelte.ts";
import ZoneNote from "#lib/range/ZoneNote.svelte";
import { station } from "#lib/shell/station.svelte.ts";
import { goto } from "$app/navigation";
import { page } from "$app/state";

/** The services whose lines reach the panel: the Tier 2 containers the Controller starts. */
const SERVICES = ["recorder", "birdnet", "bats"];

/** Pixels from the end of the list within which it counts as followed to the end. */
const NEAR_END_PX = 24;

/** How long typing rests before the search reaches the address and API. */
const SEARCH_PAUSE_MS = 300;

const INPUT =
  "mt-1 block h-11 w-full min-w-0 rounded-md border border-input bg-background px-3 text-base";
const MODE_BUTTON =
  "inline-flex min-h-9 items-center rounded-md border border-input px-3 text-sm hover:bg-muted aria-checked:border-primary aria-checked:bg-primary-soft aria-checked:font-medium aria-checked:text-primary-text";

const logs = new LiveLogs();
let list = $state<HTMLElement>();
let atEnd = true;
let expanded = $state<Set<number>>(new Set());
let lastResolved = $state<ResolvedPeriod>({});
let customOpen = $state(false);
let customDraft = $state<CustomDraft>({ from: "", to: "", invalid: false, syncedKey: "" });
let customError = $state<CustomPeriodError | null>(null);

let filters = $derived(parseLogFilters(page.url.searchParams));
let lookingBack = $derived(filters.period.kind !== "none");
let appliedPeriodKey = $derived(periodKey(filters.period));
// Only custom local wall times depend on the station time zone; presets and
// live mode are zone-independent so resolving `GET /station` never re-fetches.
let effectiveZone = $derived(filters.period.kind === "custom" ? range.zone : "UTC");
let zonePending = $derived(
  filters.period.kind === "custom" && station.identity.state.kind === "loading",
);
let periodError = $derived(zonePending ? null : customPeriodError(filters.period, effectiveZone));
let shownPeriodError = $derived<CustomPeriodError | null>(
  customDraft.invalid ? (customError ?? "invalid") : periodError,
);
let filterKey = $derived(
  `${logFiltersKey(filters)}|${effectiveZone}|${zonePending ? "pending" : "ready"}`,
);

let typedSearch = $state(untrack(() => filters.search));
let searchTimer: ReturnType<typeof setTimeout> | null = null;

function serviceLabel(id: string): string {
  return id === "recorder" ? componentKindLabel("capture") : analyzerLabel(id);
}

const LEVEL_WORDS: Record<LogLevel, () => string> = {
  debug: () => m.logs_level_debug(),
  info: () => m.logs_level_info(),
  warning: () => m.logs_level_warning(),
  error: () => m.logs_level_error(),
  critical: () => m.logs_level_critical(),
};

const LEVEL_CLASS: Record<LogLevel, string> = {
  debug: "text-muted-foreground",
  info: "text-muted-foreground",
  warning: "text-warning-text",
  error: "text-danger-text",
  critical: "text-danger-text font-semibold",
};

// A service the station logs (or named in the URL) that the app does not list yet is offered too.
let serviceOptions = $derived(
  [...new Set([...SERVICES, ...logs.services, ...(filters.service ? [filters.service] : [])])].map(
    (id) => ({
      value: id,
      label: serviceLabel(id),
    }),
  ),
);
let levelOptions = $derived(LOG_LEVELS.map((value) => ({ value, label: LEVEL_WORDS[value]() })));

function updateFilters(change: Partial<LogFilters>, replace = false): void {
  const next = withLogFilters(page.url.searchParams, { ...filters, ...change });
  const search = next.toString();
  void goto(`${page.url.pathname}${search === "" ? "" : `?${search}`}`, {
    replace,
    reset: false,
  });
}

// Keep the search field synced with back/forward navigation.
$effect(() => {
  const fromUrl = filters.search;
  untrack(() => {
    if (searchTimer === null && typedSearch.trim() !== fromUrl) typedSearch = fromUrl;
  });
});

// Keep custom time inputs synced only when the URL's own period changes,
// so edits in progress survive changes to service, level or search until Apply.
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

function runCurrentQuery(): void {
  // A station that does not serve its logs is not asked again on every return to the tab.
  if (logs.state.kind === "unavailable") return;
  // Wait for `GET /station` before judging custom local bounds so a browser in
  // another time zone never fires a live or shifted request first.
  if (zonePending) return;
  if (periodError !== null) {
    lastResolved = { invalid: periodError };
    logs.stop();
    return;
  }
  const { query, resolved } = buildLogQuery(filters, new Date(), effectiveZone);
  lastResolved = resolved;
  if (lookingBack) {
    logs.start(query);
  } else if (document.visibilityState === "visible") {
    logs.start(query);
  } else {
    logs.stop();
  }
}

$effect(() => {
  void filterKey;
  untrack(() => {
    expanded = new Set();
    atEnd = true;
    runCurrentQuery();
  });
});

function onVisibilityChange(): void {
  // Looking back at a past window never starts or disturbs a live stream on tab switch.
  if (lookingBack) return;
  runCurrentQuery();
}

function onSearchInput(): void {
  if (searchTimer !== null) clearTimeout(searchTimer);
  searchTimer = setTimeout(() => {
    searchTimer = null;
    updateFilters({ search: typedSearch }, true);
  }, SEARCH_PAUSE_MS);
}

function submitSearch(): void {
  if (searchTimer !== null) {
    clearTimeout(searchTimer);
    searchTimer = null;
  }
  updateFilters({ search: typedSearch }, true);
}

function clearSearch(): void {
  if (searchTimer !== null) {
    clearTimeout(searchTimer);
    searchTimer = null;
  }
  typedSearch = "";
  updateFilters({ search: "" }, true);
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
    runCurrentQuery();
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

function applyCustomWindow(event: SubmitEvent): void {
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

function backToLive(): void {
  choosePeriod({ kind: "none" });
}

function clearAllFilters(): void {
  if (searchTimer !== null) {
    clearTimeout(searchTimer);
    searchTimer = null;
  }
  typedSearch = "";
  customOpen = false;
  customDraft.invalid = false;
  customError = null;
  updateFilters({ service: "", level: "", search: "", period: { kind: "none" } });
}

function toggleLine(id: number): void {
  const next = new Set(expanded);
  if (next.has(id)) next.delete(id);
  else next.add(id);
  expanded = next;
}

function scrolled(): void {
  if (list) atEnd = list.scrollHeight - list.scrollTop - list.clientHeight < NEAR_END_PX;
}

let windowLabel = $derived(describePeriod(filters.period, lastResolved, i18n.locale, range.zone));

let activeFilters = $derived(
  describeLogFilters(
    filters,
    lastResolved,
    { serviceLabel, levelLabel: (lvl) => LEVEL_WORDS[lvl]() },
    i18n.locale,
    range.zone,
  ),
);

let status = $derived.by((): { tone: Tone; text: string } => {
  const state = logs.state;
  if (logs.paused && state.kind === "live") return { tone: "neutral", text: m.logs_state_paused() };
  switch (state.kind) {
    case "live":
      return { tone: "success", text: m.logs_state_live() };
    case "connecting":
      return { tone: "warning", text: m.logs_state_connecting() };
    case "loading":
      return { tone: "neutral", text: m.sd_logs_state_loading() };
    case "window":
      return {
        tone: "neutral",
        text: m.sd_logs_state_window({ window: windowLabel ?? "" }),
      };
    case "error":
      return {
        tone: "danger",
        text: state.problem ? problemText(state.problem) : m.state_unreachable(),
      };
    case "waiting": {
      const why = state.problem ? problemText(state.problem) : m.state_unreachable();
      const when = m.logs_state_waiting({ seconds: formatNumber(state.seconds, i18n.locale) });
      return { tone: "warning", text: `${why} ${when}` };
    }
    default:
      return { tone: "neutral", text: m.logs_state_stopped() };
  }
});

// While following live at the end of the list, the newest line stays in view.
$effect(() => {
  void logs.lines;
  if (!lookingBack && list && atEnd && !logs.paused) list.scrollTop = list.scrollHeight;
});

onMount(() => {
  document.addEventListener("visibilitychange", onVisibilityChange);
  return () => {
    document.removeEventListener("visibilitychange", onVisibilityChange);
    if (searchTimer !== null) clearTimeout(searchTimer);
    logs.stop();
  };
});
</script>

<Panel title={m.logs_title()} follows={lookingBack ? undefined : "now"} class="lg:col-span-2">
  {#snippet action()}
    {#if logs.state.kind !== "unavailable"}
      {#if lookingBack}
        <Button
          variant="outline"
          size="sm"
          onclick={backToLive}
          data-testid="logs-back-to-live"
        >
          {m.sd_logs_back_to_live()}
        </Button>
      {:else}
        <Button
          variant="outline"
          size="sm"
          onclick={() => (logs.paused ? logs.resume() : logs.pause())}
          data-testid="logs-pause"
        >
          {logs.paused ? m.logs_resume() : m.logs_pause()}
        </Button>
      {/if}
    {/if}
  {/snippet}
  {#if logs.state.kind === "unavailable"}
    <EmptyState kind="unavailable" title={m.logs_unavailable_title()} text={m.logs_unavailable_text()} />
  {:else}
    <div class="grid gap-3 sm:grid-cols-3">
      <SelectField
        label={m.logs_service()}
        value={filters.service}
        none={m.logs_service_all()}
        options={serviceOptions}
        onchange={(value) => updateFilters({ service: value })}
        testid="logs-service"
      />
      <SelectField
        label={m.logs_level()}
        value={filters.level}
        none={m.logs_level_all()}
        options={levelOptions}
        onchange={(value) => updateFilters({ level: value as LogLevel | "" })}
        testid="logs-level"
      />
      <div class="min-w-0 text-sm">
        <label for="logs-search-input" class="block text-muted-foreground">
          {m.sd_logs_search()}
        </label>
        <div class="relative mt-1">
          <input
            id="logs-search-input"
            type="search"
            bind:value={typedSearch}
            maxlength={LOG_SEARCH_MAX}
            placeholder={m.sd_logs_search_placeholder()}
            oninput={onSearchInput}
            onkeydown={(event) => {
              if (event.key === "Enter") {
                event.preventDefault();
                submitSearch();
              }
            }}
            class="block h-11 w-full min-w-0 rounded-md border border-input bg-background px-3 pr-9 text-base"
            data-testid="logs-search"
          />
          {#if typedSearch !== ""}
            <button
              type="button"
              onclick={clearSearch}
              aria-label={m.sd_logs_search_clear()}
              class="absolute top-1/2 right-1.5 inline-flex size-8 -translate-y-1/2 items-center justify-center rounded text-muted-foreground hover:bg-muted hover:text-foreground"
              data-testid="logs-search-clear"
            >
              <X class="size-4" aria-hidden="true" />
            </button>
          {/if}
        </div>
      </div>
    </div>

    <div class="mt-3">
      <span id="logs-window-label" class="block text-sm text-muted-foreground">
        {m.sd_logs_window()}
      </span>
      <div
        role="radiogroup"
        aria-labelledby="logs-window-label"
        class="mt-1 flex flex-wrap gap-1.5"
        data-testid="logs-window-modes"
      >
        <button
          type="button"
          role="radio"
          aria-checked={!lookingBack && !customOpen}
          class={MODE_BUTTON}
          onclick={backToLive}
          data-testid="logs-window-live"
        >
          {m.sd_logs_mode_live()}
        </button>
        <button
          type="button"
          role="radio"
          aria-checked={filters.period.kind === "preset" && filters.period.preset === "1h" && !customOpen}
          class={MODE_BUTTON}
          onclick={() => choosePeriod({ kind: "preset", preset: "1h" })}
          data-testid="logs-window-1h"
        >
          {m.sd_period_1h()}
        </button>
        <button
          type="button"
          role="radio"
          aria-checked={filters.period.kind === "preset" && filters.period.preset === "24h" && !customOpen}
          class={MODE_BUTTON}
          onclick={() => choosePeriod({ kind: "preset", preset: "24h" })}
          data-testid="logs-window-24h"
        >
          {m.sd_period_24h()}
        </button>
        <button
          type="button"
          role="radio"
          aria-checked={customOpen || filters.period.kind === "custom"}
          class={MODE_BUTTON}
          onclick={openCustom}
          data-testid="logs-window-custom"
        >
          {m.sd_period_custom()}
        </button>
      </div>

      {#if customOpen || filters.period.kind === "custom"}
        <form
          class="mt-2.5 space-y-2 rounded-md border border-border bg-muted/20 p-3"
          onsubmit={applyCustomWindow}
          novalidate
          data-testid="logs-window-form"
        >
          <div class="grid gap-3 sm:grid-cols-[1fr_1fr_auto] sm:items-end">
            <label class="block min-w-0 text-sm">
              <span class="text-muted-foreground">{m.sd_period_from()}</span>
              <input
                type="datetime-local"
                bind:value={customDraft.from}
                aria-invalid={shownPeriodError !== null ? "true" : undefined}
                aria-describedby={shownPeriodError !== null ? "logs-window-invalid" : undefined}
                class={INPUT}
                data-testid="logs-from"
              />
            </label>
            <label class="block min-w-0 text-sm">
              <span class="text-muted-foreground">{m.sd_period_to()}</span>
              <input
                type="datetime-local"
                bind:value={customDraft.to}
                aria-invalid={shownPeriodError !== null ? "true" : undefined}
                aria-describedby={shownPeriodError !== null ? "logs-window-invalid" : undefined}
                class={INPUT}
                data-testid="logs-to"
              />
            </label>
            <Button type="submit" size="sm" class="h-11" data-testid="logs-window-apply">
              {m.sd_period_apply()}
            </Button>
          </div>
          {#if shownPeriodError !== null}
            <p
              id="logs-window-invalid"
              class="text-sm text-danger-text"
              role="alert"
              data-testid="logs-window-invalid"
            >
              {periodErrorText(shownPeriodError, range.zone)}
            </p>
          {/if}
          <ZoneNote />
        </form>
      {/if}
    </div>

    {#if periodError === null}
    <div class="mt-3 flex flex-wrap items-center gap-2 text-sm">
      <p class="flex items-center gap-2" role="status" data-testid="logs-status">
        <StateDot tone={status.tone} />
        <span>{status.text}</span>
      </p>
      {#if logs.state.kind === "error"}
        <Button variant="outline" size="sm" onclick={runCurrentQuery} data-testid="logs-retry">
          {m.sd_logs_retry()}
        </Button>
      {/if}
      <!-- Outside the live region: a count that grows with every chunk is not announced. -->
      {#if !lookingBack && logs.paused && logs.missed > 0}
        <p class="num text-muted-foreground" data-testid="logs-missed">
          · {m.logs_missed({ count: formatNumber(logs.missed, i18n.locale) })}
        </p>
      {/if}
    </div>

    {#if shouldShowLogEmpty(logs.lines.length, logs.loaded, logs.state.kind)}
      {#if activeFilters.length > 0}
        <div
          class="mt-3 flex flex-wrap items-center gap-2 text-sm text-muted-foreground"
          data-testid="logs-empty"
        >
          <p>{m.sd_logs_empty_filtered({ filters: activeFilters.join(" · ") })}</p>
          <Button
            variant="ghost"
            size="sm"
            onclick={clearAllFilters}
            data-testid="logs-clear-filters"
          >
            {m.sd_logs_clear_filters()}
          </Button>
        </div>
      {:else}
        <p class="mt-3 text-sm text-muted-foreground" data-testid="logs-empty">{m.logs_empty()}</p>
      {/if}
    {:else if logs.lines.length > 0}
      {#if lookingBack && logs.hasMore}
        <div
          class="mt-3 flex flex-wrap items-center gap-2 rounded-md border border-border bg-muted/30 px-3 py-2 text-sm"
          data-testid="logs-more-banner"
        >
          <span class="text-muted-foreground">{m.sd_logs_more_notice()}</span>
          <Button
            variant="outline"
            size="sm"
            disabled={logs.loadingMore}
            onclick={() => void logs.loadMore()}
            data-testid="logs-load-more"
          >
            {logs.loadingMore ? m.sd_logs_loading_more() : m.sd_logs_load_more()}
          </Button>
          {#if logs.moreFailed}
            <span class="text-danger-text" role="alert" data-testid="logs-more-failed">
              {m.sd_logs_more_failed()}
            </span>
          {/if}
        </div>
      {/if}
      <ol
        bind:this={list}
        onscroll={scrolled}
        class="mt-3 max-h-96 overflow-y-auto rounded-md border bg-muted/40 p-2 font-mono text-xs"
        aria-label={m.logs_lines()}
        data-testid="logs-lines"
      >
        {#each logs.lines as entry (entry.id)}
          {@const fields = logFieldEntries(entry.line.fields)}
          {@const hasFields = fields.length > 0}
          {@const isOpen = hasFields && expanded.has(entry.id)}
          <li class="py-0.5">
            <div class="grid grid-cols-[1.25rem_auto_auto_auto_1fr] items-baseline gap-x-2">
              <span class="flex items-center justify-center">
                {#if hasFields}
                  <button
                    type="button"
                    class="inline-flex size-5 items-center justify-center rounded text-muted-foreground hover:bg-muted hover:text-foreground"
                    aria-expanded={isOpen}
                    aria-controls={`log-fields-${entry.id}`}
                    aria-label={isOpen ? m.sd_logs_fields_hide() : m.sd_logs_fields_show()}
                    onclick={() => toggleLine(entry.id)}
                    data-testid="logs-line-toggle"
                  >
                    <ChevronRight
                      class="size-3.5 transition-transform {isOpen ? 'rotate-90' : ''}"
                      aria-hidden="true"
                    />
                  </button>
                {/if}
              </span>
              <time class="num text-muted-foreground" datetime={entry.line.time}>
                {lookingBack
                  ? formatDateTimeExact(new Date(entry.line.time), i18n.locale, range.zone)
                  : formatTimeExact(new Date(entry.line.time), i18n.locale, range.zone)}
              </time>
              <span class={LEVEL_CLASS[entry.line.level]}>{LEVEL_WORDS[entry.line.level]()}</span>
              <span class="text-muted-foreground" title={entry.line.component_id}>
                {serviceLabel(entry.service)}
              </span>
              <span class="min-w-0 break-words whitespace-pre-wrap">{entry.line.message}</span>
            </div>
            {#if isOpen}
              <dl
                id={`log-fields-${entry.id}`}
                class="mt-1 ml-6 grid grid-cols-[auto_1fr] gap-x-3 gap-y-1 rounded border border-border bg-background/80 p-2 text-xs"
                data-testid="logs-line-fields"
              >
                {#each fields as field (field.key)}
                  <dt class="shrink-0 text-muted-foreground">{field.key}</dt>
                  <dd class="min-w-0 break-words whitespace-pre-wrap">{field.value}</dd>
                {/each}
              </dl>
            {/if}
          </li>
        {/each}
      </ol>
    {/if}
    {/if}
    <p class="mt-3 text-sm text-muted-foreground" data-testid="logs-coverage">{m.logs_coverage()}</p>
    <!-- Under HTTP/1.1 a browser keeps six connections per station; each
         followed panel holds one of them while its window is visible. -->
    <p class="mt-1 text-sm text-muted-foreground" data-testid="logs-windows">{m.logs_windows_note()}</p>
  {/if}
</Panel>
