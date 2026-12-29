import { describe, expect, it } from "vitest";
import type { FleetSchemas } from "#lib/api/fleet.ts";
import { i18n } from "#lib/i18n/locale.svelte.ts";
import {
  dayGroupsOf,
  formatClassCount,
  formatDetectionCount,
  formatSpeciesCount,
  summarizeTimelineCategories,
} from "./categories.ts";

type Bucket = FleetSchemas["DetectionTimeline"]["items"][number];

describe("fleet timeline categories (R5, D5, D6)", () => {
  it("reports coverage 'none' when no day carries categories", () => {
    const items: Bucket[] = [
      { start: "2026-12-04T00:00:00Z", detection_count: 100, species_count: 12 },
      { start: "2026-12-05T00:00:00Z", detection_count: 40, species_count: 6 },
    ];
    const summary = summarizeTimelineCategories(items);
    expect(summary).toEqual({
      coverage: { kind: "none" },
      animals: [],
      soundClasses: [],
    });
  });

  it("distinguishes empty categories [] (nothing heard) from absent (unreported)", () => {
    const items: Bucket[] = [
      { start: "2026-12-04T00:00:00Z", detection_count: 0, species_count: 0, categories: [] },
      { start: "2026-12-05T00:00:00Z", detection_count: 0, species_count: 0, categories: [] },
    ];
    const summary = summarizeTimelineCategories(items);
    expect(summary).toEqual({
      coverage: { kind: "all" },
      animals: [],
      soundClasses: [],
    });
    expect(dayGroupsOf(undefined)).toBeNull();
    expect(dayGroupsOf([])).toEqual({ animals: [], soundClasses: [] });
  });

  it("sums detections only across days, keeps animals apart from sound classes, and orders by contract", () => {
    const items: Bucket[] = [
      {
        start: "2026-12-04T00:00:00Z",
        detection_count: 130,
        species_count: 10,
        categories: [
          {
            category: "environment",
            record_type: "sound_class",
            detection_count: 10,
            species_count: 2,
          },
          { category: "human", record_type: "sound_class", detection_count: 5, species_count: 1 },
          { category: "bat", record_type: "species", detection_count: 15, species_count: 3 },
          { category: "bird", record_type: "species", detection_count: 100, species_count: 7 },
        ],
      },
      {
        start: "2026-12-05T00:00:00Z",
        detection_count: 52,
        species_count: 6,
        categories: [
          { category: "bird", record_type: "species", detection_count: 40, species_count: 5 },
          { category: "amphibian", record_type: "species", detection_count: 4, species_count: 1 },
          {
            category: "environment",
            record_type: "sound_class",
            detection_count: 8,
            species_count: 1,
          },
        ],
      },
    ];

    const summary = summarizeTimelineCategories(items);
    expect(summary.coverage).toEqual({ kind: "all" });
    expect(summary.animals).toEqual([
      { category: "bird", recordType: "species", detectionCount: 140, unvalidated: false },
      { category: "bat", recordType: "species", detectionCount: 15, unvalidated: true },
      { category: "amphibian", recordType: "species", detectionCount: 4, unvalidated: true },
    ]);
    expect(summary.soundClasses).toEqual([
      { category: "human", recordType: "sound_class", detectionCount: 5, unvalidated: true },
      { category: "environment", recordType: "sound_class", detectionCount: 18, unvalidated: true },
    ]);
    // D6: period summary entries carry detections only, never summed species counts.
    for (const entry of [...summary.animals, ...summary.soundClasses]) {
      expect("speciesCount" in entry).toBe(false);
    }
  });

  it("reports coverage 'since' only when every day from that date onward carries groups", () => {
    const items: Bucket[] = [
      { start: "2026-12-03T00:00:00Z", detection_count: 80, species_count: 9 },
      { start: "2026-12-04T00:00:00Z", detection_count: 90, species_count: 11 },
      {
        start: "2026-12-05T00:00:00Z",
        detection_count: 47,
        species_count: 6,
        categories: [
          { category: "bird", record_type: "species", detection_count: 45, species_count: 6 },
          { category: "human", record_type: "sound_class", detection_count: 2, species_count: 1 },
        ],
      },
    ];
    const summary = summarizeTimelineCategories(items);
    expect(summary.coverage).toEqual({ kind: "since", sinceStart: "2026-12-05T00:00:00Z" });
    expect(summary.animals).toEqual([
      { category: "bird", recordType: "species", detectionCount: 45, unvalidated: false },
    ]);
    expect(summary.soundClasses).toEqual([
      { category: "human", recordType: "sound_class", detectionCount: 2, unvalidated: true },
    ]);
  });

  it("reports coverage 'until' after a downgrade and 'gaps' when uncounted days lie between counted ones", () => {
    const downgraded: Bucket[] = [
      {
        start: "2026-12-01T00:00:00Z",
        detection_count: 10,
        species_count: 3,
        categories: [
          { category: "bird", record_type: "species", detection_count: 10, species_count: 3 },
        ],
      },
      { start: "2026-12-02T00:00:00Z", detection_count: 500, species_count: 18 },
      { start: "2026-12-03T00:00:00Z", detection_count: 600, species_count: 20 },
    ];
    expect(summarizeTimelineCategories(downgraded).coverage).toEqual({
      kind: "until",
      untilStart: "2026-12-01T00:00:00Z",
      countedDays: 1,
      totalDays: 3,
    });

    const gapped: Bucket[] = [
      {
        start: "2026-12-01T00:00:00Z",
        detection_count: 10,
        species_count: 3,
        categories: [
          { category: "bird", record_type: "species", detection_count: 10, species_count: 3 },
        ],
      },
      { start: "2026-12-02T00:00:00Z", detection_count: 500, species_count: 18 },
      {
        start: "2026-12-03T00:00:00Z",
        detection_count: 20,
        species_count: 4,
        categories: [
          { category: "bird", record_type: "species", detection_count: 20, species_count: 4 },
        ],
      },
    ];
    expect(summarizeTimelineCategories(gapped).coverage).toEqual({
      kind: "gaps",
      countedDays: 2,
      totalDays: 3,
    });
  });

  it("formats one detection and one species in the singular", () => {
    const previous = i18n.locale;
    try {
      i18n.locale = "en";
      expect(formatDetectionCount(1, "en")).toBe("1 detection");
      expect(formatDetectionCount(1200, "en")).toBe("1,200 detections");
      expect(formatSpeciesCount(1, "en")).toBe("1 species");
      expect(formatSpeciesCount(0, "en")).toBe("0 species");

      i18n.locale = "de";
      expect(formatDetectionCount(1, "de")).toBe("1 Erkennung");
      expect(formatDetectionCount(1200, "de")).toBe("1.200 Erkennungen");
      expect(formatSpeciesCount(1, "de")).toBe("1 Art");
      expect(formatSpeciesCount(0, "de")).toBe("0 Arten");
    } finally {
      i18n.locale = previous;
    }
  });

  it("formats singular and plural sound-class counts in English and German", () => {
    const previous = i18n.locale;
    try {
      i18n.locale = "en";
      expect(formatClassCount(1, "en")).toBe("1 class");
      expect(formatClassCount(2, "en")).toBe("2 classes");

      i18n.locale = "de";
      expect(formatClassCount(1, "de")).toBe("1 Klasse");
      expect(formatClassCount(2, "de")).toBe("2 Klassen");
    } finally {
      i18n.locale = previous;
    }
  });

  it("keeps unknown open-enum categories after known ones in alphabetical order and keeps single-day species counts", () => {
    const raw = [
      {
        category: "zeta" as FleetSchemas["SpeciesCategory"],
        record_type: "species" as const,
        detection_count: 3,
        species_count: 1,
      },
      {
        category: "alpha" as FleetSchemas["SpeciesCategory"],
        record_type: "species" as const,
        detection_count: 7,
        species_count: 2,
      },
      {
        category: "bird" as const,
        record_type: "species" as const,
        detection_count: 20,
        species_count: 4,
      },
      {
        category: "mystery_noise" as FleetSchemas["SpeciesCategory"],
        record_type: "sound_class" as const,
        detection_count: 5,
        species_count: 2,
      },
      {
        category: "human" as const,
        record_type: "sound_class" as const,
        detection_count: 2,
        species_count: 1,
      },
    ];

    const day = dayGroupsOf(raw);
    expect(day).toEqual({
      animals: [
        {
          category: "bird",
          recordType: "species",
          detectionCount: 20,
          speciesCount: 4,
          unvalidated: false,
        },
        {
          category: "alpha",
          recordType: "species",
          detectionCount: 7,
          speciesCount: 2,
          unvalidated: true,
        },
        {
          category: "zeta",
          recordType: "species",
          detectionCount: 3,
          speciesCount: 1,
          unvalidated: true,
        },
      ],
      soundClasses: [
        {
          category: "human",
          recordType: "sound_class",
          detectionCount: 2,
          speciesCount: 1,
          unvalidated: true,
        },
        {
          category: "mystery_noise",
          recordType: "sound_class",
          detectionCount: 5,
          speciesCount: 2,
          unvalidated: true,
        },
      ],
    });
  });

  it("sorts Object.prototype property names after known categories in alphabetical order", () => {
    const items: Bucket[] = [
      {
        start: "2026-12-05T00:00:00Z",
        detection_count: 35,
        species_count: 6,
        categories: [
          {
            category: "valueOf" as FleetSchemas["SpeciesCategory"],
            record_type: "species",
            detection_count: 2,
            species_count: 1,
          },
          {
            category: "constructor" as FleetSchemas["SpeciesCategory"],
            record_type: "species",
            detection_count: 3,
            species_count: 1,
          },
          {
            category: "bird",
            record_type: "species",
            detection_count: 20,
            species_count: 4,
          },
          {
            category: "__proto__" as FleetSchemas["SpeciesCategory"],
            record_type: "species",
            detection_count: 4,
            species_count: 1,
          },
          {
            category: "toString" as FleetSchemas["SpeciesCategory"],
            record_type: "species",
            detection_count: 5,
            species_count: 1,
          },
          {
            category: "hasOwnProperty" as FleetSchemas["SpeciesCategory"],
            record_type: "species",
            detection_count: 1,
            species_count: 1,
          },
        ],
      },
    ];
    const expectedOrder = [
      "bird",
      "__proto__",
      "constructor",
      "hasOwnProperty",
      "toString",
      "valueOf",
    ];
    const summary = summarizeTimelineCategories(items);
    expect(summary.animals.map((entry) => entry.category)).toEqual(expectedOrder);
    const day = dayGroupsOf(items[0]?.categories);
    expect(day?.animals.map((entry) => entry.category)).toEqual(expectedOrder);
  });
});
