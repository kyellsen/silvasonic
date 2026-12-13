import { describe, expect, it } from "vitest";
import {
  FLEET_STATION_STATES,
  STATION_STATE_FILTERS,
  stationStateFilterLabel,
  stationStateFilterOf,
  stationStateParam,
  withStationStateFilter,
} from "./filters.ts";

describe("fleet station state filter", () => {
  it("covers every FleetStationState in concern order and defaults to all", () => {
    expect(FLEET_STATION_STATES).toEqual(["silent", "error", "degraded", "ok"]);
    expect(STATION_STATE_FILTERS).toEqual(["all", "silent", "error", "degraded", "ok"]);
    expect(stationStateFilterOf(new URLSearchParams())).toBe("all");
    expect(stationStateFilterOf(new URLSearchParams("state=silent"))).toBe("silent");
    expect(stationStateFilterOf(new URLSearchParams("state=error"))).toBe("error");
    expect(stationStateFilterOf(new URLSearchParams("state=degraded"))).toBe("degraded");
    expect(stationStateFilterOf(new URLSearchParams("state=ok"))).toBe("ok");
    expect(stationStateFilterOf(new URLSearchParams("state=unknown"))).toBe("all");
  });

  it("writes the state filter to URL params while omitting all and preserving other params", () => {
    const withAlerts = new URLSearchParams("alerts=resolved");
    expect(withStationStateFilter(withAlerts, "silent").toString()).toBe(
      "alerts=resolved&state=silent",
    );
    expect(
      withStationStateFilter(new URLSearchParams("alerts=resolved&state=error"), "all").toString(),
    ).toBe("alerts=resolved");
  });

  it("maps the filter choice to listStations state query parameter", () => {
    expect(stationStateParam("all")).toBeUndefined();
    expect(stationStateParam("silent")).toEqual(["silent"]);
    expect(stationStateParam("error")).toEqual(["error"]);
    expect(stationStateParam("degraded")).toEqual(["degraded"]);
    expect(stationStateParam("ok")).toEqual(["ok"]);
  });

  it("provides plain localized labels for each choice", () => {
    expect(stationStateFilterLabel("all")).toBe("All states");
    expect(stationStateFilterLabel("silent")).toBe("No contact");
    expect(stationStateFilterLabel("error")).toBe("Fault");
    expect(stationStateFilterLabel("degraded")).toBe("Degraded");
    expect(stationStateFilterLabel("ok")).toBe("In order");
  });
});
