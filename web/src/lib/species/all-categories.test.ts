// End-to-end web coverage for all eleven contract categories, BirdNET-only
// bats across Discover / species / statistics, and German sound-class names
// (milestone v0.16.0 Phase 4: R5, R7).
import { readFileSync } from "node:fs";
import { describe, expect, it } from "vitest";
import type { Schemas } from "#lib/api/client.ts";
import { discoverListFilter, speciesListFilter } from "#lib/discover/export.ts";
import {
  categoryValidation,
  confidenceFloor,
  groupSwitchEntries,
  isSoundClassCategory,
  isUnvalidated,
  NO_FILTERS,
  speciesCategories,
} from "#lib/discover/filters.ts";
import {
  confidenceQuery,
  heatmapQuery,
  narrowSpeciesListFilter,
  speciesGroupOf,
  statsConfidenceFloor,
  statsSpeciesQuery,
  summaryQuery,
  timelineQuery,
} from "#lib/discover/stats-filter.ts";
import { i18n } from "#lib/i18n/locale.svelte.ts";
import { CONTRACT_CATEGORIES, speciesCategoryLabel, speciesGroupLabel } from "#lib/labels.ts";
import { ALL_GROUPS_ICON, categoryIcon, groupIcon } from "./category-icon.ts";
import { speciesDisplayName } from "./name.ts";

interface NonBirdFixtureRow {
  ix: number;
  scientific_name: string;
  common_name: string;
  taxon_group: string;
  record_type: string;
  has_common_name_de: boolean;
}

interface LabelTableFixture {
  label_file: string;
  sha256: string;
  total_classes: number;
  bird_count: number;
  reviewed_non_bat_mammal_genera: string[];
  non_birds: NonBirdFixtureRow[];
}

const FIXTURE_12K = JSON.parse(
  readFileSync(
    new URL(
      "../../../../services/birdnet/tests/fixtures/label_tables/birdnet_plus_v3_0_12k.json",
      import.meta.url,
    ),
    "utf8",
  ),
) as LabelTableFixture;

const FIXTURE_BNL = JSON.parse(
  readFileSync(
    new URL(
      "../../../../services/birdnet/tests/fixtures/label_tables/birdnet_plus_v3_0_10k_bnl.json",
      import.meta.url,
    ),
    "utf8",
  ),
) as LabelTableFixture;

const OTHER_MAMMALS_12K = new Set(FIXTURE_12K.reviewed_non_bat_mammal_genera);
const SOUND_GROUPS = new Set(["Anthropogenic", "Geophony", "Music"]);

/**
 * Expected group-switch side for every contract category, stated as literals
 * rather than derived from `ANIMAL_CATEGORIES` so dropping a category from
 * `ANIMAL_CATEGORIES` fails this test directly.
 */
const EXPECTED_SIDE: Record<Schemas["SpeciesCategory"], "species" | "sound_class"> = {
  bird: "species",
  bat: "species",
  mammal: "species",
  amphibian: "species",
  reptile: "species",
  fish: "species",
  insect: "species",
  arachnid: "species",
  human: "sound_class",
  environment: "sound_class",
  other: "sound_class",
};

function pickFromFixture(
  predicate: (row: NonBirdFixtureRow) => boolean,
  description: string,
): NonBirdFixtureRow {
  const found = FIXTURE_12K.non_birds.find(predicate);
  if (!found) throw new Error(`missing fixture row for ${description}`);
  return found;
}

function genusOf(scientificName: string): string {
  return scientificName.trim().split(/\s+/)[0] ?? "";
}

/** One concrete class per contract category, drawn from the committed 12K V3.0 fixture. */
const SAMPLE_PER_CATEGORY: Record<
  Schemas["SpeciesCategory"],
  { scientific_name: string; common_name: string; common_name_de: string }
> = {
  bird: {
    scientific_name: "Turdus merula",
    common_name: "Common Blackbird",
    common_name_de: "Amsel",
  },
  bat: (() => {
    const row = pickFromFixture(
      (r) =>
        r.taxon_group === "Mammalia" &&
        r.scientific_name !== "Homo sapiens" &&
        !OTHER_MAMMALS_12K.has(genusOf(r.scientific_name)),
      "bat",
    );
    return {
      scientific_name: row.scientific_name,
      common_name: row.common_name,
      common_name_de: row.common_name,
    };
  })(),
  mammal: (() => {
    const row = pickFromFixture(
      (r) =>
        r.taxon_group === "Mammalia" &&
        r.scientific_name !== "Homo sapiens" &&
        OTHER_MAMMALS_12K.has(genusOf(r.scientific_name)),
      "mammal",
    );
    return {
      scientific_name: row.scientific_name,
      common_name: row.common_name,
      common_name_de: row.common_name,
    };
  })(),
  amphibian: (() => {
    const row = pickFromFixture((r) => r.taxon_group === "Amphibia", "amphibian");
    return {
      scientific_name: row.scientific_name,
      common_name: row.common_name,
      common_name_de: row.common_name,
    };
  })(),
  reptile: (() => {
    const row = pickFromFixture((r) => r.taxon_group === "Reptilia", "reptile");
    return {
      scientific_name: row.scientific_name,
      common_name: row.common_name,
      common_name_de: row.common_name,
    };
  })(),
  fish: (() => {
    const row = pickFromFixture((r) => r.taxon_group === "Actinopterygii", "fish");
    return {
      scientific_name: row.scientific_name,
      common_name: row.common_name,
      common_name_de: row.common_name,
    };
  })(),
  insect: (() => {
    const row = pickFromFixture((r) => r.taxon_group === "Insecta", "insect");
    return {
      scientific_name: row.scientific_name,
      common_name: row.common_name,
      common_name_de: row.common_name,
    };
  })(),
  arachnid: (() => {
    const row = pickFromFixture((r) => r.taxon_group === "Arachnida", "arachnid");
    return {
      scientific_name: row.scientific_name,
      common_name: row.common_name,
      common_name_de: row.common_name,
    };
  })(),
  human: (() => {
    const row = pickFromFixture((r) => r.scientific_name === "Homo sapiens", "human");
    return {
      scientific_name: row.scientific_name,
      common_name: row.common_name,
      common_name_de: "Mensch",
    };
  })(),
  environment: (() => {
    const row = pickFromFixture((r) => r.scientific_name === "Siren", "environment (Siren)");
    return {
      scientific_name: row.scientific_name,
      common_name: row.common_name,
      common_name_de: "Sirene",
    };
  })(),
  other: {
    scientific_name: "Legacy noise",
    common_name: "Legacy noise",
    common_name_de: "Sonstiges Geräusch",
  },
};

describe("all eleven contract categories across both interface languages (R5)", () => {
  it("gives every category a distinct icon, singular and plural label, switch side and list name", () => {
    expect(CONTRACT_CATEGORIES).toHaveLength(11);

    const allCategoryStats: Schemas["CategoryStats"][] = CONTRACT_CATEGORIES.map((category) => ({
      category,
      record_type: EXPECTED_SIDE[category],
      detection_count: 5,
      species_count: 1,
      validation: category === "bird" ? "benchmarked" : "unvalidated",
    }));

    const switchEntries = groupSwitchEntries(allCategoryStats, "all");
    // Fallback mode derives species vs sound-class sides directly from ANIMAL_CATEGORIES.
    const fallbackEntries = groupSwitchEntries([], "all", { fallback: true });
    const icons = new Set<unknown>();
    const previous = i18n.locale;

    try {
      for (const locale of ["en", "de"] as const) {
        i18n.locale = locale;
        icons.clear();

        for (const category of CONTRACT_CATEGORIES) {
          const sample = SAMPLE_PER_CATEGORY[category];
          const icon = categoryIcon(category);
          expect(icon).not.toBeNull();
          expect(icon).not.toBe(ALL_GROUPS_ICON);
          expect(groupIcon(category)).toBe(icon);
          icons.add(icon);

          const singular = speciesCategoryLabel(category);
          const plural = speciesGroupLabel(category);
          expect(singular.trim().length).toBeGreaterThan(0);
          expect(plural.trim().length).toBeGreaterThan(0);
          expect(singular).not.toBe(category);
          expect(plural).not.toBe(category);

          const isAnimal = EXPECTED_SIDE[category] === "species";
          // Check both without and with /stats/categories so ANIMAL_CATEGORIES is exercised directly.
          expect(isSoundClassCategory(category)).toBe(!isAnimal);
          expect(isSoundClassCategory(category, allCategoryStats)).toBe(!isAnimal);
          for (const entries of [switchEntries, fallbackEntries]) {
            if (isAnimal) {
              expect(entries.species.some((e) => e.group === category)).toBe(true);
              expect(entries.soundClasses.some((e) => e.group === category)).toBe(false);
            } else {
              expect(entries.soundClasses.some((e) => e.group === category)).toBe(true);
              expect(entries.species.some((e) => e.group === category)).toBe(false);
            }
          }

          const commonName = locale === "de" ? sample.common_name_de : sample.common_name;
          const display = speciesDisplayName({
            common_name: commonName,
            scientific_name: sample.scientific_name,
            category,
          });
          expect(display.primary.trim().length).toBeGreaterThan(0);
          if (!isAnimal) {
            expect(display.scientificOnly).toBe(false);
            expect(display.secondary).toBeNull();
          } else if (commonName === sample.scientific_name) {
            expect(display.scientificOnly).toBe(true);
            expect(display.secondary).toBeNull();
          } else {
            expect(display.scientificOnly).toBe(false);
            expect(display.secondary).toBe(sample.scientific_name);
          }
        }

        expect(icons.size).toBe(11);
      }
    } finally {
      i18n.locale = previous;
    }
  });
});

describe("Discover, species page and statistics for BirdNET-only bats (R5)", () => {
  const BIRDNET_ONLY_CATEGORIES: Schemas["CategoryStats"][] = [
    {
      category: "bird",
      record_type: "species",
      detection_count: 42,
      species_count: 8,
      validation: "benchmarked",
    },
    {
      category: "bat",
      record_type: "species",
      detection_count: 3,
      species_count: 1,
      validation: "unvalidated",
    },
  ];
  const BIRDNET_ONLY_SETTINGS = {
    birdnet: { min_confidence: 0.35 },
  } as unknown as Schemas["Settings"];
  const WINDOW = {
    from: new Date("2026-12-01T00:00:00Z"),
    to: new Date("2026-12-02T00:00:00Z"),
  };

  it("offers bat in the group switch and queries Discover, species and statistics using BirdNET's floor", () => {
    const entries = groupSwitchEntries(BIRDNET_ONLY_CATEGORIES, "bat");
    expect(entries.species.map((e) => e.group)).toEqual(["all", "bird", "bat"]);
    expect(entries.species.find((e) => e.group === "bat")?.unvalidated).toBe(true);
    expect(isUnvalidated(categoryValidation(BIRDNET_ONLY_CATEGORIES, "bat"))).toBe(true);

    // Discover detections list & confidence slider floor.
    const listQuery = discoverListFilter(
      { ...NO_FILTERS, group: "bat" },
      WINDOW,
      BIRDNET_ONLY_CATEGORIES,
    );
    expect(listQuery.category).toEqual(["bat"]);
    expect(listQuery.analyzer).toBeUndefined();
    expect(confidenceFloor(BIRDNET_ONLY_SETTINGS, "bat")).toBe(0.35);
    expect(confidenceFloor(BIRDNET_ONLY_SETTINGS, "bat", "birdnet")).toBe(0.35);

    // Species page for BirdNET's Myotis myotis.
    const batGroup = speciesGroupOf("bat");
    expect(batGroup).toBe("bat");
    expect(statsConfidenceFloor(BIRDNET_ONLY_SETTINGS, batGroup)).toBe(0.3);
    const spList = narrowSpeciesListFilter(speciesListFilter("myotis-myotis", WINDOW, null), {
      microphone: { kind: "all" },
      confidence: 0.4,
    });
    expect(spList.species_id).toEqual(["myotis-myotis"]);
    expect(spList.min_confidence).toBe(0.4);
    expect(
      speciesDisplayName({
        common_name: "Greater Mouse-eared Bat",
        scientific_name: "Myotis myotis",
        category: "bat",
      }),
    ).toEqual({
      primary: "Greater Mouse-eared Bat",
      scientificOnly: false,
      secondary: "Myotis myotis",
    });

    // Statistics queries for group=bat.
    const batCategories = speciesCategories("bat", BIRDNET_ONLY_CATEGORIES);
    expect(batCategories).toEqual(["bat"]);
    const base = {
      from: WINDOW.from.toISOString(),
      to: WINDOW.to.toISOString(),
      category: batCategories,
    };
    expect(summaryQuery({ ...base, confidence: null }).category).toEqual(["bat"]);
    expect(
      statsSpeciesQuery({ ...base, confidence: null, sort: "-detection_count", limit: 10 })
        .category,
    ).toEqual(["bat"]);
    expect(
      timelineQuery({
        ...base,
        bucket: "hour",
        timezone: "Europe/Berlin",
        microphone: { kind: "all" },
        confidence: null,
      }).category,
    ).toEqual(["bat"]);
    expect(
      heatmapQuery({
        ...base,
        timezone: "Europe/Berlin",
        microphone: { kind: "all" },
        confidence: null,
      }).category,
    ).toEqual(["bat"]);
    expect(
      confidenceQuery({
        ...base,
        microphone: { kind: "all" },
      }).category,
    ).toEqual(["bat"]);
  });
});

describe("German common names of sound classes and Homo sapiens (R7)", () => {
  it("carries German common names for all 16 sound classes and Homo sapiens in both V3.0 tables", () => {
    for (const fixture of [FIXTURE_12K, FIXTURE_BNL]) {
      const soundClasses = fixture.non_birds.filter((row) => SOUND_GROUPS.has(row.taxon_group));
      expect(soundClasses).toHaveLength(16);
      expect(soundClasses.every((row) => row.has_common_name_de)).toBe(true);
      const human = fixture.non_birds.find((row) => row.scientific_name === "Homo sapiens");
      expect(human?.has_common_name_de).toBe(true);
    }
  });

  it("displays 'Mensch' and 'Sirene' without the English label when stored rows carry German names", () => {
    const previous = i18n.locale;
    try {
      i18n.locale = "de";

      const human = speciesDisplayName({
        common_name: "Mensch",
        scientific_name: "Homo sapiens",
        category: "human",
      });
      expect(human).toEqual({
        primary: "Mensch",
        scientificOnly: false,
        secondary: null,
      });

      const siren = speciesDisplayName({
        common_name: "Sirene",
        scientific_name: "Siren",
        category: "environment",
      });
      expect(siren).toEqual({
        primary: "Sirene",
        scientificOnly: false,
        secondary: null,
      });

      // Also when DetectionRow receives soundClass: true or before category resolution.
      expect(
        speciesDisplayName({
          common_name: "Sirene",
          scientific_name: "Siren",
          soundClass: true,
        }),
      ).toEqual({
        primary: "Sirene",
        scientificOnly: false,
        secondary: null,
      });
      expect(
        speciesDisplayName({
          common_name: "Mensch",
          scientific_name: "Homo sapiens",
        }),
      ).toEqual({
        primary: "Mensch",
        scientificOnly: false,
        secondary: null,
      });
    } finally {
      i18n.locale = previous;
    }
  });
});
