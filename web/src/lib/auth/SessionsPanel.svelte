<script lang="ts">
// Active sessions of the signed-in user (`GET /auth/sessions`,
// `DELETE /auth/sessions/{session_id}`). Revoking the current session signs
// the browser out immediately.
import { onMount, untrack } from "svelte";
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
import { goto } from "$app/navigation";
import { authMethodLabel } from "./roles.ts";
import SessionExpiredNotice from "./SessionExpiredNotice.svelte";
import { auth } from "./session.svelte.ts";

let { reloadKey = 0 }: { reloadKey?: number } = $props();

const sessions = new Query<Schemas["SessionPage"]>();
let revokingId = $state<string | null>(null);
let question = $state<Question | null>(null);
let notice = $state<{ text: string; tone: "done" | "error"; sessionExpired?: boolean } | null>(
  null,
);

function load(): void {
  void sessions.load((signal) => call(api.GET("/auth/sessions", { signal })));
}

onMount(() => {
  load();
  return () => sessions.abort();
});

$effect(() => {
  if (reloadKey > 0) untrack(load);
});

function askRevoke(session: Schemas["Session"]): void {
  const client = session.client?.user_agent || m.auth_sessions_unknown_client();
  question = {
    title: m.auth_sessions_revoke_confirm_title(),
    text: [
      session.current
        ? m.auth_sessions_revoke_confirm_current_text()
        : m.auth_sessions_revoke_confirm_text({ client }),
    ],
    action: m.auth_sessions_revoke_confirm_action(),
    destructive: true,
    run: () => revoke(session),
  };
}

async function revoke(session: Schemas["Session"]): Promise<void> {
  if (revokingId !== null) return;
  revokingId = session.id;
  notice = null;
  const result = await call(
    api.DELETE("/auth/sessions/{session_id}", {
      params: { path: { session_id: session.id } },
    }),
  );
  revokingId = null;

  if (result.kind === "ok") {
    if (session.current) {
      auth.clearSession(false);
      void goto("/login", { replaceState: true });
      return;
    }
    notice = { text: m.auth_sessions_revoked(), tone: "done" };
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

<Panel title={m.auth_sessions_title()} follows="now">
  <div class="space-y-3" data-testid="sessions-panel">
    {#if notice?.sessionExpired}
      <SessionExpiredNotice />
    {:else if notice}
      <p
        class="text-sm {notice.tone === 'error' ? 'text-danger-text' : 'text-muted-foreground'}"
        role={notice.tone === "error" ? "alert" : "status"}
        data-testid="sessions-notice"
      >
        {notice.text}
      </p>
    {/if}

    <QueryView state={sessions.state} lines={3}>
      {#snippet children(page)}
        {#if page.items.length === 0}
          <p class="text-sm text-muted-foreground" data-testid="sessions-none">
            {m.auth_sessions_none()}
          </p>
        {:else}
          <ul class="divide-y text-sm" data-testid="sessions-list">
            {#each page.items as item (item.id)}
              <li
                class="flex flex-wrap items-center justify-between gap-3 py-3"
                data-testid="session-row"
                data-session-id={item.id}
              >
                <div class="min-w-0 flex-1 space-y-0.5">
                  <div class="flex flex-wrap items-center gap-2">
                    <span class="truncate font-medium">
                      {item.client?.user_agent || m.auth_sessions_unknown_client()}
                    </span>
                    {#if item.current}
                      <span
                        class="rounded-full bg-area-soft px-2 py-0.5 text-xs font-medium text-area-text"
                        data-testid="session-current-badge"
                      >
                        {m.auth_sessions_current()}
                      </span>
                    {/if}
                  </div>
                  <p class="text-xs text-muted-foreground">
                    {authMethodLabel(item.auth_method)}
                    {#if item.client?.ip}
                      · <span class="font-mono">{item.client.ip}</span>
                    {/if}
                    · {m.auth_sessions_created()}:
                    {formatDateTime(new Date(item.created_at), i18n.locale, range.zone)}
                    {#if item.last_used_at}
                      · {m.auth_sessions_last_used()}:
                      {formatRelative(new Date(item.last_used_at), range.now, i18n.locale)}
                    {/if}
                    · {m.auth_sessions_expires()}:
                    {formatDateTime(new Date(item.expires_at), i18n.locale, range.zone)}
                  </p>
                </div>
                <Button
                  type="button"
                  variant="outline"
                  size="sm"
                  disabled={revokingId === item.id}
                  onclick={() => askRevoke(item)}
                  data-testid="session-revoke"
                >
                  {revokingId === item.id ? m.auth_sessions_revoking() : m.auth_sessions_revoke()}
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
