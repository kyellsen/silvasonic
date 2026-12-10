import { readFileSync } from "node:fs";
import { describe, expect, it } from "vitest";
import type { Problem } from "#lib/api/problem.ts";
import { i18n } from "#lib/i18n/locale.svelte.ts";
import { buildReviewPatch, normalizeReviewNote, reviewProblemText } from "./review.ts";

describe("normalizeReviewNote", () => {
  it("trims whitespace and turns blank notes into null", () => {
    expect(normalizeReviewNote("")).toBeNull();
    expect(normalizeReviewNote("   \n\t  ")).toBeNull();
    expect(normalizeReviewNote("  Power supply hum  ")).toBe("Power supply hum");
  });
});

describe("buildReviewPatch", () => {
  it("builds a confirm patch clearing any earlier corrected species", () => {
    expect(buildReviewPatch({ kind: "confirm" })).toEqual({
      review: { state: "confirmed", corrected_species_id: null },
    });
    expect(buildReviewPatch({ kind: "confirm", note: "Clear song" })).toEqual({
      review: { state: "confirmed", corrected_species_id: null, note: "Clear song" },
    });
  });

  it("builds a reject patch with optional correction clearing and note", () => {
    expect(buildReviewPatch({ kind: "reject" })).toEqual({
      review: { state: "rejected" },
    });
    expect(
      buildReviewPatch({ kind: "reject", clearCorrection: true, note: "Power supply" }),
    ).toEqual({
      review: { state: "rejected", corrected_species_id: null, note: "Power supply" },
    });
  });

  it("builds a correction patch as a rejection naming the true species", () => {
    expect(
      buildReviewPatch({ kind: "correct", speciesId: "erithacus-rubecula", note: "Robin" }),
    ).toEqual({
      review: {
        state: "rejected",
        corrected_species_id: "erithacus-rubecula",
        note: "Robin",
      },
    });
  });

  it("builds a save_note patch keeping the current review state and correction", () => {
    expect(
      buildReviewPatch({
        kind: "save_note",
        state: "rejected",
        correctedSpeciesId: "turdus-merula",
        note: "Updated",
      }),
    ).toEqual({
      review: {
        state: "rejected",
        corrected_species_id: "turdus-merula",
        note: "Updated",
      },
    });
  });

  it("builds a reset patch back to unreviewed", () => {
    expect(buildReviewPatch({ kind: "reset" })).toEqual({
      review: { state: "unreviewed" },
    });
  });
});

describe("reviewProblemText", () => {
  it("maps unknown_species field errors to localized copy", () => {
    const problem: Problem = {
      code: "validation_failed",
      title: "Unprocessable Content",
      status: 422,
      detail: "Invalid",
      request_id: null,
      extra: {
        errors: [{ pointer: "/review/corrected_species_id", code: "unknown_species" }],
      },
    };
    const previous = i18n.locale;
    try {
      i18n.locale = "en";
      expect(reviewProblemText(problem)).toBe("This station does not know the chosen species.");
      i18n.locale = "de";
      expect(reviewProblemText(problem)).toBe("Die Station kennt die gewählte Art nicht.");
    } finally {
      i18n.locale = previous;
    }
  });

  it("falls back to standard problemText for other codes", () => {
    const problem: Problem = {
      code: "database_busy",
      title: "Service Unavailable",
      status: 503,
      detail: null,
      request_id: null,
      extra: {},
    };
    const previous = i18n.locale;
    try {
      i18n.locale = "en";
      expect(reviewProblemText(problem)).toBe(
        "The station's database is busy; try again in a moment.",
      );
    } finally {
      i18n.locale = previous;
    }
  });
});

describe("Paraglide message parity", () => {
  it("keeps identical keys in en.json and de.json", () => {
    const en = JSON.parse(
      readFileSync(new URL("../../../messages/en.json", import.meta.url), "utf8"),
    ) as Record<string, string>;
    const de = JSON.parse(
      readFileSync(new URL("../../../messages/de.json", import.meta.url), "utf8"),
    ) as Record<string, string>;
    expect(Object.keys(en).sort()).toEqual(Object.keys(de).sort());
  });
});
