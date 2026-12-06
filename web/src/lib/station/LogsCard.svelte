<script lang="ts">
// Station › Diagnostics: the log lines of the station's services as they are
// written (`GET /logs`, then `GET /logs/stream`), filtered by service and
// lowest level. The lines are text, never markup. The panel follows only
// while its tab is visible: a hidden tab or a page left closes the stream.
// Rows are keyed by the id of their line, so a new line appends a row and
// the oldest drops one; nothing else on the list is drawn again.
import { onMount } from "svelte";
import EmptyState from "#lib/components/EmptyState.svelte";
import Panel from "#lib/components/Panel.svelte";
import SelectField from "#lib/components/SelectField.svelte";
import StateDot from "#lib/components/StateDot.svelte";
import { Button } from "#lib/components/ui/button/index.ts";
import { formatNumber } from "#lib/format/number.ts";
import { formatTimeExact } from "#lib/format/time.ts";
import { i18n, problemText } from "#lib/i18n/locale.svelte.ts";
import { analyzerLabel, componentKindLabel, type Tone } from "#lib/labels.ts";
import { LiveLogs, type LogLevel, type LogQuery } from "#lib/logs/live.svelte.ts";
import { m } from "#lib/paraglide/messages.js";
import { range } from "#lib/range/range.svelte.ts";

/** The services whose lines reach the panel: the Tier 2 containers the Controller starts. */
const SERVICES = ["recorder", "birdnet", "bats"];
const LEVELS: LogLevel[] = ["debug", "info", "warning", "error", "critical"];

/** Pixels from the end of the list within which it counts as followed to the end. */
const NEAR_END_PX = 24;

const logs = new LiveLogs();
let service = $state("");
let level = $state("");
let list = $state<HTMLElement>();
// Whether the list was at its end when last scrolled: only then do new lines
// scroll it. Reading further up stays where it is; Pause freezes the list.
let atEnd = true;

function serviceLabel(id: string): string {
  return id === "recorder" ? componentKindLabel("capture") : analyzerLabel(id);
}

const LEVEL_WORDS: Record<LogLevel, () => string> = {
  debug: () => m.logs_level_debug(),
  info: () => m.logs_level_info(),
  warning: () => m.logs_level_warning(),
  error: () => m.logs_level_error(),
  critical: () => m.logs_level_critical(),
};

const LEVEL_CLASS: Record<LogLevel, string> = {
  debug: "text-muted-foreground",
  info: "text-muted-foreground",
  warning: "text-warning-text",
  error: "text-danger-text",
  critical: "text-danger-text font-semibold",
};

function isLevel(value: string): value is LogLevel {
  return (LEVELS as string[]).includes(value);
}

// A service the station logs that the app does not list yet is offered too.
let serviceOptions = $derived(
  [...new Set([...SERVICES, ...logs.services])].map((id) => ({
    value: id,
    label: serviceLabel(id),
  })),
);
let levelOptions = $derived(LEVELS.map((value) => ({ value, label: LEVEL_WORDS[value]() })));

function query(): LogQuery {
  return {
    ...(service ? { component_id: [service] } : {}),
    ...(isLevel(level) ? { min_level: level } : {}),
  };
}

function follow(): void {
  // A station that does not serve its logs is not asked again on every return to the tab.
  if (logs.state.kind === "unavailable") return;
  if (document.visibilityState === "visible") logs.start(query());
  else logs.stop();
}

function scrolled(): void {
  if (list) atEnd = list.scrollHeight - list.scrollTop - list.clientHeight < NEAR_END_PX;
}

function choose(update: () => void): void {
  update();
  follow();
}

let status = $derived.by((): { tone: Tone; text: string } => {
  const state = logs.state;
  if (logs.paused && state.kind === "live") return { tone: "neutral", text: m.logs_state_paused() };
  switch (state.kind) {
    case "live":
      return { tone: "success", text: m.logs_state_live() };
    case "connecting":
      return { tone: "warning", text: m.logs_state_connecting() };
    case "waiting": {
      const why = state.problem ? problemText(state.problem) : m.state_unreachable();
      const when = m.logs_state_waiting({ seconds: formatNumber(state.seconds, i18n.locale) });
      return { tone: "warning", text: `${why} ${when}` };
    }
    default:
      return { tone: "neutral", text: m.logs_state_stopped() };
  }
});

// While following at the end of the list, the newest line stays in view.
$effect(() => {
  void logs.lines;
  if (list && atEnd && !logs.paused) list.scrollTop = list.scrollHeight;
});

onMount(() => {
  follow();
  document.addEventListener("visibilitychange", follow);
  return () => {
    document.removeEventListener("visibilitychange", follow);
    logs.stop();
  };
});
</script>

<Panel title={m.logs_title()} follows="now" class="lg:col-span-2">
  {#snippet action()}
    {#if logs.state.kind !== "unavailable"}
      <Button
        variant="outline"
        size="sm"
        onclick={() => (logs.paused ? logs.resume() : logs.pause())}
        data-testid="logs-pause"
      >
        {logs.paused ? m.logs_resume() : m.logs_pause()}
      </Button>
    {/if}
  {/snippet}
  {#if logs.state.kind === "unavailable"}
    <EmptyState kind="unavailable" title={m.logs_unavailable_title()} text={m.logs_unavailable_text()} />
  {:else}
    <div class="grid gap-3 sm:grid-cols-2">
      <SelectField
        label={m.logs_service()}
        value={service}
        none={m.logs_service_all()}
        options={serviceOptions}
        onchange={(value) => choose(() => (service = value))}
        testid="logs-service"
      />
      <SelectField
        label={m.logs_level()}
        value={level}
        none={m.logs_level_all()}
        options={levelOptions}
        onchange={(value) => choose(() => (level = value))}
        testid="logs-level"
      />
    </div>
    <div class="mt-3 flex flex-wrap items-center gap-2 text-sm">
      <p class="flex items-center gap-2" role="status" data-testid="logs-status">
        <StateDot tone={status.tone} />
        <span>{status.text}</span>
      </p>
      <!-- Outside the live region: a count that grows with every chunk is not announced. -->
      {#if logs.paused && logs.missed > 0}
        <p class="num text-muted-foreground" data-testid="logs-missed">
          · {m.logs_missed({ count: formatNumber(logs.missed, i18n.locale) })}
        </p>
      {/if}
    </div>
    {#if logs.lines.length === 0}
      <p class="mt-3 text-sm text-muted-foreground" data-testid="logs-empty">{m.logs_empty()}</p>
    {:else}
      <ol
        bind:this={list}
        onscroll={scrolled}
        class="mt-3 max-h-96 overflow-y-auto rounded-md border bg-muted/40 p-2 font-mono text-xs"
        aria-label={m.logs_lines()}
        data-testid="logs-lines"
      >
        {#each logs.lines as entry (entry.id)}
          <li class="grid grid-cols-[auto_auto_auto_1fr] gap-x-2 py-0.5">
            <time class="num text-muted-foreground" datetime={entry.line.time}>
              {formatTimeExact(new Date(entry.line.time), i18n.locale, range.zone)}
            </time>
            <span class={LEVEL_CLASS[entry.line.level]}>{LEVEL_WORDS[entry.line.level]()}</span>
            <span class="text-muted-foreground" title={entry.line.component_id}>
              {serviceLabel(entry.service)}
            </span>
            <span class="min-w-0 break-words whitespace-pre-wrap">{entry.line.message}</span>
          </li>
        {/each}
      </ol>
    {/if}
    <p class="mt-3 text-sm text-muted-foreground" data-testid="logs-coverage">{m.logs_coverage()}</p>
    <!-- Under HTTP/1.1 a browser keeps six connections per station; each
         followed panel holds one of them while its window is visible. -->
    <p class="mt-1 text-sm text-muted-foreground" data-testid="logs-windows">{m.logs_windows_note()}</p>
  {/if}
</Panel>
