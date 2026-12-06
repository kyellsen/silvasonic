import { describe, expect, it } from "vitest";
import type { Schemas } from "#lib/api/client.ts";
import type { Problem } from "#lib/api/problem.ts";
import {
  changeOf,
  draftOf,
  formatCoordinate,
  issuesOf,
  issueText,
  parseCoordinate,
  parsePair,
  rebase,
  zonesFor,
} from "./station-form.ts";

const STATION: Schemas["Station"] = {
  id: "0b6f2f0e-0000-4000-8000-000000000001",
  name: "Garten Nord",
  location: { latitude: 52.52, longitude: 13.405, elevation_m: null },
  timezone: "Europe/Berlin",
  language: "en",
  software: { version: "0.9.0", api_version: "1.0.0" },
  created_at: "2026-11-01T08:00:00Z",
};

function problem(errors: unknown[]): Problem {
  return {
    code: "validation_failed",
    title: "Unprocessable Content",
    status: 422,
    detail: null,
    request_id: null,
    extra: { errors },
  };
}

describe("reading a coordinate", () => {
  it("takes a point or a comma as the decimal mark, and a sign", () => {
    expect(parseCoordinate("52.52")).toBe(52.52);
    expect(parseCoordinate(" 52,52 ")).toBe(52.52);
    expect(parseCoordinate("-13.4")).toBe(-13.4);
    expect(parseCoordinate("−13,4")).toBe(-13.4);
    expect(parseCoordinate("52.52°")).toBe(52.52);
  });

  it("is null when empty and NaN when it is no number", () => {
    expect(parseCoordinate("  ")).toBeNull();
    expect(parseCoordinate("52.5.2")).toBeNaN();
    expect(parseCoordinate("52,5,2")).toBeNaN();
    expect(parseCoordinate("1e3")).toBeNaN();
    expect(parseCoordinate("north")).toBeNaN();
  });
});

describe("a pasted pair", () => {
  it("reads latitude and longitude as maps and phones share them", () => {
    expect(parsePair("52.520008, 13.404954")).toEqual([52.520008, 13.404954]);
    expect(parsePair("52,52; 13,40")).toEqual([52.52, 13.4]);
    expect(parsePair("52.52 13.40")).toEqual([52.52, 13.4]);
    expect(parsePair("-33.86,151.21")).toEqual([-33.86, 151.21]);
  });

  it("is no pair for a single number with a decimal comma", () => {
    expect(parsePair("52,52")).toBeNull();
    expect(parsePair("52.52")).toBeNull();
    expect(parsePair("52.52, 13.40, 34")).toBeNull();
  });
});

describe("the form's values", () => {
  it("show the coordinates with the decimal mark of the language", () => {
    expect(formatCoordinate(52.52, "en")).toBe("52.52");
    expect(formatCoordinate(52.52, "de")).toBe("52,52");
    expect(formatCoordinate(0.0000001, "en")).toBe("0.0000001");
    expect(draftOf(STATION, "de")).toEqual({
      name: "Garten Nord",
      latitude: "52,52",
      longitude: "13,405",
      timezone: "Europe/Berlin",
    });
    expect(draftOf({ ...STATION, location: null, timezone: null }, "en")).toEqual({
      name: "Garten Nord",
      latitude: "",
      longitude: "",
      timezone: "",
    });
  });
});

describe("the change to send", () => {
  const unchanged = draftOf(STATION, "en");

  it("holds only what differs", () => {
    expect(changeOf(STATION, unchanged)).toEqual({ kind: "change", body: {} });
    expect(changeOf(STATION, { ...unchanged, latitude: "52,52" })).toEqual({
      kind: "change",
      body: {},
    });
    expect(changeOf(STATION, { ...unchanged, name: "  Garten Süd " })).toEqual({
      kind: "change",
      body: { name: "Garten Süd" },
    });
    expect(changeOf(STATION, { ...unchanged, longitude: "13,41" })).toEqual({
      kind: "change",
      body: { location: { latitude: 52.52, longitude: 13.41 } },
    });
  });

  it("removes the location with both fields empty, and the time zone only by choice", () => {
    expect(changeOf(STATION, { ...unchanged, latitude: "", longitude: "" })).toEqual({
      kind: "change",
      body: { location: null },
    });
    expect(changeOf(STATION, { ...unchanged, timezone: "" })).toEqual({
      kind: "change",
      body: { timezone: null },
    });
    const bare = { ...STATION, location: null, timezone: null };
    expect(changeOf(bare, draftOf(bare, "en"))).toEqual({ kind: "change", body: {} });
  });

  it("names the fields it cannot send", () => {
    expect(changeOf(STATION, { ...unchanged, name: "   " })).toEqual({
      kind: "invalid",
      issues: { name: "too_short" },
    });
    expect(changeOf(STATION, { ...unchanged, name: "x".repeat(101) })).toMatchObject({
      issues: { name: "too_long" },
    });
    expect(changeOf(STATION, { ...unchanged, name: "Garten​Nord" })).toMatchObject({
      issues: { name: "invalid_format" },
    });
    expect(changeOf(STATION, { ...unchanged, latitude: "91", longitude: "x" })).toEqual({
      kind: "invalid",
      issues: { latitude: "out_of_range", longitude: "not_a_number" },
    });
    expect(changeOf(STATION, { ...unchanged, longitude: "" })).toEqual({
      kind: "invalid",
      issues: { location: "half_location" },
    });
  });
});

describe("a refusal of the station", () => {
  it("is sorted onto the fields by pointer, never by its detail", () => {
    const issues = issuesOf(
      problem([
        { pointer: "/timezone", code: "unknown_timezone", detail: "Mars/Olympus is unknown" },
        { pointer: "/location/latitude", code: "out_of_range" },
        { pointer: "/language", code: "not_allowed" },
      ]),
    );
    expect(issues).toEqual({ timezone: "unknown_timezone", latitude: "out_of_range" });
    expect(issueText("timezone", "unknown_timezone")).toBe(
      "The station does not know this time zone.",
    );
    expect(issueText("name", "something_new")).toBe("The station did not accept this value.");
  });
});

describe("a station changed in the meantime", () => {
  it("keeps what was typed here and takes the rest from the station", () => {
    const before = draftOf(STATION, "en");
    const now = draftOf({ ...STATION, name: "Garten Ost", timezone: "Europe/Vienna" }, "en");
    const typed = { ...before, timezone: "Europe/Paris", latitude: "52.53" };
    expect(rebase(typed, before, now)).toEqual({
      name: "Garten Ost",
      latitude: "52.53",
      longitude: "13.405",
      timezone: "Europe/Paris",
    });
  });
});

describe("the time zones to choose from", () => {
  it("are the browser's, with the station's own where the browser lacks it", () => {
    expect(zonesFor("Europe/Kiev", ["Europe/Kyiv", "Africa/Abidjan"])).toEqual([
      "Africa/Abidjan",
      "Europe/Kiev",
      "Europe/Kyiv",
    ]);
    expect(zonesFor(null, ["Europe/Kyiv"])).toEqual(["Europe/Kyiv"]);
  });
});
