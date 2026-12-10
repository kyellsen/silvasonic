import { describe, expect, it } from "vitest";
import {
  budgetPhaseLabel,
  isSpeciesCategory,
  moduleLabel,
  speciesGroupLabel,
  syncTargetLabel,
} from "./labels.ts";

describe("the words for the contract's enums", () => {
  it("names every module of the contract, analyzers under their makers' names", () => {
    expect(moduleLabel("live_audio")).toBe("Live audio");
    expect(moduleLabel("remote_access")).toBe("Remote access");
    expect(moduleLabel("cloud_sync")).toBe("Upload");
    expect(moduleLabel("birdnet")).toBe("BirdNET");
  });

  it("says that no budget is set", () => {
    expect(budgetPhaseLabel("none")).toBe("No budget set");
  });

  it("gives every species category a plural group label", () => {
    expect(speciesGroupLabel("bird")).toBe("Birds");
    expect(speciesGroupLabel("bat")).toBe("Bats");
    expect(speciesGroupLabel("amphibian")).toBe("Amphibians");
    expect(speciesGroupLabel("human")).toBe("Human sounds");
    expect(speciesGroupLabel("environment")).toBe("Environmental sounds");
    expect(speciesGroupLabel("other")).toBe("Other sounds");
    expect(isSpeciesCategory("amphibian")).toBe(true);
    expect(isSpeciesCategory("dragon")).toBe(false);
  });

  it("shows a value the app does not know yet as it came", () => {
    expect(moduleLabel("livesound")).toBe("livesound");
    expect(budgetPhaseLabel("paused")).toBe("paused");
    expect(syncTargetLabel("ftp")).toBe("ftp");
    expect(speciesGroupLabel("mollusk")).toBe("mollusk");
  });
});
