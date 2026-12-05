import { describe, expect, it } from "vitest";
import type { Schemas } from "#lib/api/client.ts";
import { dotOf } from "./station.svelte.ts";

function status(recording: number, expected: number, synced = true): Schemas["StationStatus"] {
  return {
    recording: { recording_count: recording, expected_count: expected, last_segment_at: null },
    clock: { synced },
  } as unknown as Schemas["StationStatus"];
}

describe("the header's status dot", () => {
  it("is green only while every expected microphone records", () => {
    expect(dotOf(status(2, 2))).toBe("ok");
    expect(dotOf(status(1, 2))).toBe("degraded");
    expect(dotOf(status(2, 2, false))).toBe("degraded");
    expect(dotOf(status(0, 2))).toBe("error");
  });

  it("is red for a station that expects no microphone: it records nothing", () => {
    expect(dotOf(status(0, 0))).toBe("error");
  });

  it("is unknown without a live status", () => {
    expect(dotOf(null)).toBe("unknown");
  });
});
