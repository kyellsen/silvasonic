<script lang="ts">
// This station: its name, where it stands and its time zone (PATCH /station,
// lib/settings/station-form.ts). The panel reads GET /station itself for the
// `ETag` it changes against (`If-Match`); a station changed elsewhere in the
// meantime (`412`) is a calm notice, and the form keeps what was typed here.
// Fields stay locked while the station takes no changes (`writes_enabled`).
// No map, no position of this device, no time zone from this browser: a
// person types or picks every value.
import { onMount } from "svelte";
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
import Panel from "#lib/components/Panel.svelte";
import QueryView from "#lib/components/QueryView.svelte";
import { buttonVariants } from "#lib/components/ui/button/index.ts";
import { i18n, problemText } from "#lib/i18n/locale.svelte.ts";
import { m } from "#lib/paraglide/messages.js";
import { station } from "#lib/shell/station.svelte.ts";
import {
  browserZones,
  changeOf,
  type Draft,
  draftOf,
  type Field,
  formatCoordinate,
  type Issues,
  issuesOf,
  issueText,
  NAME_MAX,
  parsePair,
  rebase,
  zonesFor,
} from "./station-form.ts";

const INPUT =
  "mt-1 block h-11 w-full rounded-md border border-input bg-background px-3 text-base aria-invalid:border-danger-text disabled:opacity-60";

/** A notice after saving: done, a state that passes, or a refusal. */
interface Notice {
  text: string;
  tone: "done" | "calm" | "error";
  sessionExpired?: boolean;
}

const read = new Query<Schemas["Station"]>();
/** What the station has, as last read or answered, and the version it is. */
let base = $state<Schemas["Station"] | null>(null);
let etag = $state<string | null>(null);
let draft = $state<Draft>({ name: "", latitude: "", longitude: "", timezone: "" });
let issues = $state<Issues>({});
let notice = $state<Notice | null>(null);
let sending = $state(false);

let writable = $derived(auth.can("admin"));
let zones = $derived(zonesFor(base?.timezone ?? null, browserZones()));
let reading = $derived(base ? changeOf(base, draft) : null);
/** Whether the form differs from the station as typed: Discard has something to undo. */
let dirty = $derived(
  base !== null && JSON.stringify(draft) !== JSON.stringify(draftOf(base, i18n.locale)),
);
/** Whether Save has something to send, or a field to point out: "52.5" for "52,5" is no change. */
let changed = $derived(
  reading !== null && (reading.kind === "invalid" || Object.keys(reading.body).length > 0),
);

/** Takes an answer of the station as the form's new ground: values, version, and the shell's identity. */
function settle(result: Extract<ApiResult<Schemas["Station"]>, { kind: "ok" }>): void {
  base = result.data;
  etag = result.response.headers.get("etag");
  draft = draftOf(result.data, i18n.locale);
  issues = {};
  void station.identity.load(() => Promise.resolve(result));
}

async function load(signal?: AbortSignal): Promise<ApiResult<Schemas["Station"]>> {
  const result = await call(api.GET("/station", { signal }));
  if (result.kind === "ok") settle(result);
  return result;
}

onMount(() => {
  void read.load((signal) => load(signal));
  return () => read.abort();
});

/** A pair pasted into either coordinate fills both; anything else pastes as usual. */
function paste(event: ClipboardEvent): void {
  const pair = parsePair(event.clipboardData?.getData("text") ?? "");
  if (pair === null) return;
  event.preventDefault();
  draft.latitude = formatCoordinate(pair[0], i18n.locale);
  draft.longitude = formatCoordinate(pair[1], i18n.locale);
  delete issues.latitude;
  delete issues.longitude;
  delete issues.location;
}

function issue(field: Field): string | null {
  const code = issues[field];
  return code ? issueText(field, code) : null;
}

async function save(event: SubmitEvent): Promise<void> {
  event.preventDefault();
  if (base === null || reading === null || sending) return;
  notice = null;
  if (reading.kind === "invalid") {
    issues = reading.issues;
    return;
  }
  issues = {};
  if (Object.keys(reading.body).length === 0) return;
  sending = true;
  const before = draftOf(base, i18n.locale);
  const result = await call(
    api.PATCH("/station", {
      params: { header: { "If-Match": etag ?? "" } },
      body: reading.body,
      headers: { "Content-Type": "application/merge-patch+json" },
    }),
  );
  sending = false;
  if (result.kind === "ok") {
    settle(result);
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
    // Changed elsewhere, or no version known: read the station again and keep what was typed here.
    const typed = $state.snapshot(draft);
    const again = await load();
    if (again.kind === "ok") draft = rebase(typed, before, draftOf(again.data, i18n.locale));
    notice = {
      text:
        problem.code === "precondition_failed"
          ? m.station_changed_elsewhere()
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
    issues = issuesOf(problem);
    if (Object.keys(issues).length > 0) return;
  }
  notice = {
    text: problemText(problem),
    tone: isTransient(problem) || problem.status === 503 ? "calm" : "error",
  };
}

function discard(): void {
  if (base !== null) draft = draftOf(base, i18n.locale);
  issues = {};
  notice = null;
}

function zoneName(zone: string): string {
  return zone.replaceAll("_", " ");
}
</script>

<Panel title={m.station_title()}>
  <QueryView state={read.state} lines={6}>
    {#snippet children()}
      <form class="space-y-5" onsubmit={save} novalidate data-testid="station-form">
        {#if station.info.data && !writable}
          <p class="text-sm text-muted-foreground" role="status" data-testid="station-locked">
            {m.error_writes_disabled()}
          </p>
        {/if}
        <fieldset class="space-y-5" disabled={!writable || sending}>
          <label class="block text-sm">
            <span class="text-muted-foreground">{m.station_name()}</span>
            <input
              name="station-name"
              bind:value={draft.name}
              maxlength={NAME_MAX}
              autocomplete="off"
              aria-invalid={issues.name ? "true" : undefined}
              aria-describedby={issues.name ? "station-name-issue" : undefined}
              class={INPUT}
              data-testid="station-name"
            />
            {#if issue("name")}
              <span id="station-name-issue" class="mt-1 block text-danger-text" data-testid="station-name-issue">{issue("name")}</span>
            {/if}
          </label>

          <fieldset aria-describedby="station-location-hint">
            <legend class="text-sm text-muted-foreground">{m.station_location()}</legend>
            <div class="grid gap-3 sm:grid-cols-2">
              <label class="block text-sm">
                <span class="text-muted-foreground">{m.station_latitude()}</span>
                <input
                  name="station-latitude"
                  bind:value={draft.latitude}
                  inputmode="decimal"
                  autocomplete="off"
                  placeholder={m.station_latitude_example()}
                  onpaste={paste}
                  aria-invalid={issues.latitude || issues.location ? "true" : undefined}
                  aria-describedby={issues.latitude ? "station-latitude-issue" : undefined}
                  class={INPUT}
                  data-testid="station-latitude"
                />
                {#if issue("latitude")}
                  <span id="station-latitude-issue" class="mt-1 block text-danger-text" data-testid="station-latitude-issue">{issue("latitude")}</span>
                {/if}
              </label>
              <label class="block text-sm">
                <span class="text-muted-foreground">{m.station_longitude()}</span>
                <input
                  name="station-longitude"
                  bind:value={draft.longitude}
                  inputmode="decimal"
                  autocomplete="off"
                  placeholder={m.station_longitude_example()}
                  onpaste={paste}
                  aria-invalid={issues.longitude || issues.location ? "true" : undefined}
                  aria-describedby={issues.longitude ? "station-longitude-issue" : undefined}
                  class={INPUT}
                  data-testid="station-longitude"
                />
                {#if issue("longitude")}
                  <span id="station-longitude-issue" class="mt-1 block text-danger-text" data-testid="station-longitude-issue">{issue("longitude")}</span>
                {/if}
              </label>
            </div>
            {#if issue("location")}
              <p class="mt-1 text-sm text-danger-text" data-testid="station-location-issue">{issue("location")}</p>
            {/if}
            <div id="station-location-hint" class="mt-1.5 space-y-1 text-sm text-muted-foreground">
              <p>{m.station_location_hint()}</p>
              <p>{m.station_location_effect()}</p>
            </div>
          </fieldset>

          <label class="block text-sm">
            <span class="text-muted-foreground">{m.station_timezone()}</span>
            <select
              name="station-timezone"
              bind:value={draft.timezone}
              aria-invalid={issues.timezone ? "true" : undefined}
              aria-describedby="station-timezone-hint"
              class={INPUT}
              data-testid="station-timezone"
            >
              <option value="">{m.station_timezone_none()}</option>
              {#each zones as zone (zone)}
                <option value={zone}>{zoneName(zone)}</option>
              {/each}
            </select>
            {#if issue("timezone")}
              <span class="mt-1 block text-danger-text" data-testid="station-timezone-issue">{issue("timezone")}</span>
            {/if}
            <span id="station-timezone-hint" class="mt-1.5 block text-muted-foreground">{m.station_timezone_hint()}</span>
          </label>
        </fieldset>

        {#if notice?.sessionExpired}
          <SessionExpiredNotice />
        {:else if notice}
          <p
            class="text-sm {notice.tone === 'error' ? 'text-danger-text' : 'text-muted-foreground'}"
            role={notice.tone === "error" ? "alert" : "status"}
            data-testid="station-notice"
          >
            {notice.text}
          </p>
        {/if}

        {#if writable}
          <div class="flex flex-wrap justify-end gap-2">
            <button
              type="button"
              class={buttonVariants({ variant: "outline" })}
              disabled={!dirty || sending}
              onclick={discard}
              data-testid="station-discard"
            >
              {m.station_discard()}
            </button>
            <button
              type="submit"
              class={buttonVariants({ variant: "default" })}
              disabled={!changed || sending}
              data-testid="station-save"
            >
              {m.station_save()}
            </button>
          </div>
        {/if}
      </form>
    {/snippet}
  </QueryView>
</Panel>
