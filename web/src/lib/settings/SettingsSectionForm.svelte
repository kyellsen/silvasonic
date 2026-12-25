<script lang="ts">
// Editable form for one writable station settings section (PATCH /settings/{section}).
// Reads GET /settings/{section} on mount for its ETag (If-Match), validates
// client-side and maps RFC 9457 Problem Details (422 errors[], 409 deletion
// confirmations, 412 conflicts, 403 writes_disabled, 503 transient busy).
import TriangleAlert from "@lucide/svelte/icons/triangle-exclamation-point";
import { onMount, tick } from "svelte";
import {
  type ApiResult,
  api,
  call,
  isSessionEnded,
  isTransient,
  type Schemas,
} from "#lib/api/client.ts";
import type { Problem } from "#lib/api/problem.ts";
import { Query } from "#lib/api/query.svelte.ts";
import SessionExpiredNotice from "#lib/auth/SessionExpiredNotice.svelte";
import { auth } from "#lib/auth/session.svelte.ts";
import ConfirmDialog, { type Question } from "#lib/components/ConfirmDialog.svelte";
import Facts from "#lib/components/Facts.svelte";
import QueryView from "#lib/components/QueryView.svelte";
import { buttonVariants } from "#lib/components/ui/button/index.ts";
import { i18n, problemText } from "#lib/i18n/locale.svelte.ts";
import { m } from "#lib/paraglide/messages.js";
import { station } from "#lib/shell/station.svelte.ts";
import { problemRows } from "./fields.ts";
import {
  asSettingsPatch,
  deletionConfirmKind,
  draftOfSection,
  emptyDraftOfSection,
  enumOptionLabel,
  type FieldSpec,
  formFieldLabel,
  isDirtySection,
  isSettingsInvalid,
  issuesFromProblem,
  patchOfSection,
  readOnlyRows,
  rebaseSectionDraft,
  repairPatchOfSection,
  SECTION_FIELDS,
  type SectionDraft,
  type SectionIssues,
  sectionIssueText,
  type WritableSection,
} from "./section-form.ts";

let {
  section,
  zoneless = false,
  onupdated,
  onclose,
}: {
  section: WritableSection;
  zoneless?: boolean;
  /** Called with the updated section payload after a successful PATCH. */
  onupdated: (data: Record<string, unknown>) => void;
  /** Called when the user closes the inline section editor. */
  onclose: () => void;
} = $props();

const INPUT =
  "mt-1 block h-11 w-full rounded-md border border-input bg-background px-3 text-base aria-invalid:border-danger-text disabled:opacity-60";

interface Notice {
  text: string;
  tone: "done" | "calm" | "error";
  sessionExpired?: boolean;
}

const read = new Query<Schemas["SettingsSectionValue"]>();
let base = $state<Record<string, unknown> | null>(null);
let invalidProblem = $state<Problem | null>(null);
let etag = $state<string | null>(null);
let draft = $state<SectionDraft>({});
let touchedKeys = $state<string[]>([]);
let issues = $state<SectionIssues>({});
let notice = $state<Notice | null>(null);
let sending = $state(false);
let question = $state<Question | null>(null);
let formEl = $state<HTMLFormElement | null>(null);

let writable = $derived(auth.can("admin"));
let specs = $derived(SECTION_FIELDS[section]);
let repairing = $derived(base === null && invalidProblem !== null);
let touched = $derived(new Set(touchedKeys));
let reading = $derived(
  base !== null
    ? patchOfSection(section, base, draft)
    : repairing
      ? repairPatchOfSection(section, draft, touched)
      : null,
);
let dirty = $derived(base !== null ? isDirtySection(section, base, draft) : touchedKeys.length > 0);
let changed = $derived(
  reading !== null && (reading.kind === "invalid" || Object.keys(reading.body).length > 0),
);
let readonlyInfo = $derived(base ? readOnlyRows(section, base, i18n.locale, zoneless) : []);

function updateTouched(spec: FieldSpec, value: string | boolean): void {
  if (
    repairing &&
    spec.kind !== "boolean" &&
    !spec.nullable &&
    typeof value === "string" &&
    value.trim() === ""
  ) {
    touchedKeys = touchedKeys.filter((k) => k !== spec.key);
    return;
  }
  if (!touchedKeys.includes(spec.key)) touchedKeys = [...touchedKeys, spec.key];
}

function fieldId(key: string): string {
  return `settings-${section}-${key.replaceAll(".", "-")}`;
}

function issueId(key: string): string {
  return `${fieldId(key)}-issue`;
}

function settle(result: Extract<ApiResult<Schemas["SettingsSectionValue"]>, { kind: "ok" }>): void {
  const data = result.data as Record<string, unknown>;
  base = data;
  invalidProblem = null;
  etag = result.response.headers.get("etag");
  draft = draftOfSection(section, data);
  touchedKeys = [];
  issues = {};
}

async function load(signal?: AbortSignal): Promise<ApiResult<Schemas["SettingsSectionValue"]>> {
  const result = await call(
    api.GET("/settings/{section}", {
      params: { path: { section } },
      signal,
    }),
  );
  if (result.kind === "ok") {
    settle(result);
    return result;
  }
  if (result.kind === "problem" && isSettingsInvalid(result.problem)) {
    base = null;
    invalidProblem = result.problem;
    etag = result.response.headers.get("etag");
    draft = emptyDraftOfSection(section);
    touchedKeys = [];
    issues = issuesFromProblem(section, result.problem);
    return {
      kind: "ok",
      data: {} as Schemas["SettingsSectionValue"],
      response: result.response,
    };
  }
  return result;
}

onMount(() => {
  void read.load((signal) => load(signal));
  return () => read.abort();
});

function clearIssue(key: string): void {
  if (issues[key]) {
    const { [key]: _removed, ...rest } = issues;
    issues = rest;
  }
  if (section === "storage" && issues.thresholds) {
    const { thresholds: _removed, ...rest } = issues;
    issues = rest;
  }
  if (section === "sync" && key.startsWith("window.") && issues.window) {
    const { window: _removed, ...rest } = issues;
    issues = rest;
  }
  if (section === "sync" && key.startsWith("archive.budget_") && issues.budget) {
    const { budget: _removed, ...rest } = issues;
    issues = rest;
  }
}

async function focusFirstInvalid(): Promise<void> {
  await tick();
  const invalid = formEl?.querySelector<HTMLElement>('[aria-invalid="true"]');
  invalid?.focus();
}

async function sendPatch(body: Record<string, unknown>, confirm = false): Promise<void> {
  if ((base === null && !repairing) || sending) return;
  sending = true;
  const wasRepairing = repairing;
  const before = base !== null ? draftOfSection(section, base) : null;
  const result = await call(
    api.PATCH("/settings/{section}", {
      params: {
        path: { section },
        header: { "If-Match": etag ?? "" },
        query: confirm ? { confirm: true } : undefined,
      },
      body: asSettingsPatch(body),
      headers: { "Content-Type": "application/merge-patch+json" },
    }),
  );
  sending = false;
  if (result.kind === "ok") {
    settle(result);
    onupdated(result.data as Record<string, unknown>);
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
  const confirmKind = deletionConfirmKind(problem);
  if (confirmKind && !confirm) {
    question = {
      title:
        confirmKind === "would_delete_recordings"
          ? m.settings_confirm_delete_recordings_title()
          : m.settings_confirm_delete_detections_title(),
      text: [problemText(problem)],
      action: m.settings_confirm_delete_action(),
      destructive: true,
      run: () => sendPatch(body, true),
    };
    return;
  }
  if (problem.code === "precondition_failed" || problem.code === "precondition_required") {
    const typed = $state.snapshot(draft);
    const prevTouched = [...touchedKeys];
    const again = await load();
    if (again.kind === "ok") {
      if (base !== null && before !== null) {
        draft = rebaseSectionDraft(section, typed, before, draftOfSection(section, base));
      } else if (wasRepairing && repairing) {
        draft = typed;
        touchedKeys = prevTouched;
      } else if (base !== null && wasRepairing) {
        const nextDraft = draftOfSection(section, base);
        for (const key of prevTouched) {
          if (key in typed) nextDraft[key] = typed[key] as string | boolean;
        }
        draft = nextDraft;
      }
    }
    notice = {
      text:
        problem.code === "precondition_failed"
          ? m.settings_changed_elsewhere()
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
  if (problem.status === 422) {
    issues = issuesFromProblem(section, problem);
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
  if ((base === null && !repairing) || reading === null || sending) return;
  notice = null;
  if (reading.kind === "invalid") {
    issues = reading.issues;
    await focusFirstInvalid();
    return;
  }
  issues = {};
  if (Object.keys(reading.body).length === 0) return;
  await sendPatch(reading.body);
}

function discard(): void {
  if (base !== null) {
    draft = draftOfSection(section, base);
    issues = {};
  } else if (repairing) {
    draft = emptyDraftOfSection(section);
    touchedKeys = [];
    issues = invalidProblem ? issuesFromProblem(section, invalidProblem) : {};
  }
  notice = null;
}

function inputModeFor(spec: FieldSpec): "numeric" | "decimal" | undefined {
  if (spec.kind === "integer") return "numeric";
  if (spec.kind === "number") return "decimal";
  return undefined;
}

function placeholderFor(spec: FieldSpec): string | undefined {
  if (spec.kind === "time") return "22:00";
  if (spec.kind === "date") return "2026-12-31";
  if (spec.key === "bandwidth_limit_bytes_per_s") return m.settings_value_unlimited();
  if (spec.key === "detection_max_age_days") return m.settings_value_keep();
  if (spec.key === "archive.budget_bytes") return m.settings_value_no_budget();
  return undefined;
}

function isFieldInvalid(spec: FieldSpec): boolean {
  if (issues[spec.key]) return true;
  if (
    section === "storage" &&
    issues.thresholds &&
    (spec.key === "warning_percent" ||
      spec.key === "critical_percent" ||
      spec.key === "emergency_percent")
  ) {
    return true;
  }
  if (section === "sync" && issues.window && spec.key.startsWith("window.")) return true;
  if (section === "sync" && issues.budget && spec.key.startsWith("archive.budget_")) return true;
  return false;
}
</script>

<QueryView state={read.state} lines={4}>
  {#snippet children()}
    <form
      bind:this={formEl}
      class="space-y-4 rounded-lg border border-border bg-muted/20 p-4"
      onsubmit={save}
      novalidate
      data-testid="settings-form-{section}"
    >
      {#if invalidProblem}
        <div
          class="flex items-start gap-3 rounded-lg bg-danger-soft px-3 py-2 text-sm"
          data-testid="settings-invalid"
        >
          <TriangleAlert class="mt-0.5 size-4 shrink-0 text-danger-text" aria-hidden="true" />
          <div class="min-w-0 space-y-1">
            <p class="text-danger-text">{problemText(invalidProblem)}</p>
            <p class="text-muted-foreground">{m.settings_invalid_text()}</p>
            <Facts rows={problemRows(section, invalidProblem)} />
            <p class="text-muted-foreground">{m.settings_repair_hint()}</p>
          </div>
        </div>
      {/if}
      <fieldset class="space-y-4" disabled={!writable || sending}>
        <div class="grid gap-3.5 sm:grid-cols-2">
          {#each specs as spec (spec.key)}
            {@const id = fieldId(spec.key)}
            {@const fieldError = issues[spec.key]}
            {#if spec.kind === "boolean"}
              <div class="sm:col-span-2">
                <label for={id} class="flex min-h-11 items-center gap-2.5 text-sm">
                  <input
                    {id}
                    type="checkbox"
                    name={spec.key}
                    class="size-5 accent-primary"
                    checked={Boolean(draft[spec.key])}
                    onchange={(event) => {
                      const next = event.currentTarget.checked;
                      draft[spec.key] = next;
                      updateTouched(spec, next);
                      clearIssue(spec.key);
                    }}
                    data-testid="settings-input-{section}-{spec.key}"
                  />
                  <span>{formFieldLabel(section, spec.key)}</span>
                </label>
                {#if fieldError}
                  <p id={issueId(spec.key)} class="mt-1 text-sm text-danger-text" data-testid="settings-issue-{section}-{spec.key}">
                    {sectionIssueText(fieldError)}
                  </p>
                {/if}
              </div>
            {:else if spec.kind === "enum"}
              <label for={id} class="block text-sm">
                <span class="text-muted-foreground">{formFieldLabel(section, spec.key)}</span>
                <select
                  {id}
                  name={spec.key}
                  value={String(draft[spec.key] ?? "")}
                  onchange={(event) => {
                    const next = event.currentTarget.value;
                    draft[spec.key] = next;
                    updateTouched(spec, next);
                    clearIssue(spec.key);
                  }}
                  aria-invalid={isFieldInvalid(spec) ? "true" : undefined}
                  aria-describedby={fieldError ? issueId(spec.key) : undefined}
                  class={INPUT}
                  data-testid="settings-input-{section}-{spec.key}"
                >
                  {#if repairing}
                    <option value="">{m.settings_repair_unchanged()}</option>
                  {/if}
                  {#each spec.options ?? [] as option (option)}
                    <option value={option}>{enumOptionLabel(option)}</option>
                  {/each}
                </select>
                {#if fieldError}
                  <span id={issueId(spec.key)} class="mt-1 block text-danger-text" data-testid="settings-issue-{section}-{spec.key}">
                    {sectionIssueText(fieldError)}
                  </span>
                {/if}
              </label>
            {:else}
              <label for={id} class="block text-sm">
                <span class="text-muted-foreground">
                  {formFieldLabel(section, spec.key)}{#if spec.unit}{" "}({spec.unit}){/if}
                </span>
                <input
                  {id}
                  type="text"
                  name={spec.key}
                  value={String(draft[spec.key] ?? "")}
                  oninput={(event) => {
                    const next = event.currentTarget.value;
                    draft[spec.key] = next;
                    updateTouched(spec, next);
                    clearIssue(spec.key);
                  }}
                  inputmode={inputModeFor(spec)}
                  placeholder={placeholderFor(spec)}
                  autocomplete="off"
                  autocorrect="off"
                  autocapitalize="none"
                  spellcheck={false}
                  aria-invalid={isFieldInvalid(spec) ? "true" : undefined}
                  aria-describedby={fieldError ? issueId(spec.key) : undefined}
                  class={INPUT}
                  data-testid="settings-input-{section}-{spec.key}"
                />
                {#if fieldError}
                  <span id={issueId(spec.key)} class="mt-1 block text-danger-text" data-testid="settings-issue-{section}-{spec.key}">
                    {sectionIssueText(fieldError)}
                  </span>
                {/if}
              </label>
            {/if}
          {/each}
        </div>

        {#if issues.thresholds}
          <p class="text-sm text-danger-text" data-testid="settings-issue-{section}-thresholds">
            {sectionIssueText(issues.thresholds)}
          </p>
        {/if}
        {#if issues.window}
          <p class="text-sm text-danger-text" data-testid="settings-issue-{section}-window">
            {sectionIssueText(issues.window)}
          </p>
        {/if}
        {#if issues.budget}
          <p class="text-sm text-danger-text" data-testid="settings-issue-{section}-budget">
            {sectionIssueText(issues.budget)}
          </p>
        {/if}
      </fieldset>

      {#if notice?.sessionExpired}
        <SessionExpiredNotice />
      {:else if notice}
        <p
          class="text-sm {notice.tone === 'error' ? 'text-danger-text' : 'text-muted-foreground'}"
          role={notice.tone === "error" ? "alert" : "status"}
          data-testid="settings-notice-{section}"
        >
          {notice.text}
        </p>
      {/if}

      <div class="flex flex-wrap justify-end gap-2">
        <button
          type="button"
          class={buttonVariants({ variant: "ghost", size: "sm" })}
          onclick={onclose}
          data-testid="settings-close-{section}"
        >
          {m.settings_action_close()}
        </button>
        {#if writable}
          <button
            type="button"
            class={buttonVariants({ variant: "outline", size: "sm" })}
            disabled={!dirty || sending}
            onclick={discard}
            data-testid="settings-discard-{section}"
          >
            {m.station_discard()}
          </button>
          <button
            type="submit"
            class={buttonVariants({ variant: "default", size: "sm" })}
            disabled={!changed || sending}
            data-testid="settings-save-{section}"
          >
            {m.station_save()}
          </button>
        {/if}
      </div>

      {#if readonlyInfo.length > 0}
        <div class="border-t border-border pt-3">
          <h4 class="mb-1 text-xs font-medium text-muted-foreground">
            {m.settings_readonly_heading()}
          </h4>
          <Facts rows={readonlyInfo} />
        </div>
      {/if}
    </form>
  {/snippet}
</QueryView>

<ConfirmDialog bind:question />
