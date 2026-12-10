<script lang="ts">
// Change the signed-in user's password (`PUT /auth/password`).
// Changing the password ends every other active session of the user (ADR-0034).
import Eye from "@lucide/svelte/icons/eye";
import EyeOff from "@lucide/svelte/icons/eye-off";
import { api, call, isSessionEnded } from "#lib/api/client.ts";
import { problemErrors } from "#lib/api/problem.ts";
import Panel from "#lib/components/Panel.svelte";
import { Button } from "#lib/components/ui/button/index.ts";
import { problemText } from "#lib/i18n/locale.svelte.ts";
import { m } from "#lib/paraglide/messages.js";
import { PASSWORD_MIN_LENGTH, validatePassword } from "./roles.ts";
import SessionExpiredNotice from "./SessionExpiredNotice.svelte";

let { onchanged }: { onchanged?: () => void } = $props();

const INPUT =
  "mt-1 block h-11 w-full rounded-md border border-input bg-background px-3 text-base aria-invalid:border-danger-text disabled:opacity-60";

let currentPassword = $state("");
let newPassword = $state("");
let confirmPassword = $state("");
let showPassword = $state(false);
let saving = $state(false);
let notice = $state<{ text: string; tone: "done" | "error"; sessionExpired?: boolean } | null>(
  null,
);
let fieldErrors = $state<Record<string, string>>({});

async function submit(event: SubmitEvent): Promise<void> {
  event.preventDefault();
  if (saving) return;
  notice = null;
  const issues: Record<string, string> = {};
  if (!currentPassword) issues.current = m.auth_password_required();
  const pwIssue = validatePassword(newPassword);
  if (pwIssue === "required") issues.next = m.auth_password_required();
  else if (pwIssue === "too_short") issues.next = m.auth_password_too_short();
  if (newPassword && confirmPassword !== newPassword) {
    issues.confirm = m.auth_password_mismatch();
  }
  fieldErrors = issues;
  if (Object.keys(issues).length > 0) return;

  saving = true;
  const result = await call(
    api.PUT("/auth/password", {
      body: {
        current_password: currentPassword,
        new_password: newPassword,
      },
    }),
  );
  saving = false;

  if (result.kind === "ok") {
    currentPassword = "";
    newPassword = "";
    confirmPassword = "";
    fieldErrors = {};
    notice = { text: m.auth_password_changed(), tone: "done" };
    onchanged?.();
    return;
  }
  if (result.kind === "unreachable") {
    notice = { text: m.state_unreachable(), tone: "error" };
    return;
  }
  const { problem } = result;
  if (isSessionEnded(problem)) {
    notice = { text: m.auth_write_session_expired(), tone: "error", sessionExpired: true };
    return;
  }
  if (problem.status === 422) {
    const mapped: Record<string, string> = {};
    for (const issue of problemErrors(problem)) {
      if (issue.pointer.includes("current_password")) mapped.current = problemText(problem);
      else if (issue.pointer.includes("new_password")) mapped.next = m.auth_password_hint();
    }
    if (Object.keys(mapped).length > 0) {
      fieldErrors = mapped;
      return;
    }
  }
  notice = { text: problemText(problem), tone: "error" };
}
</script>

<Panel title={m.auth_change_password()}>
  <form class="space-y-4" onsubmit={submit} novalidate data-testid="password-change-form">
    <label class="block text-sm">
      <span class="text-muted-foreground">{m.auth_current_password()}</span>
      <input
        name="current_password"
        type={showPassword ? "text" : "password"}
        bind:value={currentPassword}
        autocomplete="current-password"
        disabled={saving}
        aria-invalid={fieldErrors.current ? "true" : undefined}
        class={INPUT}
        data-testid="password-current"
      />
      {#if fieldErrors.current}
        <span class="mt-1 block text-xs text-danger-text" data-testid="password-current-error">
          {fieldErrors.current}
        </span>
      {/if}
    </label>

    <label class="block text-sm">
      <span class="text-muted-foreground">{m.auth_new_password()}</span>
      <div class="relative mt-1">
        <input
          name="new_password"
          type={showPassword ? "text" : "password"}
          bind:value={newPassword}
          minlength={PASSWORD_MIN_LENGTH}
          autocomplete="new-password"
          disabled={saving}
          aria-invalid={fieldErrors.next ? "true" : undefined}
          class="block h-11 w-full rounded-md border border-input bg-background pr-11 pl-3 text-base aria-invalid:border-danger-text disabled:opacity-60"
          data-testid="password-new"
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
      {#if fieldErrors.next}
        <span class="mt-1 block text-xs text-danger-text" data-testid="password-new-error">
          {fieldErrors.next}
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
        disabled={saving}
        aria-invalid={fieldErrors.confirm ? "true" : undefined}
        class={INPUT}
        data-testid="password-confirm"
      />
      {#if fieldErrors.confirm}
        <span class="mt-1 block text-xs text-danger-text" data-testid="password-confirm-error">
          {fieldErrors.confirm}
        </span>
      {/if}
    </label>

    {#if notice?.sessionExpired}
      <SessionExpiredNotice />
    {:else if notice}
      <p
        class="text-sm {notice.tone === 'error' ? 'text-danger-text' : 'text-muted-foreground'}"
        role={notice.tone === "error" ? "alert" : "status"}
        data-testid="password-notice"
      >
        {notice.text}
      </p>
    {/if}

    <div class="flex justify-end">
      <Button type="submit" disabled={saving} data-testid="password-submit">
        {saving ? m.auth_password_saving() : m.auth_change_password()}
      </Button>
    </div>
  </form>
</Panel>
