<script lang="ts">
// Detections over the range, one bar per hour, day or week, from the rollups
// (`GET /stats/detections/timeline`). A bar is a thing: it opens in the
// inspector with its counts and *set as range*. Under the chart, where the
// coverage is passed: how much of the range was recorded and how many gaps it
// has.
import type { Schemas } from "#lib/api/client.ts";
import type { QueryState } from "#lib/api/query.svelte.ts";
import Chart from "#lib/charts/Chart.svelte";
import type { ChartOption } from "#lib/charts/echarts.ts";
import Panel from "#lib/components/Panel.svelte";
import QueryView from "#lib/components/QueryView.svelte";
import { formatNumber, formatPercent } from "#lib/format/number.ts";
import { formatDay, formatTime, formatWindow } from "#lib/format/time.ts";
import { i18n } from "#lib/i18n/locale.svelte.ts";
import { m } from "#lib/paraglide/messages.js";
import { range } from "#lib/range/range.svelte.ts";
import { type PeriodScope, selection } from "#lib/shell/selection.svelte.ts";
import { sumCoverage, type TimelineBar, timelineBars } from "./buckets.ts";

let {
  timeline,
  coverage,
  scope,
}: {
  timeline: QueryState<Schemas["DetectionTimeline"]>;
  /** Left out where the card shows one species: the coverage is the station's. */
  coverage?: QueryState<Schemas["RecordingCoverage"]>;
  /** What the counts cover, for the inspector, where the page narrows them. */
  scope?: PeriodScope | PeriodScope[];
} = $props();

let bars = $derived<TimelineBar[]>(
  timeline.kind === "ok"
    ? timelineBars(timeline.data.items, range.window, range.bucket, range.zone)
    : [],
);

function tick(bar: TimelineBar): string {
  return range.bucket === "hour"
    ? formatTime(bar.window.from, i18n.locale, range.zone)
    : formatDay(bar.window.from, i18n.locale, range.zone);
}

function barText(bar: TimelineBar): string {
  return m.chart_mark_period({
    period: formatWindow(bar.window.from, bar.window.to, i18n.locale, range.zone),
    count: formatNumber(bar.detectionCount, i18n.locale),
  });
}

let option = $derived<ChartOption>({
  animation: false,
  grid: { left: 4, right: 8, top: 12, bottom: 4, containLabel: true },
  tooltip: { trigger: "item" },
  xAxis: { type: "category", data: bars.map(tick), axisTick: { alignWithLabel: true } },
  yAxis: { type: "value", minInterval: 1 },
  series: [
    {
      type: "bar",
      name: m.overview_detections(),
      data: bars.map((bar) => bar.detectionCount),
      barMaxWidth: 28,
      emphasis: { focus: "self" },
    },
  ],
});

function select(index: number): void {
  const bar = bars[index];
  if (!bar) return;
  selection.select({
    kind: "period",
    window: bar.window,
    detectionCount: bar.detectionCount,
    speciesCount: bar.speciesCount,
    scope,
  });
}

let total = $derived(bars.reduce((sum, bar) => sum + bar.detectionCount, 0));
</script>

<Panel title={m.overview_timeline()} follows="range">
  <QueryView state={timeline} lines={6}>
    {#snippet children(_)}
      {#if total === 0}
        <p class="text-sm text-muted-foreground">{m.overview_timeline_none()}</p>
      {:else}
        <Chart
          {option}
          label={m.overview_timeline_label()}
          height={220}
          marks={{
            count: bars.length,
            columns: bars.length,
            describe: (index) => (bars[index] ? barText(bars[index]) : ""),
            onselect: select,
          }}
        />
      {/if}
    {/snippet}
  </QueryView>
  {#if coverage}
  <div class="mt-4 border-t pt-3" data-testid="coverage">
    <h3 class="mb-2 text-sm font-medium">{m.coverage_title()}</h3>
    <QueryView
      state={coverage}
      lines={1}
      unavailable={{ title: m.coverage_unavailable_title(), text: m.coverage_unavailable_text() }}
    >
      {#snippet children(data)}
        {@const sum = sumCoverage(data.items)}
        {#if sum.expectedS === 0}
          <p class="text-sm text-muted-foreground">{m.coverage_none()}</p>
        {:else}
          <p class="text-sm">
            {m.coverage_recorded({
              percent: formatPercent((sum.recordedS / sum.expectedS) * 100, i18n.locale, 1),
            })} ·
            {m.coverage_gaps()}: <span class="num">{formatNumber(sum.gapCount, i18n.locale)}</span>
          </p>
        {/if}
      {/snippet}
    </QueryView>
  </div>
  {/if}
</Panel>
