<script lang="ts">
// How much of the time range every microphone recorded, hour by hour or day
// by day (`GET /stats/recordings/coverage`): a row per microphone, a cell per
// bucket. A cell says its state by shape as well as colour: full, part
// filled, outlined, flat. It is a thing: it opens in the inspector with its
// numbers and *set as range*, which brings its recordings into the list.
import { untrack } from "svelte";
import { MediaQuery } from "svelte/reactivity";
import type { Schemas } from "#lib/api/client.ts";
import type { QueryState } from "#lib/api/query.svelte.ts";
import { moveMark } from "#lib/charts/marks.ts";
import Panel from "#lib/components/Panel.svelte";
import QueryView from "#lib/components/QueryView.svelte";
import { formatPercent } from "#lib/format/number.ts";
import { formatDayNumeric, formatTime, formatWindow } from "#lib/format/time.ts";
import { i18n } from "#lib/i18n/locale.svelte.ts";
import { coverageStateLabel } from "#lib/labels.ts";
import { m } from "#lib/paraglide/messages.js";
import { range } from "#lib/range/range.svelte.ts";
import type { TimeWindow } from "#lib/range/range.ts";
import ZoneNote from "#lib/range/ZoneNote.svelte";
import { wallTime } from "#lib/range/zone.ts";
import { selection } from "#lib/shell/selection.svelte.ts";
import { station } from "#lib/shell/station.svelte.ts";
import { viewport } from "#lib/shell/viewport.svelte.ts";
import {
  type CoverageCell,
  type CoverageState,
  coverageGrid,
  coveragePercent,
} from "./coverage.ts";

/** What a coverage answer was asked for; the grid is laid out from it. */
export interface CoverageAsk {
  window: TimeWindow;
  bucket: "hour" | "day";
  zone: string;
}

let {
  coverage,
  asked,
}: {
  coverage: QueryState<Schemas["RecordingCoverage"]>;
  /** The question the answer on screen belongs to. */
  asked: CoverageAsk | null;
} = $props();

const STATES: CoverageState[] = ["complete", "gaps", "none", "idle"];
const coarse = new MediaQuery("(pointer: coarse)", false);
/** Use 44 px tappable cells on phone layouts and any coarse-pointer viewport. */
let tappable = $derived(!viewport.wide || coarse.current);

let grid = $derived(
  coverage.kind === "ok" && asked
    ? coverageGrid(
        coverage.data.items,
        (station.microphones.data?.items ?? []).map((microphone) => microphone.id),
        asked.window,
        asked.bucket,
        asked.zone,
      )
    : null,
);
let zone = $derived(asked?.zone ?? "UTC");
let columns = $derived(grid?.starts.length ?? 0);
let count = $derived((grid?.rows.length ?? 0) * columns);
/**
 * The least width of a cell: on phone layouts and coarse-pointer viewports
 * every cell stays tappable (44 px) and scrolls sideways inside its card; on
 * fine-pointer wide viewports the existing density stays.
 */
let cellWidth = $derived(tappable ? 44 : columns <= 48 ? 12 : 10);
/** Include the 1 px column gaps when tappable so each cell stays at least `cellWidth` wide. */
let gridMinWidth = $derived(
  tappable && columns > 0 ? columns * (cellWidth + 1) - 1 : columns * cellWidth,
);

/** The width of the grid on screen, in CSS pixels. */
let width = $state(0);

/** Every how many columns the axis has a label: as many as have room. */
let step = $derived.by(() => {
  const hourly = asked?.bucket === "hour";
  const cell = Math.max(cellWidth, columns > 0 ? width / columns : 0);
  const room = hourly ? 56 : 38;
  const steps = hourly ? [1, 2, 3, 6, 12] : [1, 2, 7, 14, 28];
  return steps.find((every) => every * cell >= room) ?? steps[steps.length - 1] ?? 1;
});

/** The columns that carry a label, with the label and how many columns it may take. */
let labels = $derived.by(() => {
  if (!grid || !asked) return [];
  const hourly = asked.bucket === "hour";
  const at = grid.starts
    .map((start, column) => ({ start, column }))
    .filter(({ start, column }) =>
      hourly ? wallTime(start, zone).hour % step === 0 : column % step === 0,
    );
  return at.map(({ start, column }, index) => ({
    column,
    span: (at[index + 1]?.column ?? columns) - column,
    text: hourly
      ? formatTime(start, i18n.locale, zone)
      : formatDayNumeric(start, i18n.locale, zone),
  }));
});

function name(microphoneId: string): string {
  return station.microphoneName(microphoneId) ?? m.detection_microphone();
}

function cellText(cell: CoverageCell): string {
  return m.coverage_cell({
    microphone: name(cell.microphoneId),
    period: formatWindow(cell.window.from, cell.window.to, i18n.locale, zone),
    state: coverageStateLabel(cell.state),
  });
}

/** The share of a row's expected time that was recorded, in words. */
function rowText(cells: CoverageCell[]): string | null {
  const percent = coveragePercent({
    recordedS: cells.reduce((sum, cell) => sum + cell.recordedS, 0),
    expectedS: cells.reduce((sum, cell) => sum + cell.expectedS, 0),
  });
  if (percent === null) return null;
  // Just under complete must not read as complete.
  const digits = percent > 99 && percent < 100 ? 1 : 0;
  return m.coverage_recorded_expected({ percent: formatPercent(percent, i18n.locale, digits) });
}

let scroller = $state<HTMLDivElement | null>(null);
let canScrollLeft = $state(false);
let canScrollRight = $state(false);
/** The cell the Tab key reaches; the arrow keys move it. */
let focused = $state(0);
let reachable = $derived(Math.min(focused, Math.max(0, count - 1)));
/** Range+shell key that already received its initial scroll; kept non-reactive. */
let scrolledFor: string | null = null;
let scrollKey = $derived(
  asked && grid && grid.rows.length > 0
    ? `${asked.window.from.toISOString()}/${asked.window.to.toISOString()}/${asked.bucket}/${tappable}`
    : null,
);

function updateScrollCues(): void {
  if (!scroller) {
    canScrollLeft = false;
    canScrollRight = false;
    return;
  }
  canScrollLeft = scroller.scrollLeft > 1;
  canScrollRight = scroller.scrollLeft + scroller.clientWidth < scroller.scrollWidth - 1;
}

// Position the scroller once per time range (and shell mode): today's hourly
// grid opens scrolled to the current hour; other scrollable ranges open at
// their newest end. Background refreshes (30 s polls, 60 s clock ticks) must
// preserve the user's manual scroll position.
$effect(() => {
  const key = scrollKey;
  void gridMinWidth;
  void width;
  if (!key) {
    scrolledFor = null;
    updateScrollCues();
    return;
  }
  if (!scroller || scroller.clientWidth === 0) return;
  if (scrolledFor === key) {
    updateScrollCues();
    return;
  }
  const shown = untrack(() => grid);
  const currentAsk = untrack(() => asked);
  if (!shown || !currentAsk) return;
  scrolledFor = key;
  const maxScroll = Math.max(0, scroller.scrollWidth - scroller.clientWidth);
  const nowMs = untrack(() => range.now.getTime());
  if (maxScroll === 0) {
    scroller.scrollLeft = 0;
  } else if (
    currentAsk.bucket === "hour" &&
    shown.starts.length > 0 &&
    nowMs >= (shown.starts[0]?.getTime() ?? 0) &&
    nowMs < currentAsk.window.to.getTime()
  ) {
    let current = 0;
    for (let i = 0; i < shown.starts.length; i += 1) {
      if ((shown.starts[i]?.getTime() ?? 0) <= nowMs) current = i;
    }
    const pitch = scroller.scrollWidth / shown.starts.length;
    const target = (current + 0.5) * pitch - scroller.clientWidth * 0.65;
    scroller.scrollLeft = Math.max(0, Math.min(maxScroll, target));
  } else {
    scroller.scrollLeft = maxScroll;
  }
  updateScrollCues();
});

function onkeydown(event: KeyboardEvent): void {
  const next = moveMark(event.key, reachable, count, columns);
  if (next === null) return;
  event.preventDefault();
  focused = next;
  scroller?.querySelector<HTMLElement>(`[data-index="${next}"]`)?.focus();
}
</script>

{#snippet mark(state: CoverageState, percent: number)}
  {#if state === "complete"}
    <span class="absolute inset-0 bg-success"></span>
  {:else if state === "gaps"}
    <!-- Never full and never empty: a gap shows however short it was. -->
    <span
      class="absolute inset-x-0 bottom-0 bg-warning"
      style:height="{Math.min(85, Math.max(15, percent))}%"
    ></span>
  {:else if state === "none"}
    <span class="absolute inset-0 rounded-[inherit] border-2 border-destructive"></span>
  {/if}
{/snippet}

<Panel title={m.coverage_title()} follows="range">
  <QueryView
    state={coverage}
    lines={4}
    unavailable={{ title: m.coverage_unavailable_title(), text: m.coverage_unavailable_text() }}
  >
    {#snippet children(_)}
      {#if grid && grid.rows.length > 0}
        {@const shown = grid}
        <p id="coverage-keys" class="sr-only">{m.coverage_keys_hint()}</p>
        <div
          bind:this={scroller}
          bind:clientWidth={width}
          onscroll={updateScrollCues}
          class="overflow-x-auto pb-1"
        >
          <!-- The arrow keys move between the cells, which are the controls. -->
          <!-- svelte-ignore a11y_no_noninteractive_element_interactions -->
          <div
            role="group"
            aria-label={m.coverage_title()}
            aria-describedby="coverage-keys"
            class="space-y-3"
            style:min-width="{gridMinWidth}px"
            data-testid="coverage-grid"
            {onkeydown}
          >
            {#each shown.rows as row, rowIndex (row.microphoneId)}
              {@const text = rowText(row.cells)}
              <div data-testid="coverage-row">
                <p
                  class="sticky left-0 mb-1 w-fit max-w-full text-sm"
                  style:max-width={width > 0 ? `${width}px` : undefined}
                >
                  <span class="font-medium">{name(row.microphoneId)}</span>
                  {#if text}<span class="num ml-1.5 text-muted-foreground">{text}</span>{/if}
                </p>
                <div
                  class="grid gap-px"
                  style:grid-template-columns="repeat({columns}, minmax(0, 1fr))"
                >
                  {#each row.cells as cell, column (column)}
                    {@const index = rowIndex * columns + column}
                    <button
                      type="button"
                      class="relative h-11 overflow-hidden rounded-xs bg-muted outline-offset-1 outline-ring hover:brightness-90 focus-visible:z-10 focus-visible:outline-2 aria-pressed:z-10 aria-pressed:outline-2 aria-pressed:outline-foreground"
                      tabindex={index === reachable ? 0 : -1}
                      data-index={index}
                      data-state={cell.state}
                      aria-label={cellText(cell)}
                      aria-pressed={selection.key ===
                        `coverage:${cell.microphoneId}/${cell.window.from.toISOString()}`}
                      onfocus={() => (focused = index)}
                      onclick={() => selection.select({ kind: "coverage", cell })}
                    >
                      {@render mark(cell.state, coveragePercent(cell) ?? 0)}
                    </button>
                  {/each}
                </div>
                {#if tappable && (canScrollLeft || canScrollRight)}
                  <div
                    aria-hidden="true"
                    class="pointer-events-none sticky left-0 z-10 -mt-11 flex h-11 justify-between"
                    style:width={width > 0 ? `${width}px` : "100%"}
                  >
                    <span
                      data-scroll-cue={canScrollLeft ? "visible" : undefined}
                      class="h-full w-6 bg-gradient-to-r from-card to-transparent {canScrollLeft
                        ? ''
                        : 'opacity-0'}"
                    ></span>
                    <span
                      data-scroll-cue={canScrollRight ? "visible" : undefined}
                      class="h-full w-6 bg-gradient-to-l from-card to-transparent {canScrollRight
                        ? ''
                        : 'opacity-0'}"
                    ></span>
                  </div>
                {/if}
              </div>
            {/each}
            <div
              class="num grid gap-px text-[0.65rem] leading-none text-muted-foreground"
              style:grid-template-columns="repeat({columns}, minmax(0, 1fr))"
              aria-hidden="true"
            >
              {#each labels as label (label.column)}
                <span
                  class="overflow-hidden whitespace-nowrap"
                  style:grid-column="{label.column + 1} / span {label.span}"
                >
                  {label.text}
                </span>
              {/each}
            </div>
          </div>
        </div>
        <ul class="mt-3 flex flex-wrap gap-x-4 gap-y-1.5 text-xs text-muted-foreground">
          {#each STATES as state (state)}
            <li class="flex items-center gap-1.5">
              <span
                class="relative inline-block h-4 w-3 shrink-0 overflow-hidden rounded-xs bg-muted"
                aria-hidden="true"
              >
                {@render mark(state, 55)}
              </span>
              {coverageStateLabel(state)}
            </li>
          {/each}
        </ul>
        <ZoneNote />
      {:else}
        <p class="text-sm text-muted-foreground" data-testid="coverage-none">
          {m.coverage_none()}
        </p>
      {/if}
    {/snippet}
  </QueryView>
</Panel>
