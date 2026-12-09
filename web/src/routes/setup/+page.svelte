<script lang="ts">
// First-Run Setup Wizard (ADR-0034, `POST /setup`): claims a fresh station
// using its unique setup code and creates the first administrator account.
import Eye from "@lucide/svelte/icons/eye";
import EyeOff from "@lucide/svelte/icons/eye-off";
import { api, call } from "#lib/api/client.ts";
import { problemErrors } from "#lib/api/problem.ts";
import AuthChrome from "#lib/auth/AuthChrome.svelte";
import { isAuthActive, PASSWORD_MIN_LENGTH, validatePassword } from "#lib/auth/roles.ts";
import { auth } from "#lib/auth/session.svelte.ts";
import { Button } from "#lib/components/ui/button/index.ts";
import { problemText } from "#lib/i18n/locale.svelte.ts";
import { m } from "#lib/paraglide/messages.js";
import { station } from "#lib/shell/station.svelte.ts";
import { goto } from "$app/navigation";

const INPUT =
  "mt-1 block h-11 w-full rounded-md border border-input bg-background px-3 text-base aria-invalid:border-danger-text disabled:opacity-60";

let setupCode = $state("");
let username = $state("");
let password = $state("");
let confirmPassword = $state("");
let stationName = $state("");
let showPassword = $state(false);
let submitting = $state(false);
let error = $state<string | null>(null);
let fieldErrors = $state<Record<string, string>>({});

// If the station is already set up, leave `/setup` calmly.
$effect(() => {
  const info = station.info.data;
  if (info && !info.setup_required) {
    void goto(isAuthActive(info) && auth.status !== "authenticated" ? "/login" : "/", {
      replaceState: true,
    });
  }
});

function validate(): Record<string, string> {
  const issues: Record<string, string> = {};
  if (!setupCode.trim()) issues.setup_code = m.auth_setup_code_required();
  if (!username.trim()) issues.username = m.auth_username_required();
  const pwIssue = validatePassword(password);
  if (pwIssue === "required") issues.password = m.auth_password_required();
  else if (pwIssue === "too_short") issues.password = m.auth_password_too_short();
  if (password && confirmPassword !== password) {
    issues.confirm_password = m.auth_password_mismatch();
  }
  return issues;
}

async function submit(event: SubmitEvent): Promise<void> {
  event.preventDefault();
  if (submitting) return;
  error = null;
  const issues = validate();
  fieldErrors = issues;
  if (Object.keys(issues).length > 0) return;

  submitting = true;
  const trimmedName = stationName.trim();
  const result = await call(
    api.POST("/setup", {
      body: {
        setup_code: setupCode.trim(),
        admin: {
          username: username.trim(),
          password,
        },
        station: trimmedName ? { name: trimmedName } : {},
      },
    }),
  );
  submitting = false;

  if (result.kind === "ok") {
    auth.setSession(result.data);
    await station.info.load(() => call(api.GET("/info")));
    void goto("/", { replaceState: true });
    return;
  }
  if (result.kind === "unreachable") {
    error = m.state_unreachable();
    return;
  }
  const { problem } = result;
  if (problem.status === 422) {
    const mapped: Record<string, string> = {};
    for (const issue of problemErrors(problem)) {
      if (issue.pointer.includes("setup_code")) mapped.setup_code = problemText(problem);
      else if (issue.pointer.includes("username")) mapped.username = problemText(problem);
      else if (issue.pointer.includes("password")) mapped.password = m.auth_password_hint();
    }
    if (Object.keys(mapped).length > 0) {
      fieldErrors = mapped;
      return;
    }
  }
  error = problemText(problem);
}
</script>

<AuthChrome
  title={m.auth_setup_heading()}
  heading={m.auth_setup_heading()}
  subtitle={m.auth_setup_subtitle()}
>
  <form class="space-y-4" onsubmit={submit} novalidate data-testid="setup-form">
    {#if error}
      <p
        class="rounded-lg bg-danger-soft px-3 py-2 text-sm text-danger-text"
        role="alert"
        data-testid="setup-error"
      >
        {error}
      </p>
    {/if}

    <label class="block text-sm">
      <span class="font-medium text-foreground">{m.auth_setup_code()}</span>
      <input
        name="setup_code"
        type="text"
        bind:value={setupCode}
        autocomplete="one-time-code"
        autocapitalize="characters"
        spellcheck={false}
        disabled={submitting}
        aria-invalid={fieldErrors.setup_code ? "true" : undefined}
        class="{INPUT} font-mono"
        data-testid="setup-code"
      />
      <span class="mt-1 block text-xs text-muted-foreground">{m.auth_setup_code_hint()}</span>
      {#if fieldErrors.setup_code}
        <span class="mt-1 block text-xs text-danger-text" data-testid="setup-code-error">
          {fieldErrors.setup_code}
        </span>
      {/if}
    </label>

    <div class="border-t pt-4">
      <p class="mb-3 text-xs font-medium tracking-wide text-muted-foreground uppercase">
        {m.auth_setup_admin_section()}
      </p>

      <div class="space-y-3.5">
        <label class="block text-sm">
          <span class="text-muted-foreground">{m.auth_username()}</span>
          <input
            name="username"
            type="text"
            bind:value={username}
            maxlength={64}
            autocomplete="username"
            autocapitalize="none"
            spellcheck={false}
            disabled={submitting}
            aria-invalid={fieldErrors.username ? "true" : undefined}
            class={INPUT}
            data-testid="setup-username"
          />
          {#if fieldErrors.username}
            <span class="mt-1 block text-xs text-danger-text" data-testid="setup-username-error">
              {fieldErrors.username}
            </span>
          {/if}
        </label>

        <label class="block text-sm">
          <span class="text-muted-foreground">{m.auth_password()}</span>
          <div class="relative mt-1">
            <input
              name="password"
              type={showPassword ? "text" : "password"}
              bind:value={password}
              minlength={PASSWORD_MIN_LENGTH}
              autocomplete="new-password"
              disabled={submitting}
              aria-invalid={fieldErrors.password ? "true" : undefined}
              class="block h-11 w-full rounded-md border border-input bg-background pr-11 pl-3 text-base aria-invalid:border-danger-text disabled:opacity-60"
              data-testid="setup-password"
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
          <span class="mt-1 block text-xs text-muted-foreground">{m.auth_password_hint()}</span>
          {#if fieldErrors.password}
            <span class="mt-1 block text-xs text-danger-text" data-testid="setup-password-error">
              {fieldErrors.password}
            </span>
          {/if}
        </label>

        <label class="block text-sm">
          <span class="text-muted-foreground">{m.auth_confirm_password()}</span>
          <input
            name="confirm_password"
            type={showPassword ? "text" : "password"}
            bind:value={confirmPassword}
            autocomplete="new-password"
            disabled={submitting}
            aria-invalid={fieldErrors.confirm_password ? "true" : undefined}
            class={INPUT}
            data-testid="setup-confirm-password"
          />
          {#if fieldErrors.confirm_password}
            <span class="mt-1 block text-xs text-danger-text" data-testid="setup-confirm-error">
              {fieldErrors.confirm_password}
            </span>
          {/if}
        </label>
      </div>
    </div>

    <div class="border-t pt-4">
      <label class="block text-sm">
        <span class="text-muted-foreground">{m.auth_setup_station_name()}</span>
        <input
          name="station_name"
          type="text"
          bind:value={stationName}
          placeholder={m.auth_setup_station_name_placeholder()}
          maxlength={64}
          autocomplete="off"
          disabled={submitting}
          class={INPUT}
          data-testid="setup-station-name"
        />
      </label>
    </div>

    <Button type="submit" class="mt-2 w-full" disabled={submitting} data-testid="setup-submit">
      {submitting ? m.auth_setup_submitting() : m.auth_setup_button()}
    </Button>
  </form>
</AuthChrome>
