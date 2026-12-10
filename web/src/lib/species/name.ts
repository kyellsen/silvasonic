// How a species' or detection's names are shown in lists, cards and panels.
// A class without a common name in the interface language arrives with its
// scientific name as `common_name` (Station API, Localisation): it is shown
// once, set as a scientific name, never repeated.

export interface SpeciesDisplayName {
  /** The primary name shown first (common name, or scientific name when absent). */
  primary: string;
  /** True when the primary name is itself the scientific name (set italic). */
  scientificOnly: boolean;
  /** The scientific name to show beside or under the common name, or null. */
  secondary: string | null;
}

/** Splits a class's `common_name` and `scientific_name` for display. */
export function speciesDisplayName(entry: {
  common_name: string;
  scientific_name: string;
}): SpeciesDisplayName {
  const common = entry.common_name.trim();
  const scientific = entry.scientific_name.trim();
  if (common === "" || common === scientific) {
    return {
      primary: scientific || common,
      scientificOnly: true,
      secondary: null,
    };
  }
  return {
    primary: common,
    scientificOnly: false,
    secondary: scientific === "" ? null : scientific,
  };
}
