import { render } from "svelte/server";
import { afterEach, describe, expect, it, vi } from "vitest";
import { i18n } from "#lib/i18n/locale.svelte.ts";

const mockPage = vi.hoisted(() => ({
  url: new URL("http://localhost/station/diagnostics?log_q=timeout"),
}));

vi.mock("$app/state", () => ({
  page: mockPage,
}));

vi.mock("$app/navigation", () => ({
  goto: vi.fn(),
}));

import LogsCard from "./LogsCard.svelte";

describe("LogsCard search field accessible name", () => {
  const originalLocale = i18n.locale;

  afterEach(() => {
    i18n.locale = originalLocale;
    mockPage.url = new URL("http://localhost/station/diagnostics?log_q=timeout");
  });

  it("places the clear button outside the search input's label while preserving explicit for/id labelling", () => {
    i18n.locale = "en";
    mockPage.url = new URL("http://localhost/station/diagnostics?log_q=timeout");
    const html = render(LogsCard).body;

    expect(html).toContain('data-testid="logs-search"');
    expect(html).toContain('data-testid="logs-search-clear"');

    // No <label> may wrap the clear button (which would fold its aria-label into the searchbox name).
    const labels = [...html.matchAll(/<label\b[^>]*>[\s\S]*?<\/label>/g)].map((match) => match[0]);
    for (const label of labels) {
      expect(label).not.toContain('data-testid="logs-search-clear"');
    }

    const inputMatch = html.match(/<input\b[^>]*data-testid="logs-search"[^>]*>/);
    expect(inputMatch).not.toBeNull();
    const idMatch = inputMatch?.[0].match(/\bid="([^"]+)"/);
    expect(idMatch?.[1]).toBeTruthy();
    const labelForSearch = labels.find((label) => label.includes(`for="${idMatch?.[1]}"`));
    expect(labelForSearch).toBeDefined();
    expect(labelForSearch).toContain("Search messages");
  });
});
