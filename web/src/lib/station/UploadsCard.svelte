<script lang="ts">
// Station › Storage and Sync: every attempt to upload a recording
// (`GET /sync/uploads`), newest first, 50 at a time, all of them or only the
// failed or the successful ones. The choice is in the address. The list is
// read when the page opens and when the choice changes, not on a timer: rows
// already read would move under the reader.
import { untrack } from "svelte";
import { oneOf, put } from "#lib/api/address.ts";
import { api, call, type Schemas } from "#lib/api/client.ts";
import { Listing } from "#lib/api/listing.svelte.ts";
import ListFooter from "#lib/components/ListFooter.svelte";
import Panel from "#lib/components/Panel.svelte";
import QueryView from "#lib/components/QueryView.svelte";
import SelectField from "#lib/components/SelectField.svelte";
import { m } from "#lib/paraglide/messages.js";
import { goto } from "$app/navigation";
import { page } from "$app/state";
import UploadRow from "./UploadRow.svelte";

const PAGE_SIZE = 50;

const SHOWN = ["all", "failed", "succeeded"] as const;
type Shown = (typeof SHOWN)[number];
const SHOWN_LABELS: Record<Shown, () => string> = {
  all: () => m.uploads_filter_all(),
  failed: () => m.uploads_filter_failed(),
  succeeded: () => m.uploads_filter_succeeded(),
};

const listing = new Listing<Schemas["Upload"]>();

let shown = $derived(oneOf(SHOWN, page.url.searchParams.get("uploads"), "all"));

function load(): void {
  const success = shown === "all" ? undefined : shown === "succeeded";
  void listing.load((cursor, signal) =>
    call(
      api.GET("/sync/uploads", {
        params: { query: { success, limit: PAGE_SIZE, cursor } },
        signal,
      }),
    ),
  );
}

$effect(() => {
  void shown;
  untrack(load);
});

// Leaving the page calls off the list's request still under way.
$effect(() => () => listing.abort());

function show(value: string): void {
  const params = new URLSearchParams(page.url.searchParams.toString());
  put(params, "uploads", value === "all" ? null : value);
  const search = params.toString();
  void goto(`${page.url.pathname}${search === "" ? "" : `?${search}`}`, { reset: false });
}
</script>

<Panel title={m.uploads_title()} class="lg:col-span-2">
  <div class="mb-3 max-w-xs">
    <SelectField
      label={m.uploads_filter()}
      value={shown}
      options={SHOWN.map((value) => ({ value, label: SHOWN_LABELS[value]() }))}
      onchange={show}
      testid="filter-uploads"
    />
  </div>
  <QueryView state={listing.state} lines={4}>
    {#snippet children(rows)}
      {#if rows.items.length === 0}
        <p class="text-sm text-muted-foreground" data-testid="uploads-none">
          {shown === "all" ? m.uploads_none() : m.uploads_none_filtered()}
        </p>
      {:else}
        <ul
          class="-mx-2 divide-y transition-opacity aria-busy:opacity-60"
          aria-busy={listing.busy}
          data-testid="uploads"
        >
          {#each rows.items as upload (upload.id)}
            <li><UploadRow {upload} /></li>
          {/each}
        </ul>
        <ListFooter {listing} shown={rows} failed={m.uploads_more_failed()} />
      {/if}
    {/snippet}
  </QueryView>
</Panel>
