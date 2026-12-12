<script lang="ts">
// An hour or a day of a chart in the inspector (web_interface_shell.md §4):
// its counts, and *set as range*.
import CalendarRange from "@lucide/svelte/icons/calendar-range";
import Facts from "#lib/components/Facts.svelte";
import { Button } from "#lib/components/ui/button/index.ts";
import { formatNumber } from "#lib/format/number.ts";
import { formatWindow } from "#lib/format/time.ts";
import { i18n } from "#lib/i18n/locale.svelte.ts";
import { m } from "#lib/paraglide/messages.js";
import { range } from "#lib/range/range.svelte.ts";
import type { TimeWindow } from "#lib/range/range.ts";
import { type PeriodScope, selection } from "#lib/shell/selection.svelte.ts";

let {
  window,
  detectionCount,
  speciesCount,
  scope,
}: {
  window: TimeWindow;
  detectionCount: number;
  speciesCount: number | null;
  /** What the counts cover, where the page narrows them. */
  scope?: PeriodScope | PeriodScope[];
} = $props();

let scopes = $derived(Array.isArray(scope) ? scope : scope ? [scope] : []);
</script>

<div class="space-y-4" data-testid="period-details">
  <div>
    <p class="text-sm text-muted-foreground">{m.period_title()}</p>
    <h3 class="num text-xl font-semibold">
      {formatWindow(window.from, window.to, i18n.locale, range.zone)}
    </h3>
  </div>
  <Facts
    rows={[
      ...scopes,
      { term: m.overview_detections(), value: formatNumber(detectionCount, i18n.locale) },
      {
        term: m.overview_species(),
        value: speciesCount === null ? null : formatNumber(speciesCount, i18n.locale),
      },
    ]}
  />
  <Button
    variant="outline"
    class="w-full"
    onclick={() => {
      range.setWindow(window);
      selection.clear();
    }}
  >
    <CalendarRange aria-hidden="true" />{m.period_set_range()}
  </Button>
</div>
