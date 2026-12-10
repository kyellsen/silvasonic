<script lang="ts">
// Admin Audit Log Viewer (`GET /audit-log`): filterable by action prefix,
// actor ID, and time bounds, with cursor pagination via `Listing` + `ListFooter`.
import { onMount } from "svelte";
import { api, call, type Schemas } from "#lib/api/client.ts";
import { Listing } from "#lib/api/listing.svelte.ts";
import { auth } from "#lib/auth/session.svelte.ts";
import ListFooter from "#lib/components/ListFooter.svelte";
import PageHead from "#lib/components/PageHead.svelte";
import Panel from "#lib/components/Panel.svelte";
import QueryView from "#lib/components/QueryView.svelte";
import { Button } from "#lib/components/ui/button/index.ts";
import { formatDateTimeFull } from "#lib/format/time.ts";
import { i18n } from "#lib/i18n/locale.svelte.ts";
import { m } from "#lib/paraglide/messages.js";
import { range } from "#lib/range/range.svelte.ts";

const INPUT =
  "mt-1 block h-10 w-full rounded-md border border-input bg-background px-3 text-sm disabled:opacity-60";

const entries = new Listing<Schemas["AuditEntry"]>();

let actionFilter = $state("");
let actorFilter = $state("");
let fromFilter = $state("");
let toFilter = $state("");

let isAdmin = $derived(auth.hasRole("admin"));
let filtered = $derived(
  Boolean(actionFilter.trim() || actorFilter.trim() || fromFilter || toFilter),
);

function toIsoOrUndefined(localValue: string): string | undefined {
  if (!localValue) return undefined;
  const parsed = new Date(localValue);
  return Number.isNaN(parsed.getTime()) ? undefined : parsed.toISOString();
}

function loadAudit(): void {
  if (!isAdmin) return;
  const action = actionFilter.trim() || undefined;
  const actor_id = actorFilter.trim() || undefined;
  const from = toIsoOrUndefined(fromFilter);
  const to = toIsoOrUndefined(toFilter);

  void entries.load((cursor, signal) =>
    call(
      api.GET("/audit-log", {
        params: {
          query: {
            ...(action ? { action } : {}),
            ...(actor_id ? { actor_id } : {}),
            ...(from ? { from } : {}),
            ...(to ? { to } : {}),
            ...(cursor ? { cursor } : {}),
          },
        },
        signal,
      }),
    ),
  );
}

onMount(() => {
  loadAudit();
  return () => entries.abort();
});

function applyFilters(event: SubmitEvent): void {
  event.preventDefault();
  loadAudit();
}

function resetFilters(): void {
  actionFilter = "";
  actorFilter = "";
  fromFilter = "";
  toFilter = "";
  loadAudit();
}

function actorTypeLabel(type: Schemas["AuditEntry"]["actor"]["type"]): string {
  switch (type) {
    case "user":
      return m.audit_actor_type_user();
    case "token":
      return m.audit_actor_type_token();
    case "system":
      return m.audit_actor_type_system();
    case "fleet":
      return m.audit_actor_type_fleet();
  }
}

function outcomeLabel(outcome: Schemas["AuditEntry"]["outcome"]): string {
  switch (outcome) {
    case "success":
      return m.audit_outcome_success();
    case "denied":
      return m.audit_outcome_denied();
    case "failed":
      return m.audit_outcome_failed();
  }
}

function outcomeClass(outcome: Schemas["AuditEntry"]["outcome"]): string {
  switch (outcome) {
    case "success":
      return "bg-area-soft text-area-text";
    case "denied":
      return "bg-warning-soft text-warning-text";
    case "failed":
      return "bg-danger-soft text-danger-text";
  }
}
</script>

<PageHead title={m.audit_title()} />

{#if !isAdmin}
  <Panel title={m.audit_title()}>
    <p class="text-sm text-muted-foreground" role="status" data-testid="audit-forbidden">
      {m.auth_admin_required()}
    </p>
  </Panel>
{:else}
  <div class="grid max-w-5xl gap-3.5" data-testid="audit-page">
    <Panel title={m.audit_filters()}>
      <form class="space-y-3" onsubmit={applyFilters} data-testid="audit-filter-form">
        <div class="grid gap-3 sm:grid-cols-2 lg:grid-cols-4">
          <label class="block text-sm">
            <span class="text-muted-foreground">{m.audit_action()}</span>
            <input
              type="text"
              bind:value={actionFilter}
              placeholder={m.audit_action_placeholder()}
              class="{INPUT} font-mono"
              data-testid="audit-filter-action"
            />
          </label>
          <label class="block text-sm">
            <span class="text-muted-foreground">{m.audit_actor_id()}</span>
            <input
              type="text"
              bind:value={actorFilter}
              placeholder={m.audit_actor_id_placeholder()}
              class="{INPUT} font-mono"
              data-testid="audit-filter-actor"
            />
          </label>
          <label class="block text-sm">
            <span class="text-muted-foreground">{m.audit_from()}</span>
            <input
              type="datetime-local"
              bind:value={fromFilter}
              class={INPUT}
              data-testid="audit-filter-from"
            />
          </label>
          <label class="block text-sm">
            <span class="text-muted-foreground">{m.audit_to()}</span>
            <input
              type="datetime-local"
              bind:value={toFilter}
              class={INPUT}
              data-testid="audit-filter-to"
            />
          </label>
        </div>

        <div class="flex flex-wrap justify-end gap-2">
          {#if filtered}
            <Button
              type="button"
              variant="ghost"
              size="sm"
              onclick={resetFilters}
              data-testid="audit-filter-reset"
            >
              {m.audit_reset()}
            </Button>
          {/if}
          <Button type="submit" size="sm" data-testid="audit-filter-apply">
            {m.audit_apply()}
          </Button>
        </div>
      </form>
    </Panel>

    <Panel title={m.audit_title()} follows="now">
      <QueryView
        state={entries.state}
        lines={5}
        unavailable={{ title: m.audit_unavailable_title(), text: m.audit_unavailable_text() }}
      >
        {#snippet children(shown)}
          {#if shown.items.length === 0}
            <p class="text-sm text-muted-foreground" data-testid="audit-none">
              {filtered ? m.audit_none_filtered() : m.audit_none()}
            </p>
          {:else}
            <ul class="divide-y text-sm" data-testid="audit-list">
              {#each shown.items as entry (entry.id)}
                <li class="space-y-1 py-3" data-testid="audit-row" data-audit-id={entry.id}>
                  <div class="flex flex-wrap items-center gap-2">
                    <span class="font-mono font-medium">{entry.action}</span>
                    <span class="rounded-full px-2 py-0.5 text-xs font-medium {outcomeClass(entry.outcome)}">
                      {outcomeLabel(entry.outcome)}
                    </span>
                    <span class="ml-auto text-xs text-muted-foreground num">
                      {formatDateTimeFull(new Date(entry.time), i18n.locale, range.zone)}
                    </span>
                  </div>
                  <p class="text-xs text-muted-foreground">
                    {m.audit_actor()}:
                    <span class="text-foreground">
                      {entry.actor.name ?? entry.actor.id ?? actorTypeLabel(entry.actor.type)}
                    </span>
                    ({actorTypeLabel(entry.actor.type)})
                    {#if entry.target}
                      · {m.audit_target()}:
                      <span class="font-mono">{entry.target.type}/{entry.target.id}</span>
                    {/if}
                    {#if entry.client_ip}
                      · {m.audit_client_ip()}: <span class="font-mono">{entry.client_ip}</span>
                    {/if}
                  </p>
                  {#if entry.changes && Object.keys(entry.changes).length > 0}
                    <pre
                      class="mt-1 overflow-x-auto rounded bg-muted/40 px-2.5 py-1.5 font-mono text-xs text-muted-foreground"
                    >{JSON.stringify(entry.changes)}</pre>
                  {/if}
                </li>
              {/each}
            </ul>
            <ListFooter listing={entries} {shown} failed={m.audit_more_failed()} />
          {/if}
        {/snippet}
      </QueryView>
    </Panel>
  </div>
{/if}
