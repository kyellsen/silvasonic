import { describe, expect, it } from "vitest";
import { speciesDisplayName } from "./name.ts";

describe("speciesDisplayName", () => {
  it("keeps common and scientific names separate when both are distinct", () => {
    expect(
      speciesDisplayName({
        common_name: "Eurasian Blackbird",
        scientific_name: "Turdus merula",
      }),
    ).toEqual({
      primary: "Eurasian Blackbird",
      scientificOnly: false,
      secondary: "Turdus merula",
    });
  });

  it("shows a class without a common name once, set as a scientific name", () => {
    expect(
      speciesDisplayName({
        common_name: "Gryllus campestris",
        scientific_name: "Gryllus campestris",
      }),
    ).toEqual({
      primary: "Gryllus campestris",
      scientificOnly: true,
      secondary: null,
    });
  });

  it("treats a blank common name or surrounding whitespace the same way", () => {
    expect(
      speciesDisplayName({
        common_name: "   ",
        scientific_name: "Hyla arborea",
      }),
    ).toEqual({
      primary: "Hyla arborea",
      scientificOnly: true,
      secondary: null,
    });
    expect(
      speciesDisplayName({
        common_name: " Gryllus assimilis ",
        scientific_name: "Gryllus assimilis",
      }),
    ).toEqual({
      primary: "Gryllus assimilis",
      scientificOnly: true,
      secondary: null,
    });
  });
});
