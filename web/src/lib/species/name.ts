// How a species' or detection's names are shown in lists, cards and panels.
// A biological species without a common name in the interface language arrives
// with its scientific name as `common_name` (Station API, Localisation): it is
// shown once, set italic as a scientific name, never repeated. A sound class
// (such as Engine, Human voice, Power tools, or translated V3.0 labels like
// Feuer / Fire) is never biological taxonomy: it stays upright and carries no
// italic secondary scientific name. When a detection arrives without a known
// category or classification hint, both `scientificOnly` and `secondary` stay
// off until the Station API confirms an animal species category.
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
  /** Explicit classification hint when the caller's list already filters to sound classes (`true`) or animal species (`false`). */
  soundClass?: boolean;
}): SpeciesDisplayName {
  const common = entry.common_name.trim();
  const scientific = entry.scientific_name.trim();
  const hasCategory = entry.category !== null && entry.category !== undefined;
  const isSoundClass =
    entry.soundClass === true || (hasCategory && !ANIMAL_SET.has(entry.category as string));
  const isAnimalSpecies =
    !isSoundClass &&
    (hasCategory ? ANIMAL_SET.has(entry.category as string) : entry.soundClass === false);
  if (isSoundClass) {
    return {
      primary: common || scientific,
      scientificOnly: false,
      secondary: null,
    };
  }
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
    secondary: isAnimalSpecies && scientific !== "" ? scientific : null,
  };
}
