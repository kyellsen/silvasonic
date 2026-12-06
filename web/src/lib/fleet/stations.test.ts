import { describe, expect, it } from "vitest";
import type { FleetSchemas } from "#lib/api/fleet.ts";
import { byConcern, microphoneNameIn, stateTone, zoneOf } from "./stations.ts";

type FleetStation = FleetSchemas["FleetStation"];

function station(name: string, state: string, report: Partial<FleetStation["report"]> = {}) {
  return {
    name,
    state,
    report: {
      station: { timezone: "Europe/Berlin" },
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
});
