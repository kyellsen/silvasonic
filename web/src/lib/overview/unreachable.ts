// Determines whether the Overview's requests failed as a whole because the
// station does not answer (so the page renders one notice instead of repeating
// the same alert in every card).
import type { QueryState } from "#lib/api/query.svelte.ts";

function isStaleUnreachable(state: QueryState<unknown>): boolean {
  return state.kind === "ok" && state.stale?.reason.kind === "unreachable";
}

/**
 * True when at least one page-owned Overview query is `unreachable`, every
 * other page query is `unreachable` or `unavailable` (none succeeded, holds
 * stale data, is loading, or returned an API problem), and any shared live
 * singleton queries are also `unreachable`, `unavailable`, or stale because
 * the station is unreachable.
 */
export function isOverviewUnreachable(
  pageStates: readonly QueryState<unknown>[],
  liveStates: readonly QueryState<unknown>[] = [],
): boolean {
  if (pageStates.length === 0) return false;
  let sawUnreachable = false;
  for (const state of pageStates) {
    if (state.kind === "unreachable") {
      sawUnreachable = true;
    } else if (state.kind !== "unavailable") {
      return false;
    }
  }
  if (!sawUnreachable) return false;
  for (const state of liveStates) {
    if (
      state.kind !== "unreachable" &&
      state.kind !== "unavailable" &&
      !isStaleUnreachable(state)
    ) {
      return false;
    }
  }
  return true;
}

/**
 * True when any page-owned Overview query has resolved (`ok` or `problem`).
 * Shared live singletons never clear the unreachable notice by themselves, so
 * an out-of-phase `station.refresh()` recovery cannot expose still-unreachable
 * range cards before Overview's own retry resolves.
 */
export function hasResolvedOverviewState(pageStates: readonly QueryState<unknown>[]): boolean {
  for (const state of pageStates) {
    if (state.kind === "ok" || state.kind === "problem") return true;
  }
  return false;
}

/**
 * True when any shared live singleton query has a fresh `ok` or `problem`
 * answer (used while Overview is unreachable to kick off an immediate retry of
 * page-owned queries as soon as the shell hears from the station again).
 */
export function hasFreshLiveState(liveStates: readonly QueryState<unknown>[]): boolean {
  for (const state of liveStates) {
    if (state.kind === "problem") return true;
    if (state.kind === "ok" && !isStaleUnreachable(state)) return true;
  }
  return false;
}

/**
 * True when any shared live singleton is still `unreachable` or holding stale
 * data from an unreachable failure (so an Overview-first recovery should
 * refresh live singletons alongside page-owned queries).
 */
export function hasStuckLiveState(liveStates: readonly QueryState<unknown>[]): boolean {
  for (const state of liveStates) {
    if (state.kind === "unreachable" || isStaleUnreachable(state)) return true;
  }
  return false;
}

/**
 * Fires at most once per `false -> true` edge of a condition, and never more
 * often than `minIntervalMs`. Reading only the edge boolean keeps a reactive
 * effect from re-triggering on state that its own request writes.
 */
export class EdgeCooldown {
  #wasActive = false;
  #lastFiredAt: number | null = null;
  readonly #minIntervalMs: number;

  constructor(minIntervalMs: number) {
    this.#minIntervalMs = minIntervalMs;
  }

  /**
   * Records `active` and returns true only on a `false -> true` edge when
   * `ready` is true and at least `minIntervalMs` has passed since the last
   * firing (an edge with `ready === false` updates edge state without
   * consuming the cooldown window).
   */
  trigger(active: boolean, nowMs: number, ready = true): boolean {
    const rose = active && !this.#wasActive;
    this.#wasActive = active;
    if (!rose || !ready) return false;
    if (this.#lastFiredAt !== null && nowMs - this.#lastFiredAt < this.#minIntervalMs) {
      return false;
    }
    this.#lastFiredAt = nowMs;
    return true;
  }
}
