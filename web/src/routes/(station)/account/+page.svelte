<script lang="ts">
// Account & Security page: shows the signed-in user's identity and role,
// password change (`PUT /auth/password`), active sessions (`GET/DELETE /auth/sessions`),
// and API tokens (`GET/POST/DELETE /auth/tokens`).
import LogOut from "@lucide/svelte/icons/log-out";
import PasswordChangePanel from "#lib/auth/PasswordChangePanel.svelte";
import { roleDescription, roleLabel } from "#lib/auth/roles.ts";
import SessionsPanel from "#lib/auth/SessionsPanel.svelte";
import { auth } from "#lib/auth/session.svelte.ts";
import TokensPanel from "#lib/auth/TokensPanel.svelte";
import Facts from "#lib/components/Facts.svelte";
import PageHead from "#lib/components/PageHead.svelte";
import Panel from "#lib/components/Panel.svelte";
import { Button } from "#lib/components/ui/button/index.ts";
import { m } from "#lib/paraglide/messages.js";
import { goto } from "$app/navigation";

let sessionsReload = $state(0);
let signingOut = $state(false);

async function signOut(): Promise<void> {
  if (signingOut) return;
  signingOut = true;
  const signedOut = await auth.logout();
  signingOut = false;
  if (signedOut) void goto("/login", { replaceState: true });
}
</script>

<PageHead title={m.auth_account_title()} />

<div class="grid max-w-3xl gap-3.5" data-testid="account-page">
  {#if auth.user}
    <Panel title={m.auth_account_summary()}>
      <div class="space-y-4">
        <Facts
          rows={[
            { term: m.auth_username(), value: auth.user.username, mono: true },
            { term: m.auth_display_name(), value: auth.user.display_name ?? null },
            { term: m.auth_role(), value: roleLabel(auth.user.role) },
          ]}
        />
        <p class="text-xs text-muted-foreground">{roleDescription(auth.user.role)}</p>
        <div class="flex justify-end">
          <Button
            type="button"
            variant="outline"
            size="sm"
            disabled={signingOut}
            onclick={signOut}
            data-testid="account-logout"
          >
            <LogOut class="size-4" aria-hidden="true" />{m.auth_logout()}
          </Button>
        </div>
      </div>
    </Panel>

    <PasswordChangePanel onchanged={() => (sessionsReload += 1)} />
    <SessionsPanel reloadKey={sessionsReload} />
    <TokensPanel />
  {/if}
</div>
