<script lang="ts" generics="T">
// The five states of one read (lib/api/query.svelte.ts) as a card shows them:
// the data through the `children` snippet, and a state a person can read for
// everything else. `unavailable` names what the station does not report yet.
import CloudOff from "@lucide/svelte/icons/cloud-off";
import Hourglass from "@lucide/svelte/icons/hourglass";
import Info from "@lucide/svelte/icons/info";
import TriangleAlert from "@lucide/svelte/icons/triangle-exclamation-point";
import type { Snippet } from "svelte";
import { isCalm, isTransient } from "#lib/api/client.ts";
import type { QueryState } from "#lib/api/query.svelte.ts";
import { problemText } from "#lib/i18n/locale.svelte.ts";
import { m } from "#lib/paraglide/messages.js";
import EmptyState from "./EmptyState.svelte";

let {
  state: query,
  children,
  unavailable,
  lines = 3,
}: {
  state: QueryState<T>;
  children: Snippet<[T]>;
  /** What the card says while the station does not offer the operation. */
  unavailable?: { title: string; text: string };
  /** The height of the placeholder while loading, in lines. */
  lines?: number;
} = $props();
</script>

{#if query.kind === "ok"}
  {@render children(query.data)}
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
    <p>{m.state_unreachable()}</p>
  </div>
{:else if isTransient(query.problem)}
  <!-- Busy for a moment, not broken: no alert and no danger colour; the read
       asks again by itself (Query). -->
  <div class="flex items-start gap-3 text-sm" role="status" data-testid="query-busy">
    <Hourglass class="mt-0.5 size-4 shrink-0 text-muted-foreground" aria-hidden="true" />
    <p>{m.state_busy()}</p>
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
