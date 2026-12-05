<script lang="ts">
// An hour or a day of one microphone in the inspector: how much of it was
// recorded, how many gaps it has, and *set as range*, which brings its
// recordings into the list.
import CalendarRange from "@lucide/svelte/icons/calendar-range";
import Facts from "#lib/components/Facts.svelte";
import { Button } from "#lib/components/ui/button/index.ts";
import { formatDuration } from "#lib/format/duration.ts";
import { formatNumber, formatPercent } from "#lib/format/number.ts";
import { formatWindow } from "#lib/format/time.ts";
import { i18n } from "#lib/i18n/locale.svelte.ts";
import { coverageStateLabel } from "#lib/labels.ts";
import { m } from "#lib/paraglide/messages.js";
import { range } from "#lib/range/range.svelte.ts";
import { selection } from "#lib/shell/selection.svelte.ts";
import { station } from "#lib/shell/station.svelte.ts";
import { type CoverageCell, coveragePercent } from "#lib/timeline/coverage.ts";

let { cell }: { cell: CoverageCell } = $props();

let percent = $derived(coveragePercent(cell));
</script>

<div class="space-y-4" data-testid="coverage-details">
  <div>
    <p class="text-sm text-muted-foreground">{m.period_title()}</p>
    <h3 class="num text-xl font-semibold">
      {formatWindow(cell.window.from, cell.window.to, i18n.locale, range.zone)}
    </h3>
  </div>
  <Facts
    rows={[
      { term: m.detection_microphone(), value: station.microphoneName(cell.microphoneId) },
      { term: m.coverage_state(), value: coverageStateLabel(cell.state) },
      {
        term: m.coverage_recorded_term(),
        value:
          percent === null
            ? null
            : m.coverage_recorded_of({
                recorded: formatDuration(cell.recordedS, i18n.locale),
                expected: formatDuration(cell.expectedS, i18n.locale),
                percent: formatPercent(percent, i18n.locale),
              }),
      },
      {
        term: m.coverage_gaps(),
        value: percent === null ? null : formatNumber(cell.gapCount, i18n.locale),
      },
    ]}
  />
  <Button
    variant="outline"
    class="w-full"
    onclick={() => {
      range.setWindow(cell.window);
      selection.clear();
    }}
  >
    <CalendarRange aria-hidden="true" />{m.period_set_range()}
  </Button>
</div>
