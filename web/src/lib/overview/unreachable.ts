// Determines whether the Overview's requests failed as a whole because the
// station does not answer (so the page renders one notice instead of repeating
// the same alert in every card).
import type { QueryState } from "#lib/api/query.svelte.ts";

/**
 * True when at least one Overview query is `unreachable` and every other query
 * is either `unreachable` or `unavailable` (none succeeded, holds stale data,
 * is still loading, or returned an API problem).
 */
export function isOverviewUnreachable(states: readonly QueryState<unknown>[]): boolean {
  if (states.length === 0) return false;
  let sawUnreachable = false;
  for (const state of states) {
    if (state.kind === "unreachable") {
      sawUnreachable = true;
    } else if (state.kind !== "unavailable") {
      return false;
    }
  }
  return sawUnreachable;
}
