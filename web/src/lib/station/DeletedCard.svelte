<script lang="ts">
// Station › Storage and Sync: the recordings whose audio the station deleted
// (`GET /recordings?deleted=only`), the latest deletion first, with when and
// by what. The entry of a recording stays; it opens in the inspector.
import { onMount } from "svelte";
import { api, call, type Schemas } from "#lib/api/client.ts";
import { Listing } from "#lib/api/listing.svelte.ts";
import ListFooter from "#lib/components/ListFooter.svelte";
import Panel from "#lib/components/Panel.svelte";
import QueryView from "#lib/components/QueryView.svelte";
import { m } from "#lib/paraglide/messages.js";
import RecordingRow from "#lib/timeline/RecordingRow.svelte";

const PAGE_SIZE = 20;

const listing = new Listing<Schemas["Recording"]>();

onMount(() => {
  void listing.load((cursor, signal) =>
    call(
      api.GET("/recordings", {
        params: { query: { deleted: "only", sort: "-deleted_at", limit: PAGE_SIZE, cursor } },
        signal,
      }),
    ),
  );
  return () => listing.abort();
});
</script>

<Panel title={m.deleted_title()} class="lg:col-span-2">
  <QueryView state={listing.state} lines={3}>
    {#snippet children(rows)}
      {#if rows.items.length === 0}
        <p class="text-sm text-muted-foreground" data-testid="deleted-none">{m.deleted_none()}</p>
      {:else}
        <ul class="-mx-2 divide-y" data-testid="deleted-recordings">
          {#each rows.items as recording (recording.id)}
            <li><RecordingRow {recording} deletion /></li>
          {/each}
        </ul>
        <ListFooter {listing} shown={rows} failed={m.deleted_more_failed()} />
      {/if}
    {/snippet}
  </QueryView>
</Panel>
