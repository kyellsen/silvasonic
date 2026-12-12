import { describe, expect, it } from "vitest";
import {
  connectionFilterOf,
  connectionStateParam,
  shouldShowConnectionFilter,
  withConnectionFilter,
} from "./microphone-filter.ts";

describe("microphone connection_state filter", () => {
  it("reads valid connection values and defaults unknown or missing values to all", () => {
    expect(connectionFilterOf(new URLSearchParams(""))).toBe("all");
    expect(connectionFilterOf(new URLSearchParams("connection=connected"))).toBe("connected");
    expect(connectionFilterOf(new URLSearchParams("connection=disconnected"))).toBe("disconnected");
    expect(connectionFilterOf(new URLSearchParams("connection=other"))).toBe("all");
  });

  it("writes only non-default values to URL state while keeping range", () => {
    expect(withConnectionFilter(new URLSearchParams("range=7d"), "connected").toString()).toBe(
      "range=7d&connection=connected",
    );
    expect(
      withConnectionFilter(new URLSearchParams("range=7d&connection=connected"), "all").toString(),
    ).toBe("range=7d");
  });

  it("maps to the API connection_state parameter or undefined for all", () => {
    expect(connectionStateParam("all")).toBeUndefined();
    expect(connectionStateParam("connected")).toBe("connected");
    expect(connectionStateParam("disconnected")).toBe("disconnected");
  });

  it("hides the filter for stations with at most one microphone unless active in the URL", () => {
    expect(shouldShowConnectionFilter(0, "all")).toBe(false);
    expect(shouldShowConnectionFilter(1, "all")).toBe(false);
    expect(shouldShowConnectionFilter(2, "all")).toBe(true);
    expect(shouldShowConnectionFilter(1, "connected")).toBe(true);
  });
});
