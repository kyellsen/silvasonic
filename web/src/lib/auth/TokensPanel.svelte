<script lang="ts">
// Personal and (for admins) all-user API tokens (`GET /auth/tokens`,
// `POST /auth/tokens`, `DELETE /auth/tokens/{token_id}`).
// Created secrets are displayed once with a one-click copy button (ADR-0034).
import Check from "@lucide/svelte/icons/check";
import Copy from "@lucide/svelte/icons/copy";
import { onMount } from "svelte";
import { api, call, isSessionEnded, type Schemas } from "#lib/api/client.ts";
import { Query } from "#lib/api/query.svelte.ts";
import ConfirmDialog, { type Question } from "#lib/components/ConfirmDialog.svelte";
import Panel from "#lib/components/Panel.svelte";
import QueryView from "#lib/components/QueryView.svelte";
import { Button } from "#lib/components/ui/button/index.ts";
import { formatDateTime, formatRelative } from "#lib/format/time.ts";
import { i18n, problemText } from "#lib/i18n/locale.svelte.ts";
import { m } from "#lib/paraglide/messages.js";
import { range } from "#lib/range/range.svelte.ts";
import {
  assignableRoles,
  type Role,
  roleLabel,
  type TokenExpiryPreset,
  tokenExpiryIso,
} from "./roles.ts";
import SessionExpiredNotice from "./SessionExpiredNotice.svelte";
import { auth } from "./session.svelte.ts";

const INPUT =
  "mt-1 block h-10 w-full rounded-md border border-input bg-background px-3 text-sm aria-invalid:border-danger-text disabled:opacity-60";

const tokens = new Query<Schemas["ApiTokenPage"]>();
let ownerScope = $state<"me" | "all">("me");
let name = $state("");
let selectedRole = $state<Role>("viewer");
let readOnly = $state(false);
let expiry = $state<TokenExpiryPreset>("90d");
let creating = $state(false);
let revokingId = $state<string | null>(null);
let question = $state<Question | null>(null);
let created = $state<Schemas["ApiTokenCreated"] | null>(null);
let copied = $state(false);
let notice = $state<{ text: string; tone: "done" | "error"; sessionExpired?: boolean } | null>(
  null,
);

let isAdmin = $derived(auth.hasRole("admin"));
let allowedRoles = $derived(auth.role ? assignableRoles(auth.role) : (["viewer"] as Role[]));

$effect(() => {
  if (!allowedRoles.includes(selectedRole)) {
    selectedRole = allowedRoles[allowedRoles.length - 1] ?? "viewer";
  }
});

function load(owner: "me" | "all" = ownerScope): void {
  void tokens.load((signal) =>
    call(
      api.GET("/auth/tokens", {
        params: { query: { owner } },
        signal,
      }),
    ),
  );
}

onMount(() => {
  load();
  return () => tokens.abort();
});

function switchOwner(next: "me" | "all"): void {
  if (ownerScope === next) return;
  ownerScope = next;
  load(next);
}

async function copySecret(): Promise<void> {
  if (!created) return;
  try {
    await navigator.clipboard.writeText(created.token);
    copied = true;
    setTimeout(() => (copied = false), 2000);
  } catch {
    // Clipboard unavailable; secret remains selectable in the banner.
  }
}

async function createToken(event: SubmitEvent): Promise<void> {
  event.preventDefault();
  if (creating) return;
  notice = null;
  const trimmed = name.trim();
  if (!trimmed) {
    notice = { text: m.tokens_name_required(), tone: "error" };
    return;
  }
  creating = true;
  created = null;
  copied = false;
  const expiresAt = tokenExpiryIso(expiry);
  const result = await call(
    api.POST("/auth/tokens", {
      body: {
        name: trimmed,
        role: selectedRole,
        scopes: readOnly ? ["read"] : null,
        ...(expiresAt ? { expires_at: expiresAt } : { expires_at: null }),
      },
    }),
  );
  creating = false;

  if (result.kind === "ok") {
    created = result.data;
    name = "";
    load();
    return;
  }
  if (result.kind === "unreachable") {
    notice = { text: m.state_unreachable(), tone: "error" };
    return;
  }
  if (isSessionEnded(result.problem)) {
    notice = { text: m.auth_write_session_expired(), tone: "error", sessionExpired: true };
    return;
  }
  notice = { text: problemText(result.problem), tone: "error" };
}

function askRevoke(token: Schemas["ApiToken"]): void {
  if (token.owner_id === null) return;
  question = {
    title: m.tokens_revoke_confirm_title({ name: token.name }),
    text: [m.tokens_revoke_confirm_text({ name: token.name })],
    action: m.tokens_revoke_confirm_action(),
    destructive: true,
    run: () => revoke(token.id),
  };
}

async function revoke(tokenId: string): Promise<void> {
  if (revokingId !== null) return;
  revokingId = tokenId;
  notice = null;
  const result = await call(
    api.DELETE("/auth/tokens/{token_id}", {
      params: { path: { token_id: tokenId } },
    }),
  );
  revokingId = null;

  if (result.kind === "ok") {
    if (created?.id === tokenId) created = null;
    notice = { text: m.tokens_revoked(), tone: "done" };
    load();
    return;
  }
  if (result.kind === "unreachable") {
    notice = { text: m.state_unreachable(), tone: "error" };
    return;
  }
  if (isSessionEnded(result.problem)) {
    notice = { text: m.auth_write_session_expired(), tone: "error", sessionExpired: true };
    return;
  }
  notice = { text: problemText(result.problem), tone: "error" };
}
</script>

<Panel title={m.tokens_title()} follows="now">
  <div class="space-y-4" data-testid="tokens-panel">
    {#if created}
      <div
        class="rounded-lg border border-warning/40 bg-warning-soft p-3.5 text-sm"
        role="status"
        data-testid="token-created-banner"
      >
        <div class="flex flex-wrap items-start justify-between gap-2">
          <div>
            <p class="font-medium text-warning-text">
              {m.tokens_created_title()}: {created.name}
            </p>
            <p class="mt-1 text-xs text-muted-foreground">{m.tokens_created_hint()}</p>
          </div>
          <Button
            type="button"
            variant="ghost"
            size="sm"
            onclick={() => (created = null)}
            data-testid="token-dismiss"
          >
            {m.tokens_dismiss()}
          </Button>
        </div>
        <div class="mt-2.5 flex flex-wrap items-center gap-2">
          <code
            class="min-w-0 flex-1 select-all break-all rounded bg-background px-2.5 py-1.5 font-mono text-xs"
            data-testid="token-secret"
          >
            {created.token}
          </code>
          <Button
            type="button"
            variant="outline"
            size="sm"
            onclick={copySecret}
            data-testid="token-copy"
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

    {#if notice?.sessionExpired}
      <SessionExpiredNotice />
    {:else if notice}
      <p
        class="text-sm {notice.tone === 'error' ? 'text-danger-text' : 'text-muted-foreground'}"
        role={notice.tone === "error" ? "alert" : "status"}
        data-testid="tokens-notice"
      >
        {notice.text}
      </p>
    {/if}

    <form
      class="space-y-3 rounded-lg border border-border bg-muted/20 p-3.5"
      onsubmit={createToken}
      novalidate
      data-testid="token-create-form"
    >
      <div class="grid gap-3 sm:grid-cols-3">
        <label class="block text-sm sm:col-span-1">
          <span class="text-muted-foreground">{m.tokens_name()}</span>
          <input
            type="text"
            name="token_name"
            bind:value={name}
            placeholder={m.tokens_name_placeholder()}
            maxlength={100}
            disabled={creating}
            class={INPUT}
            data-testid="token-name-input"
          />
        </label>

        <label class="block text-sm">
          <span class="text-muted-foreground">{m.tokens_role()}</span>
          <select
            name="token_role"
            bind:value={selectedRole}
            disabled={creating || allowedRoles.length <= 1}
            class={INPUT}
            data-testid="token-role-select"
          >
            {#each allowedRoles as role (role)}
              <option value={role}>{roleLabel(role)}</option>
            {/each}
          </select>
        </label>

        <label class="block text-sm">
          <span class="text-muted-foreground">{m.tokens_expiry()}</span>
          <select
            name="token_expiry"
            bind:value={expiry}
            disabled={creating}
            class={INPUT}
            data-testid="token-expiry-select"
          >
            <option value="30d">{m.tokens_expiry_30d()}</option>
            <option value="90d">{m.tokens_expiry_90d()}</option>
            <option value="365d">{m.tokens_expiry_365d()}</option>
            <option value="never">{m.tokens_expiry_never()}</option>
          </select>
        </label>
      </div>

      {#if allowedRoles.length > 1}
        <label class="flex items-start gap-2.5 text-sm">
          <input
            type="checkbox"
            bind:checked={readOnly}
            disabled={creating}
            class="mt-0.5 size-4 accent-primary"
            data-testid="token-readonly-checkbox"
          />
          <span>
            <span class="block font-medium">{m.tokens_read_only()}</span>
            <span class="block text-xs text-muted-foreground">{m.tokens_read_only_hint()}</span>
          </span>
        </label>
      {/if}

      <div class="flex justify-end">
        <Button type="submit" size="sm" disabled={creating} data-testid="token-create-submit">
          {creating ? m.tokens_creating() : m.tokens_create()}
        </Button>
      </div>
    </form>

    {#if isAdmin}
      <div class="flex gap-1 rounded-lg bg-muted p-1 text-sm" role="tablist">
        <button
          type="button"
          role="tab"
          aria-selected={ownerScope === "me"}
          class="flex-1 rounded-md px-3 py-1.5 {ownerScope === 'me'
            ? 'bg-card font-medium text-foreground shadow-sm'
            : 'text-muted-foreground'}"
          onclick={() => switchOwner("me")}
          data-testid="tokens-owner-me"
        >
          {m.tokens_owner_me()}
        </button>
        <button
          type="button"
          role="tab"
          aria-selected={ownerScope === "all"}
          class="flex-1 rounded-md px-3 py-1.5 {ownerScope === 'all'
            ? 'bg-card font-medium text-foreground shadow-sm'
            : 'text-muted-foreground'}"
          onclick={() => switchOwner("all")}
          data-testid="tokens-owner-all"
        >
          {m.tokens_owner_all()}
        </button>
      </div>
    {/if}

    <QueryView state={tokens.state} lines={3}>
      {#snippet children(page)}
        {#if page.items.length === 0}
          <p class="text-sm text-muted-foreground" data-testid="tokens-none">{m.tokens_none()}</p>
        {:else}
          <ul class="divide-y text-sm" data-testid="tokens-list">
            {#each page.items as token (token.id)}
              <li
                class="flex flex-wrap items-center justify-between gap-3 py-3"
                data-testid="token-row"
                data-token-id={token.id}
              >
                <div class="min-w-0 flex-1 space-y-0.5">
                  <div class="flex flex-wrap items-center gap-2">
                    <span class="truncate font-medium">{token.name}</span>
                    <span class="rounded-full bg-muted px-2 py-0.5 text-xs text-muted-foreground">
                      {roleLabel(token.role)}
                    </span>
                    {#if token.scopes?.includes("read")}
                      <span
                        class="rounded-full border border-border px-2 py-0.5 text-xs text-muted-foreground"
                        data-testid="token-readonly-badge"
                      >
                        {m.tokens_read_only_badge()}
                      </span>
                    {/if}
                    {#if token.owner_id === null}
                      <span
                        class="rounded-full bg-area-soft px-2 py-0.5 text-xs font-medium text-area-text"
                        data-testid="token-station-badge"
                      >
                        {m.tokens_owner_station()}
                      </span>
                    {/if}
                  </div>
                  <p class="text-xs text-muted-foreground">
                    {m.tokens_prefix()}: <span class="font-mono">{token.token_prefix}</span>
                    · {m.tokens_last_used()}:
                    {token.last_used_at
                      ? formatRelative(new Date(token.last_used_at), range.now, i18n.locale)
                      : m.tokens_never_used()}
                    · {m.tokens_expires()}:
                    {token.expires_at
                      ? formatDateTime(new Date(token.expires_at), i18n.locale, range.zone)
                      : m.tokens_no_expiry()}
                  </p>
                </div>
                {#if token.owner_id !== null}
                  <Button
                    type="button"
                    variant="outline"
                    size="sm"
                    disabled={revokingId === token.id}
                    onclick={() => askRevoke(token)}
                    data-testid="token-revoke"
                  >
                    {revokingId === token.id ? m.tokens_revoking() : m.tokens_revoke()}
                  </Button>
                {/if}
              </li>
            {/each}
          </ul>
        {/if}
      {/snippet}
    </QueryView>
  </div>
</Panel>

<ConfirmDialog bind:question />
