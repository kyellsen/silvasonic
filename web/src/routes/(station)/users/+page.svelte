<script lang="ts">
// Admin Users & 3-Roles CRUD (`GET/POST /users`, `PATCH/DELETE /users/{user_id}`).
// Handles RFC 9457 Problem Details including `session_required`, `403`, `409`
// (last active admin protection / username conflict), and `422` validation errors.
import { onMount } from "svelte";
import { api, call, isSessionEnded, type Schemas } from "#lib/api/client.ts";
import { Listing } from "#lib/api/listing.svelte.ts";
import { problemErrors } from "#lib/api/problem.ts";
import {
  PASSWORD_MIN_LENGTH,
  ROLES,
  type Role,
  roleDescription,
  roleLabel,
  validatePassword,
} from "#lib/auth/roles.ts";
import SessionExpiredNotice from "#lib/auth/SessionExpiredNotice.svelte";
import { auth } from "#lib/auth/session.svelte.ts";
import ConfirmDialog, { type Question } from "#lib/components/ConfirmDialog.svelte";
import ListFooter from "#lib/components/ListFooter.svelte";
import PageHead from "#lib/components/PageHead.svelte";
import Panel from "#lib/components/Panel.svelte";
import QueryView from "#lib/components/QueryView.svelte";
import { Button } from "#lib/components/ui/button/index.ts";
import { formatDateTime } from "#lib/format/time.ts";
import { i18n, LANGUAGE_NAMES, problemText } from "#lib/i18n/locale.svelte.ts";
import { m } from "#lib/paraglide/messages.js";
import { range } from "#lib/range/range.svelte.ts";

const INPUT =
  "mt-1 block h-10 w-full rounded-md border border-input bg-background px-3 text-sm aria-invalid:border-danger-text disabled:opacity-60";

const users = new Listing<Schemas["User"]>();
let notice = $state<{ text: string; tone: "done" | "error"; sessionExpired?: boolean } | null>(
  null,
);
let question = $state<Question | null>(null);

// Create user form state
let newUsername = $state("");
let newDisplayName = $state("");
let newRole = $state<Role>("viewer");
let newPassword = $state("");
let newLanguage = $state<string>("");
let creating = $state(false);
let createErrors = $state<Record<string, string>>({});

// Inline edit state
let editingId = $state<string | null>(null);
let editDisplayName = $state("");
let editRole = $state<Role>("viewer");
let editActive = $state(true);
let editLanguage = $state<string>("");
let editPassword = $state("");
let savingEdit = $state(false);
let editErrors = $state<Record<string, string>>({});
let deletingId = $state<string | null>(null);

let isAdmin = $derived(auth.hasRole("admin"));

function loadUsers(): void {
  if (!isAdmin) return;
  void users.load((cursor, signal) =>
    call(
      api.GET("/users", {
        params: { query: cursor ? { cursor } : undefined },
        signal,
      }),
    ),
  );
}

onMount(() => {
  loadUsers();
  return () => users.abort();
});

function startEdit(user: Schemas["User"]): void {
  editingId = user.id;
  editDisplayName = user.display_name ?? "";
  editRole = user.role;
  editActive = user.active;
  editLanguage = user.language ?? "";
  editPassword = "";
  editErrors = {};
  notice = null;
}

function cancelEdit(): void {
  editingId = null;
  editErrors = {};
}

async function createUser(event: SubmitEvent): Promise<void> {
  event.preventDefault();
  if (creating) return;
  notice = null;
  const issues: Record<string, string> = {};
  if (!newUsername.trim()) issues.username = m.auth_username_required();
  const pwIssue = validatePassword(newPassword);
  if (pwIssue === "required") issues.password = m.auth_password_required();
  else if (pwIssue === "too_short") issues.password = m.auth_password_too_short();
  createErrors = issues;
  if (Object.keys(issues).length > 0) return;

  creating = true;
  const trimmedDisplay = newDisplayName.trim();
  const result = await call(
    api.POST("/users", {
      body: {
        username: newUsername.trim(),
        password: newPassword,
        role: newRole,
        ...(trimmedDisplay ? { display_name: trimmedDisplay } : {}),
        ...(newLanguage ? { language: newLanguage } : {}),
      },
    }),
  );
  creating = false;

  if (result.kind === "ok") {
    notice = { text: m.users_created({ username: result.data.username }), tone: "done" };
    newUsername = "";
    newDisplayName = "";
    newPassword = "";
    newRole = "viewer";
    newLanguage = "";
    createErrors = {};
    loadUsers();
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
      if (issue.pointer.includes("username")) mapped.username = problemText(problem);
      else if (issue.pointer.includes("password")) mapped.password = m.auth_password_hint();
    }
    if (Object.keys(mapped).length > 0) {
      createErrors = mapped;
      return;
    }
  }
  notice = { text: problemText(problem), tone: "error" };
}

async function saveEdit(user: Schemas["User"], event: SubmitEvent): Promise<void> {
  event.preventDefault();
  if (savingEdit) return;
  notice = null;
  const issues: Record<string, string> = {};
  if (editPassword.length > 0 && validatePassword(editPassword) === "too_short") {
    issues.password = m.auth_password_too_short();
  }
  editErrors = issues;
  if (Object.keys(issues).length > 0) return;

  const body: Schemas["UserUpdate"] = {
    display_name: editDisplayName.trim() || null,
    role: editRole,
    active: editActive,
    language: editLanguage || null,
    ...(editPassword ? { password: editPassword } : {}),
  };

  savingEdit = true;
  const result = await call(
    api.PATCH("/users/{user_id}", {
      params: { path: { user_id: user.id } },
      body,
      headers: { "Content-Type": "application/merge-patch+json" },
    }),
  );
  savingEdit = false;

  if (result.kind === "ok") {
    editingId = null;
    editErrors = {};
    notice = { text: m.users_saved({ username: result.data.username }), tone: "done" };
    loadUsers();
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
      if (issue.pointer.includes("password")) mapped.password = m.auth_password_hint();
    }
    if (Object.keys(mapped).length > 0) {
      editErrors = mapped;
      return;
    }
  }
  notice = { text: problemText(problem), tone: "error" };
}

function askDelete(user: Schemas["User"]): void {
  question = {
    title: m.users_delete_confirm_title({ username: user.username }),
    text: [m.users_delete_confirm_text({ username: user.username })],
    action: m.users_delete_confirm_action(),
    destructive: true,
    run: () => deleteUser(user),
  };
}

async function deleteUser(user: Schemas["User"]): Promise<void> {
  if (deletingId !== null) return;
  deletingId = user.id;
  notice = null;
  const result = await call(
    api.DELETE("/users/{user_id}", {
      params: { path: { user_id: user.id } },
    }),
  );
  deletingId = null;

  if (result.kind === "ok") {
    if (editingId === user.id) editingId = null;
    notice = { text: m.users_deleted({ username: user.username }), tone: "done" };
    loadUsers();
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

<PageHead title={m.users_title()} />

{#if !isAdmin}
  <Panel title={m.users_title()}>
    <p class="text-sm text-muted-foreground" role="status" data-testid="users-forbidden">
      {m.auth_admin_required()}
    </p>
  </Panel>
{:else}
  <div class="grid max-w-4xl gap-3.5" data-testid="users-page">
    {#if notice?.sessionExpired}
      <SessionExpiredNotice />
    {:else if notice}
      <p
        class="rounded-lg px-3.5 py-2.5 text-sm {notice.tone === 'error'
          ? 'bg-danger-soft text-danger-text'
          : 'bg-muted text-foreground'}"
        role={notice.tone === "error" ? "alert" : "status"}
        data-testid="users-notice"
      >
        {notice.text}
      </p>
    {/if}

    <Panel title={m.users_create_heading()}>
      <form class="space-y-4" onsubmit={createUser} novalidate data-testid="user-create-form">
        <div class="grid gap-3.5 sm:grid-cols-2">
          <label class="block text-sm">
            <span class="text-muted-foreground">{m.auth_username()}</span>
            <input
              name="username"
              type="text"
              bind:value={newUsername}
              maxlength={64}
              autocomplete="off"
              autocapitalize="none"
              spellcheck={false}
              disabled={creating}
              aria-invalid={createErrors.username ? "true" : undefined}
              class={INPUT}
              data-testid="user-create-username"
            />
            {#if createErrors.username}
              <span class="mt-1 block text-xs text-danger-text" data-testid="user-create-username-error">
                {createErrors.username}
              </span>
            {/if}
          </label>

          <label class="block text-sm">
            <span class="text-muted-foreground">{m.auth_display_name()}</span>
            <input
              name="display_name"
              type="text"
              bind:value={newDisplayName}
              maxlength={100}
              autocomplete="off"
              disabled={creating}
              class={INPUT}
              data-testid="user-create-display-name"
            />
          </label>

          <label class="block text-sm">
            <span class="text-muted-foreground">{m.auth_role()}</span>
            <select
              name="role"
              bind:value={newRole}
              disabled={creating}
              class={INPUT}
              data-testid="user-create-role"
            >
              {#each ROLES as role (role)}
                <option value={role}>{roleLabel(role)}</option>
              {/each}
            </select>
            <span class="mt-1 block text-xs text-muted-foreground">{roleDescription(newRole)}</span>
          </label>

          <label class="block text-sm">
            <span class="text-muted-foreground">{m.users_language()}</span>
            <select
              name="language"
              bind:value={newLanguage}
              disabled={creating}
              class={INPUT}
              data-testid="user-create-language"
            >
              <option value="">{m.users_language_station()}</option>
              {#each i18n.locales as locale (locale)}
                <option value={locale}>{LANGUAGE_NAMES[locale]()}</option>
              {/each}
            </select>
          </label>

          <label class="block text-sm sm:col-span-2">
            <span class="text-muted-foreground">{m.auth_password()}</span>
            <input
              name="password"
              type="password"
              bind:value={newPassword}
              minlength={PASSWORD_MIN_LENGTH}
              autocomplete="new-password"
              disabled={creating}
              aria-invalid={createErrors.password ? "true" : undefined}
              class={INPUT}
              data-testid="user-create-password"
            />
            <span class="mt-1 block text-xs text-muted-foreground">{m.auth_password_hint()}</span>
            {#if createErrors.password}
              <span class="mt-1 block text-xs text-danger-text" data-testid="user-create-password-error">
                {createErrors.password}
              </span>
            {/if}
          </label>
        </div>

        <div class="flex justify-end">
          <Button type="submit" disabled={creating} data-testid="user-create-submit">
            {creating ? m.users_creating() : m.users_create_button()}
          </Button>
        </div>
      </form>
    </Panel>

    <Panel title={m.users_title()} follows="now">
      <QueryView state={users.state} lines={4}>
        {#snippet children(shown)}
          {#if shown.items.length === 0}
            <p class="text-sm text-muted-foreground" data-testid="users-none">{m.users_none()}</p>
          {:else}
            <ul class="divide-y text-sm" data-testid="users-list">
              {#each shown.items as user (user.id)}
                <li class="py-3.5" data-testid="user-row" data-user-id={user.id}>
                  <div class="flex flex-wrap items-center justify-between gap-3">
                    <div class="min-w-0 flex-1 space-y-0.5">
                      <div class="flex flex-wrap items-center gap-2">
                        <span class="truncate font-medium">{user.username}</span>
                        {#if user.display_name}
                          <span class="truncate text-muted-foreground">({user.display_name})</span>
                        {/if}
                        <span class="rounded-full bg-area-soft px-2 py-0.5 text-xs font-medium text-area-text">
                          {roleLabel(user.role)}
                        </span>
                        <span
                          class="rounded-full px-2 py-0.5 text-xs {user.active
                            ? 'bg-muted text-muted-foreground'
                            : 'bg-danger-soft text-danger-text'}"
                        >
                          {user.active ? m.users_active() : m.users_inactive()}
                        </span>
                        {#if auth.user?.id === user.id}
                          <span class="rounded-full border px-2 py-0.5 text-xs text-muted-foreground">
                            {m.users_you()}
                          </span>
                        {/if}
                      </div>
                      <p class="text-xs text-muted-foreground">
                        {m.users_last_login()}:
                        {user.last_login_at
                          ? formatDateTime(new Date(user.last_login_at), i18n.locale, range.zone)
                          : m.users_never_logged_in()}
                      </p>
                    </div>
                    <div class="flex items-center gap-2">
                      {#if editingId !== user.id}
                        <Button
                          type="button"
                          variant="outline"
                          size="sm"
                          onclick={() => startEdit(user)}
                          data-testid="user-edit-{user.username}"
                        >
                          {m.users_edit()}
                        </Button>
                      {/if}
                      <Button
                        type="button"
                        variant="outline"
                        size="sm"
                        disabled={deletingId === user.id}
                        onclick={() => askDelete(user)}
                        data-testid="user-delete-{user.username}"
                      >
                        {m.users_delete()}
                      </Button>
                    </div>
                  </div>

                  {#if editingId === user.id}
                    <form
                      class="mt-3 space-y-3 rounded-lg border border-border bg-muted/20 p-3.5"
                      onsubmit={(event) => saveEdit(user, event)}
                      novalidate
                      data-testid="user-edit-form"
                    >
                      <div class="grid gap-3 sm:grid-cols-2">
                        <label class="block text-sm">
                          <span class="text-muted-foreground">{m.auth_display_name()}</span>
                          <input
                            type="text"
                            bind:value={editDisplayName}
                            maxlength={100}
                            disabled={savingEdit}
                            class={INPUT}
                            data-testid="user-edit-display-name"
                          />
                        </label>

                        <label class="block text-sm">
                          <span class="text-muted-foreground">{m.auth_role()}</span>
                          <select
                            bind:value={editRole}
                            disabled={savingEdit}
                            class={INPUT}
                            data-testid="user-edit-role"
                          >
                            {#each ROLES as role (role)}
                              <option value={role}>{roleLabel(role)}</option>
                            {/each}
                          </select>
                        </label>

                        <label class="block text-sm">
                          <span class="text-muted-foreground">{m.users_language()}</span>
                          <select
                            bind:value={editLanguage}
                            disabled={savingEdit}
                            class={INPUT}
                            data-testid="user-edit-language"
                          >
                            <option value="">{m.users_language_station()}</option>
                            {#each i18n.locales as locale (locale)}
                              <option value={locale}>{LANGUAGE_NAMES[locale]()}</option>
                            {/each}
                          </select>
                        </label>

                        <label class="flex min-h-10 items-center gap-2.5 self-end text-sm">
                          <input
                            type="checkbox"
                            bind:checked={editActive}
                            disabled={savingEdit}
                            class="size-4 accent-primary"
                            data-testid="user-edit-active"
                          />
                          <span>{m.users_active()}</span>
                        </label>

                        <label class="block text-sm sm:col-span-2">
                          <span class="text-muted-foreground">{m.users_reset_password()}</span>
                          <input
                            type="password"
                            bind:value={editPassword}
                            placeholder={m.users_reset_password_placeholder()}
                            autocomplete="new-password"
                            disabled={savingEdit}
                            aria-invalid={editErrors.password ? "true" : undefined}
                            class={INPUT}
                            data-testid="user-edit-password"
                          />
                          {#if editErrors.password}
                            <span class="mt-1 block text-xs text-danger-text" data-testid="user-edit-password-error">
                              {editErrors.password}
                            </span>
                          {/if}
                        </label>
                      </div>

                      <div class="flex flex-wrap justify-end gap-2">
                        <Button
                          type="button"
                          variant="ghost"
                          size="sm"
                          onclick={cancelEdit}
                          data-testid="user-edit-cancel"
                        >
                          {m.action_cancel()}
                        </Button>
                        <Button type="submit" size="sm" disabled={savingEdit} data-testid="user-edit-save">
                          {savingEdit ? m.users_saving() : m.users_save()}
                        </Button>
                      </div>
                    </form>
                  {/if}
                </li>
              {/each}
            </ul>
            <ListFooter listing={users} {shown} failed={m.users_more_failed()} />
          {/if}
        {/snippet}
      </QueryView>
    </Panel>
  </div>

  <ConfirmDialog bind:question />
{/if}
