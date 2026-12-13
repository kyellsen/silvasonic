import { render } from "svelte/server";
import { afterEach, describe, expect, it, vi } from "vitest";
import type { Schemas } from "#lib/api/client.ts";
import type { QueryState } from "#lib/api/query.svelte.ts";

const mockPage = vi.hoisted(() => ({
  url: new URL("http://localhost/discover/statistics?range=season"),
}));

const mockSummary = vi.hoisted(() => ({
  next: null as QueryState<Schemas["StatsSummary"]> | null,
}));

vi.mock("$app/state", () => ({
  page: mockPage,
}));

vi.mock("$app/navigation", () => ({
  goto: vi.fn(),
}));

vi.mock("#lib/api/query.svelte.ts", async () => {
  const actual = await vi.importActual<typeof import("#lib/api/query.svelte.ts")>(
    "#lib/api/query.svelte.ts",
  );
  class TestQuery<T> extends actual.Query<T> {
    constructor(options?: { within?: number | (() => number) | null }) {
      super(options);
      if (mockSummary.next !== null) {
        this.state = mockSummary.next as QueryState<T>;
        mockSummary.next = null;
      }
    }
  }
  return { ...actual, Query: TestQuery };
});

import StatisticsPage from "./+page.svelte";

const SUMMARY: QueryState<Schemas["StatsSummary"]> = {
  kind: "ok",
  data: {
    from: "2026-02-28T23:00:00Z",
    to: "2026-12-05T23:00:00Z",
    recording_count: 100,
    recorded_duration_s: 3600,
    detection_count: 42,
    species_count: 12,
    new_species_count: 4,
  },
};

function renderWithUrl(url: string): string {
  mockPage.url = new URL(url);
  mockSummary.next = SUMMARY;
  return render(StatisticsPage).body;
}

afterEach(() => {
  mockSummary.next = null;
  mockPage.url = new URL("http://localhost/discover/statistics?range=season");
});

describe("Discover › Statistics new-species link", () => {
  it("links the new-species count to the filtered species grid for the page's period", () => {
    const seasonHtml = renderWithUrl("http://localhost/discover/statistics?range=season");
    expect(seasonHtml).toContain('data-testid="new-species-link"');
    expect(seasonHtml).toContain('aria-label="New: 4 — show new species"');
    expect(seasonHtml).toContain('href="/discover/species?range=season&amp;order=first&amp;new=1"');

    const analyzerHtml = renderWithUrl(
      "http://localhost/discover/statistics?range=7d&analyzer=birdnet&microphone=mic-1&confidence=0.7",
    );
    expect(analyzerHtml).toContain(
      'href="/discover/species?range=7d&amp;analyzer=birdnet&amp;order=first&amp;new=1"',
    );

    const groupHtml = renderWithUrl("http://localhost/discover/statistics?range=season&group=bats");
    expect(groupHtml).toContain(
      'href="/discover/species?range=season&amp;order=first&amp;new=1&amp;group=bats"',
    );

    const customHtml = renderWithUrl(
      "http://localhost/discover/statistics?from=2026-05-01T00:00&to=2026-05-08T00:00",
    );
    expect(customHtml).toContain(
      'href="/discover/species?from=2026-05-01T00%3A00&amp;to=2026-05-08T00%3A00&amp;order=first&amp;new=1"',
    );
  });
});
