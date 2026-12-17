<script lang="ts">
// Removing a station from the fleet server (`DELETE /stations/{station_id}`):
// asks for confirmation with a dialog that names the station, explains what is
// removed on the server and what stays untouched on the station itself, and
// requires typing the station's name before sending the request.
import { AlertDialog } from "bits-ui";
import Panel from "#lib/components/Panel.svelte";
import { Button, buttonVariants } from "#lib/components/ui/button/index.ts";
import { m } from "#lib/paraglide/messages.js";
import { goto } from "$app/navigation";
import {
  deleteFleetStation,
  matchesStationName,
  recordRemovedStation,
  removeStationError,
} from "./remove.ts";

let {
  stationId,
  stationName,
}: {
  stationId: string;
  stationName: string;
} = $props();

let dialogOpen = $state(false);
let typedName = $state("");
let removing = $state(false);
let error = $state<string | null>(null);

let nameMatches = $derived(matchesStationName(typedName, stationName));
let targetStation = $derived(stationId);

$effect(() => {
  // Reset transient state when switching stations so nothing leaks across routes.
  void targetStation;
  dialogOpen = false;
  typedName = "";
  removing = false;
  error = null;
});

function openDialog(): void {
  typedName = "";
  error = null;
  dialogOpen = true;
}

function closeDialog(): void {
  if (removing) return;
  dialogOpen = false;
  typedName = "";
}

async function confirmRemove(event: SubmitEvent): Promise<void> {
  event.preventDefault();
  if (!nameMatches || removing) return;
  const targetId = stationId;
  const targetName = stationName;
  removing = true;
  error = null;
  const result = await deleteFleetStation(targetId);
  if (targetId !== stationId) return;
  removing = false;
  dialogOpen = false;
  typedName = "";

  if (result.kind === "ok") {
    recordRemovedStation(targetName);
    await goto("/stations");
    return;
  }
  error = removeStationError(result);
}
</script>

<Panel title={m.fc_remove_station_title()}>
  <div class="space-y-3" data-testid="fleet-remove-panel">
    <p class="text-sm text-muted-foreground">{m.fc_remove_station_intro()}</p>

    {#if error}
      <p
        class="rounded-lg bg-danger-soft px-3.5 py-2.5 text-sm font-medium text-danger-text"
        role="alert"
        data-testid="fleet-remove-error"
      >
        {error}
      </p>
    {/if}

    <div>
      <Button
        type="button"
        variant="destructive"
        size="sm"
        class="bg-danger-soft text-danger-text hover:bg-danger-soft/80 dark:bg-danger-soft dark:hover:bg-danger-soft/80"
        disabled={removing}
        onclick={openDialog}
        data-testid="fleet-remove-open"
      >
        {m.fc_remove_station_action()}
      </Button>
    </div>
  </div>
</Panel>

<AlertDialog.Root
  open={dialogOpen}
  onOpenChange={(next) => {
    if (!next) closeDialog();
  }}
>
  <AlertDialog.Portal>
    <AlertDialog.Overlay class="fixed inset-0 z-40 bg-foreground/30" />
    <AlertDialog.Content
      class="fixed top-1/2 left-1/2 z-50 w-[min(32rem,calc(100vw-2rem))] -translate-x-1/2 -translate-y-1/2 rounded-xl bg-card p-5 text-card-foreground shadow-lg ring-1 ring-foreground/10"
      data-testid="fleet-remove-dialog"
    >
      <AlertDialog.Title class="text-lg font-semibold">
        {m.fc_remove_confirm_title({ station: stationName })}
      </AlertDialog.Title>
      <AlertDialog.Description class="mt-2 space-y-2 text-sm text-muted-foreground">
        <span class="block">{m.fc_remove_confirm_server({ station: stationName })}</span>
        <span class="block">{m.fc_remove_confirm_station()}</span>
      </AlertDialog.Description>

      <form class="mt-4 space-y-4" onsubmit={confirmRemove}>
        <label class="block text-sm">
          <span class="text-muted-foreground">
            {m.fc_remove_confirm_input_label({ station: stationName })}
          </span>
          <input
            type="text"
            bind:value={typedName}
            autocomplete="off"
            autocapitalize="none"
            spellcheck={false}
            disabled={removing}
            class="mt-1 block h-11 w-full rounded-md border border-input bg-background px-3 text-base disabled:opacity-60"
            data-testid="fleet-remove-confirm-input"
          />
        </label>

        <div class="flex flex-wrap justify-end gap-2">
          <AlertDialog.Cancel
            type="button"
            class={buttonVariants({ variant: "outline" })}
            disabled={removing}
            data-testid="fleet-remove-cancel"
          >
            {m.action_cancel()}
          </AlertDialog.Cancel>
          <Button
            type="submit"
            variant="destructive"
            class="bg-danger-soft text-danger-text hover:bg-danger-soft/80 dark:bg-danger-soft dark:hover:bg-danger-soft/80"
            disabled={!nameMatches || removing}
            data-testid="fleet-remove-confirm"
          >
            {removing ? m.fc_remove_removing() : m.fc_remove_confirm_action()}
          </Button>
        </div>
      </form>
    </AlertDialog.Content>
  </AlertDialog.Portal>
</AlertDialog.Root>
