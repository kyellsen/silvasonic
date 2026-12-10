<script lang="ts">
// Station › Modules: the station's optional features (`GET /modules`), each
// with whether it is wanted, what it is doing and what it has done. A state
// or a category the app does not know shows as the station sends it.
// The switch writes `enabled` (`PATCH /modules/{id}`) and is there only
// while the station takes changes (`writes_enabled` of `GET /info`); else a
// sentence says the station is read only. After a switch the card shows what
// the API answers, not what was asked for: `state` follows on its own.
// While the list could not be read again, every state is what the station
// last reported, with a hollow dot: nothing runs in green for a station
// that does not answer.
import { Switch } from "bits-ui";
import { onMount } from "svelte";
import { api, call, isSessionEnded, type Schemas } from "#lib/api/client.ts";
import { Query } from "#lib/api/query.svelte.ts";
import SessionExpiredNotice from "#lib/auth/SessionExpiredNotice.svelte";
import { auth } from "#lib/auth/session.svelte.ts";
import Facts from "#lib/components/Facts.svelte";
import Panel from "#lib/components/Panel.svelte";
import QueryView from "#lib/components/QueryView.svelte";
import StateDot from "#lib/components/StateDot.svelte";
import { formatShortDuration } from "#lib/format/duration.ts";
import { formatNumber } from "#lib/format/number.ts";
import { formatDateTimeFull, formatRelative } from "#lib/format/time.ts";
import { i18n, problemText } from "#lib/i18n/locale.svelte.ts";
import {
  componentMessage,
  moduleCategoryLabel,
  moduleLabel,
  moduleStateLabel,
  reportedLabel,
  type Tone,
} from "#lib/labels.ts";
import { m } from "#lib/paraglide/messages.js";
import { range } from "#lib/range/range.svelte.ts";
import { REFRESH_MS, station } from "#lib/shell/station.svelte.ts";

const modules = new Query<Schemas["ModulePage"]>({ within: REFRESH_MS });

/** Whether the station takes changes; until `GET /info` says so, it does not. */
let writable = $derived(auth.can("operator"));
/** The modules whose switch is on its way to the station. */
let switching = $state<Record<string, boolean>>({});
/** Per module, what the last switch came to where it did not go through. */
let notice = $state<Record<string, string>>({});
let sessionExpired = $state<Record<string, boolean>>({});

/** How soon after a switch the list is read again, so `state` shows its move. */
const FOLLOW_MS = 3000;

function replace(changed: Schemas["Module"]): void {
  if (modules.state.kind !== "ok") return;
  const page = modules.state.data;
  modules.state = {
    kind: "ok",
    data: { ...page, items: page.items.map((item) => (item.id === changed.id ? changed : item)) },
  };
}

async function toggle(module: Schemas["Module"], enabled: boolean): Promise<void> {
  if (switching[module.id]) return;
  switching[module.id] = true;
  delete notice[module.id];
  delete sessionExpired[module.id];
  const result = await call(
    api.PATCH("/modules/{module_id}", {
      params: { path: { module_id: module.id } },
      body: { enabled },
      headers: { "Content-Type": "application/merge-patch+json" },
    }),
  );
  switching[module.id] = false;
  if (result.kind === "ok") {
    replace(result.data);
    setTimeout(() => load(), FOLLOW_MS);
  } else if (result.kind === "unreachable") {
    notice[module.id] = m.state_unreachable();
  } else if (isSessionEnded(result.problem)) {
    sessionExpired[module.id] = true;
  } else {
    const { code } = result.problem;
    // A station that stopped taking changes says so in `GET /info` too.
    if (code === "writes_disabled") void station.info.load(() => call(api.GET("/info")));
    // A module the station cannot run: the list says so once read again.
    if (code === "module_unavailable") load();
    // A refusal is a notice beside the switch (role=status), never an alert.
    notice[module.id] =
      code === "conflict" && module.id === "cloud_sync"
        ? m.module_conflict_upload()
        : problemText(result.problem);
  }
}

/**
 * Reads the list: `anew` after a switch, so an answer from before it cannot
 * stay on screen; `again` as the clock ticks, skipped while a read is on its way.
 */
function load(how: "anew" | "again" = "anew"): void {
  if (modules.state.kind === "unavailable") return;
  const request = (signal: AbortSignal) => call(api.GET("/modules", { signal }));
  void (how === "anew" ? modules.load(request) : modules.refresh(request));
}

onMount(() => {
  load();
  const timer = setInterval(() => {
    if (document.visibilityState === "visible") load("again");
  }, REFRESH_MS);
  return () => {
    clearInterval(timer);
    modules.abort();
  };
});

const TONES: Record<string, Tone> = {
  running: "success",
  idle: "success",
  starting: "warning",
  failed: "danger",
  disabled: "neutral",
  unavailable: "neutral",
};

/** A state the app does not know, `unknown` included, is drawn hollow. */
function tone(state: string): Tone | "unknown" {
  return TONES[state] ?? "unknown";
}

function count(value: number | null | undefined): string | null {
  return value === null || value === undefined ? null : formatNumber(value, i18n.locale);
}

function facts(module: Schemas["Module"]) {
  const activity = module.activity ?? {};
  const last = activity.last_activity_at ? new Date(activity.last_activity_at) : null;
  return [
    { term: m.module_category(), value: moduleCategoryLabel(module.category) },
    {
      term: m.module_wanted(),
      // With a switch the switch says it.
      value:
        writable && module.available
          ? null
          : module.enabled
            ? m.module_wanted_yes()
            : m.module_wanted_no(),
    },
    { term: m.module_pending(), value: count(activity.pending_count) },
    { term: m.module_processed(), value: count(activity.processed_count) },
    { term: m.module_errors(), value: count(activity.error_count) },
    {
      term: m.module_average(),
      value:
        activity.average_duration_ms === null || activity.average_duration_ms === undefined
          ? null
          : formatShortDuration(activity.average_duration_ms, i18n.locale),
    },
    {
      term: m.module_last_activity(),
      value: last ? formatRelative(last, range.now, i18n.locale) : null,
    },
    { term: m.module_model(), value: activity.model_version ?? null },
    {
      term: m.module_updated(),
      value: formatDateTimeFull(new Date(module.updated_at), i18n.locale, range.zone),
    },
  ];
}
</script>

<QueryView
  state={modules.state}
  lines={4}
  unavailable={{ title: m.modules_unavailable_title(), text: m.modules_unavailable_text() }}
>
  {#snippet children(page, stale)}
    {#if station.info.data && !writable}
      <p class="mb-3.5 text-sm text-muted-foreground" data-testid="modules-read-only">
        {m.modules_read_only()}
      </p>
    {/if}
    {#if page.items.length === 0}
      <p class="text-sm text-muted-foreground" data-testid="modules-none">{m.modules_none()}</p>
    {:else}
      <div class="grid gap-3.5 lg:grid-cols-2" data-testid="modules">
        {#each page.items as module (module.id)}
          <Panel title={moduleLabel(module.id)} follows="now">
            <div data-testid="module" data-module={module.id}>
              <p class="flex items-center gap-2 text-base font-medium">
                <StateDot tone={stale ? "unknown" : tone(module.state)} />
                <span data-testid="module-state">
                  {reportedLabel(moduleStateLabel(module.state), stale !== null)}
                </span>
              </p>
              {#if module.message}
                <p class="mt-1 text-sm text-muted-foreground">{componentMessage(module.message)}</p>
              {/if}
              {#if !module.available}
                <p class="mt-1 text-sm text-muted-foreground">{m.module_not_available()}</p>
              {:else if writable}
                <div class="mt-3 flex min-h-11 items-center justify-between gap-3">
                  <span class="text-sm" id="switch-{module.id}">{m.module_switch()}</span>
                  <span class="flex items-center gap-2">
                    {#if switching[module.id]}
                      <span class="text-sm text-muted-foreground">{m.module_switching()}</span>
                    {/if}
                    <Switch.Root
                      bind:checked={() => module.enabled, (next) => void toggle(module, next)}
                      disabled={switching[module.id]}
                      aria-labelledby="switch-{module.id}"
                      data-testid="module-switch"
                      class="inline-flex h-6 w-11 shrink-0 items-center rounded-full border-2 border-transparent bg-input transition-colors focus-visible:ring-[3px] focus-visible:ring-ring/50 focus-visible:outline-none disabled:opacity-50 data-[state=checked]:bg-primary"
                    >
                      <Switch.Thumb
                        class="pointer-events-none block size-5 rounded-full bg-background shadow transition-transform data-[state=checked]:translate-x-5"
                      />
                    </Switch.Root>
                  </span>
                </div>
              {/if}
              {#if sessionExpired[module.id]}
                <div class="mt-2"><SessionExpiredNotice /></div>
              {:else if notice[module.id]}
                <p class="mt-1 text-sm text-muted-foreground" role="status" data-testid="module-notice">
                  {notice[module.id]}
                </p>
              {/if}
              <div class="mt-3"><Facts rows={facts(module)} /></div>
            </div>
          </Panel>
        {/each}
      </div>
    {/if}
  {/snippet}
</QueryView>
