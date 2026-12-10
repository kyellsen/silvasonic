<script lang="ts">
// The signed-in user's account menu in the wide shell header: shows username
// and localized role, links to Account & Security, and offers Sign out.
import LogOut from "@lucide/svelte/icons/log-out";
import ShieldCheck from "@lucide/svelte/icons/shield-check";
import UserRound from "@lucide/svelte/icons/user-round";
import { roleLabel } from "#lib/auth/roles.ts";
import { auth } from "#lib/auth/session.svelte.ts";
import { buttonVariants } from "#lib/components/ui/button/index.ts";
import * as DropdownMenu from "#lib/components/ui/dropdown-menu/index.ts";
import { m } from "#lib/paraglide/messages.js";
import { range } from "#lib/range/range.svelte.ts";
import { goto } from "$app/navigation";

let signingOut = $state(false);

async function signOut(): Promise<void> {
  if (signingOut) return;
  signingOut = true;
  const signedOut = await auth.logout();
  signingOut = false;
  if (signedOut) void goto("/login", { replaceState: true });
}
</script>

{#if auth.user}
  <DropdownMenu.Root>
    <DropdownMenu.Trigger
      class={buttonVariants({ variant: "ghost", class: "gap-2 px-2.5" })}
      aria-label={`${m.auth_account_menu()}: ${auth.user.username}`}
      data-testid="account-menu-trigger"
    >
      <UserRound class="size-4" aria-hidden="true" />
      <span class="max-w-28 truncate text-sm max-[1024px]:hidden">
        {auth.user.display_name || auth.user.username}
      </span>
    </DropdownMenu.Trigger>
    <DropdownMenu.Content align="end" class="w-56" data-testid="account-menu-content">
      <DropdownMenu.Label class="space-y-0.5">
        <p class="truncate font-medium text-foreground">
          {auth.user.display_name || auth.user.username}
        </p>
        <p class="truncate text-xs font-normal text-muted-foreground" data-testid="account-menu-role">
          {auth.user.username} · {roleLabel(auth.user.role)}
        </p>
      </DropdownMenu.Label>
      <DropdownMenu.Separator />
      <DropdownMenu.Item
        onSelect={() => void goto(range.href("/account"))}
        data-testid="account-menu-security"
      >
        <ShieldCheck class="size-4" aria-hidden="true" />
        <span>{m.auth_account_title()}</span>
      </DropdownMenu.Item>
      <DropdownMenu.Separator />
      <DropdownMenu.Item
        disabled={signingOut}
        onSelect={() => void signOut()}
        data-testid="account-menu-logout"
      >
        <LogOut class="size-4" aria-hidden="true" />
        <span>{m.auth_logout()}</span>
      </DropdownMenu.Item>
    </DropdownMenu.Content>
  </DropdownMenu.Root>
{/if}
