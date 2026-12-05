import { describe, expect, it } from "vitest";
import { entryOf, MORE_ENTRIES, NAV_GROUPS, TABS, visible } from "./nav.ts";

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
    expect(visible(observe, (name) => name === "weather").map((entry) => entry.id)).toContain(
      "environment",
    );
  });

  it("has the five tabs of the phone shell, the overview as Today", () => {
    expect(TABS.map((entry) => entry.id)).toEqual(["today", "discover", "live", "station", "more"]);
    expect(TABS[0]?.path).toBe("/");
  });

  it("lists under More every menu entry that is no tab", () => {
    const tabs = new Set(TABS.map((entry) => entry.path));
    const menu = NAV_GROUPS.flatMap((group) => group.entries).filter((e) => !tabs.has(e.path));
    expect(new Set(MORE_ENTRIES.map((e) => e.id))).toEqual(new Set(menu.map((e) => e.id)));
  });
});
