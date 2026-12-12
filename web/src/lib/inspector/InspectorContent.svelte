<script lang="ts">
// What the inspector holds (web_interface_shell.md §4): the selected thing,
// or, with nothing selected, what the current page lets the user select. It
// never shows filler. The same content fills the phone's bottom sheet.

import { m } from "#lib/paraglide/messages.js";
import { selectables } from "#lib/shell/nav.ts";
import { selection } from "#lib/shell/selection.svelte.ts";
import { page } from "$app/state";
import ComponentDetails from "./ComponentDetails.svelte";
import CoverageDetails from "./CoverageDetails.svelte";
import DetectionDetails from "./DetectionDetails.svelte";
import MicrophoneDetails from "./MicrophoneDetails.svelte";
import PeriodDetails from "./PeriodDetails.svelte";
import RecordingDetails from "./RecordingDetails.svelte";
import UploadDetails from "./UploadDetails.svelte";

let hints = $derived(selectables(page.url.pathname));
let selected = $derived(selection.current);
</script>

{#if selected === null}
  <div class="space-y-2 text-sm" data-testid="inspector-empty">
    <p class="font-medium">{m.inspector_nothing_selected()}</p>
    {#if hints.length === 0}
      <p class="text-muted-foreground">{m.inspector_nothing_selectable()}</p>
    {:else}
      <p class="text-muted-foreground">{m.inspector_selectable()}</p>
      <ul class="list-disc space-y-1 pl-5 text-muted-foreground">
        {#each hints as hint (hint)}
          <li>{hint}</li>
        {/each}
      </ul>
    {/if}
  </div>
{:else if selected.kind === "detection"}
  <DetectionDetails detection={selected.detection} />
{:else if selected.kind === "microphone"}
  <MicrophoneDetails microphone={selected.microphone} focusEdit={selected.focusEdit} />
{:else if selected.kind === "recording"}
  <RecordingDetails recording={selected.recording} />
{:else if selected.kind === "upload"}
  <UploadDetails upload={selected.upload} />
{:else if selected.kind === "component"}
  <ComponentDetails component={selected.component} />
{:else if selected.kind === "coverage"}
  <CoverageDetails cell={selected.cell} />
{:else}
  <PeriodDetails
    window={selected.window}
    detectionCount={selected.detectionCount}
    speciesCount={selected.speciesCount}
    scope={selected.scope}
  />
{/if}
