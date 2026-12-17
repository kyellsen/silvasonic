import { describe, expect, it } from "vitest";
import {
  connectionFilterOf,
  connectionStateParam,
  enrollmentFilterOf,
  enrollmentStateParam,
  shouldShowConnectionFilter,
  shouldShowEnrollmentFilter,
  withConnectionFilter,
  withEnrollmentFilter,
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

describe("microphone enrollment_state filter", () => {
  it("reads valid enrollment values and defaults unknown or missing values to all", () => {
    expect(enrollmentFilterOf(new URLSearchParams(""))).toBe("all");
    expect(enrollmentFilterOf(new URLSearchParams("enrollment=pending"))).toBe("pending");
    expect(enrollmentFilterOf(new URLSearchParams("enrollment=enrolled"))).toBe("enrolled");
    expect(enrollmentFilterOf(new URLSearchParams("enrollment=ignored"))).toBe("ignored");
    expect(enrollmentFilterOf(new URLSearchParams("enrollment=unknown"))).toBe("all");
  });

  it("writes only non-default values to URL state while keeping connection and range", () => {
    expect(
      withEnrollmentFilter(
        new URLSearchParams("range=7d&connection=connected"),
        "pending",
      ).toString(),
    ).toBe("range=7d&connection=connected&enrollment=pending");
    expect(
      withEnrollmentFilter(
        new URLSearchParams("range=7d&connection=connected&enrollment=pending"),
        "all",
      ).toString(),
    ).toBe("range=7d&connection=connected");
  });

  it("maps to the API enrollment_state parameter or undefined for all", () => {
    expect(enrollmentStateParam("all")).toBeUndefined();
    expect(enrollmentStateParam("pending")).toBe("pending");
    expect(enrollmentStateParam("enrolled")).toBe("enrolled");
    expect(enrollmentStateParam("ignored")).toBe("ignored");
  });

  it("hides the filter when every microphone is enrolled unless active in the URL", () => {
    expect(shouldShowEnrollmentFilter([], "all")).toBe(false);
    expect(
      shouldShowEnrollmentFilter(
        [{ enrollment_state: "enrolled" }, { enrollment_state: "enrolled" }],
        "all",
      ),
    ).toBe(false);
    expect(
      shouldShowEnrollmentFilter(
        [{ enrollment_state: "enrolled" }, { enrollment_state: "pending" }],
        "all",
      ),
    ).toBe(true);
    expect(shouldShowEnrollmentFilter([{ enrollment_state: "ignored" }], "all")).toBe(true);
    expect(shouldShowEnrollmentFilter([{ enrollment_state: "enrolled" }], "pending")).toBe(true);
  });
});
