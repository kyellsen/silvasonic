<script lang="ts">
// Says in which time zone the page shows and buckets time, where a reader
// could take it for another one (range.svelte.ts, `zone`): the device's while
// the station has none set, the station's when the device is somewhere else.
// Nothing is shown while the two agree.
import { m } from "#lib/paraglide/messages.js";
import { station } from "#lib/shell/station.svelte.ts";
import { DEVICE_ZONE, range } from "./range.svelte.ts";

let identity = $derived(station.identity.data);
</script>

{#if identity}
  {#if identity.timezone === null}
    <p class="text-xs text-muted-foreground" data-testid="zone-note">
      {m.range_zone_device({ zone: range.zone })}
    </p>
  {:else if range.zone !== DEVICE_ZONE}
    <p class="text-xs text-muted-foreground" data-testid="zone-note">
      {m.range_zone_station({ zone: range.zone })}
    </p>
  {/if}
{/if}
