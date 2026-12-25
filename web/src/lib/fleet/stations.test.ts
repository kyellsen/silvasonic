import { describe, expect, it } from "vitest";
import type { FleetSchemas } from "#lib/api/fleet.ts";
import {
  byConcern,
  clockInfo,
  detectionsToday,
  droppedReportsCount,
  droppedReportsTone,
  formatClockSummary,
  microphoneNameIn,
  softwareVersionOf,
  stateTone,
  zoneOf,
} from "./stations.ts";

type FleetStation = FleetSchemas["FleetStation"];

function station(
  name: string,
  state: string,
  report: Partial<NonNullable<FleetStation["report"]>> = {},
  extra: Partial<FleetStation> = {},
) {
  return {
    name,
    state,
    clock_offset_s: 0.4,
    ...extra,
    report: {
      station: { timezone: "Europe/Berlin" },
      status: { clock: { synced: true } },
      microphones: null,
      detection_timeline: null,
      ...report,
    },
  } as unknown as FleetStation;
}

describe("the Console's stations", () => {
  it("list the one out of contact first and the ones in order last", () => {
    const sorted = [
      station("Wiese", "ok"),
      station("Garten", "ok"),
      station("Hecke", "degraded"),
      station("Teich", "silent"),
      station("Wald", "error"),
    ].toSorted(byConcern);
    expect(sorted.map((item) => item.name)).toEqual(["Teich", "Wald", "Hecke", "Garten", "Wiese"]);
  });

  it("show being out of contact as gravely as a fault", () => {
    expect(stateTone("ok")).toBe("success");
    expect(stateTone("degraded")).toBe("warning");
    expect(stateTone("error")).toBe("danger");
    expect(stateTone("silent")).toBe("danger");
    expect(stateTone("rebooting")).toBe("unknown");
  });

  it("tell times in the timeline's zone, then the station's, else in none", () => {
    const timeline = { bucket: "day", timezone: "Europe/Vienna", items: [] };
    expect(zoneOf(station("A", "ok", { detection_timeline: timeline } as never))).toBe(
      "Europe/Vienna",
    );
    expect(zoneOf(station("B", "ok"))).toBe("Europe/Berlin");
    expect(zoneOf(station("C", "ok", { station: { timezone: null } } as never))).toBeNull();
  });

  it("pass over a zone the browser does not know instead of failing on it", () => {
    const timeline = { bucket: "day", timezone: "Not/AZone", items: [] };
    expect(zoneOf(station("A", "ok", { detection_timeline: timeline } as never))).toBe(
      "Europe/Berlin",
    );
    expect(zoneOf(station("B", "ok", { station: { timezone: "Not/AZone" } } as never))).toBeNull();
  });

  it("find a microphone's name in any station's last report", () => {
    const microphones = [{ id: "m1", name: "UltraMic" }];
    const stations = [station("A", "ok"), station("B", "ok", { microphones } as never)];
    expect(microphoneNameIn(stations, "m1")).toBe("UltraMic");
    expect(microphoneNameIn(stations, "m2")).toBeNull();
  });

  it("summarises the station clock from sync status and arrival offset", () => {
    expect(clockInfo(station("A", "ok"))).toEqual({ synced: true, offsetS: 0.4, off: false });
    expect(formatClockSummary(station("A", "ok"), "en")).toBe("Synchronised");

    const unsynced = station("B", "degraded", { status: { clock: { synced: false } } } as never);
    expect(formatClockSummary(unsynced, "en")).toBe("Not synchronised");

    const drifted = station("C", "degraded", {}, { clock_offset_s: -95.4 });
    expect(clockInfo(drifted).off).toBe(true);
    expect(formatClockSummary(drifted, "en")).toBe("Off by 95 s");

    const atLimit = station("C2", "ok", {}, { clock_offset_s: 30 });
    expect(clockInfo(atLimit).off).toBe(false);
    expect(formatClockSummary(atLimit, "en")).toBe("Synchronised");

    const unknownSyncWithinLimit = station("D1", "degraded", { status: null } as never, {
      clock_offset_s: 0.4,
    });
    expect(formatClockSummary(unknownSyncWithinLimit, "en")).toBeNull();

    const unknownSyncDrifted = station("D2", "degraded", { status: null } as never, {
      clock_offset_s: 45,
    });
    expect(formatClockSummary(unknownSyncDrifted, "en")).toBe("Off by 45 s");

    const unknown = station("D", "degraded", { status: null } as never, { clock_offset_s: null });
    expect(formatClockSummary(unknown, "en")).toBeNull();
  });

  it("reads today's detections in the station's time zone", () => {
    const now = new Date("2027-01-01T23:30:00Z"); // 2027-01-02 00:30 in Europe/Berlin
    const timeline = {
      bucket: "day",
      timezone: "Europe/Berlin",
      items: [
        { start: "2026-12-31T23:00:00Z", detection_count: 120, species_count: 11 }, // Jan 1 Berlin
        { start: "2027-01-01T23:00:00Z", detection_count: 42, species_count: 7 }, // Jan 2 Berlin
      ],
    };
    const s = station("A", "ok", { detection_timeline: timeline } as never);
    expect(detectionsToday(s, now)).toEqual({ detections: 42, species: 7 });
    expect(detectionsToday(station("B", "ok"), now)).toBeNull();
    expect(
      detectionsToday(
        station("C", "ok", {
          detection_timeline: { bucket: "day", timezone: "Europe/Berlin", items: [] },
        } as never),
        now,
      ),
    ).toEqual({ detections: 0, species: 0 });
  });

  it("reads the station software version and dropped report count with warning tone on trouble", () => {
    const clean = station("A", "ok", {
      station: { timezone: "Europe/Berlin", software: { version: "0.11.0", api_version: "1.0.0" } },
      dropped_count: 0,
    } as never);
    expect(softwareVersionOf(clean)).toBe("0.11.0");
    expect(droppedReportsCount(clean)).toBe(0);
    expect(droppedReportsTone(0)).toBeNull();
    expect(droppedReportsTone(0, true)).toBeNull();

    const troubled = station("B", "degraded", {
      station: { timezone: "Europe/Berlin", software: { version: "0.10.2", api_version: "1.0.0" } },
      dropped_count: 4,
    } as never);
    expect(softwareVersionOf(troubled)).toBe("0.10.2");
    expect(droppedReportsCount(troubled)).toBe(4);
    expect(droppedReportsTone(4)).toBe("warning");
    expect(droppedReportsTone(4, true)).toBe("unknown");

    const missing = station("C", "ok", {
      station: { timezone: "Europe/Berlin", software: { version: "", api_version: "1.0.0" } },
      dropped_count: -2,
    } as never);
    expect(softwareVersionOf(missing)).toBeNull();
    expect(droppedReportsCount(missing)).toBe(0);
  });
});
