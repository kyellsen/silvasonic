<script lang="ts">
// Detections by hour of day and date (`GET /stats/detections/heatmap`), from
// the rollups. Up to two days are a strip of hours; a longer range shows days
// across and hours down. A cell is a thing: it opens in the inspector with
// its count and *set as range*. The colour scale is the token package's.
import type { Schemas } from "#lib/api/client.ts";
import type { QueryState } from "#lib/api/query.svelte.ts";
import Chart from "#lib/charts/Chart.svelte";
import { type ChartOption, sequentialColours } from "#lib/charts/echarts.ts";
import Panel from "#lib/components/Panel.svelte";
import QueryView from "#lib/components/QueryView.svelte";
import { formatNumber } from "#lib/format/number.ts";
import { formatDay, formatWindow } from "#lib/format/time.ts";
import { i18n } from "#lib/i18n/locale.svelte.ts";
import { m } from "#lib/paraglide/messages.js";
import { range } from "#lib/range/range.svelte.ts";
import ZoneNote from "#lib/range/ZoneNote.svelte";
import { type PeriodScope, selection } from "#lib/shell/selection.svelte.ts";
import { theme } from "#lib/theme/theme.svelte.ts";
import { type HeatGrid, heatGrid } from "./buckets.ts";

let {
  heatmap,
  scope,
}: {
  heatmap: QueryState<Schemas["DetectionHeatmap"]>;
  /** What the counts cover, for the inspector, where the page narrows them. */
  scope?: PeriodScope | PeriodScope[];
} = $props();

let grid = $derived<HeatGrid | null>(
  heatmap.kind === "ok" ? heatGrid(heatmap.data.items, range.window, range.zone) : null,
);

const HOURS = Array.from({ length: 24 }, (_, hour) => String(hour).padStart(2, "0"));

function option(of: HeatGrid): ChartOption {
  const days = of.days.map((day) => formatDay(day, i18n.locale, range.zone));
  const across = of.orientation === "hours-across";
  return {
    animation: false,
    grid: { left: 4, right: 8, top: 8, bottom: 4, containLabel: true },
    tooltip: {
      trigger: "item",
      formatter: (params: { dataIndex: number }) => {
        const cell = of.cells[params.dataIndex];
        return cell ? cellText(of, params.dataIndex) : "";
      },
    },
    xAxis: { type: "category", data: across ? HOURS : days, splitArea: { show: false } },
    yAxis: {
      type: "category",
      data: across ? days : HOURS,
      inverse: true,
      splitArea: { show: false },
    },
    // An hour without a detection stays unpainted: the scale starts at the
    // first detection, so the pattern of the active hours is what shows.
    visualMap: {
      type: "continuous",
      min: 0,
      max: Math.max(of.max, 1),
      range: [0.5, Math.max(of.max, 1)],
      show: false,
      inRange: { color: sequentialColours(theme.scheme) },
      outOfRange: { color: "transparent" },
    },
    series: [
      {
        type: "heatmap",
        name: m.overview_detections(),
        data: of.cells.map((cell) => [cell.x, cell.y, cell.detectionCount]),
        itemStyle: {
          borderWidth: across || of.days.length <= 31 ? 1 : 0,
          borderColor: "transparent",
        },
        emphasis: { itemStyle: { borderWidth: 2 } },
      },
    ],
  };
}

function cellText(of: HeatGrid, index: number): string {
  const cell = of.cells[index];
  if (!cell) return "";
  return m.chart_mark_period({
    period: formatWindow(cell.window.from, cell.window.to, i18n.locale, range.zone),
    count: formatNumber(cell.detectionCount, i18n.locale),
  });
}

function select(of: HeatGrid, index: number): void {
  const cell = of.cells[index];
  if (!cell) return;
  selection.select({
    kind: "period",
    window: cell.window,
    detectionCount: cell.detectionCount,
    speciesCount: null,
    scope,
  });
}

function height(of: HeatGrid): number {
  return of.orientation === "hours-across" ? 44 + of.days.length * 40 : 24 * 14 + 44;
}
</script>

<Panel title={m.overview_heatmap()} follows="range">
  <QueryView state={heatmap} lines={6}>
    {#snippet children(_)}
      {#if grid}
        {@const shown = grid}
        <Chart
          option={option(shown)}
          label={m.overview_heatmap_label()}
          height={height(shown)}
          marks={{
            count: shown.cells.length,
            columns: shown.columns,
            describe: (index) => cellText(shown, index),
            onselect: (index) => select(shown, index),
          }}
        />
        <p class="mt-2 text-xs text-muted-foreground">{m.overview_heatmap_note()}</p>
        <ZoneNote />
      {/if}
    {/snippet}
  </QueryView>
</Panel>
