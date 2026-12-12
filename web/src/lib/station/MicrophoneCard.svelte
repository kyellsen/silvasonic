<script lang="ts">
// A microphone on the Station page: state only (web_interface_shell.md §4);
// its details and, later, its settings are in the inspector. The whole card
// selects it. The recording state is what the API answers: `unknown` until
// the station reports live state from the heartbeats; as last reported, with
// a hollow dot, while the list could not be read again. It reads no station
// state: the present, the selection and whether it is past come in as props.
import Mic from "@lucide/svelte/icons/mic";
import Pencil from "@lucide/svelte/icons/pencil";
import type { Schemas } from "#lib/api/client.ts";
import StateDot from "#lib/components/StateDot.svelte";
import { buttonVariants } from "#lib/components/ui/button/index.ts";
import { formatSampleRate } from "#lib/format/duration.ts";
import { formatRelative } from "#lib/format/time.ts";
import { i18n } from "#lib/i18n/locale.svelte.ts";
import {
  connectionLabel,
  enrollmentLabel,
  recordingStateLabel,
  recordingTone,
  reportedLabel,
} from "#lib/labels.ts";
import { m } from "#lib/paraglide/messages.js";

let {
  microphone,
  now,
  selected = false,
  past = false,
  editable = false,
  onselect,
  onedit,
}: {
  microphone: Schemas["Microphone"];
  /** The present, against which the last segment is told. */
  now: Date;
  /** Whether the inspector shows this microphone. */
  selected?: boolean;
  /** Whether its state is only what was last reported (`Query.stale`). */
  past?: boolean;
  /** Whether the user may edit this microphone (shows the Edit action). */
  editable?: boolean;
  /** Called when the card is chosen. */
  onselect: () => void;
  /** Called when the Edit action is chosen; opens the inspector form for this microphone. */
  onedit?: () => void;
} = $props();

let activity = $derived(microphone.recording);
let facts = $derived(
  [
    microphone.model,
    microphone.capture ? formatSampleRate(microphone.capture.sample_rate_hz, i18n.locale) : null,
    connectionLabel(microphone.connection_state),
  ].filter(Boolean),
);
</script>

<div
  class="flex w-full flex-col rounded-xl bg-card text-left text-card-foreground ring-1 hover:ring-foreground/25 {selected
    ? 'ring-2 ring-primary'
    : 'ring-foreground/10'}"
  data-testid="microphone-card"
>
  <button
    type="button"
    class="flex w-full flex-col gap-3 rounded-xl p-4 text-left focus-visible:ring-3 focus-visible:ring-ring focus-visible:outline-none"
    aria-pressed={selected}
    onclick={onselect}
  >
    <span class="flex w-full min-w-0 items-start gap-3">
      <span class="flex size-10 shrink-0 items-center justify-center rounded-lg bg-muted">
        <Mic class="size-5 text-muted-foreground" aria-hidden="true" />
      </span>
      <span class="w-0 min-w-0 flex-1">
        <span class="block truncate text-base font-semibold">{microphone.name}</span>
        <span class="num block truncate text-sm text-muted-foreground">{facts.join(" · ")}</span>
      </span>
      {#if microphone.enrollment_state !== "enrolled"}
        <span class="shrink-0 rounded-full bg-info-soft px-2 py-0.5 text-xs text-info-text">
          {enrollmentLabel(microphone.enrollment_state)}
        </span>
      {/if}
    </span>
    <span class="flex items-center gap-2 text-base">
      <StateDot tone={past || activity.state === "unknown" ? "unknown" : recordingTone(activity)} />
      <span>{reportedLabel(recordingStateLabel(activity.state), past)}</span>
      <span class="ml-auto text-sm text-muted-foreground">
        {microphone.enabled ? m.microphone_switched_on() : m.microphone_switched_off()}
      </span>
    </span>
    {#if activity.state === "unknown"}
      <span class="text-sm text-muted-foreground">{m.microphone_live_unavailable()}</span>
    {:else if activity.last_segment_at}
      <span class="text-sm text-muted-foreground">
        {m.status_last_segment()}: {formatRelative(
          new Date(activity.last_segment_at),
          now,
          i18n.locale,
        )}
      </span>
    {/if}
  </button>
  {#if editable && onedit}
    <div class="flex justify-end border-t border-border/60 px-4 py-2">
      <button
        type="button"
        class={buttonVariants({ variant: "outline", size: "sm" })}
        aria-label={m.microphone_edit_label({ name: microphone.name })}
        onclick={onedit}
        data-testid="microphone-edit"
      >
        <Pencil aria-hidden="true" />{m.settings_action_edit()}
      </button>
    </div>
  {/if}
</div>
