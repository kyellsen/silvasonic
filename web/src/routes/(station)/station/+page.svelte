<script lang="ts">
// Station › Microphones: every microphone the station has seen, as cards
// that show state only. Selecting one opens it in the inspector.
import QueryView from "#lib/components/QueryView.svelte";
import { m } from "#lib/paraglide/messages.js";
import { range } from "#lib/range/range.svelte.ts";
import { selection } from "#lib/shell/selection.svelte.ts";
import { station } from "#lib/shell/station.svelte.ts";
import MicrophoneCard from "#lib/station/MicrophoneCard.svelte";
</script>

<QueryView state={station.microphones.state} lines={4}>
  {#snippet children(page, stale)}
    {#if page.items.length === 0}
      <p class="text-muted-foreground">{m.microphones_none()}</p>
    {:else}
      <ul class="grid gap-3.5 md:grid-cols-2" data-testid="microphones">
        {#each page.items as microphone (microphone.id)}
          <li>
            <MicrophoneCard
              {microphone}
              now={range.now}
              selected={selection.key === `microphone:${microphone.id}`}
              past={stale !== null}
              onselect={() => selection.select({ kind: "microphone", microphone })}
            />
          </li>
        {/each}
      </ul>
    {/if}
  {/snippet}
</QueryView>
