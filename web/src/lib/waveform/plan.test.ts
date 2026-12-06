import { describe, expect, it } from "vitest";
import type { Schemas } from "#lib/api/client.ts";
import { MAX_DECODE_RATE, WAVEFORM_MAX_BYTES, waveformPlan } from "./plan.ts";

const PROCESSED = "/api/v1/recordings/r/audio?stream=processed";
const RAW = "/api/v1/recordings/r/audio?stream=raw";

function recording(change: Partial<Schemas["Recording"]> = {}): Schemas["Recording"] {
  return {
    duration_s: 10,
    raw: { available: true, size_bytes: 7_680_000, sample_rate_hz: 384_000, audio_url: RAW },
    processed: {
      available: true,
      size_bytes: 960_000,
      sample_rate_hz: 48_000,
      audio_url: PROCESSED,
    },
    ...change,
  } as Schemas["Recording"];
}

describe("the waveform of a recording", () => {
  it("is drawn from the standard format at its own rate, and says ultrasound is not in it", () => {
    expect(waveformPlan(recording(), PROCESSED)).toEqual({
      kind: "draw",
      rate: 48_000,
      ultrasound: true,
    });
  });

  it("decodes a raw file at most at the rate both browsers take", () => {
    expect(waveformPlan(recording({ processed: null }), RAW)).toEqual({
      kind: "draw",
      rate: MAX_DECODE_RATE,
      ultrasound: true,
    });
    const audible = recording({
      raw: { available: true, size_bytes: 960_000, sample_rate_hz: 48_000, audio_url: RAW },
    });
    expect(waveformPlan(audible, PROCESSED)).toMatchObject({ ultrasound: false });
  });

  it("is not read above the size the page reads, by the size of the file heard", () => {
    const long = recording({
      processed: null,
      raw: {
        available: true,
        size_bytes: WAVEFORM_MAX_BYTES + 1,
        sample_rate_hz: 384_000,
        audio_url: RAW,
      },
    });
    expect(waveformPlan(long, RAW)).toEqual({ kind: "skip", reason: "too_large" });
    // A large raw file does not stop the waveform of the small standard one.
    const both = recording({
      raw: {
        available: true,
        size_bytes: WAVEFORM_MAX_BYTES * 3,
        sample_rate_hz: 384_000,
        audio_url: RAW,
      },
    });
    expect(waveformPlan(both, PROCESSED)).toMatchObject({ kind: "draw" });
  });

  it("is not drawn for a recording of no length", () => {
    expect(waveformPlan(recording({ duration_s: 0 }), PROCESSED)).toEqual({
      kind: "skip",
      reason: "no_length",
    });
  });
});
