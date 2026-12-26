import { describe, expect, it } from "vitest";
import {
  FLEET_STATION_STATES,
  filterByGroup,
  groupFilterOf,
  groupOf,
  groupOptionsOf,
  lifecycleViewOf,
  STATION_LIFECYCLE_VIEWS,
  STATION_STATE_FILTERS,
  stationStateFilterLabel,
  stationStateFilterOf,
  stationStateParam,
  UNGROUPED_GROUP,
  withGroupFilter,
  withLifecycleView,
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

describe("fleet station lifecycle filter", () => {
  it("defaults absent and unknown lifecycle params to the field view", () => {
    expect(STATION_LIFECYCLE_VIEWS).toEqual(["reporting", "prepared", "delivered", "retired"]);
    expect(lifecycleViewOf(new URLSearchParams())).toBe("reporting");
    expect(lifecycleViewOf(new URLSearchParams("lifecycle=reporting"))).toBe("reporting");
    expect(lifecycleViewOf(new URLSearchParams("lifecycle=prepared"))).toBe("prepared");
    expect(lifecycleViewOf(new URLSearchParams("lifecycle=delivered"))).toBe("delivered");
    expect(lifecycleViewOf(new URLSearchParams("lifecycle=retired"))).toBe("retired");
    expect(lifecycleViewOf(new URLSearchParams("lifecycle=future"))).toBe("reporting");
  });

  it("omits ?lifecycle= for the field view, clears state and group on view switch, and keeps alerts", () => {
    expect(
      withLifecycleView(
        new URLSearchParams("alerts=all&state=silent&group=nord"),
        "prepared",
      ).toString(),
    ).toBe("alerts=all&lifecycle=prepared");
    expect(
      withLifecycleView(
        new URLSearchParams("alerts=resolved&lifecycle=prepared&group=nord"),
        "reporting",
      ).toString(),
    ).toBe("alerts=resolved");
    expect(
      withLifecycleView(new URLSearchParams("lifecycle=prepared"), "delivered").toString(),
    ).toBe("lifecycle=delivered");
  });
});

describe("fleet station group filter", () => {
  it("reads and writes ?group= including ungrouped stations", () => {
    expect(groupFilterOf(new URLSearchParams())).toBeNull();
    expect(groupFilterOf(new URLSearchParams("group="))).toBeNull();
    expect(groupFilterOf(new URLSearchParams("group=heide"))).toBe("heide");
    expect(groupFilterOf(new URLSearchParams(`group=${UNGROUPED_GROUP}`))).toBe(UNGROUPED_GROUP);

    expect(withGroupFilter(new URLSearchParams("lifecycle=prepared"), "heide").toString()).toBe(
      "lifecycle=prepared&group=heide",
    );
    expect(
      withGroupFilter(new URLSearchParams("lifecycle=prepared&group=heide"), null).toString(),
    ).toBe("lifecycle=prepared");
    expect(withGroupFilter(new URLSearchParams(), UNGROUPED_GROUP).toString()).toBe(
      `group=${UNGROUPED_GROUP}`,
    );
  });

  it("appears only when at least two groups (or a group and ungrouped stations) exist, or when active in URL", () => {
    expect(groupOf({ group: "heide" })).toBe("heide");
    expect(groupOf({ group: "  " })).toBeNull();
    expect(groupOf({ group: null })).toBeNull();

    // Fewer than two distinct groups -> hidden
    expect(groupOptionsOf([], null)).toBeNull();
    expect(groupOptionsOf([{ group: null }, { group: null }], null)).toBeNull();
    expect(groupOptionsOf([{ group: "heide" }, { group: "heide" }], null)).toBeNull();

    // Two named groups -> shown sorted, without ungrouped option
    expect(groupOptionsOf([{ group: "moor" }, { group: "heide" }], null)).toEqual([
      { value: "heide", label: "heide" },
      { value: "moor", label: "moor" },
    ]);

    // One named group + ungrouped -> shown with ungrouped choice
    expect(groupOptionsOf([{ group: "heide" }, { group: null }], null)).toEqual([
      { value: "heide", label: "heide" },
      { value: UNGROUPED_GROUP, label: "No group" },
    ]);

    // Active group in URL keeps the filter visible even when no station matches
    expect(groupOptionsOf([{ group: "heide" }], "old-batch")).toEqual([
      { value: "heide", label: "heide" },
      { value: "old-batch", label: "old-batch" },
    ]);
  });

  it("filters loaded stations by group or ungrouped", () => {
    const items = [
      { id: "1", group: "heide" },
      { id: "2", group: "moor" },
      { id: "3", group: null },
    ];
    expect(filterByGroup(items, null).map((s) => s.id)).toEqual(["1", "2", "3"]);
    expect(filterByGroup(items, "heide").map((s) => s.id)).toEqual(["1"]);
    expect(filterByGroup(items, UNGROUPED_GROUP).map((s) => s.id)).toEqual(["3"]);
    expect(filterByGroup(items, "missing")).toEqual([]);
  });
});
