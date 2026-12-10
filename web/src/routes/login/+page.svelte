<script lang="ts">
// Station Sign-In Page (ADR-0034, `POST /auth/login`): authenticates with
// username and password, stores the returned session, and navigates calmly to
// the requested station page.
import Eye from "@lucide/svelte/icons/eye";
import EyeOff from "@lucide/svelte/icons/eye-off";
import { api, call } from "#lib/api/client.ts";
import AuthChrome from "#lib/auth/AuthChrome.svelte";
import { sanitizeNextPath } from "#lib/auth/roles.ts";
import { auth } from "#lib/auth/session.svelte.ts";
import { Button } from "#lib/components/ui/button/index.ts";
import { problemText } from "#lib/i18n/locale.svelte.ts";
import { m } from "#lib/paraglide/messages.js";
import { station } from "#lib/shell/station.svelte.ts";
import { goto } from "$app/navigation";
import { page } from "$app/state";

const INPUT =
  "mt-1 block h-11 w-full rounded-md border border-input bg-background px-3 text-base aria-invalid:border-danger-text disabled:opacity-60";

let username = $state("");
let password = $state("");
let totpCode = $state("");
let showPassword = $state(false);
let submitting = $state(false);
let error = $state<string | null>(null);

let nextTarget = $derived(sanitizeNextPath(page.url.searchParams.get("next")));
let supportsTotp = $derived(station.info.data?.auth_methods.includes("totp") ?? false);

$effect(() => {
  if (station.info.data?.setup_required) {
    void goto("/setup", { replaceState: true });
    return;
  }
  if (auth.status === "authenticated" && !auth.expiredOnWrite) {
    void goto(nextTarget, { replaceState: true });
  }
});

async function submit(event: SubmitEvent): Promise<void> {
  event.preventDefault();
  if (submitting) return;
  error = null;
  if (!username.trim()) {
    error = m.auth_username_required();
    return;
  }
  if (!password) {
    error = m.auth_password_required();
    return;
  }
  submitting = true;
  const result = await call(
    api.POST("/auth/login", {
      body: {
        username: username.trim(),
        password,
        ...(totpCode.trim() ? { totp_code: totpCode.trim() } : {}),
      },
    }),
  );
  submitting = false;

  if (result.kind === "ok") {
    auth.setSession(result.data);
    void goto(nextTarget, { replaceState: true });
    return;
  }
  if (result.kind === "unreachable") {
    error = m.state_unreachable();
    return;
  }
  error = problemText(result.problem);
}
</script>

<AuthChrome
  title={m.auth_login_button()}
  heading={m.auth_login_heading()}
  subtitle={m.auth_login_subtitle()}
>
  <form class="space-y-4" onsubmit={submit} novalidate data-testid="login-form">
    {#if auth.expired && !error}
      <p
        class="rounded-lg bg-muted px-3 py-2 text-sm text-muted-foreground"
        role="status"
        data-testid="login-expired"
      >
        {m.auth_login_expired()}
      </p>
    {/if}

    {#if error}
      <p
        class="rounded-lg bg-danger-soft px-3 py-2 text-sm text-danger-text"
        role="alert"
        data-testid="login-error"
      >
        {error}
      </p>
    {/if}

    <label class="block text-sm">
      <span class="text-muted-foreground">{m.auth_username()}</span>
      <input
        name="username"
        type="text"
        bind:value={username}
        autocomplete="username"
        autocapitalize="none"
        spellcheck={false}
        disabled={submitting}
        class={INPUT}
        data-testid="login-username"
      />
    </label>

    <label class="block text-sm">
      <span class="text-muted-foreground">{m.auth_password()}</span>
      <div class="relative mt-1">
        <input
          name="password"
          type={showPassword ? "text" : "password"}
          bind:value={password}
          autocomplete="current-password"
          disabled={submitting}
          class="block h-11 w-full rounded-md border border-input bg-background pr-11 pl-3 text-base aria-invalid:border-danger-text disabled:opacity-60"
          data-testid="login-password"
        />
        <button
          type="button"
          class="absolute inset-y-0 right-0 flex w-11 items-center justify-center text-muted-foreground hover:text-foreground"
          aria-label={showPassword ? m.auth_hide_password() : m.auth_show_password()}
          onclick={() => (showPassword = !showPassword)}
        >
          {#if showPassword}<EyeOff class="size-4" aria-hidden="true" />{:else}<Eye class="size-4" aria-hidden="true" />{/if}
        </button>
      </div>
    </label>

    {#if supportsTotp}
      <label class="block text-sm">
        <span class="text-muted-foreground">{m.auth_totp_code()}</span>
        <input
          name="totp_code"
          type="text"
          bind:value={totpCode}
          inputmode="numeric"
          autocomplete="one-time-code"
          disabled={submitting}
          class="{INPUT} font-mono"
          data-testid="login-totp"
        />
      </label>
    {/if}

    <Button type="submit" class="mt-2 w-full" disabled={submitting} data-testid="login-submit">
      {submitting ? m.auth_login_signing_in() : m.auth_login_button()}
    </Button>
  </form>
</AuthChrome>
