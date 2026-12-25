<script lang="ts">
// Editable settings form for one microphone inside the Station inspector
// (PATCH /microphones/{microphone_id}). Fetches GET /microphones/{id} for its
// ETag (If-Match) and GET /microphone-profiles for available profile choices.
import { tick, untrack } from "svelte";
import {
  type ApiResult,
  api,
  call,
  isSessionEnded,
  isTransient,
  type Schemas,
} from "#lib/api/client.ts";
import { Query } from "#lib/api/query.svelte.ts";
import SessionExpiredNotice from "#lib/auth/SessionExpiredNotice.svelte";
import { auth } from "#lib/auth/session.svelte.ts";
import ConfirmDialog, { type Question } from "#lib/components/ConfirmDialog.svelte";
import QueryView from "#lib/components/QueryView.svelte";
import { buttonVariants } from "#lib/components/ui/button/index.ts";
import { problemText } from "#lib/i18n/locale.svelte.ts";
import { enrollmentLabel } from "#lib/labels.ts";
import { m } from "#lib/paraglide/messages.js";
import { station } from "#lib/shell/station.svelte.ts";
import {
  changeOfMicrophone,
  draftOfMicrophone,
  ENROLLMENT_STATES,
  type EnrollmentState,
  isDirtyMicrophone,
  MICROPHONE_NAME_MAX,
  type MicrophoneConfirmKind,
  type MicrophoneDraft,
  type MicrophoneField,
  type MicrophoneIssues,
  microphoneConfirmKind,
  microphoneConflictText,
  microphoneIssuesOf,
  microphoneIssueText,
  profileOptionsFor,
  rebaseMicrophoneDraft,
} from "./microphone-form.ts";

let {
  microphoneId,
  focusRequest,
  onProfileChange,
}: {
  microphoneId: string;
  /** Token incremented when opened via a card's Edit control; focuses the first field once loaded. */
  focusRequest?: number;
  /** Notifies the enclosing inspector whenever the form's current profile choice changes. */
  onProfileChange?: (slug: string) => void;
} = $props();

const INPUT =
  "mt-1 block h-11 w-full rounded-md border border-input bg-background px-3 text-base aria-invalid:border-danger-text disabled:opacity-60";

interface Notice {
  text: string;
  tone: "done" | "calm" | "error";
  sessionExpired?: boolean;
}

const read = new Query<Schemas["Microphone"]>();
let base = $state<Schemas["Microphone"] | null>(null);
let etag = $state<string | null>(null);
let profiles = $state<Schemas["MicrophoneProfile"][]>([]);
let draft = $state<MicrophoneDraft>({
  name: "",
  enabled: false,
  enrollment_state: "pending",
  profile_slug: "",
});
let issues = $state<MicrophoneIssues>({});
let notice = $state<Notice | null>(null);
let sending = $state(false);
let question = $state<Question | null>(null);
let formEl = $state<HTMLFormElement | null>(null);

let currentId = $derived(microphoneId);
let writable = $derived(auth.can("operator"));
let reading = $derived(base ? changeOfMicrophone(base, draft) : null);
let dirty = $derived(base !== null && isDirtyMicrophone(base, draft));
let changed = $derived(
  reading !== null && (reading.kind === "invalid" || Object.keys(reading.body).length > 0),
);
let profileOptions = $derived(profileOptionsFor(base?.profile_slug, profiles));

function settle(result: Extract<ApiResult<Schemas["Microphone"]>, { kind: "ok" }>): void {
  base = result.data;
  etag = result.response.headers.get("etag");
  draft = draftOfMicrophone(result.data);
  issues = {};
}

function syncIntoStationList(updated: Schemas["Microphone"]): void {
  const page = station.microphones.data;
  if (!page) return;
  const items = page.items.map((item) => (item.id === updated.id ? updated : item));
  void station.microphones.load(() =>
    Promise.resolve({
      kind: "ok" as const,
      data: { ...page, items },
      response: new Response(),
    }),
  );
}

async function loadMicrophone(
  id: string,
  signal?: AbortSignal,
): Promise<ApiResult<Schemas["Microphone"]>> {
  const result = await call(
    api.GET("/microphones/{microphone_id}", {
      params: { path: { microphone_id: id } },
      signal,
    }),
  );
  if (result.kind === "ok") settle(result);
  return result;
}

async function loadProfiles(signal?: AbortSignal): Promise<void> {
  const result = await call(api.GET("/microphone-profiles", { signal }));
  if (result.kind === "ok") {
    profiles = result.data.items;
  }
}

$effect(() => {
  const id = currentId;
  const controller = new AbortController();
  untrack(() => {
    base = null;
    etag = null;
    issues = {};
    notice = null;
    question = null;
    void read.load((signal) => loadMicrophone(id, signal));
    void loadProfiles(controller.signal);
  });
  return () => {
    read.abort();
    controller.abort();
  };
});

let lastFocused = 0;
$effect(() => {
  const token = focusRequest;
  const loaded = read.state.kind === "ok";
  const form = formEl;
  if (!token || token === lastFocused || !loaded || !form) return;
  lastFocused = token;
  void tick().then(() => {
    form.scrollIntoView({ block: "nearest" });
    form.querySelector<HTMLElement>('[data-testid="microphone-name"]')?.focus();
  });
});

// Let the enclosing inspector follow the profile chosen in the form once loaded
// (covers initial load, selection changes, discard, rebase, and saved updates).
$effect(() => {
  if (base === null) return;
  const slug = draft.profile_slug;
  untrack(() => onProfileChange?.(slug));
});

function clearIssue(field: MicrophoneField): void {
  if (issues[field]) {
    const { [field]: _removed, ...rest } = issues;
    issues = rest;
  }
}

function issue(field: MicrophoneField): string | null {
  const code = issues[field];
  return code ? microphoneIssueText(field, code) : null;
}

async function focusFirstInvalid(): Promise<void> {
  await tick();
  const invalid = formEl?.querySelector<HTMLElement>('[aria-invalid="true"]');
  invalid?.focus();
}

function confirmQuestionFor(
  kind: MicrophoneConfirmKind,
  body: Schemas["MicrophoneUpdate"],
): Question {
  if (kind === "disable") {
    return {
      title: m.settings_microphone_confirm_disable_title(),
      text: [m.settings_microphone_confirm_disable_text()],
      action: m.settings_microphone_confirm_disable_action(),
      destructive: true,
      run: () => sendPatch(body),
    };
  }
  return {
    title: m.settings_microphone_confirm_unenroll_title(),
    text: [m.settings_microphone_confirm_unenroll_text()],
    action: m.settings_microphone_confirm_unenroll_action(),
    destructive: true,
    run: () => sendPatch(body),
  };
}

async function sendPatch(body: Schemas["MicrophoneUpdate"]): Promise<void> {
  if (base === null || sending) return;
  sending = true;
  const before = draftOfMicrophone(base);
  const id = base.id;
  const result = await call(
    api.PATCH("/microphones/{microphone_id}", {
      params: {
        path: { microphone_id: id },
        header: { "If-Match": etag ?? "" },
      },
      body,
      headers: { "Content-Type": "application/merge-patch+json" },
    }),
  );
  sending = false;

  if (result.kind === "ok") {
    settle(result);
    syncIntoStationList(result.data);
    notice = { text: m.station_saved(), tone: "done" };
    return;
  }
  if (result.kind === "unreachable") {
    notice = { text: m.state_unreachable(), tone: "calm" };
    return;
  }
  const { problem } = result;
  if (isSessionEnded(problem)) {
    notice = { text: m.auth_write_session_expired(), tone: "error", sessionExpired: true };
    return;
  }
  if (problem.code === "precondition_failed" || problem.code === "precondition_required") {
    const typed = $state.snapshot(draft);
    const again = await loadMicrophone(id);
    if (again.kind === "ok") {
      draft = rebaseMicrophoneDraft(typed, before, draftOfMicrophone(again.data));
    }
    notice = {
      text:
        problem.code === "precondition_failed"
          ? m.settings_microphone_changed_elsewhere()
          : problemText(problem),
      tone: "calm",
    };
    return;
  }
  if (problem.code === "writes_disabled") {
    void station.info.load(() => call(api.GET("/info")));
    notice = { text: problemText(problem), tone: "calm" };
    return;
  }
  if (problem.status === 409) {
    notice = { text: microphoneConflictText(problem), tone: "calm" };
    return;
  }
  if (problem.status === 422) {
    issues = microphoneIssuesOf(problem);
    if (Object.keys(issues).length > 0) {
      await focusFirstInvalid();
      return;
    }
  }
  notice = {
    text: problemText(problem),
    tone: isTransient(problem) || problem.status === 503 ? "calm" : "error",
  };
}

async function save(event: SubmitEvent): Promise<void> {
  event.preventDefault();
  if (base === null || reading === null || sending) return;
  notice = null;
  if (reading.kind === "invalid") {
    issues = reading.issues;
    await focusFirstInvalid();
    return;
  }
  issues = {};
  if (Object.keys(reading.body).length === 0) return;
  const confirmKind = microphoneConfirmKind(base, reading.body);
  if (confirmKind !== null) {
    question = confirmQuestionFor(confirmKind, reading.body);
    return;
  }
  await sendPatch(reading.body);
}

function discard(): void {
  if (base !== null) draft = draftOfMicrophone(base);
  issues = {};
  notice = null;
}
</script>

<section aria-labelledby="microphone-settings-heading">
  <h4 id="microphone-settings-heading" class="mb-2 text-sm font-medium">
    {m.settings_microphone_title()}
  </h4>
  <QueryView state={read.state} lines={4}>
    {#snippet children()}
      <form
        bind:this={formEl}
        class="space-y-4 rounded-lg border border-border bg-muted/20 p-3.5"
        onsubmit={save}
        novalidate
        data-testid="microphone-form"
      >
        <fieldset class="space-y-3.5" disabled={!writable || sending}>
          <label for="mic-name" class="block text-sm">
            <span class="text-muted-foreground">{m.station_name()}</span>
            <input
              id="mic-name"
              name="name"
              type="text"
              value={draft.name}
              oninput={(event) => {
                draft.name = event.currentTarget.value;
                clearIssue("name");
              }}
              maxlength={MICROPHONE_NAME_MAX}
              autocomplete="off"
              aria-invalid={issues.name ? "true" : undefined}
              aria-describedby={issues.name ? "mic-name-issue" : undefined}
              class={INPUT}
              data-testid="microphone-name"
            />
            {#if issue("name")}
              <span id="mic-name-issue" class="mt-1 block text-danger-text" data-testid="microphone-name-issue">
                {issue("name")}
              </span>
            {/if}
          </label>

          <label for="mic-enabled" class="flex min-h-11 items-center gap-2.5 text-sm">
            <input
              id="mic-enabled"
              name="enabled"
              type="checkbox"
              class="size-5 accent-primary"
              checked={draft.enabled}
              onchange={(event) => {
                draft.enabled = event.currentTarget.checked;
                clearIssue("enabled");
              }}
              data-testid="microphone-enabled"
            />
            <span>{m.settings_microphone_enabled()}</span>
          </label>

          <label for="mic-enrollment" class="block text-sm">
            <span class="text-muted-foreground">{m.microphone_enrollment()}</span>
            <select
              id="mic-enrollment"
              name="enrollment_state"
              value={draft.enrollment_state}
              onchange={(event) => {
                draft.enrollment_state = event.currentTarget.value as EnrollmentState;
                clearIssue("enrollment_state");
                clearIssue("profile_slug");
              }}
              aria-invalid={issues.enrollment_state ? "true" : undefined}
              aria-describedby={issues.enrollment_state ? "mic-enrollment-issue" : undefined}
              class={INPUT}
              data-testid="microphone-enrollment"
            >
              {#each ENROLLMENT_STATES as state (state)}
                <option value={state}>{enrollmentLabel(state)}</option>
              {/each}
            </select>
            {#if issue("enrollment_state")}
              <span id="mic-enrollment-issue" class="mt-1 block text-danger-text" data-testid="microphone-enrollment-issue">
                {issue("enrollment_state")}
              </span>
            {/if}
          </label>

          <label for="mic-profile" class="block text-sm">
            <span class="text-muted-foreground">{m.microphone_profile()}</span>
            <select
              id="mic-profile"
              name="profile_slug"
              value={draft.profile_slug}
              onchange={(event) => {
                draft.profile_slug = event.currentTarget.value;
                clearIssue("profile_slug");
              }}
              aria-invalid={issues.profile_slug ? "true" : undefined}
              aria-describedby={issues.profile_slug ? "mic-profile-issue" : "mic-profile-hint"}
              class={INPUT}
              data-testid="microphone-profile"
            >
              <option value="">{m.settings_microphone_profile_none()}</option>
              {#each profileOptions as option (option.slug)}
                <option value={option.slug}>{option.label}</option>
              {/each}
            </select>
            {#if issue("profile_slug")}
              <span id="mic-profile-issue" class="mt-1 block text-danger-text" data-testid="microphone-profile-issue">
                {issue("profile_slug")}
              </span>
            {/if}
            <span id="mic-profile-hint" class="mt-1 block text-xs text-muted-foreground">
              {m.settings_microphone_profile_hint()}
            </span>
          </label>
        </fieldset>

        {#if notice?.sessionExpired}
          <SessionExpiredNotice />
        {:else if notice}
          <p
            class="text-sm {notice.tone === 'error' ? 'text-danger-text' : 'text-muted-foreground'}"
            role={notice.tone === "error" ? "alert" : "status"}
            data-testid="microphone-notice"
          >
            {notice.text}
          </p>
        {/if}

        {#if writable}
          <div class="flex flex-wrap justify-end gap-2">
            <button
              type="button"
              class={buttonVariants({ variant: "outline", size: "sm" })}
              disabled={!dirty || sending}
              onclick={discard}
              data-testid="microphone-discard"
            >
              {m.station_discard()}
            </button>
            <button
              type="submit"
              class={buttonVariants({ variant: "default", size: "sm" })}
              disabled={!changed || sending}
              data-testid="microphone-save"
            >
              {m.station_save()}
            </button>
          </div>
        {/if}
      </form>
    {/snippet}
  </QueryView>
</section>

<ConfirmDialog bind:question />
