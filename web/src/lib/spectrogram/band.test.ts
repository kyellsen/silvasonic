import { describe, expect, it } from "vitest";
import type { Schemas } from "#lib/api/client.ts";
import {
  activePresetOf,
  bandQueryParams,
  defaultBand,
  detectionFrequencyBand,
  formatKhzInput,
  frequencyToYFraction,
  nyquistOf,
  parseKhzText,
  presetsFor,
  projectDetectionOverlays,
  validateBandInput,
} from "./band.ts";

const RECORDING = {
  id: "01a24749-990a-7177-9f28-40a4b03d1dd4",
  duration_s: 10,
};

function makeDetection(overrides: Partial<Schemas["Detection"]> = {}): Schemas["Detection"] {
  return {
    id: "01a2474d-2dff-7f46-9f1c-a94fdfad4297",
    recording_id: RECORDING.id,
    microphone_id: "01a24748-a3ed-7e11-8048-b9c8d01814e4",
    analyzer: "birdnet",
    species_id: "turdus-merula",
    scientific_name: "Turdus merula",
    common_name: "Eurasian Blackbird",
    started_at: "2026-12-05T17:38:47Z",
    ended_at: "2026-12-05T17:38:50Z",
    offset_s: 3,
    confidence: 0.85,
    review: { state: "unreviewed" },
    ...overrides,
  };
}

describe("presets and defaults by sample rate", () => {
  it("offers full band only for recordings at or below 96 kHz", () => {
    expect(presetsFor(48_000)).toEqual([{ id: "full", minHz: 0, maxHz: 24_000 }]);
    expect(presetsFor(96_000)).toEqual([{ id: "full", minHz: 0, maxHz: 48_000 }]);
    expect(defaultBand(48_000)).toEqual({ minHz: 0, maxHz: 24_000 });
    expect(activePresetOf(defaultBand(48_000), presetsFor(48_000))).toBe("full");
  });

  it("adds ultrasonic and audible presets for recordings above 96 kHz", () => {
    expect(presetsFor(384_000)).toEqual([
      { id: "full", minHz: 0, maxHz: 192_000 },
      { id: "ultrasonic", minHz: 9_000, maxHz: 150_000 },
      { id: "audible", minHz: 0, maxHz: 24_000 },
    ]);
    expect(presetsFor(192_000)).toEqual([
      { id: "full", minHz: 0, maxHz: 96_000 },
      { id: "ultrasonic", minHz: 9_000, maxHz: 96_000 },
      { id: "audible", minHz: 0, maxHz: 24_000 },
    ]);
    // Default for 384 kHz keeps the bat top ceiling (150 kHz).
    expect(defaultBand(384_000)).toEqual({ minHz: 0, maxHz: 150_000 });
  });

  it("maps band bounds to API query parameters, omitting defaults", () => {
    expect(bandQueryParams({ minHz: 0, maxHz: 192_000 }, 192_000)).toEqual({
      min_frequency_hz: undefined,
      max_frequency_hz: undefined,
    });
    expect(bandQueryParams({ minHz: 0, maxHz: 150_000 }, 192_000)).toEqual({
      min_frequency_hz: undefined,
      max_frequency_hz: 150_000,
    });
    expect(bandQueryParams({ minHz: 9_000, maxHz: 150_000 }, 192_000)).toEqual({
      min_frequency_hz: 9_000,
      max_frequency_hz: 150_000,
    });
    expect(bandQueryParams({ minHz: 15_000, maxHz: 96_000 }, 96_000)).toEqual({
      min_frequency_hz: 15_000,
      max_frequency_hz: undefined,
    });
  });
});

describe("frequency band input validation and refusal", () => {
  it("accepts valid kHz values with dot or comma decimal separators within [0, Nyquist]", () => {
    expect(validateBandInput("0", "24", 24_000)).toEqual({
      ok: true,
      band: { minHz: 0, maxHz: 24_000 },
    });
    expect(validateBandInput("9,5", "150", 192_000)).toEqual({
      ok: true,
      band: { minHz: 9_500, maxHz: 150_000 },
    });
    expect(formatKhzInput(9_500)).toBe("9.5");
    expect(formatKhzInput(192_000)).toBe("192");
    expect(parseKhzText(" 12,25 ")).toBe(12.25);
  });

  it("refuses lower >= upper", () => {
    expect(validateBandInput("20", "20", 192_000)).toEqual({
      ok: false,
      field: "range",
      code: "lower_not_below_upper",
    });
    expect(validateBandInput("80", "20", 192_000)).toEqual({
      ok: false,
      field: "range",
      code: "lower_not_below_upper",
    });
  });

  it("refuses values above Nyquist", () => {
    expect(validateBandInput("0", "25", nyquistOf(48_000))).toEqual({
      ok: false,
      field: "max",
      code: "above_nyquist",
      maxKhz: 24,
    });
    expect(validateBandInput("0", "200", nyquistOf(384_000))).toEqual({
      ok: false,
      field: "max",
      code: "above_nyquist",
      maxKhz: 192,
    });
    expect(validateBandInput("200", "190", nyquistOf(384_000))).toEqual({
      ok: false,
      field: "min",
      code: "above_nyquist",
      maxKhz: 192,
    });
  });

  it("refuses negative or non-numeric input", () => {
    expect(validateBandInput("-5", "20", 24_000)).toEqual({
      ok: false,
      field: "min",
      code: "below_zero",
    });
    expect(validateBandInput("0", "-1", 24_000)).toEqual({
      ok: false,
      field: "max",
      code: "below_zero",
    });
    expect(validateBandInput("", "20", 24_000)).toEqual({
      ok: false,
      field: "min",
      code: "not_a_number",
    });
    expect(validateBandInput("0", "abc", 24_000)).toEqual({
      ok: false,
      field: "max",
      code: "not_a_number",
    });
    expect(validateBandInput("12kHz", "20", 24_000)).toEqual({
      ok: false,
      field: "min",
      code: "not_a_number",
    });
  });
});

describe("frequency mapping and detection overlay projection", () => {
  it("maps frequencies linearly with maxHz at top (0) and minHz at bottom (1)", () => {
    const band = { minHz: 10_000, maxHz: 110_000 };
    expect(frequencyToYFraction(110_000, band)).toBeCloseTo(0);
    expect(frequencyToYFraction(60_000, band)).toBeCloseTo(0.5);
    expect(frequencyToYFraction(10_000, band)).toBeCloseTo(1);
  });

  it("projects a detection without frequency bounds as a top-edge time marker across any band", () => {
    const bird = makeDetection({
      id: "bird-1",
      analyzer: "birdnet",
      offset_s: 3,
      started_at: "2026-12-05T17:38:47Z",
      ended_at: "2026-12-05T17:38:50Z",
      details: {},
    });
    const bat = makeDetection({
      id: "bat-unbounded",
      analyzer: "bats",
      offset_s: 6,
      started_at: "2026-12-05T17:38:50Z",
      ended_at: "2026-12-05T17:38:52Z",
      details: { sensitivity: 1.0 },
    });

    expect(detectionFrequencyBand(bird)).toBeNull();
    expect(detectionFrequencyBand(bat)).toBeNull();
    expect(
      detectionFrequencyBand({ details: { min_frequency_hz: 50_000, max_frequency_hz: 40_000 } }),
    ).toBeNull();
    expect(
      detectionFrequencyBand({ details: { min_frequency_hz: -1, max_frequency_hz: 10_000 } }),
    ).toBeNull();

    // Unbounded detections become time markers in both audible and ultrasonic bands.
    for (const band of [
      { minHz: 0, maxHz: 24_000 },
      { minHz: 30_000, maxHz: 150_000 },
    ]) {
      const overlays = projectDetectionOverlays([bird, bat], RECORDING, band);
      expect(overlays).toHaveLength(2);
      expect(overlays[0]).toMatchObject({
        kind: "marker",
        id: "bird-1",
        leftPct: 30,
        widthPct: 30,
      });
      expect(overlays[1]).toMatchObject({
        kind: "marker",
        id: "bat-unbounded",
        leftPct: 60,
        widthPct: 20,
      });
    }
  });

  it("projects a detection with explicit frequency bounds as a box at exact time and frequency coordinates", () => {
    const batCall = makeDetection({
      id: "bat-1",
      analyzer: "bats",
      offset_s: 2,
      started_at: "2026-12-05T17:38:46Z",
      ended_at: "2026-12-05T17:38:48Z",
      details: { min_frequency_hz: 40_000, max_frequency_hz: 80_000 },
    });
    const [overlay] = projectDetectionOverlays([batCall], RECORDING, {
      minHz: 20_000,
      maxHz: 100_000,
    });
    expect(overlay).toBeDefined();
    expect(overlay?.kind).toBe("box");
    if (overlay?.kind === "box") {
      expect(overlay.leftPct).toBeCloseTo(20);
      expect(overlay.widthPct).toBeCloseTo(20);
      // 80 kHz in [20, 100] -> top 25%; 40 kHz -> bottom 75% -> height 50%.
      expect(overlay.topPct).toBeCloseTo(25);
      expect(overlay.heightPct).toBeCloseTo(50);
      expect(overlay.clippedTop).toBe(false);
      expect(overlay.clippedBottom).toBe(false);
    }
  });

  it("clips a bounded detection that partially crosses the bottom or top band edge", () => {
    const lowCall = makeDetection({
      id: "bird-bounded",
      analyzer: "birdnet",
      offset_s: 3,
      started_at: "2026-12-05T17:38:47Z",
      ended_at: "2026-12-05T17:38:50Z",
      details: { min_frequency_hz: 2_000, max_frequency_hz: 24_000 },
    });
    const [clippedBottom] = projectDetectionOverlays([lowCall], RECORDING, {
      minHz: 10_000,
      maxHz: 50_000,
    });
    expect(clippedBottom?.kind).toBe("box");
    if (clippedBottom?.kind === "box") {
      expect(clippedBottom.topPct).toBeCloseTo(((50_000 - 24_000) / 40_000) * 100);
      expect(clippedBottom.heightPct).toBeCloseTo((14_000 / 40_000) * 100);
      expect(clippedBottom.clippedTop).toBe(false);
      expect(clippedBottom.clippedBottom).toBe(true);
    }

    const highCall = makeDetection({
      id: "bat-high",
      analyzer: "bats",
      details: { low_freq_hz: 60_000, high_freq_hz: 120_000 },
    });
    const [clippedTop] = projectDetectionOverlays([highCall], RECORDING, {
      minHz: 20_000,
      maxHz: 100_000,
    });
    expect(clippedTop?.kind).toBe("box");
    if (clippedTop?.kind === "box") {
      expect(clippedTop.topPct).toBeCloseTo(0);
      expect(clippedTop.heightPct).toBeCloseTo(50);
      expect(clippedTop.clippedTop).toBe(true);
      expect(clippedTop.clippedBottom).toBe(false);
    }
  });

  it("hides bounded detections outside the chosen band while keeping unbounded time markers", () => {
    const unbounded = makeDetection({ id: "unbounded-1", analyzer: "birdnet", details: {} });
    const lowBounded = makeDetection({
      id: "bird-bounded",
      analyzer: "birdnet",
      details: { min_frequency_hz: 2_000, max_frequency_hz: 24_000 },
    });
    const highBounded = makeDetection({
      id: "bat-bounded",
      analyzer: "bats",
      details: { min_frequency_hz: 40_000, max_frequency_hz: 80_000 },
    });

    // Ultrasonic view (30-150 kHz): low bounded box hidden, high bounded box + unbounded marker kept.
    const ultrasonic = projectDetectionOverlays([unbounded, lowBounded, highBounded], RECORDING, {
      minHz: 30_000,
      maxHz: 150_000,
    });
    expect(ultrasonic.map((o) => [o.id, o.kind])).toEqual([
      ["unbounded-1", "marker"],
      ["bat-bounded", "box"],
    ]);

    // Audible view (0-24 kHz): high bounded box hidden, low bounded box + unbounded marker kept.
    const audible = projectDetectionOverlays([unbounded, lowBounded, highBounded], RECORDING, {
      minHz: 0,
      maxHz: 24_000,
    });
    expect(audible.map((o) => [o.id, o.kind])).toEqual([
      ["unbounded-1", "marker"],
      ["bird-bounded", "box"],
    ]);

    // Touching boundary only (box ends at 24 kHz, band starts at 24 kHz): hidden.
    expect(
      projectDetectionOverlays([lowBounded], RECORDING, { minHz: 24_000, maxHz: 100_000 }),
    ).toEqual([]);
  });

  it("reads explicit frequency bounds from either details pair and returns null without them", () => {
    expect(
      detectionFrequencyBand({
        details: { min_frequency_hz: 2_000, max_frequency_hz: 6_000 },
      }),
    ).toEqual({ minHz: 2_000, maxHz: 6_000 });
    expect(
      detectionFrequencyBand({
        details: { low_freq_hz: 40_000, high_freq_hz: 80_000 },
      }),
    ).toEqual({ minHz: 40_000, maxHz: 80_000 });
    expect(detectionFrequencyBand({ details: {} })).toBeNull();
  });
});
