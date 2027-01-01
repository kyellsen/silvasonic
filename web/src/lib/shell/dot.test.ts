import { describe, expect, it } from "vitest";
import type { Schemas } from "#lib/api/client.ts";
import { dotOf } from "./dot.ts";

function status(
  recording: number,
  expected: number,
  synced = true,
  missing?: number,
): Schemas["StationStatus"] {
  return {
    recording: {
      recording_count: recording,
      expected_count: expected,
      ...(missing !== undefined ? { missing_count: missing } : {}),
      last_segment_at: null,
    },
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
    expect(dotOf(status(0, 0, true, 0))).toBe("error");
    expect(dotOf(status(0, 0, false, 0))).toBe("error");
  });

  it("is amber (degraded, not error) when a microphone is missing (mic2 R5)", () => {
    expect(dotOf(status(0, 0, true, 1))).toBe("degraded");
    expect(dotOf(status(1, 1, true, 1))).toBe("degraded");
    expect(dotOf(status(0, 1, true, 1))).toBe("error");
    expect(dotOf(status(1, 1, true, 0))).toBe("ok");
  });

  it("is unknown without a live status", () => {
    expect(dotOf(null)).toBe("unknown");
  });
});
