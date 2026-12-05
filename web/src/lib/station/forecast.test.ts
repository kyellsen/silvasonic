import { describe, expect, it } from "vitest";
import { cleanupForecast } from "./forecast.ts";

describe("cleanupForecast", () => {
  it("counts the days while the clean-up is within a year", () => {
    expect(cleanupForecast(12, 70, "en")).toBe("Clean-up starts at 70%; about 12 days until then.");
    expect(cleanupForecast(365, 70, "en")).toBe(
      "Clean-up starts at 70%; about 365 days until then.",
    );
  });

  it("says more than a year rather than a count of thousands of days", () => {
    expect(cleanupForecast(2154.3, 70, "en")).toBe("Clean-up starts at 70%, in more than a year.");
  });
});
