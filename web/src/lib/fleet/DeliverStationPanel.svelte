<script lang="ts">
// Marking a `prepared` bench station as delivered (`PATCH /stations/{station_id}`
// with `{ lifecycle: "delivered" }`): shows non-blocking advisories beforehand
// (never reported, incomplete microphones, open critical alerts) and words the
// five-minute recent-report refusal cleanly.
import type { FleetSchemas } from "#lib/api/fleet.ts";
import Panel from "#lib/components/Panel.svelte";
import { Button } from "#lib/components/ui/button/index.ts";
import { m } from "#lib/paraglide/messages.js";
import {
  deliveryWarnings,
  deliveryWarningText,
  lifecycleActionError,
  updateFleetStationLifecycle,
} from "./lifecycle.ts";

let {
  station,
  ondelivered,
}: {
  station: FleetSchemas["FleetStation"];
  ondelivered: (updated: FleetSchemas["FleetStation"]) => void;
} = $props();

let delivering = $state(false);
let error = $state<string | null>(null);

let warnings = $derived(deliveryWarnings(station));
let targetStation = $derived(station.id);

$effect(() => {
  void targetStation;
  delivering = false;
  error = null;
});

async function deliver(): Promise<void> {
  if (delivering) return;
  const targetId = station.id;
  delivering = true;
  error = null;
  const result = await updateFleetStationLifecycle(targetId, "delivered");
  if (targetId !== station.id) return;
  delivering = false;
  if (result.kind === "ok") {
    ondelivered(result.data);
    return;
  }
  error = lifecycleActionError(result, "delivered");
}
</script>

<Panel title={m.fc_deliver_title()}>
  <div class="space-y-3" data-testid="fleet-deliver-panel">
    <p class="text-sm text-muted-foreground">{m.fc_deliver_intro()}</p>

    {#if warnings.length > 0}
      <div
        class="rounded-lg bg-warning-soft px-3.5 py-2.5 text-sm text-warning-text"
        data-testid="fleet-deliver-warnings"
      >
        <p class="font-medium">{m.fc_deliver_warn_heading()}</p>
        <ul class="mt-1 list-disc space-y-0.5 pl-5">
          {#each warnings as warning (warning.kind)}
            <li>{deliveryWarningText(warning)}</li>
          {/each}
        </ul>
      </div>
    {/if}

    {#if error}
      <p
        class="rounded-lg bg-danger-soft px-3.5 py-2.5 text-sm font-medium text-danger-text"
        role="alert"
        data-testid="fleet-deliver-error"
      >
        {error}
      </p>
    {/if}

    <div>
      <Button
        type="button"
        size="sm"
        disabled={delivering}
        onclick={deliver}
        data-testid="fleet-deliver-action"
      >
        {delivering ? m.fc_deliver_marking() : m.fc_deliver_action()}
      </Button>
    </div>
  </div>
</Panel>
