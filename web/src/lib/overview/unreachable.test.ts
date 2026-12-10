import { describe, expect, it, vi } from "vitest";
import type { QueryState } from "#lib/api/query.svelte.ts";
import {
  EdgeCooldown,
  hasFreshLiveState,
  hasResolvedOverviewState,
  hasStuckLiveState,
  isOverviewUnreachable,
} from "./unreachable.ts";

const OK: QueryState<number> = { kind: "ok", data: 1 };
const STALE_OK: QueryState<number> = {
  kind: "ok",
  data: 1,
  stale: { asOf: new Date("2026-12-05T18:49:00Z"), reason: { kind: "unreachable" } },
};
const STALE_PROBLEM_OK: QueryState<number> = {
  kind: "ok",
  data: 1,
  stale: {
    asOf: new Date("2026-12-05T18:49:00Z"),
    reason: {
      kind: "problem",
      problem: {
        title: "Internal Server Error",
        status: 500,
        code: "internal_error",
        detail: null,
        request_id: null,
        extra: {},
      },
    },
  },
};
const UNREACHABLE: QueryState<number> = { kind: "unreachable" };
const UNAVAILABLE: QueryState<number> = { kind: "unavailable" };
const LOADING: QueryState<number> = { kind: "loading" };
const PROBLEM: QueryState<number> = {
  kind: "problem",
  problem: {
    title: "Internal Server Error",
    status: 500,
    code: "internal_error",
    detail: null,
    request_id: null,
    extra: {},
  },
};

describe("isOverviewUnreachable", () => {
  it("is true when all overview queries are unreachable", () => {
    expect(isOverviewUnreachable([UNREACHABLE, UNREACHABLE, UNREACHABLE])).toBe(true);
  });

  it("is true when every query is either unreachable or unavailable, with at least one unreachable", () => {
    expect(isOverviewUnreachable([UNREACHABLE, UNAVAILABLE, UNREACHABLE])).toBe(true);
  });

  it("is false when any query succeeded (partial failure) or holds stale data", () => {
    expect(isOverviewUnreachable([OK, UNREACHABLE, UNREACHABLE])).toBe(false);
    expect(isOverviewUnreachable([STALE_OK, UNREACHABLE, UNREACHABLE])).toBe(false);
  });

  it("is false while any query is still loading or failed with an API problem", () => {
    expect(isOverviewUnreachable([UNREACHABLE, LOADING])).toBe(false);
    expect(isOverviewUnreachable([UNREACHABLE, PROBLEM])).toBe(false);
    expect(isOverviewUnreachable([PROBLEM, PROBLEM])).toBe(false);
  });

  it("is false for empty lists or unavailable-only lists", () => {
    expect(isOverviewUnreachable([])).toBe(false);
    expect(isOverviewUnreachable([UNAVAILABLE, UNAVAILABLE])).toBe(false);
  });

  it("treats stale-unreachable live singleton states as unreachable when all page queries are unreachable", () => {
    expect(isOverviewUnreachable([UNREACHABLE, UNAVAILABLE], [STALE_OK, STALE_OK])).toBe(true);
    expect(isOverviewUnreachable([UNREACHABLE, UNREACHABLE], [STALE_OK, UNAVAILABLE])).toBe(true);
    expect(isOverviewUnreachable([UNREACHABLE, UNREACHABLE], [OK, STALE_OK])).toBe(false);
    expect(isOverviewUnreachable([UNREACHABLE, UNREACHABLE], [STALE_PROBLEM_OK, STALE_OK])).toBe(
      false,
    );
    expect(isOverviewUnreachable([UNREACHABLE, UNREACHABLE], [PROBLEM, STALE_OK])).toBe(false);
    expect(isOverviewUnreachable([UNREACHABLE, UNREACHABLE], [LOADING, STALE_OK])).toBe(false);
  });
});

describe("hasResolvedOverviewState", () => {
  it("is true when any page query is ok or problem", () => {
    expect(hasResolvedOverviewState([OK, LOADING])).toBe(true);
    expect(hasResolvedOverviewState([PROBLEM, LOADING])).toBe(true);
  });

  it("is false when page queries are loading, unreachable, or unavailable", () => {
    expect(hasResolvedOverviewState([LOADING, UNREACHABLE])).toBe(false);
    expect(hasResolvedOverviewState([UNREACHABLE, UNAVAILABLE])).toBe(false);
  });
});

describe("hasFreshLiveState", () => {
  it("is true when a shared live singleton has a fresh ok or problem state", () => {
    expect(hasFreshLiveState([OK, STALE_OK])).toBe(true);
    expect(hasFreshLiveState([PROBLEM, STALE_OK])).toBe(true);
    expect(hasFreshLiveState([STALE_PROBLEM_OK])).toBe(true);
  });

  it("is false when live singletons are stale-unreachable, unreachable, unavailable, or loading", () => {
    expect(hasFreshLiveState([STALE_OK, STALE_OK])).toBe(false);
    expect(hasFreshLiveState([UNREACHABLE, UNAVAILABLE])).toBe(false);
    expect(hasFreshLiveState([LOADING, STALE_OK])).toBe(false);
    expect(hasFreshLiveState([])).toBe(false);
  });
});

describe("hasStuckLiveState", () => {
  it("is true when any live singleton is unreachable or stale-unreachable", () => {
    expect(hasStuckLiveState([UNREACHABLE, OK])).toBe(true);
    expect(hasStuckLiveState([OK, STALE_OK])).toBe(true);
    expect(hasStuckLiveState([STALE_OK, UNAVAILABLE])).toBe(true);
  });

  it("is false when live singletons are fresh ok, loading, unavailable, or API problems", () => {
    expect(hasStuckLiveState([OK, OK])).toBe(false);
    expect(hasStuckLiveState([OK, LOADING])).toBe(false);
    expect(hasStuckLiveState([PROBLEM, STALE_PROBLEM_OK])).toBe(false);
    expect(hasStuckLiveState([UNAVAILABLE])).toBe(false);
    expect(hasStuckLiveState([])).toBe(false);
  });
});

describe("EdgeCooldown", () => {
  it("fires once per false-to-true edge and enforces a minimum distance in time", () => {
    const gate = new EdgeCooldown(30_000);
    // Initial false does not fire.
    expect(gate.trigger(false, 0)).toBe(false);
    // First false -> true edge fires once.
    expect(gate.trigger(true, 1_000)).toBe(true);
    // Staying true never re-fires.
    expect(gate.trigger(true, 2_000)).toBe(false);
    expect(gate.trigger(true, 40_000)).toBe(false);
    // Oscillating false -> true inside the 30 s cooldown is suppressed.
    expect(gate.trigger(false, 5_000)).toBe(false);
    expect(gate.trigger(true, 10_000)).toBe(false);
    expect(gate.trigger(false, 20_000)).toBe(false);
    expect(gate.trigger(true, 30_999)).toBe(false);
    // Once 30 s have passed since last firing (1_000 + 30_000), next edge fires.
    expect(gate.trigger(false, 31_000)).toBe(false);
    expect(gate.trigger(true, 31_000)).toBe(true);
  });

  it("does not consume cooldown when ready is false on an initial edge", () => {
    const gate = new EdgeCooldown(30_000);
    // Mounting while already active (not ready) records the state without locking cooldown.
    expect(gate.trigger(true, 0, false)).toBe(false);
    expect(gate.trigger(false, 5_000, true)).toBe(false);
    // Real subsequent edge fires even though less than 30 s passed since mount.
    expect(gate.trigger(true, 10_000, true)).toBe(true);
  });

  it("bounds repeated oscillations over a simulated minute under fake timers", () => {
    vi.useFakeTimers();
    try {
      vi.setSystemTime(new Date("2026-12-05T18:50:00Z"));
      const gate = new EdgeCooldown(30_000);
      let fires = 0;
      for (let second = 0; second <= 60; second++) {
        gate.trigger(false, Date.now());
        if (gate.trigger(true, Date.now())) fires += 1;
        vi.advanceTimersByTime(1_000);
      }
      // At most 1 firing at t=0, t=30 s, and t=60 s -> bound is 3 over 60 s.
      expect(fires).toBeLessThanOrEqual(3);
      expect(fires).toBe(3);
    } finally {
      vi.useRealTimers();
    }
  });
});
