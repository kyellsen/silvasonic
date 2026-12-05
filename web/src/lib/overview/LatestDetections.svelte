<script lang="ts">
// The newest detections of the range, each a row that opens in the inspector.
import type { Schemas } from "#lib/api/client.ts";
import type { QueryState } from "#lib/api/query.svelte.ts";
import DetectionRow from "#lib/components/DetectionRow.svelte";
import Panel from "#lib/components/Panel.svelte";
import QueryView from "#lib/components/QueryView.svelte";
import { m } from "#lib/paraglide/messages.js";

let { detections }: { detections: QueryState<Schemas["DetectionPage"]> } = $props();
</script>

<Panel title={m.overview_latest()} follows="range">
  <QueryView state={detections} lines={5}>
    {#snippet children(page)}
      {#if page.items.length === 0}
        <p class="text-sm text-muted-foreground">{m.overview_latest_none()}</p>
      {:else}
        <ul class="-mx-2 divide-y" data-testid="latest-detections">
          {#each page.items as detection (detection.id)}
            <li><DetectionRow {detection} /></li>
          {/each}
        </ul>
      {/if}
    {/snippet}
  </QueryView>
</Panel>
