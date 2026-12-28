<script lang="ts">
// Station tokens bound to one station: list, create (showing the secret once
// with a copy button), and revoke. Uses the Fleet API's CSRF middleware
// automatically via fleetApi.
import Check from "@lucide/svelte/icons/check";
import Copy from "@lucide/svelte/icons/copy";
import { call } from "#lib/api/client.ts";
import { type FleetSchemas, fleetApi } from "#lib/api/fleet.ts";
import type { QueryState } from "#lib/api/query.svelte.ts";
import ConfirmDialog, { type Question } from "#lib/components/ConfirmDialog.svelte";
import Panel from "#lib/components/Panel.svelte";
import QueryView from "#lib/components/QueryView.svelte";
import { Button } from "#lib/components/ui/button/index.ts";
import { formatRelative } from "#lib/format/time.ts";
import { i18n } from "#lib/i18n/locale.svelte.ts";
import { m } from "#lib/paraglide/messages.js";
import { fleetProblemText, fleetWords } from "./words.ts";

let {
  stationId,
  stationName,
  tokens,
  now,
  retired = false,
  onchange,
}: {
  stationId: string;
  stationName: string;
  tokens: QueryState<FleetSchemas["StationTokenPage"]>;
  now: Date;
  retired?: boolean;
  onchange: () => void;
} = $props();

const words = fleetWords();

let newName = $state("");
let creating = $state(false);
let revokingId = $state<string | null>(null);
let question = $state<Question | null>(null);
let created = $state<FleetSchemas["StationTokenCreated"] | null>(null);
let copied = $state(false);
let actionError = $state<string | null>(null);
let copyTimer: ReturnType<typeof setTimeout> | null = null;

function clearCopyTimer(): void {
  if (copyTimer !== null) {
    clearTimeout(copyTimer);
    copyTimer = null;
  }
}

let targetStation = $derived(stationId);

$effect(() => {
  // Reset transient state when switching stations so a secret is never shown on another station.
  void targetStation;
  newName = "";
  created = null;
  copied = false;
  actionError = null;
  question = null;
  clearCopyTimer();
  return () => clearCopyTimer();
});

async function copySecret(): Promise<void> {
  if (!created) return;
  try {
    await navigator.clipboard.writeText(created.token);
    copied = true;
    clearCopyTimer();
    copyTimer = setTimeout(() => {
      copied = false;
      copyTimer = null;
    }, 2000);
  } catch {
    // Clipboard unavailable; the secret remains selectable in the banner.
  }
}

async function createToken(event: SubmitEvent): Promise<void> {
  event.preventDefault();
  if (retired) return;
  const trimmed = newName.trim() || stationName;
  if (!trimmed || creating) return;
  creating = true;
  actionError = null;
  created = null;
  copied = false;
  clearCopyTimer();
  const result = await call(
    fleetApi.POST("/station-tokens", {
      body: { name: trimmed, station_id: stationId },
    }),
  );
  creating = false;
  if (result.kind === "ok") {
    created = result.data;
    newName = "";
    onchange();
  } else if (result.kind === "problem") {
    actionError = fleetProblemText(result.problem);
  } else {
    actionError = m.fu_fleet_unreachable_no_retry();
  }
}

function askRevoke(token: FleetSchemas["StationToken"]): void {
  question = {
    title: m.fleet_tokens_revoke_confirm_title({ name: token.name }),
    text: [m.fleet_tokens_revoke_confirm_text({ name: token.name, station: stationName })],
    action: m.fleet_tokens_revoke_confirm_action(),
    destructive: true,
    run: () => revokeToken(token.id),
  };
}

async function revokeToken(tokenId: string): Promise<void> {
  if (revokingId !== null) return;
  revokingId = tokenId;
  actionError = null;
  const result = await call(
    fleetApi.DELETE("/station-tokens/{token_id}", {
      params: { path: { token_id: tokenId } },
    }),
  );
  revokingId = null;
  if (result.kind === "ok") {
    if (created?.id === tokenId) created = null;
    onchange();
  } else if (result.kind === "problem") {
    actionError = fleetProblemText(result.problem);
  } else {
    actionError = m.fu_fleet_unreachable_no_retry();
  }
}
</script>

<Panel title={m.fleet_tokens_title()} follows={retired ? undefined : "now"}>
  <div class="space-y-4" data-testid="fleet-detail-tokens">
    {#if created}
      <div
        class="rounded-lg border border-warning/40 bg-warning-soft p-3 text-sm"
        role="status"
        data-testid="fleet-token-created"
      >
        <div class="flex flex-wrap items-start justify-between gap-2">
          <div class="min-w-0 flex-1">
            <p class="break-words font-medium text-warning-text">
              {m.fleet_tokens_created_title()}: {created.name}
            </p>
            <p class="mt-1 text-xs text-foreground">{m.fleet_tokens_created_hint()}</p>
          </div>
          <Button
            type="button"
            variant="ghost"
            size="sm"
            onclick={() => {
              created = null;
              copied = false;
              clearCopyTimer();
            }}
            data-testid="fleet-token-dismiss"
          >
            {m.tokens_dismiss()}
          </Button>
        </div>
        <div class="mt-2 flex flex-wrap items-center gap-2">
          <code
            class="min-w-0 max-w-full basis-full select-all break-all rounded bg-background px-2.5 py-1.5 font-mono text-xs sm:basis-0 sm:flex-1"
            data-testid="fleet-token-secret"
          >
            {created.token}
          </code>
          <Button
            type="button"
            variant="outline"
            size="sm"
            onclick={copySecret}
            data-testid="fleet-token-copy"
          >
            {#if copied}
              <Check class="size-4" aria-hidden="true" />{m.tokens_copied()}
            {:else}
              <Copy class="size-4" aria-hidden="true" />{m.tokens_copy()}
            {/if}
          </Button>
        </div>
      </div>
    {/if}

    {#if actionError}
      <p class="text-sm text-danger-text" role="alert" data-testid="fleet-token-error">
        {actionError}
      </p>
    {/if}

    {#if retired}
      <p
        class="rounded-lg bg-muted px-3.5 py-2.5 text-sm text-muted-foreground"
        data-testid="fleet-tokens-retired"
      >
        {m.fleet_tokens_retired()}
      </p>
    {:else}
      <form class="flex flex-wrap items-end gap-2" onsubmit={createToken}>
        <label class="flex min-w-0 basis-full flex-col gap-1 text-sm sm:min-w-48 sm:basis-0 sm:flex-1">
          <span class="text-muted-foreground">{m.fleet_tokens_name_label()}</span>
          <input
            type="text"
            bind:value={newName}
            placeholder={m.fleet_tokens_name_placeholder()}
            maxlength={100}
            class="h-9 w-full min-w-0 rounded-md border border-input bg-background px-3 text-sm"
            data-testid="fleet-token-name-input"
          />
        </label>
        <Button type="submit" size="sm" disabled={creating} data-testid="fleet-token-create">
          {creating ? m.fleet_tokens_creating() : m.fleet_tokens_create()}
        </Button>
      </form>
    {/if}

    <QueryView state={tokens} lines={2} {...words}>
      {#snippet children(page)}
        {@const bound = page.items.filter((token) => token.station_id === stationId)}
        {#if bound.length === 0}
          {#if !retired}
            <p class="text-sm text-muted-foreground" data-testid="fleet-tokens-none">
              {m.fleet_tokens_none()}
            </p>
          {/if}
        {:else}
          <ul class="divide-y text-sm" data-testid="fleet-tokens-list">
            {#each bound as token (token.id)}
              <li class="flex flex-wrap items-center gap-3 py-2.5" data-testid="fleet-token-row">
                <div class="min-w-0 flex-1">
                  <p class="break-words font-medium">{token.name}</p>
                  <p class="break-words text-xs text-muted-foreground">
                    {m.fleet_tokens_prefix()}: <span class="break-all font-mono">{token.token_prefix}</span> ·
                    {m.fleet_tokens_last_used()}:
                    {token.last_used_at
                      ? formatRelative(new Date(token.last_used_at), now, i18n.locale)
                      : m.fleet_tokens_never_used()}
                  </p>
                </div>
                <Button
                  type="button"
                  variant="outline"
                  size="sm"
                  disabled={revokingId === token.id}
                  onclick={() => askRevoke(token)}
                  data-testid="fleet-token-revoke"
                >
                  {revokingId === token.id ? m.fleet_tokens_revoking() : m.fleet_tokens_revoke()}
                </Button>
              </li>
            {/each}
          </ul>
        {/if}
      {/snippet}
    </QueryView>
  </div>
</Panel>

<ConfirmDialog bind:question />
