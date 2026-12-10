<script lang="ts">
// One number of *At a glance*: a label, the chip that says what it follows,
// the value and a line under it. A tile that has a page of its own links there.
import type { Snippet } from "svelte";
import Chip from "#lib/components/Chip.svelte";
import StateDot from "#lib/components/StateDot.svelte";
import { i18n } from "#lib/i18n/locale.svelte.ts";
import { rangeLabel } from "#lib/range/label.ts";
import { range } from "#lib/range/range.svelte.ts";
import { type TileState, tileStateTone } from "./tile-states.ts";

let {
  label,
  follows,
  href,
  wide = follows === "now",
  status,
  children,
  testid,
}: {
  label: string;
  follows: "range" | "now";
  href?: string;
  /** Takes the whole row on a phone. */
  wide?: boolean;
  /** Operational state shown as a dot plus a word, never colour alone. */
  status?: { state: TileState; label: string };
  children: Snippet;
  testid: string;
} = $props();

const RING: Record<TileState, string> = {
  ok: "ring-foreground/10",
  neutral: "ring-foreground/10",
  unknown: "ring-foreground/10",
  warning: "ring-warning/70",
  critical: "ring-destructive/60",
};

const HOVER_RING: Record<TileState, string> = {
  ok: "hover:ring-foreground/25",
  neutral: "hover:ring-foreground/25",
  unknown: "hover:ring-foreground/25",
  warning: "hover:ring-warning",
  critical: "hover:ring-destructive",
};

const PILL: Record<TileState, string> = {
  ok: "bg-success-soft text-success-text",
  warning: "bg-warning-soft text-warning-text",
  critical: "bg-danger-soft text-danger-text",
  neutral: "bg-muted text-muted-foreground",
  unknown: "bg-muted text-muted-foreground",
};

// Two tiles share a phone's width for short presets. Tiles about now, odd
// tiles left over, and custom time ranges (whose date-span chip is wider than
// half a phone screen) take the whole row on a phone so neither the heading
// nor the chip clips or wraps.
let fullRow = $derived(wide || (follows === "range" && range.choice.kind === "custom"));

let chipTitle = $derived(
  follows === "range" && range.choice.kind === "custom"
    ? rangeLabel(range.choice, range.now, i18n.locale, range.zone)
    : undefined,
);

let frame = $derived(
  `flex min-h-32 min-w-0 flex-col gap-2 rounded-xl bg-card p-4 text-card-foreground ring-1 ${
    status ? RING[status.state] : "ring-foreground/10"
  } ${fullRow ? "max-sm:col-span-2 max-sm:min-h-0" : "max-sm:px-2.5 max-sm:py-3"} ${
    follows === "now" ? "max-sm:gap-1 max-sm:px-3.5 max-sm:py-2.5" : ""
  }`,
);

let hoverRing = $derived(status ? HOVER_RING[status.state] : "hover:ring-foreground/25");
</script>

{#snippet body()}
  {#if status}
    <div class="flex items-center gap-x-2 gap-y-1.5 sm:flex-wrap">
      <h3 class="min-w-0 truncate text-sm font-medium text-muted-foreground">{label}</h3>
      <div class="sm:order-last sm:basis-full">
        <span
          class="inline-flex items-center gap-1.5 rounded-full px-2 py-0.5 text-xs font-medium {PILL[
            status.state
          ]}"
        >
          <StateDot tone={tileStateTone(status.state)} />
          <span>{status.label}</span>
        </span>
      </div>
      <div class="ml-auto shrink-0"><Chip {follows} /></div>
    </div>
  {:else}
    <div class="flex items-center justify-between gap-1 sm:flex-wrap sm:gap-x-2 sm:gap-y-1">
      <h3
        class="min-w-0 max-w-full shrink-0 truncate text-[0.8125rem] font-medium text-muted-foreground max-sm:max-w-[55%] sm:text-sm"
      >
        {label}
      </h3>
      <div
        class="min-w-0 max-w-full overflow-hidden [&>[data-follows]]:block [&>[data-follows]]:max-w-full [&>[data-follows]]:truncate [&>[data-follows]_svg]:mr-1 [&>[data-follows]_svg]:inline-block [&>[data-follows]_svg]:align-[-0.125em] {fullRow
          ? ''
          : 'max-sm:[&>[data-follows]]:px-1.5'}"
        title={chipTitle}
      >
        <Chip {follows} />
      </div>
    </div>
  {/if}
  {@render children()}
{/snippet}

{#if href}
  <a
    {href}
    class="{frame} {hoverRing}"
    data-testid={testid}
    data-tile-state={status?.state}
  >
    {@render body()}
  </a>
{:else}
  <div class={frame} data-testid={testid} data-tile-state={status?.state}>{@render body()}</div>
{/if}
