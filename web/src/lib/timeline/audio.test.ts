import { describe, expect, it } from "vitest";
import type { Schemas } from "#lib/api/client.ts";
import { audioGone, audioOf } from "./audio.ts";

function file(available: boolean, url: string): Schemas["RecordingFile"] {
  return {
    available,
    size_bytes: 1_000,
    sample_rate_hz: 48_000,
    audio_url: available ? url : null,
  };
}

function recording(overrides: Partial<Schemas["Recording"]>): Schemas["Recording"] {
  return {
    raw: file(true, "/raw.wav"),
    processed: file(true, "/processed.wav"),
    ...overrides,
  } as Schemas["Recording"];
}

describe("the audio of a recording", () => {
  it("plays the processed stream where it is available, else the raw one", () => {
    expect(audioOf(recording({}))).toBe("/processed.wav");
    expect(audioOf(recording({ processed: file(false, "/processed.wav") }))).toBe("/raw.wav");
    expect(audioOf(recording({ processed: null }))).toBe("/raw.wav");
    expect(audioOf(recording({ raw: file(false, "/raw.wav") }))).toBe("/processed.wav");
  });

  it("says why there is none: found missing, or deleted", () => {
    const none = { raw: file(false, ""), processed: file(false, "") };
    expect(audioGone(recording({}))).toBeNull();
    expect(audioGone(recording({ ...none }))).toBe("missing");
    expect(
      audioGone(
        recording({ ...none, deleted_at: "2026-12-06T08:00:00Z", deletion_reason: "missing" }),
      ),
    ).toBe("missing");
    expect(
      audioGone(
        recording({ ...none, deleted_at: "2026-12-06T08:00:00Z", deletion_reason: "retention" }),
      ),
    ).toBe("deleted");
  });
});
