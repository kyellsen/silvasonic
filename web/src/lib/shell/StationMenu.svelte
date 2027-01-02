<script lang="ts">
// The station in the header (web_interface_shell.md §2): its name with the
// status dot. The menu shows the address and three rows that link to their
// pages: recording, clock, upload queue. The dot is always paired with words.
import ChevronDown from "@lucide/svelte/icons/chevron-down";
import Clock from "@lucide/svelte/icons/clock";
import CloudUpload from "@lucide/svelte/icons/cloud-upload";
import Mic from "@lucide/svelte/icons/mic";
import StateDot from "#lib/components/StateDot.svelte";
import { buttonVariants } from "#lib/components/ui/button/index.ts";
import * as DropdownMenu from "#lib/components/ui/dropdown-menu/index.ts";
import {
  componentMessage,
  missingMicrophoneLabel,
  reportedLabel,
  syncStateLabel,
} from "#lib/labels.ts";
import { m } from "#lib/paraglide/messages.js";
import { range } from "#lib/range/range.svelte.ts";
import { goto } from "$app/navigation";
import { hasDisconnectedCapture } from "./dot.ts";
import { station } from "./station.svelte.ts";
import { dotLabel, dotTone } from "./status.ts";

let name = $derived(station.identity.data?.name ?? m.shell_station());
let status = $derived(station.status.data);
let sync = $derived(station.sync.data);
let statusPast = $derived(station.status.stale !== null);
let syncPast = $derived(station.sync.stale !== null);
</script>

<DropdownMenu.Root>
  <DropdownMenu.Trigger
    class={buttonVariants({ variant: "ghost", class: "min-w-0 px-2.5" })}
    aria-label={`${m.shell_station()}: ${name}, ${dotLabel(station.dot)}`}
    data-testid="station-menu"
  >
    <StateDot tone={dotTone(station.dot)} />
    <span class="max-w-[90px] truncate min-[1100px]:max-w-[220px]">{name}</span>
    <ChevronDown class="text-muted-foreground" aria-hidden="true" />
  </DropdownMenu.Trigger>
  <DropdownMenu.Content align="start" class="w-72">
    <DropdownMenu.Label>
      <span class="block truncate text-base font-semibold">{name}</span>
      <span class="block truncate text-xs font-normal text-muted-foreground">{location.host}</span>
    </DropdownMenu.Label>
    <DropdownMenu.Separator />
    <DropdownMenu.Item onSelect={() => goto(range.href("/station"))}>
      <Mic aria-hidden="true" />
      <span class="min-w-0">
        <span class="block">{m.status_recording()}</span>
        <span class="block text-xs text-muted-foreground">
          {#if status}
            {#if (status.recording.missing_count ?? 0) > 0}
              {#if status.recording.expected_count === 0 && status.recording.recording_count === 0}
                {#if hasDisconnectedCapture(status)}
                  {reportedLabel(
                    `${componentMessage("microphone_not_connected")} · ${missingMicrophoneLabel(status.recording.missing_count ?? 1)}`,
                    statusPast,
                  )} · {dotLabel(station.dot)}
                {:else}
                  {reportedLabel(
                    missingMicrophoneLabel(status.recording.missing_count ?? 1),
                    statusPast,
                  )} · {dotLabel(station.dot)}
                {/if}
              {:else}
                {reportedLabel(
                  `${m.status_recording_count({
                    recording: String(status.recording.recording_count),
                    expected: String(status.recording.expected_count),
                  })} · ${missingMicrophoneLabel(status.recording.missing_count ?? 1)}`,
                  statusPast,
                )} · {dotLabel(station.dot)}
              {/if}
            {:else}
              {reportedLabel(
                m.status_recording_count({
                  recording: String(status.recording.recording_count),
                  expected: String(status.recording.expected_count),
                }),
                statusPast,
              )} · {dotLabel(station.dot)}
            {/if}
          {:else}
            {m.status_not_reported()}
          {/if}
        </span>
      </span>
    </DropdownMenu.Item>
    <DropdownMenu.Item onSelect={() => goto(range.href("/station/diagnostics"))}>
      <Clock aria-hidden="true" />
      <span class="min-w-0">
        <span class="block">{m.status_clock()}</span>
        <span class="block text-xs text-muted-foreground">
          {#if status && status.clock.synced !== null}
            {reportedLabel(
              status.clock.synced ? m.status_clock_synced() : m.status_clock_unsynced(),
              statusPast,
            )}
          {:else}
            {m.status_not_reported()}
          {/if}
        </span>
      </span>
    </DropdownMenu.Item>
    <DropdownMenu.Item onSelect={() => goto(range.href("/station/storage"))}>
      <CloudUpload aria-hidden="true" />
      <span class="min-w-0">
        <span class="block">{m.status_upload()}</span>
        <span class="block text-xs text-muted-foreground">
          {#if sync}
            <!-- Without an archive nothing waits for one: the state says which it is. -->
            {reportedLabel(
              sync.pending_count === null
                ? syncStateLabel(sync.state)
                : m.status_upload_pending({ count: String(sync.pending_count) }),
              syncPast,
            )}
          {:else}
            {m.status_not_reported()}
          {/if}
        </span>
      </span>
    </DropdownMenu.Item>
  </DropdownMenu.Content>
</DropdownMenu.Root>
