<script lang="ts">
// One chart (ADR-0036, web_interface_shell.md §8): drawn at the width of its
// card and again when that width or the colour scheme changes. A mark that
// stands for something selectable opens it: by a click, or by keyboard — the
// chart takes the focus, the arrow keys move from mark to mark, and Enter or
// Space selects the one the keys are on (§9).
import { onDestroy, onMount } from "svelte";
import { m } from "#lib/paraglide/messages.js";
import { theme } from "#lib/theme/theme.svelte.ts";
import { type ChartOption, type EChart, makeChart } from "./echarts.ts";
import { moveMark } from "./marks.ts";

let {
  option,
  label,
  height,
  marks,
}: {
  option: ChartOption;
  /** What the chart shows, for a screen reader. */
  label: string;
  height: number;
  /** The selectable marks of the first series, numbered row by row. */
  marks?: {
    count: number;
    /** Marks per row; a bar chart has one row. */
    columns: number;
    /** What a mark stands for, read out as the keys move. */
    describe: (index: number) => string;
    onselect: (index: number) => void;
  };
} = $props();

let host = $state<HTMLDivElement | null>(null);
let chart: EChart | null = null;
let observer: ResizeObserver | null = null;
let drawn = $state<"light" | "dark" | null>(null);
let active = $state<number | null>(null);
const hintId = $props.id();

async function draw(): Promise<void> {
  if (!host) return;
  const scheme = theme.scheme;
  const made = await makeChart(host, scheme);
  if (!host || scheme !== theme.scheme) {
    made.dispose();
    return;
  }
  chart?.dispose();
  chart = made;
  chart.setOption(option, true);
  chart.on("click", (event) => {
    if (marks && typeof event.dataIndex === "number" && event.seriesIndex === 0) {
      marks.onselect(event.dataIndex);
    }
  });
  drawn = scheme;
}

onMount(() => {
  void draw();
  if (host) {
    observer = new ResizeObserver(() => chart?.resize());
    observer.observe(host);
  }
});

// The option changed: draw the data again. The scheme changed: a chart keeps
// the theme it was made with, so it is made again.
$effect(() => {
  const next = option;
  if (drawn === null) return;
  if (drawn !== theme.scheme) void draw();
  else chart?.setOption(next, true);
});

function highlight(index: number | null): void {
  chart?.dispatchAction({ type: "downplay", seriesIndex: 0 });
  if (index === null) {
    chart?.dispatchAction({ type: "hideTip" });
    return;
  }
  chart?.dispatchAction({ type: "highlight", seriesIndex: 0, dataIndex: index });
  chart?.dispatchAction({ type: "showTip", seriesIndex: 0, dataIndex: index });
}

function onkeydown(event: KeyboardEvent): void {
  if (!marks) return;
  if (event.key === "Enter" || event.key === " ") {
    if (active !== null) {
      event.preventDefault();
      marks.onselect(active);
    }
    return;
  }
  const next = moveMark(event.key, active ?? 0, marks.count, marks.columns);
  if (next === null) return;
  event.preventDefault();
  active = next;
  highlight(next);
}

function onfocus(): void {
  if (!marks || marks.count === 0) return;
  active = Math.min(active ?? 0, marks.count - 1);
  highlight(active);
}

function onblur(): void {
  highlight(null);
}

onDestroy(() => {
  observer?.disconnect();
  chart?.dispose();
  chart = null;
});
</script>

{#if marks}
  <!-- A chart whose marks are moved through by keys is a widget of its own:
       `application` hands the arrow keys to it, and no native element fits. -->
  <!-- svelte-ignore a11y_no_noninteractive_tabindex, a11y_no_noninteractive_element_interactions -->
  <div
    role="application"
    aria-label={label}
    aria-describedby={hintId}
    tabindex="0"
    class="w-full rounded-md"
    data-chart
    {onkeydown}
    {onfocus}
    {onblur}
  >
    <div bind:this={host} class="w-full" style:height="{height}px" aria-hidden="true"></div>
    <p id={hintId} class="sr-only">{m.chart_keys_hint()}</p>
    <p class="sr-only" aria-live="polite">
      {active !== null && active < marks.count ? marks.describe(active) : ""}
    </p>
  </div>
{:else}
  <div bind:this={host} role="img" aria-label={label} class="w-full" style:height="{height}px" data-chart></div>
{/if}
