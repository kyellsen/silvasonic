// Page-level Svelte SSR rendering tests for Discover, Statistics, Species page,
// and DetectionDetails with BirdNET-only bats, analyzer-scoped confidence
// floors, and German sound-class names (milestone v0.16.0 Phase 4: R5, R6, R7).
import { render } from "svelte/server";
import { afterEach, describe, expect, it, vi } from "vitest";
import type { Schemas } from "#lib/api/client.ts";
import type { QueryState } from "#lib/api/query.svelte.ts";

const mockPage = vi.hoisted(() => ({
  url: new URL("http://localhost/discover?range=season"),
  params: {} as Record<string, string>,
}));

const mockQueues = vi.hoisted(() => ({
  queries: [] as QueryState<unknown>[],
  listings: [] as QueryState<{ items: unknown[]; next_cursor: string | null }>[],
}));

vi.mock("$app/state", () => ({
  page: mockPage,
}));

vi.mock("$app/navigation", () => ({
  beforeNavigate: vi.fn(),
  goto: vi.fn(),
}));

vi.mock("#lib/api/query.svelte.ts", async () => {
  const actual = await vi.importActual<typeof import("#lib/api/query.svelte.ts")>(
    "#lib/api/query.svelte.ts",
  );
  class TestQuery<T> extends actual.Query<T> {
    constructor(options?: { within?: number | (() => number) | null }) {
      super(options);
      const next = mockQueues.queries.shift();
      if (next !== undefined) {
        this.state = next as QueryState<T>;
      }
    }
  }
  return { ...actual, Query: TestQuery };
});

vi.mock("#lib/api/listing.svelte.ts", async () => {
  const actual = await vi.importActual<typeof import("#lib/api/listing.svelte.ts")>(
    "#lib/api/listing.svelte.ts",
  );
  class TestListing<T> extends actual.Listing<T> {
    constructor() {
      super();
      const next = mockQueues.listings.shift();
      if (next !== undefined) {
        this.state = next as typeof this.state;
      }
    }
  }
  return { ...actual, Listing: TestListing };
});

import { discoverCategories } from "#lib/discover/categories.svelte.ts";
import { i18n } from "#lib/i18n/locale.svelte.ts";
import DetectionDetails from "#lib/inspector/DetectionDetails.svelte";
import { rememberSpecies } from "#lib/review/updates.svelte.ts";
import DiscoverPage from "./+page.svelte";
import SpeciesPage from "./species/[id]/+page.svelte";
import StatisticsPage from "./statistics/+page.svelte";

const BIRDNET_ONLY_CATEGORIES: Schemas["CategoryStats"][] = [
  {
    category: "bird",
    record_type: "species",
    detection_count: 14,
    species_count: 3,
    validation: "benchmarked",
  },
  {
    category: "bat",
    record_type: "species",
    detection_count: 2,
    species_count: 1,
    validation: "unvalidated",
  },
  {
    category: "human",
    record_type: "sound_class",
    detection_count: 1,
    species_count: 1,
    validation: "unvalidated",
  },
  {
    category: "environment",
    record_type: "sound_class",
    detection_count: 1,
    species_count: 1,
    validation: "unvalidated",
  },
];

const DUAL_SETTINGS = {
  birdnet: { min_confidence: 0.65 },
  bats: { min_confidence: 0.5 },
} as unknown as Schemas["Settings"];

const BIRDNET_ONLY_SETTINGS = {
  birdnet: { min_confidence: 0.35 },
} as unknown as Schemas["Settings"];

const MYOTIS_DETECTION: Schemas["Detection"] = {
  id: "019ad5c0-0000-7000-8000-000000000301",
  recording_id: "019ad5c0-0000-7000-8000-000000000003",
  microphone_id: "019ad5c0-0000-7000-8000-000000000001",
  analyzer: "birdnet",
  species_id: "myotis-myotis",
  scientific_name: "Myotis myotis",
  common_name: "Greater Mouse-eared Bat",
  started_at: "2026-12-05T17:38:46Z",
  ended_at: "2026-12-05T17:38:49Z",
  offset_s: 3,
  confidence: 0.78,
  clock_synced: true,
  clip_url: "/api/v1/detections/019ad5c0-0000-7000-8000-000000000301/clip",
  model_version: "3.0",
  details: { min_confidence: 0.35, sensitivity: 1.0, overlap_s: 0.0 },
  review: { state: "unreviewed" },
};

const MYOTIS_SPECIES: Schemas["Species"] = {
  id: "myotis-myotis",
  scientific_name: "Myotis myotis",
  common_name: "Greater Mouse-eared Bat",
  common_names: { en: "Greater Mouse-eared Bat", de: "Großes Mausohr" },
  category: "bat",
  analyzers: ["birdnet"],
  watched: false,
  stats: {
    detection_count: 2,
    first_detected_at: "2026-12-05T17:38:46Z",
    last_detected_at: "2026-12-05T17:41:00Z",
    max_confidence: 0.78,
    first_ever_detected_at: "2026-12-05T17:38:46Z",
  },
};

const HUMAN_DE_DETECTION: Schemas["Detection"] = {
  ...MYOTIS_DETECTION,
  id: "019ad5c0-0000-7000-8000-000000000302",
  species_id: "homo-sapiens",
  scientific_name: "Homo sapiens",
  common_name: "Mensch",
};

const SIREN_DE_DETECTION: Schemas["Detection"] = {
  ...MYOTIS_DETECTION,
  id: "019ad5c0-0000-7000-8000-000000000303",
  species_id: "siren",
  scientific_name: "Siren",
  common_name: "Sirene",
};

const LOADING: QueryState<never> = { kind: "loading" };

afterEach(() => {
  mockQueues.queries.length = 0;
  mockQueues.listings.length = 0;
  mockPage.url = new URL("http://localhost/discover?range=season");
  mockPage.params = {};
  discoverCategories.query.state = { kind: "loading" };
  i18n.locale = "en";
});

describe("Discover, Statistics, Species page and DetectionDetails rendering (R5, R6, R7)", () => {
  it("renders Discover for BirdNET-only bats and wires analyzer into confidenceFloor", () => {
    discoverCategories.query.state = {
      kind: "ok",
      data: { items: BIRDNET_ONLY_CATEGORIES },
    };
    rememberSpecies([MYOTIS_SPECIES], "en");

    // 1) Analyzer-scoped floor: birdnet 0.65 vs bats 0.5 -> min="0.65" when analyzer=birdnet.
    mockPage.url = new URL("http://localhost/discover?range=season&group=bat&analyzer=birdnet");
    // Discover instantiates: species Query, settings Query, detections Listing.
    mockQueues.queries.push(
      { kind: "ok", data: { items: [MYOTIS_SPECIES], next_cursor: null } },
      { kind: "ok", data: DUAL_SETTINGS },
    );
    mockQueues.listings.push({
      kind: "ok",
      data: { items: [MYOTIS_DETECTION], next_cursor: null },
    });
    const analyzerHtml = render(DiscoverPage).body;
    expect(analyzerHtml).toContain('data-testid="filter-confidence"');
    expect(analyzerHtml).toContain('min="0.65"');
    expect(analyzerHtml).toContain('data-group="bat"');
    expect(analyzerHtml).toContain('data-testid="unvalidated-notice"');
    expect(analyzerHtml).toContain("Greater Mouse-eared Bat");
    expect(analyzerHtml).toContain("Myotis myotis");

    // 2) BirdNET-only station (no bats section): group=bat still gets BirdNET's floor (0.35).
    mockPage.url = new URL("http://localhost/discover?range=season&group=bat");
    mockQueues.queries.push(
      { kind: "ok", data: { items: [MYOTIS_SPECIES], next_cursor: null } },
      { kind: "ok", data: BIRDNET_ONLY_SETTINGS },
    );
    mockQueues.listings.push({
      kind: "ok",
      data: { items: [MYOTIS_DETECTION], next_cursor: null },
    });
    const birdnetOnlyHtml = render(DiscoverPage).body;
    expect(birdnetOnlyHtml).toContain('min="0.35"');
  });

  it("renders Statistics for BirdNET-only bats and passes analyzer to StatsFilterBar", () => {
    discoverCategories.query.state = {
      kind: "ok",
      data: { items: BIRDNET_ONLY_CATEGORIES },
    };

    const summary: Schemas["StatsSummary"] = {
      from: "2026-12-01T00:00:00Z",
      to: "2026-12-06T00:00:00Z",
      recording_count: 10,
      recorded_duration_s: 600,
      detection_count: 2,
      species_count: 1,
      new_species_count: 1,
    };

    // Statistics instantiates 7 Queries: summary, top, rarest, timeline, heatmap, confidence, settings.
    mockPage.url = new URL(
      "http://localhost/discover/statistics?range=season&group=bat&analyzer=birdnet",
    );
    mockQueues.queries.push(
      { kind: "ok", data: summary },
      { kind: "ok", data: { items: [MYOTIS_SPECIES], next_cursor: null } },
      { kind: "ok", data: { items: [MYOTIS_SPECIES], next_cursor: null } },
      LOADING,
      LOADING,
      LOADING,
      { kind: "ok", data: DUAL_SETTINGS },
    );
    const analyzerHtml = render(StatisticsPage).body;
    expect(analyzerHtml).toContain('data-group="bat"');
    expect(analyzerHtml).toContain('data-testid="unvalidated-notice"');
    expect(analyzerHtml).toContain('data-testid="statistics-detections"');
    expect(analyzerHtml).toContain('data-testid="statistics-species"');
    expect(analyzerHtml).toContain('min="0.6"');

    // BirdNET-only station: group=bat without analyzer uses BirdNET's floor (0.3).
    mockPage.url = new URL("http://localhost/discover/statistics?range=season&group=bat");
    mockQueues.queries.push(
      { kind: "ok", data: summary },
      LOADING,
      LOADING,
      LOADING,
      LOADING,
      LOADING,
      { kind: "ok", data: BIRDNET_ONLY_SETTINGS },
    );
    const birdnetOnlyHtml = render(StatisticsPage).body;
    expect(birdnetOnlyHtml).toContain('min="0.3"');
  });

  it("renders Species page for a BirdNET-only bat and passes analyzer to StatsFilterBar", () => {
    discoverCategories.query.state = {
      kind: "ok",
      data: { items: BIRDNET_ONLY_CATEGORIES },
    };

    // SpeciesPage instantiates 4 Queries (species, timeline, heatmap, settings) + 1 Listing.
    mockPage.params = { id: "myotis-myotis" };
    mockPage.url = new URL(
      "http://localhost/discover/species/myotis-myotis?range=season&analyzer=birdnet",
    );
    mockQueues.queries.push({ kind: "ok", data: MYOTIS_SPECIES }, LOADING, LOADING, {
      kind: "ok",
      data: DUAL_SETTINGS,
    });
    mockQueues.listings.push({
      kind: "ok",
      data: { items: [MYOTIS_DETECTION], next_cursor: null },
    });
    const html = render(SpeciesPage).body;
    expect(html).toContain("Greater Mouse-eared Bat");
    expect(html).toContain('data-testid="species-scientific"');
    expect(html).toContain("Myotis myotis");
    expect(html).toContain('data-testid="unvalidated-notice"');
    expect(html).toContain("BirdNET");
    expect(html).toContain('min="0.6"');

    // BirdNET-only station: floor follows BirdNET (0.3), not 0.
    mockPage.url = new URL("http://localhost/discover/species/myotis-myotis?range=season");
    mockQueues.queries.push({ kind: "ok", data: MYOTIS_SPECIES }, LOADING, LOADING, {
      kind: "ok",
      data: BIRDNET_ONLY_SETTINGS,
    });
    mockQueues.listings.push({
      kind: "ok",
      data: { items: [MYOTIS_DETECTION], next_cursor: null },
    });
    const birdnetOnlyHtml = render(SpeciesPage).body;
    expect(birdnetOnlyHtml).toContain('min="0.3"');
  });

  it("renders DetectionDetails for a BirdNET bat with standard clip playback, not time expansion (R6)", () => {
    rememberSpecies([MYOTIS_SPECIES], "en");
    mockPage.url = new URL("http://localhost/discover?range=season&group=bat");
    const html = render(DetectionDetails, { props: { detection: MYOTIS_DETECTION } }).body;
    expect(html).toContain("Greater Mouse-eared Bat");
    expect(html).toContain("Myotis myotis");
    expect(html).toContain("Play clip");
    expect(html).toContain("BirdNET 3.0");
    // A 48 kHz BirdNET bat clip must not render the ultrasonic time-expansion player.
    expect(html).not.toContain('data-testid="time-expansion"');
  });

  it("renders Mensch and Sirene (never English labels) in German Discover lists (R7)", () => {
    i18n.locale = "de";
    discoverCategories.query.state = {
      kind: "ok",
      data: { items: BIRDNET_ONLY_CATEGORIES },
    };

    mockPage.url = new URL("http://localhost/discover?range=season&group=human");
    mockQueues.queries.push(
      { kind: "ok", data: { items: [], next_cursor: null } },
      { kind: "ok", data: BIRDNET_ONLY_SETTINGS },
    );
    mockQueues.listings.push({
      kind: "ok",
      data: { items: [HUMAN_DE_DETECTION], next_cursor: null },
    });
    const humanHtml = render(DiscoverPage).body;
    expect(humanHtml).toContain("Mensch");
    expect(humanHtml).not.toContain("Homo sapiens");

    mockPage.url = new URL("http://localhost/discover?range=season&group=environment");
    mockQueues.queries.push(
      { kind: "ok", data: { items: [], next_cursor: null } },
      { kind: "ok", data: BIRDNET_ONLY_SETTINGS },
    );
    mockQueues.listings.push({
      kind: "ok",
      data: { items: [SIREN_DE_DETECTION], next_cursor: null },
    });
    const sirenHtml = render(DiscoverPage).body;
    expect(sirenHtml).toContain("Sirene");
    expect(sirenHtml).not.toContain(">Siren<");
  });
});
