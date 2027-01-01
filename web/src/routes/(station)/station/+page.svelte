<script lang="ts">
// Station › Microphones: every microphone the station has seen, as cards.
// Selecting a card opens it in the inspector; users with operator access also
// get an Edit control that opens and focuses the existing inspector form.
// When the station knows more than one microphone, the page can be narrowed by
// `connection_state`, and whenever any microphone is not enrolled, also by
// `enrollment_state`, via `GET /microphones`.
import { untrack } from "svelte";
import { api, call, type Schemas } from "#lib/api/client.ts";
import { Query } from "#lib/api/query.svelte.ts";
import { auth } from "#lib/auth/session.svelte.ts";
import QueryView from "#lib/components/QueryView.svelte";
import SelectField from "#lib/components/SelectField.svelte";
import {
  connectionLabel,
  enrollmentLabel,
  missingMicrophoneAction,
  missingMicrophoneLabel,
  reportedLabel,
} from "#lib/labels.ts";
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
  ENROLLMENT_FILTERS,
  type EnrollmentFilter,
  enrollmentFilterOf,
  enrollmentStateParam,
  shouldShowConnectionFilter,
  shouldShowEnrollmentFilter,
  withConnectionFilter,
  withEnrollmentFilter,
} from "#lib/station/microphone-filter.ts";
import { goto } from "$app/navigation";
import { page } from "$app/state";

const filtered = new Query<Schemas["MicrophonePage"]>({ within: REFRESH_MS });
let editToken = 0;

let writable = $derived(auth.can("operator"));
let connectionFilter = $derived(connectionFilterOf(page.url.searchParams));
let enrollmentFilter = $derived(enrollmentFilterOf(page.url.searchParams));
let allMicrophones = $derived(station.microphones.data?.items ?? []);
let missingCount = $derived(station.status.data?.recording.missing_count ?? 0);
let statusPast = $derived(station.status.stale !== null);
let showConnection = $derived(shouldShowConnectionFilter(allMicrophones.length, connectionFilter));
let showEnrollment = $derived(shouldShowEnrollmentFilter(allMicrophones, enrollmentFilter));
let hasFilter = $derived(connectionFilter !== "all" || enrollmentFilter !== "all");

let connectionOptions = $derived(
  CONNECTION_FILTERS.map((value) => ({
    value,
    label: value === "all" ? m.microphones_filter_all() : connectionLabel(value),
  })),
);

let enrollmentOptions = $derived(
  ENROLLMENT_FILTERS.map((value) => ({
    value,
    label: value === "all" ? m.sd_enrollment_filter_all() : enrollmentLabel(value),
  })),
);

function navigateWith(params: URLSearchParams): void {
  const search = params.toString();
  void goto(`${page.url.pathname}${search === "" ? "" : `?${search}`}`, { reset: false });
}

function setConnectionFilter(value: string): void {
  navigateWith(withConnectionFilter(page.url.searchParams, value as ConnectionFilter));
}

function setEnrollmentFilter(value: string): void {
  navigateWith(withEnrollmentFilter(page.url.searchParams, value as EnrollmentFilter));
}

$effect(() => {
  const connection_state = connectionStateParam(connectionFilter);
  const enrollment_state = enrollmentStateParam(enrollmentFilter);
  if (connection_state === undefined && enrollment_state === undefined) {
    untrack(() => filtered.abort());
    return;
  }
  const query = {
    ...(connection_state !== undefined ? { connection_state } : {}),
    ...(enrollment_state !== undefined ? { enrollment_state } : {}),
  };
  const request = (signal: AbortSignal) =>
    call(api.GET("/microphones", { params: { query }, signal }));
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
  if (!hasFilter) return station.microphones.state;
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

{#if showConnection || showEnrollment}
  <div
    class="mb-4 grid gap-3 {showConnection && showEnrollment ? 'max-w-xl sm:grid-cols-2' : 'max-w-xs'}"
    data-testid="microphones-filter"
  >
    {#if showConnection}
      <SelectField
        label={m.microphones_filter()}
        value={connectionFilter}
        options={connectionOptions}
        onchange={setConnectionFilter}
        testid="filter-connection"
      />
    {/if}
    {#if showEnrollment}
      <SelectField
        label={m.microphone_enrollment()}
        value={enrollmentFilter}
        options={enrollmentOptions}
        onchange={setEnrollmentFilter}
        testid="filter-enrollment"
      />
    {/if}
  </div>
{/if}

<QueryView state={listedState} lines={4}>
  {#snippet children(listed, stale)}
    {#if listed.items.length === 0}
      {#if !hasFilter && missingCount > 0}
        <div
          class="rounded-lg px-3.5 py-2.5 text-sm {statusPast
            ? 'bg-muted text-muted-foreground'
            : 'bg-warning-soft text-warning-text'}"
          data-testid="microphones-none"
          data-microphone-missing={missingCount}
        >
          <p class="font-medium">{reportedLabel(missingMicrophoneLabel(missingCount), statusPast)}</p>
          <p class="mt-0.5">{missingMicrophoneAction(missingCount)}</p>
        </div>
      {:else}
        <p class="text-muted-foreground" data-testid="microphones-none">
          {!hasFilter ? m.microphones_none() : m.microphones_none_filtered()}
        </p>
      {/if}
    {:else}
      {#if missingCount > 0}
        <div
          class="mb-4 rounded-lg px-3.5 py-2.5 text-sm {statusPast
            ? 'bg-muted text-muted-foreground'
            : 'bg-warning-soft text-warning-text'}"
          data-testid="microphone-missing-notice"
          data-microphone-missing={missingCount}
        >
          <p class="font-medium">{reportedLabel(missingMicrophoneLabel(missingCount), statusPast)}</p>
          <p class="mt-0.5">{missingMicrophoneAction(missingCount)}</p>
        </div>
      {/if}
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
