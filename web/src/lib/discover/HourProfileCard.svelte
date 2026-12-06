<script lang="ts">
// Detections by hour of day, summed over the days of the range: the daily
// rhythm of a group at a glance, a dawn chorus for birds and a night for
// bats. Derived from the heat map's answer (`GET /stats/detections/heatmap`),
// so it asks the station nothing more. An hour of day spans every day of the
// range and is no window, so its bars open nothing.
import type { Schemas } from "#lib/api/client.ts";
import type { QueryState } from "#lib/api/query.svelte.ts";
import Chart from "#lib/charts/Chart.svelte";
import type { ChartOption } from "#lib/charts/echarts.ts";
import Panel from "#lib/components/Panel.svelte";
import QueryView from "#lib/components/QueryView.svelte";
import { formatNumber } from "#lib/format/number.ts";
import { i18n } from "#lib/i18n/locale.svelte.ts";
import { m } from "#lib/paraglide/messages.js";
import ZoneNote from "#lib/range/ZoneNote.svelte";
import { hourProfile } from "./stats.ts";

let { heatmap }: { heatmap: QueryState<Schemas["DetectionHeatmap"]> } = $props();

const HOURS = Array.from({ length: 24 }, (_, hour) => String(hour).padStart(2, "0"));

let hours = $derived(heatmap.kind === "ok" ? hourProfile(heatmap.data.items) : []);
let sum = $derived(hours.reduce((all, count) => all + count, 0));

let option = $derived<ChartOption>({
  animation: false,
  grid: { left: 4, right: 8, top: 12, bottom: 4, containLabel: true },
  tooltip: {
    trigger: "item",
    formatter: (params: { dataIndex: number }) =>
      m.discover_hour_mark({
        hour: HOURS[params.dataIndex] ?? "",
        count: formatNumber(hours[params.dataIndex] ?? 0, i18n.locale),
      }),
  },
  xAxis: { type: "category", data: HOURS, axisTick: { alignWithLabel: true } },
  yAxis: { type: "value", minInterval: 1 },
  series: [
    {
      type: "bar",
      name: m.overview_detections(),
      data: hours,
      barMaxWidth: 20,
      emphasis: { focus: "self" },
    },
  ],
});
</script>

<Panel title={m.discover_hours()} follows="range">
  <QueryView state={heatmap} lines={6}>
    {#snippet children(_)}
      {#if sum === 0}
        <p class="text-sm text-muted-foreground">{m.overview_timeline_none()}</p>
      {:else}
        <Chart {option} label={m.discover_hours_label()} height={220} />
        <ZoneNote />
      {/if}
    {/snippet}
  </QueryView>
</Panel>
