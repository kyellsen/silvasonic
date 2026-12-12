<script lang="ts">
// Shared analyzer picker for Statistics, Overview, and species pages.
// Keeps the chosen analyzer in URL state (`?analyzer=<id>`, omitted for all)
// and stays hidden when the station has at most one analyzer.
import { untrack } from "svelte";
import type { Schemas } from "#lib/api/client.ts";
import SelectField from "#lib/components/SelectField.svelte";
import { analyzerLabel } from "#lib/labels.ts";
import { m } from "#lib/paraglide/messages.js";
import { station } from "#lib/shell/station.svelte.ts";
import { goto } from "$app/navigation";
import { page } from "$app/state";
import { stationAnalyzers } from "./analyzers.svelte.ts";
import { analyzerOf, withAnalyzer } from "./filters.ts";

let { class: className = "" }: { class?: string } = $props();

$effect(() => {
  void station.info.data?.capabilities;
  untrack(() => {
    void stationAnalyzers.ensure();
  });
});

let analyzers = $derived(stationAnalyzers.list(station.info.data?.capabilities));
let chosen = $derived(analyzerOf(page.url.searchParams));
let options = $derived.by(() => {
  const base = analyzers.map((id) => ({ value: id, label: analyzerLabel(id) }));
  if (chosen !== null && !base.some((option) => option.value === chosen)) {
    return [{ value: chosen, label: analyzerLabel(chosen) }, ...base];
  }
  return base;
});

function select(value: string): void {
  const next = value === "" ? null : (value as Schemas["Analyzer"]);
  const search = withAnalyzer(page.url.searchParams, next).toString();
  void goto(`${page.url.pathname}${search === "" ? "" : `?${search}`}`, { reset: false });
}
</script>

{#if analyzers.length > 1}
  <div class="max-w-xs {className}" data-testid="analyzer-filter">
    <SelectField
      label={m.discover_analyzer()}
      value={chosen ?? ""}
      none={m.discover_analyzer_all()}
      {options}
      onchange={select}
      testid="filter-analyzer"
    />
  </div>
{/if}
