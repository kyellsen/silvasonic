import { describe, expect, it } from "vitest";
import { problemText } from "./locale.svelte.ts";

describe("problemText", () => {
  it("uses the app's words for a code of the contract's registry", () => {
    expect(problemText({ code: "busy", title: "Service Unavailable" })).toBe(
      "The station is busy right now.",
    );
    expect(problemText({ code: "internal_error", title: "Internal Server Error" })).toBe(
      "The station ran into an internal error.",
    );
  });

  it("falls back to the problem's own title for a code the app does not know", () => {
    expect(problemText({ code: "quota_exceeded", title: "Quota exceeded" })).toBe("Quota exceeded");
  });
});
