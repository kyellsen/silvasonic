<script lang="ts">
// The quiet line over data that a read again could not renew (`Query.stale`):
// as of when, with the date once it is not today in the page's zone, and why.
// QueryView puts it over its content; a view that reads a query without one,
// as the inspector does, puts it at its top.
import Clock from "@lucide/svelte/icons/clock";
import { isTransient } from "#lib/api/client.ts";
import type { Problem } from "#lib/api/problem.ts";
import type { Stale } from "#lib/api/query.svelte.ts";
import { formatDateTime, formatTime, sameDay } from "#lib/format/time.ts";
import { i18n, problemText as stationProblemText } from "#lib/i18n/locale.svelte.ts";
import { m } from "#lib/paraglide/messages.js";
import { pageZone } from "./zone.ts";

let {
  stale,
  unreachable = m.state_unreachable(),
  busy = m.state_busy(),
  problemText = stationProblemText,
}: {
  stale: Stale;
  /** The reason while the server does not answer. */
  unreachable?: string;
  /** The reason while the server is busy. */
  busy?: string;
  /** A problem's text for a person. */
  problemText?: (problem: Problem) => string;
} = $props();

const zone = pageZone();

let text = $derived.by(() => {
  const now = new Date();
  const time = sameDay(stale.asOf, now, zone())
    ? formatTime(stale.asOf, i18n.locale, zone())
    : formatDateTime(stale.asOf, i18n.locale, zone());
  const { reason } = stale;
  const why =
    reason.kind === "unreachable"
      ? unreachable
      : isTransient(reason.problem)
        ? busy
        : problemText(reason.problem);
  return `${m.state_stale_as_of({ time })} · ${why}`;
});
</script>

<p class="mb-2 flex items-start gap-2 text-xs text-muted-foreground" role="status" data-testid="query-stale">
  <Clock class="mt-0.5 size-3.5 shrink-0 text-warning-text" aria-hidden="true" />
  <span>{text}</span>
</p>
