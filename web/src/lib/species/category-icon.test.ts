import { describe, expect, it } from "vitest";
import { ALL_GROUPS_ICON, CATEGORY_ICONS, categoryIcon, groupIcon } from "./category-icon.ts";

describe("category icons", () => {
  it("gives every contract category a distinct sign and shares none with all", () => {
    const entries = Object.entries(CATEGORY_ICONS);
    const icons = entries.map(([, icon]) => icon);
    expect(new Set(icons).size).toBe(entries.length);
    expect(icons).not.toContain(ALL_GROUPS_ICON);
  });

  it("looks up known categories and falls back cleanly", () => {
    expect(categoryIcon("bird")).toBe(CATEGORY_ICONS.bird);
    expect(categoryIcon("amphibian")).toBe(CATEGORY_ICONS.amphibian);
    expect(categoryIcon("human")).toBe(CATEGORY_ICONS.human);
    expect(categoryIcon("environment")).toBe(CATEGORY_ICONS.environment);
    expect(categoryIcon(null)).toBeNull();
    expect(categoryIcon("dragon")).toBeNull();
    expect(groupIcon("all")).toBe(ALL_GROUPS_ICON);
    expect(groupIcon("insect")).toBe(CATEGORY_ICONS.insect);
    expect(groupIcon("dragon")).toBe(ALL_GROUPS_ICON);
  });
});
