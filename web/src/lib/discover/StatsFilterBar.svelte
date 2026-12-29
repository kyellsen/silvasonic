<script lang="ts">
// Shared microphone and minimum-confidence filter bar for Discover › Statistics
// and species pages. Keeps `?microphone=<id>` and `?confidence=<0.1..0.9>` in
// URL state beside range, group and analyzer; hides the microphone picker on a
// single-microphone station unless the URL names a microphone; shows an unknown
// microphone id in the URL as "Unknown microphone" with a clear action.
import TriangleAlert from "@lucide/svelte/icons/triangle-exclamation-point";
import type { Schemas } from "#lib/api/client.ts";
import type { QueryState } from "#lib/api/query.svelte.ts";
import SelectField from "#lib/components/SelectField.svelte";
import { Button } from "#lib/components/ui/button/index.ts";
import { m } from "#lib/paraglide/messages.js";
import { station } from "#lib/shell/station.svelte.ts";
import { goto } from "$app/navigation";
import { page } from "$app/state";
import { analyzerOf, type Group } from "./filters.ts";
import StatsFilterConfidence from "./StatsFilterConfidence.svelte";
import {
  microphoneFilterOptions,
  microphoneSelectValue,
  resolveMicrophone,
  showMicrophonePicker,
  statsConfidenceFloor,
  statsConfidenceOf,
  withStatsConfidence,
  withStatsMicrophone,
} from "./stats-filter.ts";

let {
  group = "all",
  analyzer = undefined,
  settings = null,
  microphones = station.microphones.state,
  class: className = "",
}: {
  group?: Group;
  /** Explicit analyzer filter; defaults to `?analyzer=` from the current URL. */
  analyzer?: Schemas["Analyzer"] | null;
  settings?: Schemas["Settings"] | null;
  /** Defaults to the station store; overrideable in unit rendering tests. */
  microphones?: QueryState<Schemas["MicrophonePage"]>;
  class?: string;
} = $props();

let microphoneItems = $derived(microphones.kind === "ok" ? microphones.data.items : []);
let microphoneChoice = $derived(resolveMicrophone(page.url.searchParams, microphones));
let showMic = $derived(showMicrophonePicker(microphoneItems, microphoneChoice));
let micOptions = $derived(
  microphoneFilterOptions(microphoneItems, microphoneChoice, m.sf_microphone_unknown()),
);
let micValue = $derived(microphoneSelectValue(microphoneChoice));

let effectiveAnalyzer = $derived(
  analyzer !== undefined ? analyzer : analyzerOf(page.url.searchParams),
);
let confidence = $derived(statsConfidenceOf(page.url.searchParams));
let floor = $derived(statsConfidenceFloor(settings, group, effectiveAnalyzer));

function navigate(nextParams: URLSearchParams): void {
  const search = nextParams.toString();
  void goto(`${page.url.pathname}${search === "" ? "" : `?${search}`}`, { reset: false });
}

function selectMicrophone(value: string): void {
  const next = value === "" ? null : value;
  navigate(withStatsMicrophone(page.url.searchParams, next));
}

function clearMicrophone(): void {
  navigate(withStatsMicrophone(page.url.searchParams, null));
}

function selectConfidence(value: number | null): void {
  navigate(withStatsConfidence(page.url.searchParams, value));
}
</script>

<div class="mb-5 min-w-0 space-y-3 {className}">
  <form
    aria-label={m.discover_filters()}
    class="grid grid-cols-1 items-end gap-3 sm:grid-cols-2 lg:grid-cols-3"
    onsubmit={(event) => event.preventDefault()}
    data-testid="stats-filters"
  >
    {#if showMic}
      <SelectField
        label={m.detection_microphone()}
        value={micValue}
        none={m.discover_microphone_all()}
        options={micOptions}
        onchange={selectMicrophone}
        testid="filter-microphone"
      />
    {/if}
    <div class="min-w-0 {showMic ? 'lg:col-span-2' : 'sm:col-span-2 lg:col-span-2'}">
      <StatsFilterConfidence
        value={confidence}
        {floor}
        onchange={selectConfidence}
        testid="filter-confidence"
      />
    </div>
  </form>

  {#if microphoneChoice.kind === "unknown"}
    <div
      role="status"
      class="flex min-w-0 flex-wrap items-center justify-between gap-2 rounded-lg bg-warning-soft px-3.5 py-2 text-sm text-warning-text"
      data-testid="stats-unknown-microphone"
    >
      <span class="flex min-w-0 items-start gap-2">
        <TriangleAlert class="mt-0.5 size-4 shrink-0" aria-hidden="true" />
        <span>{m.sf_microphone_unknown_note()}</span>
      </span>
      <Button
        variant="outline"
        size="sm"
        class="min-h-11"
        onclick={clearMicrophone}
        data-testid="stats-clear-microphone"
      >
        {m.sf_microphone_unknown_clear()}
      </Button>
    </div>
  {/if}
</div>
