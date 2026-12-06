<script lang="ts" generics="T">
// The five states of one read (lib/api/query.svelte.ts) as a card shows them:
// the data through the `children` snippet, and a state a person can read for
// everything else. `unavailable` names what the station does not report yet.
// The words speak of the station; a page that reads another server (the
// Console, a fleet server) passes its own for every state but loading.
// Data that a read again could not renew stays readable under a quiet line:
// as of when, with the date once it is not today, and why; the line stays
// as long as the data is old. The snippet gets the mark too, so that the
// content can show what is no longer current as last reported.

import Clock from "@lucide/svelte/icons/clock";
import CloudOff from "@lucide/svelte/icons/cloud-off";
import Hourglass from "@lucide/svelte/icons/hourglass";
import Info from "@lucide/svelte/icons/info";
import TriangleAlert from "@lucide/svelte/icons/triangle-exclamation-point";
import type { Snippet } from "svelte";
import { isCalm, isTransient } from "#lib/api/client.ts";
import type { Problem } from "#lib/api/problem.ts";
import type { QueryState, Stale } from "#lib/api/query.svelte.ts";
import { formatDateTime, formatTime, sameDay } from "#lib/format/time.ts";
import { i18n, problemText as stationProblemText } from "#lib/i18n/locale.svelte.ts";
import { m } from "#lib/paraglide/messages.js";
import EmptyState from "./EmptyState.svelte";
import { pageZone } from "./zone.ts";

let {
  state: query,
  children,
  unavailable,
  unreachable = m.state_unreachable(),
  busy = m.state_busy(),
  problemText = stationProblemText,
  lines = 3,
}: {
  state: QueryState<T>;
  children: Snippet<[T, Stale | null]>;
  /** What the card says while the station does not offer the operation. */
  unavailable?: { title: string; text: string };
  /** What the card says while the server does not answer. */
  unreachable?: string;
  /** What the card says while the server is busy for a moment. */
  busy?: string;
  /** A problem's text for a person. */
  problemText?: (problem: Problem) => string;
  /** The height of the placeholder while loading, in lines. */
  lines?: number;
} = $props();

const zone = pageZone();

/** The quiet line over data that is no longer current. */
function staleText(stale: Stale): string {
  const now = new Date();
  const time = sameDay(stale.asOf, now, zone())
    ? formatTime(stale.asOf, i18n.locale, zone())
    : formatDateTime(stale.asOf, i18n.locale, zone());
  const { reason } = stale;
  const why =
    reason.kind === "unreachable"
      ? unreachable
      : isTransient(reason.problem)
        ? busy
        : problemText(reason.problem);
  return `${m.state_stale_as_of({ time })} · ${why}`;
}
</script>

{#if query.kind === "ok"}
  {#if query.stale}
    <p class="mb-2 flex items-start gap-2 text-xs text-muted-foreground" role="status" data-testid="query-stale">
      <Clock class="mt-0.5 size-3.5 shrink-0 text-warning-text" aria-hidden="true" />
      <span>{staleText(query.stale)}</span>
    </p>
  {/if}
  {@render children(query.data, query.stale ?? null)}
{:else if query.kind === "loading"}
  <div class="space-y-2" aria-busy="true" aria-label={m.state_loading()}>
    {#each { length: lines } as _, line (line)}
      <div class="h-4 animate-pulse rounded bg-muted" style:width="{90 - line * 15}%"></div>
    {/each}
  </div>
{:else if query.kind === "unavailable"}
  <EmptyState
    kind="unavailable"
    title={unavailable?.title ?? m.state_unavailable_title()}
    text={unavailable?.text ?? m.state_unavailable_text()}
  />
{:else if query.kind === "unreachable"}
  <div class="flex items-start gap-3 text-sm" role="alert">
    <CloudOff class="mt-0.5 size-4 shrink-0 text-warning-text" aria-hidden="true" />
    <p>{unreachable}</p>
  </div>
{:else if isTransient(query.problem)}
  <!-- Busy for a moment, not broken: no alert and no danger colour; the read
       asks again by itself (Query). -->
  <div class="flex items-start gap-3 text-sm" role="status" data-testid="query-busy">
    <Hourglass class="mt-0.5 size-4 shrink-0 text-muted-foreground" aria-hidden="true" />
    <p>{busy}</p>
  </div>
{:else if isCalm(query.problem)}
  <!-- A state of the station to tell, not a fault of this page: the database
       is of another schema version. Asking again does not help. -->
  <div class="flex items-start gap-3 text-sm" role="status" data-testid="query-calm">
    <Info class="mt-0.5 size-4 shrink-0 text-muted-foreground" aria-hidden="true" />
    <div class="min-w-0">
      <p>{problemText(query.problem)}</p>
      {#if query.problem.detail}<p class="text-muted-foreground">{query.problem.detail}</p>{/if}
    </div>
  </div>
{:else}
  <div class="flex items-start gap-3 text-sm" role="alert">
    <TriangleAlert class="mt-0.5 size-4 shrink-0 text-danger-text" aria-hidden="true" />
    <div class="min-w-0">
      <p>{problemText(query.problem)}</p>
      {#if query.problem.detail}<p class="text-muted-foreground">{query.problem.detail}</p>{/if}
    </div>
  </div>
{/if}
