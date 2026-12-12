import { describe, expect, it } from "vitest";
import {
  DISCOVER_TABS,
  entryOf,
  MORE_ENTRIES,
  NAV_GROUPS,
  recordingPath,
  selectables,
  speciesPath,
  TABS,
  visible,
} from "./nav.ts";

describe("navigation (web_interface_shell.md §8)", () => {
  it("finds the entry of a path, and of a sub-page", () => {
    expect(entryOf("/")?.id).toBe("overview");
    expect(entryOf("/station/storage")?.id).toBe("station");
    expect(entryOf("/stationery")).toBeNull();
  });

  it("gives observing magenta, the environment teal and operating slate", () => {
    expect(entryOf("/")?.area).toBe("silvasonic");
    expect(entryOf("/environment")?.area).toBe("silvasonic-umwelt");
    expect(entryOf("/station")?.area).toBe("silvasonic-station");
    expect(entryOf("/settings")?.area).toBe("silvasonic-station");
  });

  it("shows a module's entry only while the station offers the module", () => {
    const observe = NAV_GROUPS[0]?.entries ?? [];
    expect(visible(observe, () => false).map((entry) => entry.id)).not.toContain("environment");
    expect(visible(observe, () => false).map((entry) => entry.id)).not.toContain("live");
    expect(visible(observe, (name) => name === "weather").map((entry) => entry.id)).toContain(
      "environment",
    );
    expect(visible(observe, (name) => name === "live_audio").map((entry) => entry.id)).toContain(
      "live",
    );
    expect(visible(TABS, () => false).map((entry) => entry.id)).toEqual([
      "today",
      "discover",
      "station",
      "more",
    ]);
    expect(visible(TABS, (name) => name === "live_audio").map((entry) => entry.id)).toEqual([
      "today",
      "discover",
      "live",
      "station",
      "more",
    ]);
  });

  it("has the five tabs of the phone shell, the overview as Today", () => {
    expect(TABS.map((entry) => entry.id)).toEqual(["today", "discover", "live", "station", "more"]);
    expect(TABS[0]?.path).toBe("/");
  });

  it("has the tabs of Discover inside Discover, the species index above the species pages", () => {
    expect(DISCOVER_TABS.map((tab) => tab.path)).toEqual([
      "/discover",
      "/discover/species",
      "/discover/statistics",
    ]);
    for (const tab of DISCOVER_TABS) expect(entryOf(tab.path)?.id).toBe("discover");
    expect(speciesPath("turdus-merula").startsWith(`${DISCOVER_TABS[1].path}/`)).toBe(true);
  });

  it("names what a tab of Discover lets the user select", () => {
    expect(selectables("/discover")).toHaveLength(1);
    expect(selectables("/discover/statistics")).toHaveLength(2);
    expect(selectables("/discover/species")).toEqual([]);
  });

  it("has the page of a recording inside Timeline, where a detection is selected", () => {
    const path = recordingPath("0b6f2f0e-0000-4000-8000-000000000001");
    expect(path).toBe("/timeline/recordings/0b6f2f0e-0000-4000-8000-000000000001");
    expect(entryOf(path)?.id).toBe("timeline");
    expect(selectables(path)).toHaveLength(1);
  });

  it("lists under More every menu entry that is no tab", () => {
    const tabs = new Set(TABS.map((entry) => entry.path));
    const menu = NAV_GROUPS.flatMap((group) => group.entries).filter((e) => !tabs.has(e.path));
    expect(new Set(MORE_ENTRIES.map((e) => e.id))).toEqual(new Set(menu.map((e) => e.id)));
  });

  it("gates auth and admin entries by the signed-in role", () => {
    const operate = NAV_GROUPS[1]?.entries ?? [];
    expect(visible(operate, () => false, null).map((e) => e.id)).toEqual([
      "station",
      "settings",
      "info",
    ]);
    expect(visible(operate, () => false, "viewer").map((e) => e.id)).toEqual([
      "station",
      "settings",
      "account",
      "info",
    ]);
    expect(visible(operate, () => false, "operator").map((e) => e.id)).toEqual([
      "station",
      "settings",
      "account",
      "info",
    ]);
    expect(visible(operate, () => false, "admin").map((e) => e.id)).toEqual([
      "station",
      "settings",
      "account",
      "users",
      "audit-log",
      "info",
    ]);
  });
});
