import { describe, expect, it } from "vitest";
import type { ApiResult } from "#lib/api/client.ts";
import type { FleetSchemas } from "#lib/api/fleet.ts";
import { fetchAllStationTokens } from "./tokens.ts";

function token(id: string, stationId: string): FleetSchemas["StationToken"] {
  return {
    id,
    name: `Token ${id}`,
    token_prefix: "sft_test",
    station_id: stationId,
    created_at: "2026-12-05T18:50:00Z",
    last_used_at: null,
  };
}

function okPage(
  items: FleetSchemas["StationToken"][],
  next_cursor: string | null,
): ApiResult<FleetSchemas["StationTokenPage"]> {
  return { kind: "ok", data: { items, next_cursor }, response: new Response() };
}

describe("fetchAllStationTokens", () => {
  it("follows every page to the end and deduplicates overlapping ids", async () => {
    const pages: Record<string, ApiResult<FleetSchemas["StationTokenPage"]>> = {
      "": okPage([token("t1", "s1"), token("t2", "s2")], "c2"),
      c2: okPage([token("t2", "s2"), token("t3", "s3")], "c3"),
      c3: okPage([token("t4", "s1")], null),
    };
    const seen: Array<string | undefined> = [];
    const result = await fetchAllStationTokens(async (cursor) => {
      seen.push(cursor);
      return pages[cursor ?? ""] ?? okPage([], null);
    }, new AbortController().signal);

    expect(seen).toEqual([undefined, "c2", "c3"]);
    expect(result.kind).toBe("ok");
    if (result.kind === "ok") {
      expect(result.data.items.map((t) => t.id)).toEqual(["t1", "t2", "t3", "t4"]);
      expect(result.data.next_cursor).toBeNull();
    }
  });

  it("stops on a repeated cursor instead of looping forever", async () => {
    let calls = 0;
    const result = await fetchAllStationTokens(async () => {
      calls += 1;
      return okPage([token(`t${calls}`, "s1")], "same");
    }, new AbortController().signal);

    expect(calls).toBe(2);
    expect(result.kind).toBe("ok");
  });

  it("returns the error when a later page fails instead of a partial empty list", async () => {
    const result = await fetchAllStationTokens(async (cursor) => {
      if (!cursor) return okPage([token("t1", "s2")], "c2");
      return { kind: "unreachable" };
    }, new AbortController().signal);

    expect(result).toEqual({ kind: "unreachable" });
  });

  it("stops immediately when the AbortSignal is already aborted", async () => {
    const controller = new AbortController();
    controller.abort();
    let calls = 0;
    const result = await fetchAllStationTokens(async () => {
      calls += 1;
      return okPage([], null);
    }, controller.signal);

    expect(calls).toBe(0);
    expect(result).toEqual({ kind: "unreachable" });
  });
});
