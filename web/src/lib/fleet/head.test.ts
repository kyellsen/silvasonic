import { describe, expect, it } from "vitest";
import { consoleHeadFor } from "./head.ts";

describe("console phone head state (web_interface_shell.md §7, §10)", () => {
  it("has no back target on the stations list and ignores any stale detail title", () => {
    expect(consoleHeadFor("/(fleet)/stations", "Garten Nord", "Stations")).toEqual({
      parentHref: null,
      title: "Stations",
    });
  });

  it("links back to /stations on a station detail page and shows its loaded name", () => {
    expect(consoleHeadFor("/(fleet)/stations/[station_id]", "Teich Süd", "Stations")).toEqual({
      parentHref: "/stations",
      title: "Teich Süd",
    });
  });

  it("falls back to the stations title while the station detail is loading or blank", () => {
    expect(consoleHeadFor("/(fleet)/stations/[station_id]", null, "Stationen")).toEqual({
      parentHref: "/stations",
      title: "Stationen",
    });
    expect(consoleHeadFor("/(fleet)/stations/[station_id]", "   ", "Stationen")).toEqual({
      parentHref: "/stations",
      title: "Stationen",
    });
  });

  it("treats unknown or missing route ids as top-level", () => {
    expect(consoleHeadFor(null, "Garten Nord", "Stations")).toEqual({
      parentHref: null,
      title: "Stations",
    });
  });
});
