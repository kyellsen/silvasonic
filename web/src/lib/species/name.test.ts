import { describe, expect, it } from "vitest";
import { speciesDisplayName } from "./name.ts";

describe("speciesDisplayName", () => {
  it("keeps common and scientific names separate when both are distinct for an animal species", () => {
    expect(
      speciesDisplayName({
        common_name: "Eurasian Blackbird",
        scientific_name: "Turdus merula",
        category: "bird",
      }),
    ).toEqual({
      primary: "Eurasian Blackbird",
      scientificOnly: false,
      secondary: "Turdus merula",
    });
  });

  it("shows a biological species without a common name once, set as a scientific name", () => {
    expect(
      speciesDisplayName({
        common_name: "Gryllus campestris",
        scientific_name: "Gryllus campestris",
        category: "insect",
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
        category: "amphibian",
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
        category: "insect",
      }),
    ).toEqual({
      primary: "Gryllus assimilis",
      scientificOnly: true,
      secondary: null,
    });
  });

  it("keeps a one-name entry upright while its category is unknown", () => {
    expect(
      speciesDisplayName({
        common_name: "Engine",
        scientific_name: "Engine",
      }),
    ).toEqual({
      primary: "Engine",
      scientificOnly: false,
      secondary: null,
    });
    expect(
      speciesDisplayName({
        common_name: "Power tools",
        scientific_name: "Power tools",
        category: null,
      }),
    ).toEqual({
      primary: "Power tools",
      scientificOnly: false,
      secondary: null,
    });
  });

  it("keeps sound classes upright when common and scientific names are identical", () => {
    const engine = {
      common_name: "Engine",
      scientific_name: "Engine",
      category: "environment" as const,
    };
    const voice = {
      common_name: "Human voice",
      scientific_name: "Human voice",
      category: "human" as const,
    };
    const tools = {
      common_name: "Power tools",
      scientific_name: "Power tools",
      category: "other" as const,
    };
    expect(speciesDisplayName(engine)).toEqual({
      primary: "Engine",
      scientificOnly: false,
      secondary: null,
    });
    expect(speciesDisplayName(voice)).toEqual({
      primary: "Human voice",
      scientificOnly: false,
      secondary: null,
    });
    expect(speciesDisplayName(tools)).toEqual({
      primary: "Power tools",
      scientificOnly: false,
      secondary: null,
    });
  });

  it("omits the secondary English label on translated sound classes and while category is unknown", () => {
    expect(
      speciesDisplayName({
        common_name: "Feuer",
        scientific_name: "Fire",
        category: "environment",
      }),
    ).toEqual({
      primary: "Feuer",
      scientificOnly: false,
      secondary: null,
    });
    expect(
      speciesDisplayName({
        common_name: "Feuerwaffe",
        scientific_name: "Gun",
        soundClass: true,
      }),
    ).toEqual({
      primary: "Feuerwaffe",
      scientificOnly: false,
      secondary: null,
    });
    expect(
      speciesDisplayName({
        common_name: "Feuer",
        scientific_name: "Fire",
      }),
    ).toEqual({
      primary: "Feuer",
      scientificOnly: false,
      secondary: null,
    });
  });
});
