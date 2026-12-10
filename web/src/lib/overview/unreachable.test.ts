import { describe, expect, it } from "vitest";
import type { QueryState } from "#lib/api/query.svelte.ts";
import {
  hasFreshLiveState,
  hasResolvedOverviewState,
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
