// How a species' or detection's names are shown in lists, cards and panels.
// A biological species without a common name in the interface language arrives
// with its scientific name as `common_name` (Station API, Localisation): it is
// shown once, set italic as a scientific name, never repeated. A sound class
// (such as Engine, Human voice, or Power tools) shares one name for both fields
// too, and stays upright rather than italicized as Latin taxonomy. When a
// detection arrives without a category, a one-name entry stays upright until
// its category is resolved from the Station API as an animal species.
import { ANIMAL_CATEGORIES } from "#lib/labels.ts";

const ANIMAL_SET = new Set<string>(ANIMAL_CATEGORIES);

export interface SpeciesDisplayName {
  /** The primary name shown first (common name, or scientific name when absent). */
  primary: string;
  /** True when the primary name is a Latin scientific name shown without a common name (set italic). */
  scientificOnly: boolean;
  /** The scientific name to show beside or under the common name, or null. */
  secondary: string | null;
}

/** Whether common and scientific names are equal (or common is blank), so category decides italics. */
export function needsCategoryForItalic(entry: {
  common_name: string;
  scientific_name: string;
}): boolean {
  const common = entry.common_name.trim();
  const scientific = entry.scientific_name.trim();
  return common === "" || common === scientific;
}

/** Splits a class's `common_name` and `scientific_name` for display. */
export function speciesDisplayName(entry: {
  common_name: string;
  scientific_name: string;
  category?: string | null;
  soundClass?: boolean;
}): SpeciesDisplayName {
  const common = entry.common_name.trim();
  const scientific = entry.scientific_name.trim();
  const isAnimalSpecies =
    entry.soundClass !== true &&
    entry.category !== null &&
    entry.category !== undefined &&
    ANIMAL_SET.has(entry.category);
  if (common === "" || common === scientific) {
    return {
      primary: scientific || common,
      scientificOnly: isAnimalSpecies,
      secondary: null,
    };
  }
  return {
    primary: common,
    scientificOnly: false,
    secondary: scientific === "" ? null : scientific,
  };
}
