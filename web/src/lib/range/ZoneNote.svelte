<script lang="ts">
// Says in which time zone the page shows and buckets time, while that is not
// the station's own: the station reports a placeholder zone until its time
// zone is a setting, so the app uses the device's (range.svelte.ts,
// `displayZone`). Nothing is shown once the two agree.
import { m } from "#lib/paraglide/messages.js";
import { station } from "#lib/shell/station.svelte.ts";
import { range } from "./range.svelte.ts";

let stationZone = $derived(station.identity.data?.timezone ?? null);
</script>

{#if stationZone !== null && stationZone !== range.zone}
  <p class="text-xs text-muted-foreground" data-testid="zone-note">
    {m.range_zone_note({ zone: range.zone, station: stationZone })}
  </p>
{/if}
