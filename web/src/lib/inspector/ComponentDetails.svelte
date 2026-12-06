<script lang="ts">
// A service of the station in the inspector: its state and what it reports,
// as of the latest status, and as last reported while the status could not
// be read again (under its quiet line) or lists it no longer (with a note):
// an old green is never shown. Load, restarts and log lines are not in the status;
// restarting is a write and waits for the API's writes.
import type { Schemas } from "#lib/api/client.ts";
import Facts from "#lib/components/Facts.svelte";
import StaleLine from "#lib/components/StaleLine.svelte";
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

/** The service in the newest status, or null where the status lists it no longer. */
let listed = $derived(
  station.status.data?.components.find((item) => item.id === component.id) ?? null,
);
/** The last version of the selected service seen in a status. */
let seen: Schemas["ComponentStatus"] | null = null;
/** As the newest status lists it; as last seen where it no longer does. */
let shown = $derived.by(() => {
  if (seen === null || seen.id !== component.id) seen = component;
  if (listed) seen = listed;
  return seen;
});
let stale = $derived(station.status.stale);
let past = $derived(stale !== null || listed === null);
</script>

<div class="space-y-4" data-testid="component-details">
  {#if stale || listed === null}
    <div>
      {#if stale}<StaleLine {stale} />{/if}
      {#if listed === null}
        <p class="text-xs text-muted-foreground" role="status" data-testid="not-listed">
          {m.state_not_listed()}
        </p>
      {/if}
    </div>
  {/if}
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
