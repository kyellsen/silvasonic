import { describe, expect, it } from "vitest";
import type { ApiResult, Schemas } from "#lib/api/client.ts";
import { ANALYZERS_FRESH_MS, StationAnalyzers } from "./analyzers.svelte.ts";

function ok(items: Schemas["Module"][]): ApiResult<Schemas["ModulePage"]> {
  return {
    kind: "ok",
    data: { items, next_cursor: null },
    response: new Response(null, { status: 200 }),
  };
}

function problem(status: number, code: string): ApiResult<Schemas["ModulePage"]> {
  return {
    kind: "problem",
    problem: { status, code, title: code, detail: null, request_id: null, extra: {} },
    response: new Response(null, { status }),
  };
}

const BIRDNET: Schemas["Module"] = {
  id: "birdnet",
  category: "analysis",
  available: true,
  enabled: true,
  state: "running",
  updated_at: "2026-12-05T08:00:00Z",
};

const BATS: Schemas["Module"] = {
  id: "bats",
  category: "analysis",
  available: true,
  enabled: false,
  state: "disabled",
  updated_at: "2026-12-05T08:00:00Z",
};

describe("StationAnalyzers", () => {
  it("reads /modules once within the freshness window and returns analysis modules", async () => {
    let clock = 1_000;
    let calls = 0;
    const store = new StationAnalyzers(
      async () => {
        calls += 1;
        return ok([BIRDNET, BATS]);
      },
      () => clock,
    );

    await store.ensure();
    expect(calls).toBe(1);
    expect(store.list(["birdnet"])).toEqual(["birdnet", "bats"]);

    clock += ANALYZERS_FRESH_MS - 1;
    await store.ensure();
    expect(calls).toBe(1);

    clock += 2;
    await store.ensure();
    expect(calls).toBe(2);
  });

  it("falls back to /info capabilities when /modules is unavailable and stops re-asking", async () => {
    let calls = 0;
    const store = new StationAnalyzers(async () => {
      calls += 1;
      return problem(404, "not_found");
    });

    await store.ensure();
    expect(calls).toBe(1);
    expect(store.list(["birdnet", "cloud_sync"])).toEqual(["birdnet"]);
    expect(store.list(["birdnet", "bats", "cloud_sync"])).toEqual(["birdnet", "bats"]);

    await store.ensure();
    expect(calls).toBe(1);
  });
});
