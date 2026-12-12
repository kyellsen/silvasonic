<script lang="ts">
// Station › Microphones: every microphone the station has seen, as cards.
// Selecting a card opens it in the inspector; users with operator access also
// get an Edit control that opens and focuses the existing inspector form.
// When the station knows more than one microphone, the page can be narrowed by
// `connection_state` via `GET /microphones?connection_state=...`.
import { untrack } from "svelte";
import { api, call, type Schemas } from "#lib/api/client.ts";
import { Query } from "#lib/api/query.svelte.ts";
import { auth } from "#lib/auth/session.svelte.ts";
import QueryView from "#lib/components/QueryView.svelte";
import SelectField from "#lib/components/SelectField.svelte";
import { connectionLabel } from "#lib/labels.ts";
import { m } from "#lib/paraglide/messages.js";
import { range } from "#lib/range/range.svelte.ts";
import { selection } from "#lib/shell/selection.svelte.ts";
import { REFRESH_MS, station } from "#lib/shell/station.svelte.ts";
import MicrophoneCard from "#lib/station/MicrophoneCard.svelte";
import {
  CONNECTION_FILTERS,
  type ConnectionFilter,
  connectionFilterOf,
  connectionStateParam,
  shouldShowConnectionFilter,
  withConnectionFilter,
} from "#lib/station/microphone-filter.ts";
import { goto } from "$app/navigation";
import { page } from "$app/state";

const filtered = new Query<Schemas["MicrophonePage"]>({ within: REFRESH_MS });
let editToken = 0;

let writable = $derived(auth.can("operator"));
let filter = $derived(connectionFilterOf(page.url.searchParams));
let totalCount = $derived(station.microphones.data?.items.length ?? 0);
let showFilter = $derived(shouldShowConnectionFilter(totalCount, filter));

let filterOptions = $derived(
  CONNECTION_FILTERS.map((value) => ({
    value,
    label: value === "all" ? m.microphones_filter_all() : connectionLabel(value),
  })),
);

function setFilter(value: string): void {
  const next = value as ConnectionFilter;
  const search = withConnectionFilter(page.url.searchParams, next).toString();
  void goto(`${page.url.pathname}${search === "" ? "" : `?${search}`}`, { reset: false });
}

$effect(() => {
  const connection_state = connectionStateParam(filter);
  if (connection_state === undefined) {
    untrack(() => filtered.abort());
    return;
  }
  const request = (signal: AbortSignal) =>
    call(api.GET("/microphones", { params: { query: { connection_state } }, signal }));
  untrack(() => {
    void filtered.load(request);
  });
  const timer = setInterval(() => {
    if (document.visibilityState === "visible") void filtered.refresh(request);
  }, REFRESH_MS);
  return () => {
    clearInterval(timer);
    filtered.abort();
  };
});

// Keep filtered cards synchronized with edits saved through the inspector form.
let listedState = $derived.by(() => {
  if (filter === "all") return station.microphones.state;
  const state = filtered.state;
  const allItems = station.microphones.data?.items;
  if (state.kind !== "ok" || !allItems) return state;
  const byId = new Map(allItems.map((item) => [item.id, item]));
  return {
    ...state,
    data: {
      ...state.data,
      items: state.data.items.map((item) => byId.get(item.id) ?? item),
    },
  };
});

function editMicrophone(microphone: Schemas["Microphone"]): void {
  selection.open({ kind: "microphone", microphone, focusEdit: ++editToken });
}
</script>

{#if showFilter}
  <div class="mb-4 max-w-xs" data-testid="microphones-filter">
    <SelectField
      label={m.microphones_filter()}
      value={filter}
      options={filterOptions}
      onchange={setFilter}
      testid="filter-connection"
    />
  </div>
{/if}

<QueryView state={listedState} lines={4}>
  {#snippet children(listed, stale)}
    {#if listed.items.length === 0}
      <p class="text-muted-foreground" data-testid="microphones-none">
        {filter === "all" ? m.microphones_none() : m.microphones_none_filtered()}
      </p>
    {:else}
      <ul class="grid gap-3.5 md:grid-cols-2" data-testid="microphones">
        {#each listed.items as microphone (microphone.id)}
          <li>
            <MicrophoneCard
              {microphone}
              now={range.now}
              selected={selection.key === `microphone:${microphone.id}`}
              past={stale !== null}
              editable={writable}
              onselect={() => selection.select({ kind: "microphone", microphone })}
              onedit={() => editMicrophone(microphone)}
            />
          </li>
        {/each}
      </ul>
    {/if}
  {/snippet}
</QueryView>
