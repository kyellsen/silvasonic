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
  projectDetectionBoxes,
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

describe("frequency mapping and detection box projection", () => {
  it("maps frequencies linearly with maxHz at top (0) and minHz at bottom (1)", () => {
    const band = { minHz: 10_000, maxHz: 110_000 };
    expect(frequencyToYFraction(110_000, band)).toBeCloseTo(0);
    expect(frequencyToYFraction(60_000, band)).toBeCloseTo(0.5);
    expect(frequencyToYFraction(10_000, band)).toBeCloseTo(1);
  });

  it("projects a detection inside the chosen band to exact time and frequency coordinates", () => {
    const batCall = makeDetection({
      id: "bat-1",
      analyzer: "bats",
      offset_s: 2,
      started_at: "2026-12-05T17:38:46Z",
      ended_at: "2026-12-05T17:38:48Z",
      details: { min_frequency_hz: 40_000, max_frequency_hz: 80_000 },
    });
    const [box] = projectDetectionBoxes(
      [batCall],
      RECORDING,
      { minHz: 20_000, maxHz: 100_000 },
      192_000,
    );
    expect(box).toBeDefined();
    expect(box?.leftPct).toBeCloseTo(20);
    expect(box?.widthPct).toBeCloseTo(20);
    // 80 kHz in [20, 100] -> top 25%; 40 kHz -> bottom 75% -> height 50%.
    expect(box?.topPct).toBeCloseTo(25);
    expect(box?.heightPct).toBeCloseTo(50);
    expect(box?.clippedTop).toBe(false);
    expect(box?.clippedBottom).toBe(false);
  });

  it("clips a detection that partially crosses the band edges", () => {
    const bird = makeDetection({
      id: "bird-1",
      analyzer: "birdnet",
      offset_s: 3,
      started_at: "2026-12-05T17:38:47Z",
      ended_at: "2026-12-05T17:38:50Z",
    });
    // BirdNET covers 0-24 kHz; in a 10-50 kHz band it is clipped to [10, 24] kHz.
    const [box] = projectDetectionBoxes(
      [bird],
      RECORDING,
      { minHz: 10_000, maxHz: 50_000 },
      192_000,
    );
    expect(box).toBeDefined();
    expect(box?.topPct).toBeCloseTo(((50_000 - 24_000) / 40_000) * 100);
    expect(box?.heightPct).toBeCloseTo((14_000 / 40_000) * 100);
    expect(box?.clippedTop).toBe(false);
    expect(box?.clippedBottom).toBe(true);

    // Explicit bounds crossing the top edge get clipped at top (0%).
    const highCall = makeDetection({
      id: "bat-high",
      analyzer: "bats",
      details: { low_freq_hz: 60_000, high_freq_hz: 120_000 },
    });
    const [clippedTop] = projectDetectionBoxes(
      [highCall],
      RECORDING,
      { minHz: 20_000, maxHz: 100_000 },
      192_000,
    );
    expect(clippedTop?.topPct).toBeCloseTo(0);
    expect(clippedTop?.heightPct).toBeCloseTo(50);
    expect(clippedTop?.clippedTop).toBe(true);
    expect(clippedTop?.clippedBottom).toBe(false);
  });

  it("hides detections completely outside the chosen band", () => {
    const bird = makeDetection({ id: "bird-1", analyzer: "birdnet" }); // 0-24 kHz
    const bat = makeDetection({ id: "bat-1", analyzer: "bats" }); // 9-150 kHz

    // Pure ultrasonic view (30-150 kHz): bird is hidden, bat is shown.
    const ultrasonicBoxes = projectDetectionBoxes(
      [bird, bat],
      RECORDING,
      { minHz: 30_000, maxHz: 150_000 },
      192_000,
    );
    expect(ultrasonicBoxes.map((b) => b.id)).toEqual(["bat-1"]);

    // Low audible view (0-8 kHz): bat is hidden, bird is shown.
    const audibleBoxes = projectDetectionBoxes(
      [bird, bat],
      RECORDING,
      { minHz: 0, maxHz: 8_000 },
      192_000,
    );
    expect(audibleBoxes.map((b) => b.id)).toEqual(["bird-1"]);

    // Touching boundary only (bird ends at 24 kHz, band starts at 24 kHz): hidden.
    expect(
      projectDetectionBoxes([bird], RECORDING, { minHz: 24_000, maxHz: 100_000 }, 192_000),
    ).toEqual([]);
  });

  it("prefers explicit detail frequency bounds over analyzer defaults", () => {
    expect(
      detectionFrequencyBand(
        { analyzer: "birdnet", details: { min_frequency_hz: 2_000, max_frequency_hz: 6_000 } },
        24_000,
      ),
    ).toEqual({ minHz: 2_000, maxHz: 6_000 });
    expect(detectionFrequencyBand({ analyzer: "bats", details: {} }, 192_000)).toEqual({
      minHz: 9_000,
      maxHz: 150_000,
    });
  });
});
