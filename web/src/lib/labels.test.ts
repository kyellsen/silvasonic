import { describe, expect, it } from "vitest";
import { i18n } from "#lib/i18n/locale.svelte.ts";
import { m } from "#lib/paraglide/messages.js";
import {
  alertTitle,
  budgetPhaseLabel,
  componentMessage,
  degradedReasonLabel,
  isAnalyzer,
  isKnownAlert,
  isSpeciesCategory,
  missingMicrophoneAction,
  missingMicrophoneLabel,
  moduleLabel,
  speciesGroupLabel,
  stationLifecycleLabel,
  syncTargetLabel,
} from "./labels.ts";

describe("the words for the contract's enums", () => {
  it("names every module of the contract, analyzers under their makers' names", () => {
    expect(moduleLabel("live_audio")).toBe("Live audio");
    expect(moduleLabel("remote_access")).toBe("Remote access");
    expect(moduleLabel("cloud_sync")).toBe("Upload");
    expect(moduleLabel("birdnet")).toBe("BirdNET");
    expect(isAnalyzer("birdnet")).toBe(true);
    expect(isAnalyzer("bats")).toBe(true);
    expect(isAnalyzer("weather")).toBe(false);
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

  it("names the Discover group switch and inspector line Group / Gruppe", () => {
    const previous = i18n.locale;
    try {
      i18n.locale = "en";
      expect(m.discover_group()).toBe("Group");
      i18n.locale = "de";
      expect(m.discover_group()).toBe("Gruppe");
    } finally {
      i18n.locale = previous;
    }
  });

  it("shows a value the app does not know yet as it came", () => {
    expect(moduleLabel("livesound")).toBe("livesound");
    expect(budgetPhaseLabel("paused")).toBe("paused");
    expect(syncTargetLabel("ftp")).toBe("ftp");
    expect(speciesGroupLabel("mollusk")).toBe("mollusk");
    expect(stationLifecycleLabel("staging")).toBe("staging");
  });

  it("names every station lifecycle in English and German and keeps unknown values verbatim", () => {
    const previous = i18n.locale;
    try {
      i18n.locale = "en";
      expect(stationLifecycleLabel("reporting")).toBe("In the field");
      expect(stationLifecycleLabel("prepared")).toBe("On the bench");
      expect(stationLifecycleLabel("delivered")).toBe("On the way");
      expect(stationLifecycleLabel("retired")).toBe("Retired");
      expect(stationLifecycleLabel("experimental")).toBe("experimental");

      i18n.locale = "de";
      expect(stationLifecycleLabel("reporting")).toBe("Im Einsatz");
      expect(stationLifecycleLabel("prepared")).toBe("Am Arbeitsplatz");
      expect(stationLifecycleLabel("delivered")).toBe("Unterwegs");
      expect(stationLifecycleLabel("retired")).toBe("Stillgelegt");
      expect(stationLifecycleLabel("experimental")).toBe("experimental");
    } finally {
      i18n.locale = previous;
    }
  });

  it("knows station.duplicate in English and German", () => {
    const previous = i18n.locale;
    try {
      expect(isKnownAlert("station.duplicate")).toBe(true);
      i18n.locale = "en";
      expect(alertTitle("station.duplicate")).not.toBe("station.duplicate");
      expect(alertTitle("station.duplicate").toLowerCase()).toContain("identity");
      i18n.locale = "de";
      expect(alertTitle("station.duplicate")).not.toBe("station.duplicate");
      expect(alertTitle("station.duplicate").toLowerCase()).toContain("kennung");
    } finally {
      i18n.locale = previous;
    }
  });

  it("words microphone.missing, degraded reasons, and actions in English and German (mic2 R5)", () => {
    const previous = i18n.locale;
    try {
      expect(isKnownAlert("microphone.missing")).toBe(true);
      i18n.locale = "en";
      expect(alertTitle("microphone.missing")).toBe("Microphone missing");
      expect(componentMessage("microphone_missing")).toBe("Microphone missing");
      expect(missingMicrophoneLabel(1)).toBe("Microphone missing");
      expect(missingMicrophoneLabel(2)).toBe("2 microphones missing");
      expect(missingMicrophoneAction(1)).toBe(
        "Connect the microphone. Recording then starts by itself.",
      );
      expect(missingMicrophoneAction(2)).toBe(
        "Connect the microphones. Recording then starts by itself.",
      );
      expect(degradedReasonLabel("microphone_missing", 1)).toBe("Microphone missing");
      expect(degradedReasonLabel("microphone_missing", 2)).toBe("2 microphones missing");
      expect(degradedReasonLabel("future_reason")).toBe("future_reason");

      i18n.locale = "de";
      expect(alertTitle("microphone.missing")).toBe("Mikrofon fehlt");
      expect(componentMessage("microphone_missing")).toBe("Mikrofon fehlt");
      expect(missingMicrophoneLabel(1)).toBe("Mikrofon fehlt");
      expect(missingMicrophoneLabel(2)).toBe("2 Mikrofone fehlen");
      expect(missingMicrophoneAction(1)).toBe(
        "Schließe das Mikrofon an. Die Aufnahme startet dann von selbst.",
      );
      expect(missingMicrophoneAction(2)).toBe(
        "Schließe die Mikrofone an. Die Aufnahme startet dann von selbst.",
      );
      expect(degradedReasonLabel("microphone_missing", 1)).toBe("Mikrofon fehlt");
      expect(degradedReasonLabel("microphone_missing", 2)).toBe("2 Mikrofone fehlen");
    } finally {
      i18n.locale = previous;
    }
  });
});
