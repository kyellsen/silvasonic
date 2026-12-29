import { describe, expect, it } from "vitest";
import { i18n } from "#lib/i18n/locale.svelte.ts";
import { CONTRACT_CATEGORIES } from "#lib/labels.ts";
import { ALL_GROUPS_ICON, categoryIcon, groupIcon } from "./category-icon.ts";
import {
  CATEGORY_VALIDATION,
  categoryValidationOf,
  groupDisplayName,
  isCategoryUnvalidated,
} from "./groups.ts";

describe("shared species group metadata (R5, D5)", () => {
  it("maps every contract category to its validation level and marks non-birds unvalidated", () => {
    expect(Object.keys(CATEGORY_VALIDATION)).toEqual([...CONTRACT_CATEGORIES]);
    expect(categoryValidationOf("bird")).toBe("benchmarked");
    expect(isCategoryUnvalidated("bird")).toBe(false);

    for (const category of CONTRACT_CATEGORIES) {
      if (category === "bird") continue;
      expect(categoryValidationOf(category)).toBe("unvalidated");
      expect(isCategoryUnvalidated(category)).toBe(true);
    }
  });

  it("handles an unknown open-enum category with neutral sign, raw name, and unvalidated mark", () => {
    expect(groupIcon("dragon")).toBe(ALL_GROUPS_ICON);
    expect(groupDisplayName("dragon")).toBe("dragon");
    expect(categoryValidationOf("dragon")).toBe("unvalidated");
    expect(isCategoryUnvalidated("dragon")).toBe(true);
  });

  it("treats Object.prototype property names as ordinary unknown categories", () => {
    for (const name of ["constructor", "valueOf", "__proto__", "hasOwnProperty", "toString"]) {
      expect(categoryIcon(name)).toBeNull();
      expect(groupIcon(name)).toBe(ALL_GROUPS_ICON);
      expect(groupDisplayName(name)).toBe(name);
      expect(categoryValidationOf(name)).toBe("unvalidated");
      expect(isCategoryUnvalidated(name)).toBe(true);
    }
  });

  it("returns localized plural names in English and German", () => {
    const previous = i18n.locale;
    try {
      i18n.locale = "en";
      expect(groupDisplayName("bird")).toBe("Birds");
      expect(groupDisplayName("human")).toBe("Human sounds");
      expect(groupDisplayName("environment")).toBe("Environmental sounds");

      i18n.locale = "de";
      expect(groupDisplayName("bird")).toBe("Vögel");
      expect(groupDisplayName("human")).toBe("Menschliche Geräusche");
      expect(groupDisplayName("environment")).toBe("Umgebungsgeräusche");
    } finally {
      i18n.locale = previous;
    }
  });
});
