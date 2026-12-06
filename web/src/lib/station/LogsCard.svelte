<script lang="ts">
// Station › Diagnostics: the log lines of the station's services as they are
// written (`GET /logs`, then `GET /logs/stream`), filtered by service and
// lowest level. The lines are text, never markup. The panel follows only
// while its tab is visible: a hidden tab or a page left closes the stream.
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

const logs = new LiveLogs();
let service = $state("");
let level = $state("");
let list = $state<HTMLElement>();

function serviceOf(componentId: string): string {
  return componentId.split(":", 1)[0] ?? componentId;
}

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
  warning: "text-warning",
  error: "text-destructive",
  critical: "text-destructive font-semibold",
};

function isLevel(value: string): value is LogLevel {
  return (LEVELS as string[]).includes(value);
}

// A service the station logs that the app does not list yet is offered too.
let serviceOptions = $derived(
  [...new Set([...SERVICES, ...logs.lines.map((line) => serviceOf(line.component_id))])].map(
    (id) => ({ value: id, label: serviceLabel(id) }),
  ),
);
let levelOptions = $derived(LEVELS.map((value) => ({ value, label: LEVEL_WORDS[value]() })));

function query(): LogQuery {
  return {
    ...(service ? { component_id: [service] } : {}),
    ...(isLevel(level) ? { min_level: level } : {}),
  };
}

function follow(): void {
  if (document.visibilityState === "visible") logs.start(query());
  else logs.stop();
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

// While following, the newest line stays in view.
$effect(() => {
  void logs.lines;
  if (list && !logs.paused) list.scrollTop = list.scrollHeight;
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
        aria-pressed={logs.paused}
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
    <p class="mt-3 flex items-center gap-2 text-sm" role="status" data-testid="logs-status">
      <StateDot tone={status.tone} />
      <span>{status.text}</span>
      {#if logs.paused && logs.missed > 0}
        <span class="num text-muted-foreground">
          · {m.logs_missed({ count: formatNumber(logs.missed, i18n.locale) })}
        </span>
      {/if}
    </p>
    {#if logs.lines.length === 0}
      <p class="mt-3 text-sm text-muted-foreground" data-testid="logs-empty">{m.logs_empty()}</p>
    {:else}
      <ol
        bind:this={list}
        class="mt-3 max-h-96 overflow-y-auto rounded-md border bg-muted/40 p-2 font-mono text-xs"
        aria-label={m.logs_lines()}
        data-testid="logs-lines"
      >
        {#each logs.lines as line, index (index)}
          <li class="grid grid-cols-[auto_auto_auto_1fr] gap-x-2 py-0.5">
            <time class="num text-muted-foreground" datetime={line.time}>
              {formatTimeExact(new Date(line.time), i18n.locale, range.zone)}
            </time>
            <span class={LEVEL_CLASS[line.level]}>{LEVEL_WORDS[line.level]()}</span>
            <span class="text-muted-foreground" title={line.component_id}>
              {serviceLabel(serviceOf(line.component_id))}
            </span>
            <span class="min-w-0 break-words whitespace-pre-wrap">{line.message}</span>
          </li>
        {/each}
      </ol>
    {/if}
    <p class="mt-3 text-sm text-muted-foreground" data-testid="logs-coverage">{m.logs_coverage()}</p>
  {/if}
</Panel>
