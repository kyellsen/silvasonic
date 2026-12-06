<script lang="ts">
// A service of the station in the inspector: its state and what it reports,
// as of the latest status, and as last reported while the status could not
// be read again. Load, restarts and log lines are not in the status;
// restarting is a write and waits for the API's writes.
import type { Schemas } from "#lib/api/client.ts";
import Facts from "#lib/components/Facts.svelte";
import StateDot from "#lib/components/StateDot.svelte";
import { formatDateTimeFull } from "#lib/format/time.ts";
import { i18n } from "#lib/i18n/locale.svelte.ts";
import {
  componentKindLabel,
  componentMessage,
  componentStateLabel,
  reportedLabel,
} from "#lib/labels.ts";
import { m } from "#lib/paraglide/messages.js";
import { range } from "#lib/range/range.svelte.ts";
import { station } from "#lib/shell/station.svelte.ts";
import { componentName, componentTone } from "#lib/station/components.ts";

let { component }: { component: Schemas["ComponentStatus"] } = $props();

/** The service as the newest status lists it; the selected one where it no longer does. */
let shown = $derived(
  station.status.data?.components.find((item) => item.id === component.id) ?? component,
);
let past = $derived(station.status.stale !== null);
</script>

<div class="space-y-4" data-testid="component-details">
  <div>
    <h3 class="text-xl font-semibold">
      {componentName(shown, (id) => station.microphoneName(id))}
    </h3>
    <p class="flex items-center gap-2 text-muted-foreground">
      <StateDot tone={past ? "unknown" : componentTone(shown.state)} />
      {reportedLabel(componentStateLabel(shown.state), past)}
    </p>
  </div>
  {#if shown.message}
    <p class="rounded-lg bg-muted px-3 py-2 text-sm">{componentMessage(shown.message)}</p>
  {/if}
  <Facts
    rows={[
      { term: m.component_kind(), value: componentKindLabel(shown.kind) },
      { term: m.component_id(), value: shown.id, mono: true },
      {
        term: m.component_updated(),
        value: formatDateTimeFull(new Date(shown.updated_at), i18n.locale, range.zone),
      },
    ]}
  />
</div>
