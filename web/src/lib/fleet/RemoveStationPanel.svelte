<script lang="ts">
// Final typed-name confirmation panel shared by both removing a station
// (`DELETE /stations/{station_id}`) and retiring a station
// (`PATCH /stations/{station_id}` with `{ lifecycle: "retired" }`, ADR-0057 §2.7).
// One component handles both so typed-name confirmation, keyboard dismissal,
// busy guards, and refusal wording are never duplicated.
import { AlertDialog } from "bits-ui";
import type { FleetSchemas } from "#lib/api/fleet.ts";
import Panel from "#lib/components/Panel.svelte";
import { Button, buttonVariants } from "#lib/components/ui/button/index.ts";
import { m } from "#lib/paraglide/messages.js";
import { goto } from "$app/navigation";
import { lifecycleActionError, updateFleetStationLifecycle } from "./lifecycle.ts";
import {
  deleteFleetStation,
  matchesStationName,
  recordRemovedStation,
  removeStationError,
} from "./remove.ts";

let {
  stationId,
  stationName,
  mode = "remove",
  onretired,
}: {
  stationId: string;
  stationName: string;
  mode?: "remove" | "retire";
  onretired?: (updated: FleetSchemas["FleetStation"]) => void;
} = $props();

let dialogOpen = $state(false);
let typedName = $state("");
let busy = $state(false);
let error = $state<string | null>(null);

let nameMatches = $derived(matchesStationName(typedName, stationName));
let targetStation = $derived(stationId);
let prefix = $derived(mode === "retire" ? "fleet-retire" : "fleet-remove");

let copy = $derived(
  mode === "retire"
    ? {
        panelTitle: m.fc_retire_station_title(),
        intro: m.fc_retire_station_intro(),
        openAction: m.fc_retire_station_action(),
        dialogTitle: m.fc_retire_confirm_title({ station: stationName }),
        firstLine: m.fc_retire_confirm_effects({ station: stationName }),
        secondLine: m.fc_retire_confirm_name_kept(),
        busyLabel: m.fc_retire_retiring(),
        confirmAction: m.fc_retire_confirm_action(),
      }
    : {
        panelTitle: m.fc_remove_station_title(),
        intro: m.fc_remove_station_intro(),
        openAction: m.fc_remove_station_action(),
        dialogTitle: m.fc_remove_confirm_title({ station: stationName }),
        firstLine: m.fc_remove_confirm_server({ station: stationName }),
        secondLine: m.fc_remove_confirm_station(),
        busyLabel: m.fc_remove_removing(),
        confirmAction: m.fc_remove_confirm_action(),
      },
);

$effect(() => {
  // Reset transient state when switching stations so nothing leaks across routes.
  void targetStation;
  dialogOpen = false;
  typedName = "";
  busy = false;
  error = null;
});

function openDialog(): void {
  typedName = "";
  error = null;
  dialogOpen = true;
}

function closeDialog(): void {
  if (busy) return;
  dialogOpen = false;
  typedName = "";
}

async function confirmAction(event: SubmitEvent): Promise<void> {
  event.preventDefault();
  if (!nameMatches || busy) return;
  const targetId = stationId;
  const targetName = stationName;
  const currentMode = mode;
  busy = true;
  error = null;

  if (currentMode === "retire") {
    const result = await updateFleetStationLifecycle(targetId, "retired");
    if (targetId !== stationId) return;
    busy = false;
    dialogOpen = false;
    typedName = "";
    if (result.kind === "ok") {
      onretired?.(result.data);
      return;
    }
    error = lifecycleActionError(result, "retired");
    return;
  }

  const result = await deleteFleetStation(targetId);
  if (targetId !== stationId) return;
  busy = false;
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

<Panel title={copy.panelTitle}>
  <div class="space-y-3" data-testid="{prefix}-panel">
    <p class="text-sm text-muted-foreground">{copy.intro}</p>

    {#if error}
      <p
        class="rounded-lg bg-danger-soft px-3.5 py-2.5 text-sm font-medium text-danger-text"
        role="alert"
        data-testid="{prefix}-error"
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
        disabled={busy}
        onclick={openDialog}
        data-testid="{prefix}-open"
      >
        {copy.openAction}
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
      data-testid="{prefix}-dialog"
    >
      <AlertDialog.Title class="text-lg font-semibold">
        {copy.dialogTitle}
      </AlertDialog.Title>
      <AlertDialog.Description class="mt-2 space-y-2 text-sm text-muted-foreground">
        <span class="block">{copy.firstLine}</span>
        <span class="block">{copy.secondLine}</span>
      </AlertDialog.Description>

      <form class="mt-4 space-y-4" onsubmit={confirmAction}>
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
            disabled={busy}
            class="mt-1 block h-11 w-full rounded-md border border-input bg-background px-3 text-base disabled:opacity-60"
            data-testid="{prefix}-confirm-input"
          />
        </label>

        <div class="flex flex-wrap justify-end gap-2">
          <AlertDialog.Cancel
            type="button"
            class={buttonVariants({ variant: "outline" })}
            disabled={busy}
            data-testid="{prefix}-cancel"
          >
            {m.action_cancel()}
          </AlertDialog.Cancel>
          <Button
            type="submit"
            variant="destructive"
            class="bg-danger-soft text-danger-text hover:bg-danger-soft/80 dark:bg-danger-soft dark:hover:bg-danger-soft/80"
            disabled={!nameMatches || busy}
            data-testid="{prefix}-confirm"
          >
            {busy ? copy.busyLabel : copy.confirmAction}
          </Button>
        </div>
      </form>
    </AlertDialog.Content>
  </AlertDialog.Portal>
</AlertDialog.Root>
