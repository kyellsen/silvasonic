<script lang="ts">
// Station › Modules: the station's optional features (`GET /modules`), each
// with whether it is wanted, what it is doing and what it has done. Read
// only: the switch comes with `PATCH /modules/{id}`, and only where the
// station says it takes changes. A state or a category the app does not know
// shows as the station sends it.
import { onMount } from "svelte";
import { api, call, type Schemas } from "#lib/api/client.ts";
import { Query } from "#lib/api/query.svelte.ts";
import Facts from "#lib/components/Facts.svelte";
import Panel from "#lib/components/Panel.svelte";
import QueryView from "#lib/components/QueryView.svelte";
import StateDot from "#lib/components/StateDot.svelte";
import { formatShortDuration } from "#lib/format/duration.ts";
import { formatNumber } from "#lib/format/number.ts";
import { formatDateTimeFull, formatRelative } from "#lib/format/time.ts";
import { i18n } from "#lib/i18n/locale.svelte.ts";
import {
  componentMessage,
  moduleCategoryLabel,
  moduleLabel,
  moduleStateLabel,
  type Tone,
} from "#lib/labels.ts";
import { m } from "#lib/paraglide/messages.js";
import { range } from "#lib/range/range.svelte.ts";
import { REFRESH_MS } from "#lib/shell/station.svelte.ts";

const modules = new Query<Schemas["ModulePage"]>();

function load(): void {
  if (modules.state.kind === "unavailable") return;
  void modules.load(() => call(api.GET("/modules")));
}

onMount(() => {
  load();
  const timer = setInterval(() => {
    if (document.visibilityState === "visible") load();
  }, REFRESH_MS);
  return () => clearInterval(timer);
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
      value: module.enabled ? m.module_wanted_yes() : m.module_wanted_no(),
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
  {#snippet children(page)}
    {#if page.items.length === 0}
      <p class="text-sm text-muted-foreground" data-testid="modules-none">{m.modules_none()}</p>
    {:else}
      <div class="grid gap-3.5 lg:grid-cols-2" data-testid="modules">
        {#each page.items as module (module.id)}
          <Panel title={moduleLabel(module.id)} follows="now">
            <div data-testid="module" data-module={module.id}>
              <p class="flex items-center gap-2 text-base font-medium">
                <StateDot tone={tone(module.state)} />
                <span data-testid="module-state">{moduleStateLabel(module.state)}</span>
              </p>
              {#if module.message}
                <p class="mt-1 text-sm text-muted-foreground">{componentMessage(module.message)}</p>
              {/if}
              {#if !module.available}
                <p class="mt-1 text-sm text-muted-foreground">{m.module_not_available()}</p>
              {/if}
              <div class="mt-3"><Facts rows={facts(module)} /></div>
            </div>
          </Panel>
        {/each}
      </div>
    {/if}
  {/snippet}
</QueryView>
