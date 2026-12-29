// Shared species group metadata used by both the Station app and the Fleet Console:
// group signs (`category-icon.ts`), localized group names (`labels.ts`, no second
// table), and the validation status matching `silvasonic.core.schemas.species`.
import type { Schemas } from "#lib/api/client.ts";
import { speciesGroupLabel } from "#lib/labels.ts";

export { ALL_GROUPS_ICON, CATEGORY_ICONS, categoryIcon, groupIcon } from "./category-icon.ts";

/**
 * Validation level of each known contract category, mirroring
 * `_CATEGORY_VALIDATION` in `packages/core/src/silvasonic/core/schemas/species.py`.
 * Typed against `Schemas["SpeciesCategory"]` so a new category fails type-checking
 * until its validation level is decided.
 */
export const CATEGORY_VALIDATION = {
  bird: "benchmarked",
  bat: "unvalidated",
  mammal: "unvalidated",
  amphibian: "unvalidated",
  reptile: "unvalidated",
  fish: "unvalidated",
  insect: "unvalidated",
  arachnid: "unvalidated",
  human: "unvalidated",
  environment: "unvalidated",
  other: "unvalidated",
} as const satisfies Record<Schemas["SpeciesCategory"], Schemas["CategoryValidation"]>;

const VALIDATIONS: Record<string, Schemas["CategoryValidation"]> = CATEGORY_VALIDATION;

/** Validation level of `category`, defaulting to `"unvalidated"` for unknown open-enum values. */
export function categoryValidationOf(category: string): Schemas["CategoryValidation"] {
  return Object.hasOwn(VALIDATIONS, category)
    ? (VALIDATIONS[category] ?? "unvalidated")
    : "unvalidated";
}

/** Whether `category` carries the "unvalidated" mark in the Station app. */
export function isCategoryUnvalidated(category: string): boolean {
  const validation = categoryValidationOf(category);
  return validation !== "benchmarked" && validation !== "validated";
}

/** Localized plural group name from the shared contract table; unknown values stay raw. */
export function groupDisplayName(category: string): string {
  return speciesGroupLabel(category);
}
