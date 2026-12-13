import { afterEach, describe, expect, it } from "vitest";
import { i18n } from "#lib/i18n/locale.svelte.ts";
import { fleetProblemText, fleetWords } from "./words.ts";

describe("fleetProblemText", () => {
  it("words the admin listener's refusals as the fleet server's", () => {
    expect(fleetProblemText({ code: "csrf_rejected", title: "Forbidden" })).toBe(
      "The fleet server refused the request; reloading the page helps.",
    );
    expect(fleetProblemText({ code: "invalid_host", title: "Bad Request" })).toBe(
      "The fleet server does not answer to this address; open the Console under a name its operator lists.",
    );
  });

  it("falls back to the server's title for a code it has no words for", () => {
    expect(fleetProblemText({ code: "something_new", title: "Teapot" })).toBe("Teapot");
  });
});

describe("fleetWords", () => {
  const originalLocale = i18n.locale;

  afterEach(() => {
    i18n.locale = originalLocale;
  });

  it("omits the automatic-retry sentence when the view is not polling", () => {
    const wordsWithOptions = fleetWords as (options?: {
      polling?: boolean;
    }) => ReturnType<typeof fleetWords>;

    i18n.locale = "en";
    expect(wordsWithOptions().unreachable).toContain("tries again");
    expect(wordsWithOptions({ polling: true }).unreachable).toContain("tries again");
    expect(wordsWithOptions({ polling: false }).unreachable).toBe(
      "The fleet server does not answer.",
    );
    expect(wordsWithOptions({ polling: false }).unreachable).not.toContain("tries again");

    i18n.locale = "de";
    expect(wordsWithOptions({ polling: true }).unreachable).toContain("versucht es von selbst");
    expect(wordsWithOptions({ polling: false }).unreachable).toBe(
      "Der Flottenserver antwortet nicht.",
    );
    expect(wordsWithOptions({ polling: false }).unreachable).not.toContain(
      "versucht es von selbst",
    );
  });
});
