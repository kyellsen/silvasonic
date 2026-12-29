import { readFileSync } from "node:fs";
import { render } from "svelte/server";
import { beforeEach, describe, expect, it, vi } from "vitest";
import type { Schemas } from "#lib/api/client.ts";
import type { QueryState } from "#lib/api/query.svelte.ts";

const mockPage = vi.hoisted(() => ({
  url: new URL("http://localhost/discover/statistics?range=season"),
}));

vi.mock("$app/state", () => ({
  page: mockPage,
}));

vi.mock("$app/navigation", () => ({
  goto: vi.fn(),
}));

import StatisticsPage from "../../routes/(station)/discover/statistics/+page.svelte";
import StatsFilterBar from "./StatsFilterBar.svelte";
import StatsFilterConfidence from "./StatsFilterConfidence.svelte";
import {
  confidenceQuery,
  heatmapQuery,
  microphoneFilterOptions,
  microphoneParam,
  microphoneSelectValue,
  narrowSpeciesListFilter,
  rawMicrophoneOf,
  resolveMicrophone,
  roundStatsConfidence,
  STATS_CONFIDENCE_MAX,
  STATS_CONFIDENCE_STEP,
  showMicrophonePicker,
  speciesAllTimeScopeNote,
  speciesGroupOf,
  statisticsUnfilteredNotes,
  statsConfidenceFloor,
  statsConfidenceOf,
  statsConfidenceStart,
  statsPeriodScopes,
  statsSpeciesQuery,
  summaryQuery,
  timelineQuery,
  withStatsConfidence,
  withStatsMicrophone,
} from "./stats-filter.ts";

const MIC_A_ID = "01a24748-a3ed-7e11-8048-b9c8d01814e4";
const MIC_B_ID = "01a2474a-cb47-73f8-abc8-1d8bec70f970";
const REMOVED_MIC_ID = "01a2474a-0000-7000-8000-000000000099";

function micOf(id: string, name: string): Schemas["Microphone"] {
  return {
    id,
    hardware_id: `hw-${id.slice(0, 8)}`,
    name,
    model: "FieldMic",
    serial_number: null,
    connection_state: "connected",
    first_seen_at: "2026-12-01T00:00:00Z",
    last_seen_at: "2026-12-05T12:00:00Z",
    enrollment_state: "enrolled",
    enabled: true,
    profile_slug: "field_mic",
    capture: null,
    recording: { state: "recording", last_segment_at: null, failure_reason: null },
    hardware: {
      alsa_card_index: 1,
      alsa_device: "hw:1,0",
      alsa_name: name,
      usb_vendor_id: null,
      usb_product_id: null,
      usb_serial: null,
      usb_bus_path: null,
    },
  };
}

const MIC_A = micOf(MIC_A_ID, "Meadow North");
const MIC_B = micOf(MIC_B_ID, "Ridge South");

function okMics(items: Schemas["Microphone"][]): QueryState<Schemas["MicrophonePage"]> {
  return { kind: "ok", data: { items, next_cursor: null } };
}

const SETTINGS = {
  birdnet: { min_confidence: 0.65 },
  bats: { min_confidence: 0.5 },
} as unknown as Schemas["Settings"];

describe("microphone resolution and URL state (R1, R4)", () => {
  it("reads raw microphone params and treats empty or all as null", () => {
    expect(rawMicrophoneOf(new URLSearchParams(""))).toBeNull();
    expect(rawMicrophoneOf(new URLSearchParams("microphone="))).toBeNull();
    expect(rawMicrophoneOf(new URLSearchParams("microphone=all"))).toBeNull();
    expect(rawMicrophoneOf(new URLSearchParams(`microphone=${MIC_A_ID}`))).toBe(MIC_A_ID);
    expect(rawMicrophoneOf(new URLSearchParams("microphone=removed-mic"))).toBe("removed-mic");
  });

  it("resolves all, pending, known and unknown microphone states cleanly", () => {
    const loaded = okMics([MIC_A, MIC_B]);
    expect(resolveMicrophone(new URLSearchParams("range=season"), loaded)).toEqual({ kind: "all" });

    // Valid UUID waits while /microphones is loading so no removed id is sent prematurely.
    expect(
      resolveMicrophone(new URLSearchParams(`microphone=${MIC_A_ID}`), { kind: "loading" }),
    ).toEqual({ kind: "pending", id: MIC_A_ID });

    // Non-UUID is unknown immediately without waiting for /microphones.
    expect(
      resolveMicrophone(new URLSearchParams("microphone=not-a-uuid"), { kind: "loading" }),
    ).toEqual({ kind: "unknown", raw: "not-a-uuid" });

    // Known microphone resolves to its id and display name.
    expect(resolveMicrophone(new URLSearchParams(`microphone=${MIC_B_ID}`), loaded)).toEqual({
      kind: "known",
      id: MIC_B_ID,
      name: "Ridge South",
    });

    // Removed UUID is unknown once /microphones has loaded.
    expect(resolveMicrophone(new URLSearchParams(`microphone=${REMOVED_MIC_ID}`), loaded)).toEqual({
      kind: "unknown",
      raw: REMOVED_MIC_ID,
    });

    // Unreachable /microphones never stalls forever or sends a broken filter.
    expect(
      resolveMicrophone(new URLSearchParams(`microphone=${MIC_A_ID}`), { kind: "unreachable" }),
    ).toEqual({ kind: "unknown", raw: MIC_A_ID });
  });

  it("hides the microphone picker on a single-microphone station unless the URL names one", () => {
    expect(showMicrophonePicker([], { kind: "all" })).toBe(false);
    expect(showMicrophonePicker([MIC_A], { kind: "all" })).toBe(false);
    expect(showMicrophonePicker([MIC_A], { kind: "pending", id: MIC_A_ID })).toBe(false);
    expect(showMicrophonePicker([MIC_A, MIC_B], { kind: "all" })).toBe(true);
    expect(showMicrophonePicker([MIC_A], { kind: "unknown", raw: REMOVED_MIC_ID })).toBe(true);
    expect(showMicrophonePicker([], { kind: "unknown", raw: "gone" })).toBe(true);
  });

  it("builds options with unknown label prepended and maps select value", () => {
    const unknownChoice = { kind: "unknown" as const, raw: REMOVED_MIC_ID };
    expect(microphoneFilterOptions([MIC_A, MIC_B], unknownChoice, "Unknown microphone")).toEqual([
      { value: REMOVED_MIC_ID, label: "Unknown microphone" },
      { value: MIC_A_ID, label: "Meadow North" },
      { value: MIC_B_ID, label: "Ridge South" },
    ]);
    expect(microphoneSelectValue({ kind: "all" })).toBe("");
    expect(microphoneSelectValue({ kind: "known", id: MIC_A_ID, name: "Meadow North" })).toBe(
      MIC_A_ID,
    );
    expect(microphoneSelectValue(unknownChoice)).toBe(REMOVED_MIC_ID);
  });

  it("writes and clears microphone in URL params while keeping group, analyzer and confidence", () => {
    const base = new URLSearchParams("range=season&group=bird&analyzer=birdnet&confidence=0.8");
    const withMic = withStatsMicrophone(base, MIC_A_ID);
    expect(withMic.get("microphone")).toBe(MIC_A_ID);
    expect(withMic.get("group")).toBe("bird");
    expect(withMic.get("analyzer")).toBe("birdnet");
    expect(withMic.get("confidence")).toBe("0.8");

    const cleared = withStatsMicrophone(withMic, null);
    expect(cleared.has("microphone")).toBe(false);
    expect(cleared.toString()).toBe("range=season&group=bird&analyzer=birdnet&confidence=0.8");
  });

  it("only emits microphone_id for a known microphone", () => {
    expect(microphoneParam({ kind: "all" })).toBeUndefined();
    expect(microphoneParam({ kind: "pending", id: MIC_A_ID })).toBeUndefined();
    expect(microphoneParam({ kind: "unknown", raw: REMOVED_MIC_ID })).toBeUndefined();
    expect(microphoneParam({ kind: "known", id: MIC_A_ID, name: "Meadow North" })).toEqual([
      MIC_A_ID,
    ]);
  });
});

describe("statistics minimum confidence in whole tenths (R2)", () => {
  it("rounds to whole tenths between 0 and 0.9", () => {
    expect(roundStatsConfidence(-0.2)).toBe(0);
    expect(roundStatsConfidence(0.74)).toBe(0.7);
    expect(roundStatsConfidence(0.76)).toBe(0.8);
    expect(roundStatsConfidence(1)).toBe(STATS_CONFIDENCE_MAX);
  });

  it("accepts whole tenths 0.1..0.9 from URL and rejects non-tenths that /stats/* refuses", () => {
    for (let step = 1; step <= 9; step += 1) {
      const value = step / 10;
      expect(statsConfidenceOf(new URLSearchParams(`confidence=${value}`))).toBe(value);
    }
    expect(statsConfidenceOf(new URLSearchParams("confidence=0.70"))).toBe(0.7);

    // Non-tenths (5 % steps or arbitrary numbers) and bounds outside (0, 0.9] become null.
    for (const bad of ["0", "0.05", "0.55", "0.65", "0.75", "0.85", "0.95", "1", "-0.1", "abc"]) {
      expect(statsConfidenceOf(new URLSearchParams(`confidence=${bad}`))).toBeNull();
    }
  });

  it("computes the floor from settings rounded down to a whole tenth, respecting analyzer (D5)", () => {
    expect(statsConfidenceFloor(SETTINGS, "all")).toBe(0.5);
    expect(statsConfidenceFloor(SETTINGS, "bird")).toBe(0.6);
    expect(statsConfidenceFloor(SETTINGS, "bat")).toBe(0.5);
    expect(statsConfidenceFloor(SETTINGS, "bat", "birdnet")).toBe(0.6);
    expect(statsConfidenceFloor(SETTINGS, "bat", "bats")).toBe(0.5);
    const lowBirdnet = {
      birdnet: { min_confidence: 0.25 },
      bats: { min_confidence: 0.5 },
    } as unknown as Schemas["Settings"];
    expect(statsConfidenceFloor(lowBirdnet, "bat")).toBe(0.2);
    expect(statsConfidenceFloor(lowBirdnet, "bat", "birdnet")).toBe(0.2);
    expect(statsConfidenceFloor(lowBirdnet, "bat", "bats")).toBe(0.5);
    const birdnetOnly = {
      birdnet: { min_confidence: 0.35 },
    } as unknown as Schemas["Settings"];
    expect(statsConfidenceFloor(birdnetOnly, "bat")).toBe(0.3);
    expect(statsConfidenceFloor(null, "all")).toBe(0);
    const high = { birdnet: { min_confidence: 0.99 } } as unknown as Schemas["Settings"];
    expect(statsConfidenceFloor(high, "bird")).toBe(0.9);
  });

  it("starts at floor or one tenth below an older link at or beneath the floor", () => {
    expect(statsConfidenceStart(0.6, null)).toBe(0.6);
    expect(statsConfidenceStart(0.6, 0.8)).toBe(0.6);
    expect(statsConfidenceStart(0.6, 0.6)).toBe(0.5);
    expect(statsConfidenceStart(0.6, 0.5)).toBe(0.4);
    expect(statsConfidenceStart(0, 0.1)).toBe(0);
  });

  it("round-trips every valid step in URL params and omits null", () => {
    const base = new URLSearchParams(`range=7d&microphone=${MIC_A_ID}`);
    for (
      let step = 1;
      step <= Math.round(STATS_CONFIDENCE_MAX / STATS_CONFIDENCE_STEP);
      step += 1
    ) {
      const value = roundStatsConfidence(step * STATS_CONFIDENCE_STEP);
      const written = withStatsConfidence(base, value);
      expect(written.get("confidence")).toMatch(/^0\.[1-9]$/);
      expect(written.get("microphone")).toBe(MIC_A_ID);
      expect(statsConfidenceOf(written)).toBe(value);
    }
    expect(
      withStatsConfidence(new URLSearchParams("range=7d&confidence=0.8"), null).toString(),
    ).toBe("range=7d");
  });

  it("maps species categories to groups for floor calculation", () => {
    expect(speciesGroupOf("bird")).toBe("bird");
    expect(speciesGroupOf("bat")).toBe("bat");
    expect(speciesGroupOf("environment")).toBe("environment");
    expect(speciesGroupOf(null)).toBe("all");
    expect(speciesGroupOf("unknown_kind")).toBe("all");
  });
});

describe("API query builders pass microphone_id and min_confidence only where accepted (R1, R2)", () => {
  const from = "2026-03-01T00:00:00.000Z";
  const to = "2026-12-05T19:00:00.000Z";
  const knownMic = { kind: "known" as const, id: MIC_A_ID, name: "Meadow North" };
  const unknownMic = { kind: "unknown" as const, raw: REMOVED_MIC_ID };

  it("passes microphone_id to timeline, heatmap, confidence and species list/export, and omits for all/unknown", () => {
    const tl = timelineQuery({
      bucket: "day",
      from,
      to,
      timezone: "Europe/Berlin",
      category: ["bird"],
      analyzer: ["birdnet"],
      microphone: knownMic,
      confidence: 0.7,
    });
    expect(tl.microphone_id).toEqual([MIC_A_ID]);
    expect(tl.min_confidence).toBe(0.7);

    const hm = heatmapQuery({
      from,
      to,
      timezone: "Europe/Berlin",
      species_id: ["turdus-merula"],
      microphone: knownMic,
      confidence: 0.8,
    });
    expect(hm.microphone_id).toEqual([MIC_A_ID]);
    expect(hm.min_confidence).toBe(0.8);

    const conf = confidenceQuery({
      from,
      to,
      category: ["bird"],
      microphone: knownMic,
    });
    expect(conf.microphone_id).toEqual([MIC_A_ID]);
    expect("min_confidence" in conf).toBe(false);

    // "all" and "unknown" send no microphone_id and no min_confidence when cleared.
    expect(
      timelineQuery({
        bucket: "day",
        from,
        to,
        timezone: "UTC",
        microphone: { kind: "all" },
        confidence: null,
      }),
    ).toMatchObject({ microphone_id: undefined, min_confidence: undefined });

    expect(
      heatmapQuery({
        from,
        to,
        timezone: "UTC",
        microphone: unknownMic,
        confidence: null,
      }),
    ).toMatchObject({ microphone_id: undefined, min_confidence: undefined });

    expect(
      confidenceQuery({
        from,
        to,
        microphone: unknownMic,
      }),
    ).toMatchObject({ microphone_id: undefined });

    const narrowed = narrowSpeciesListFilter(
      { from, to, species_id: ["turdus-merula"] },
      { microphone: knownMic, confidence: 0.8 },
    );
    expect(narrowed).toEqual({
      from,
      to,
      species_id: ["turdus-merula"],
      microphone_id: [MIC_A_ID],
      min_confidence: 0.8,
    });

    const unnarrowed = narrowSpeciesListFilter(
      { from, to, species_id: ["turdus-merula"] },
      { microphone: unknownMic, confidence: null },
    );
    expect(unnarrowed).toEqual({ from, to, species_id: ["turdus-merula"] });
  });

  it("passes min_confidence (and never microphone_id) to summary and species queries", () => {
    const sum = summaryQuery({
      from,
      to,
      category: ["bird"],
      analyzer: ["birdnet"],
      confidence: 0.7,
    });
    expect(sum.min_confidence).toBe(0.7);
    expect("microphone_id" in sum).toBe(false);

    const sumAll = summaryQuery({ from, to, category: ["bird"], confidence: null });
    expect(sumAll.min_confidence).toBeUndefined();

    const sp = statsSpeciesQuery({
      from,
      to,
      category: ["bird"],
      confidence: 0.9,
      sort: "-detection_count",
      limit: 10,
    });
    expect(sp.min_confidence).toBe(0.9);
    expect("microphone_id" in sp).toBe(false);
  });
});

describe("unfiltered-scope honesty notices and period inspector scopes (R3)", () => {
  const knownMic = { kind: "known" as const, id: MIC_A_ID, name: "Meadow North" };
  const unknownMic = { kind: "unknown" as const, raw: REMOVED_MIC_ID };

  it("flags unfiltered figures on statistics only while the corresponding filter is active", () => {
    expect(statisticsUnfilteredNotes({ microphone: { kind: "all" }, confidence: null })).toEqual({
      allMicrophones: false,
      allConfidence: false,
    });
    expect(statisticsUnfilteredNotes({ microphone: unknownMic, confidence: null })).toEqual({
      allMicrophones: false,
      allConfidence: false,
    });
    expect(statisticsUnfilteredNotes({ microphone: knownMic, confidence: null })).toEqual({
      allMicrophones: true,
      allConfidence: false,
    });
    expect(statisticsUnfilteredNotes({ microphone: { kind: "all" }, confidence: 0.8 })).toEqual({
      allMicrophones: false,
      allConfidence: true,
    });
    expect(statisticsUnfilteredNotes({ microphone: knownMic, confidence: 0.8 })).toEqual({
      allMicrophones: true,
      allConfidence: true,
    });
  });

  it("selects the all-time panel notice on a species page across every filter combination", () => {
    expect(speciesAllTimeScopeNote({ microphone: { kind: "all" }, confidence: null })).toBe("none");
    expect(speciesAllTimeScopeNote({ microphone: unknownMic, confidence: null })).toBe("none");
    expect(speciesAllTimeScopeNote({ microphone: knownMic, confidence: null })).toBe("microphones");
    expect(speciesAllTimeScopeNote({ microphone: { kind: "all" }, confidence: 0.7 })).toBe(
      "confidence",
    );
    expect(speciesAllTimeScopeNote({ microphone: knownMic, confidence: 0.7 })).toBe("both");
  });

  it("includes active microphone and confidence in period inspector scopes", () => {
    expect(
      statsPeriodScopes({
        group: { term: "Group", value: "Birds" },
        analyzer: { term: "Analyzer", value: "BirdNET" },
        microphone: knownMic,
        microphoneTerm: "Microphone",
        confidence: 0.8,
        confidenceTerm: "Least confidence",
        confidenceValue: (value) => `${Math.round(value * 100)}% and above`,
      }),
    ).toEqual([
      { term: "Group", value: "Birds" },
      { term: "Analyzer", value: "BirdNET" },
      { term: "Microphone", value: "Meadow North" },
      { term: "Least confidence", value: "80% and above" },
    ]);

    expect(
      statsPeriodScopes({
        microphone: { kind: "all" },
        microphoneTerm: "Microphone",
        confidence: null,
        confidenceTerm: "Least confidence",
        confidenceValue: String,
      }),
    ).toEqual([]);
  });
});

describe("StatsFilterBar and StatsFilterConfidence rendering (R1, R2, R4)", () => {
  beforeEach(() => {
    mockPage.url = new URL("http://localhost/discover/statistics?range=season");
  });

  it("hides the microphone picker on a single-microphone station while showing confidence", () => {
    const html = render(StatsFilterBar, {
      props: { group: "all", settings: SETTINGS, microphones: okMics([MIC_A]) },
    }).body;
    expect(html).not.toContain('data-testid="filter-microphone"');
    expect(html).not.toContain("stats-unknown-microphone");
    expect(html).toContain('data-testid="filter-confidence"');
    expect(html).toContain('min="0.5"');
    expect(html).toContain('max="0.9"');
    expect(html).toContain('step="0.1"');
    expect(html).toContain('aria-valuetext="All"');
  });

  it("shows both microphone names on a multi-microphone station", () => {
    const html = render(StatsFilterBar, {
      props: { group: "all", settings: SETTINGS, microphones: okMics([MIC_A, MIC_B]) },
    }).body;
    expect(html).toContain('data-testid="filter-microphone"');
    expect(html).toContain("All microphones");
    expect(html).toContain("Meadow North");
    expect(html).toContain("Ridge South");
    expect(html).not.toContain("stats-unknown-microphone");
  });

  it("shows an unknown microphone in the URL with a clear action even on a one-microphone station", () => {
    mockPage.url = new URL(
      `http://localhost/discover/statistics?range=season&microphone=${REMOVED_MIC_ID}`,
    );
    const html = render(StatsFilterBar, {
      props: { group: "all", settings: SETTINGS, microphones: okMics([MIC_A]) },
    }).body;
    expect(html).toContain('data-testid="filter-microphone"');
    expect(html).toContain("Unknown microphone");
    expect(html).toContain('data-testid="stats-unknown-microphone"');
    expect(html).toContain('role="status"');
    expect(html).toContain('data-testid="stats-clear-microphone"');
    expect(html).toContain("Show all microphones");
  });

  it("renders active confidence value in words and lowers min for older links below the floor", () => {
    const html = render(StatsFilterConfidence, {
      props: { value: 0.5, floor: 0.6, onchange: () => {}, testid: "filter-confidence" },
    }).body;
    expect(html).toContain('min="0.4"');
    expect(html).toContain('max="0.9"');
    expect(html).toContain('step="0.1"');
    expect(html).toContain('aria-valuetext="50% and above"');
    expect(html).toContain("50% and above");
  });

  it("keeps min-w-0 on every card wrapper inside statistics two-column grids so phone viewports never overflow", () => {
    const html = render(StatisticsPage).body;
    const wrappers = [...html.matchAll(/<div class="([^"]*space-y-1\.5[^"]*)">/g)].map(
      (match) => match[1] ?? "",
    );
    expect(wrappers).toHaveLength(3);
    for (const classes of wrappers) {
      expect(classes.split(/\s+/)).toContain("min-w-0");
    }
  });

  it("sets the rendered slider floor from the analyzer prop or URL parameter for group='bat' (D5)", () => {
    // SETTINGS has birdnet 0.65 (floor 0.6) and bats 0.5 (floor 0.5).
    const birdnetHtml = render(StatsFilterBar, {
      props: {
        group: "bat",
        analyzer: "birdnet",
        settings: SETTINGS,
        microphones: okMics([MIC_A]),
      },
    }).body;
    expect(birdnetHtml).toContain('min="0.6"');

    const batsHtml = render(StatsFilterBar, {
      props: {
        group: "bat",
        analyzer: "bats",
        settings: SETTINGS,
        microphones: okMics([MIC_A]),
      },
    }).body;
    expect(batsHtml).toContain('min="0.5"');

    // Without an explicit prop, StatsFilterBar reads ?analyzer= from the page URL.
    mockPage.url = new URL(
      "http://localhost/discover/statistics?range=season&group=bat&analyzer=birdnet",
    );
    const fromUrlHtml = render(StatsFilterBar, {
      props: { group: "bat", settings: SETTINGS, microphones: okMics([MIC_A]) },
    }).body;
    expect(fromUrlHtml).toContain('min="0.6"');

    // BirdNET-only station (no bats section) still gets BirdNET's floor for group="bat".
    mockPage.url = new URL("http://localhost/discover/statistics?range=season&group=bat");
    const birdnetOnly = { birdnet: { min_confidence: 0.35 } } as unknown as Schemas["Settings"];
    const birdnetOnlyHtml = render(StatsFilterBar, {
      props: { group: "bat", settings: birdnetOnly, microphones: okMics([MIC_A]) },
    }).body;
    expect(birdnetOnlyHtml).toContain('min="0.3"');
  });
});

describe("sf_ i18n keys", () => {
  it("defines every sf_ key in both en.json and de.json in sorted order", () => {
    const en = JSON.parse(
      readFileSync(new URL("../../../messages/en.json", import.meta.url), "utf8"),
    ) as Record<string, string>;
    const de = JSON.parse(
      readFileSync(new URL("../../../messages/de.json", import.meta.url), "utf8"),
    ) as Record<string, string>;

    const enSf = Object.keys(en).filter((key) => key.startsWith("sf_"));
    const deSf = Object.keys(de).filter((key) => key.startsWith("sf_"));
    expect(enSf.length).toBeGreaterThanOrEqual(7);
    expect(deSf).toEqual(enSf);

    for (const dict of [en, de]) {
      const keys = Object.keys(dict).filter((key) => key !== "$schema");
      const sorted = [...keys].sort();
      expect(keys).toEqual(sorted);
    }
  });
});
