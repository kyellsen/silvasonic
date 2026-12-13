import { afterEach, describe, expect, it } from "vitest";
import { i18n } from "#lib/i18n/locale.svelte.ts";
import { detectionDetailRows } from "./detection-details.ts";

describe("detection detail rows", () => {
  const originalLocale = i18n.locale;

  afterEach(() => {
    i18n.locale = originalLocale;
  });

  it("formats BirdNET detection details with labels and units in English and German", () => {
    const bird = {
      model_version: "v2.4",
      details: {
        model_version: "v2.4",
        sensitivity: 1.25,
        overlap_s: 1.5,
        min_confidence: 0.65,
        location_filter_active: true,
        geo_model_id: "birdnet-meta-2.4",
        lat: 0.1234,
        lon: 0.5678,
        week: 20,
      },
    };

    i18n.locale = "en";
    expect(detectionDetailRows(bird, "en")).toEqual([
      { key: "sensitivity", term: "Sensitivity", value: "1.25" },
      { key: "overlap_s", term: "Window overlap", value: "1.5 sec" },
      { key: "min_confidence", term: "Minimum confidence", value: "65%" },
      { key: "location_filter_active", term: "Location filter", value: "On" },
      { key: "geo_model_id", term: "Range model", value: "birdnet-meta-2.4", mono: true },
      { key: "lat", term: "Latitude", value: "0.1234°" },
      { key: "lon", term: "Longitude", value: "0.5678°" },
      { key: "week", term: "Calendar week", value: "20" },
    ]);

    i18n.locale = "de";
    const deRows = detectionDetailRows(bird, "de");
    expect(deRows.map((row) => row.term)).toEqual([
      "Empfindlichkeit",
      "Fensterüberlappung",
      "Mindestkonfidenz",
      "Standortfilter",
      "Verbreitungsmodell",
      "Breitengrad",
      "Längengrad",
      "Kalenderwoche",
    ]);
    expect(deRows.find((r) => r.key === "sensitivity")?.value).toBe("1,25");
    expect(deRows.find((r) => r.key === "location_filter_active")?.value).toBe("Ein");
    expect(deRows.find((r) => r.key === "lat")?.value).toBe("0,1234°");
  });

  it("omits null optional bird fields and reports location filter off", () => {
    i18n.locale = "en";
    const rows = detectionDetailRows(
      {
        model_version: "v2.4",
        details: {
          model_version: "v2.4",
          sensitivity: 1,
          overlap_s: 0,
          min_confidence: 0.65,
          location_filter_active: false,
          lat: null,
          lon: null,
          week: null,
        },
      },
      "en",
    );
    expect(rows).toEqual([
      { key: "sensitivity", term: "Sensitivity", value: "1" },
      { key: "overlap_s", term: "Window overlap", value: "0 sec" },
      { key: "min_confidence", term: "Minimum confidence", value: "65%" },
      { key: "location_filter_active", term: "Location filter", value: "Off" },
    ]);
  });

  it("formats BatDetect pass settings and clip window in both languages", () => {
    const bat = {
      model_version: "0.21",
      details: {
        min_confidence: 0.5,
        window_count: 4,
        mean_confidence: 0.78,
        clip_start_s: 1.25,
        clip_end_s: 2.75,
      },
    };

    i18n.locale = "en";
    expect(detectionDetailRows(bat, "en")).toEqual([
      { key: "min_confidence", term: "Minimum confidence", value: "50%" },
      { key: "mean_confidence", term: "Mean confidence", value: "78%" },
      { key: "window_count", term: "Windows in pass", value: "4" },
      { key: "clip_window", term: "Clip window", value: "1.25 sec – 2.75 sec" },
    ]);

    i18n.locale = "de";
    const deRows = detectionDetailRows(bat, "de");
    expect(deRows.map((row) => row.term)).toEqual([
      "Mindestkonfidenz",
      "Mittlere Konfidenz",
      "Fenster im Durchflug",
      "Clip-Ausschnitt",
    ]);
    expect(deRows.find((r) => r.key === "clip_window")?.value).toContain("1,25");
    expect(deRows.find((r) => r.key === "clip_window")?.value).toContain("2,75");
  });

  it("handles older bat rows without a clip span", () => {
    i18n.locale = "en";
    const rows = detectionDetailRows(
      {
        model_version: "0.21",
        details: {
          min_confidence: 0.5,
          window_count: 2,
          mean_confidence: 0.62,
          clip_start_s: null,
          clip_end_s: null,
        },
      },
      "en",
    );
    expect(rows.map((row) => row.key)).toEqual([
      "min_confidence",
      "mean_confidence",
      "window_count",
    ]);
  });

  it("preserves unknown fields under their raw keys rather than dropping them", () => {
    i18n.locale = "en";
    const rows = detectionDetailRows(
      {
        model_version: "v3.0",
        details: {
          sensitivity: 1,
          peak_frequency_hz: 45_200,
          snr_db: 18.4,
          custom_flag: true,
          extra_meta: { band: "ultra" },
          empty_ignored: null,
        },
      },
      "en",
    );
    expect(rows).toEqual([
      { key: "sensitivity", term: "Sensitivity", value: "1" },
      { key: "peak_frequency_hz", term: "peak_frequency_hz", value: "45.2\u00a0kHz" },
      { key: "snr_db", term: "snr_db", value: "18.4\u00a0dB" },
      { key: "custom_flag", term: "custom_flag", value: "Yes" },
      { key: "extra_meta", term: "extra_meta", value: '{"band":"ultra"}', mono: true },
    ]);
  });

  it("returns no rows when details are absent or empty", () => {
    i18n.locale = "en";
    expect(detectionDetailRows({ model_version: "v2.4", details: undefined }, "en")).toEqual([]);
    expect(detectionDetailRows({ model_version: "v2.4", details: {} }, "en")).toEqual([]);
    expect(
      detectionDetailRows({ model_version: "v2.4", details: { model_version: "v2.4" } }, "en"),
    ).toEqual([]);
  });

  it("shows model_version from details when it differs from detection.model_version", () => {
    i18n.locale = "en";
    expect(
      detectionDetailRows({ model_version: null, details: { model_version: "v2.4" } }, "en"),
    ).toEqual([{ key: "model_version", term: "Model version", value: "v2.4", mono: true }]);
  });

  it("shows known detail keys with unexpected value types rather than dropping them", () => {
    i18n.locale = "en";
    const rows = detectionDetailRows(
      {
        model_version: "v2.4",
        details: {
          geo_model_id: 7,
          lat: "0.1234",
          lon: "0.5678",
          week: "20",
          clip_start_s: "1.0",
          clip_end_s: "2.5",
          model_version: 24,
        },
      },
      "en",
    );
    expect(rows).toEqual([
      { key: "clip_start_s", term: "Clip start", value: "1.0" },
      { key: "clip_end_s", term: "Clip end", value: "2.5" },
      { key: "geo_model_id", term: "Range model", value: "7" },
      { key: "lat", term: "Latitude", value: "0.1234" },
      { key: "lon", term: "Longitude", value: "0.5678" },
      { key: "week", term: "Calendar week", value: "20" },
      { key: "model_version", term: "Model version", value: "24" },
    ]);
  });
});
