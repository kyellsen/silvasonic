<script lang="ts">
// How sure the analyzers were: the detections of the range per tenth of
// confidence (`GET /stats/detections/confidence`), from the hourly counts.
// The station stores no detection below an analyzer's least confidence, so
// the tenths below it stay empty and the shape above it is what can be read;
// the note says so. The bars open nothing.
import type { Schemas } from "#lib/api/client.ts";
import type { QueryState } from "#lib/api/query.svelte.ts";
import Chart from "#lib/charts/Chart.svelte";
import type { ChartOption } from "#lib/charts/echarts.ts";
import Panel from "#lib/components/Panel.svelte";
import QueryView from "#lib/components/QueryView.svelte";
import { formatConfidence, formatNumber } from "#lib/format/number.ts";
import { i18n } from "#lib/i18n/locale.svelte.ts";
import { m } from "#lib/paraglide/messages.js";
import { total } from "./stats.ts";

let { confidence }: { confidence: QueryState<Schemas["DetectionConfidence"]> } = $props();

let bands = $derived(confidence.kind === "ok" ? confidence.data.items : []);

function bandText(index: number): string {
  const band = bands[index];
  if (!band) return "";
  return m.discover_confidence_mark({
    lower: formatConfidence(band.confidence_from, i18n.locale),
    upper: formatConfidence(band.confidence_to, i18n.locale),
    count: formatNumber(band.detection_count, i18n.locale),
  });
}

let option = $derived<ChartOption>({
  animation: false,
  grid: { left: 4, right: 8, top: 12, bottom: 4, containLabel: true },
  tooltip: {
    trigger: "item",
    formatter: (params: { dataIndex: number }) => bandText(params.dataIndex),
  },
  xAxis: {
    type: "category",
    data: bands.map((band) => formatConfidence(band.confidence_from, i18n.locale)),
    axisTick: { alignWithLabel: true },
  },
  yAxis: { type: "value", minInterval: 1 },
  series: [
    {
      type: "bar",
      name: m.overview_detections(),
      data: bands.map((band) => band.detection_count),
      barMaxWidth: 28,
      emphasis: { focus: "self" },
    },
  ],
});
</script>

<Panel title={m.discover_confidence_title()} follows="range">
  <QueryView state={confidence} lines={6}>
    {#snippet children(data)}
      {#if total(data.items) === 0}
        <p class="text-sm text-muted-foreground">{m.overview_timeline_none()}</p>
      {:else}
        <Chart {option} label={m.discover_confidence_label()} height={220} />
        <p class="mt-2 text-xs text-muted-foreground">{m.discover_confidence_note()}</p>
      {/if}
    {/snippet}
  </QueryView>
</Panel>
