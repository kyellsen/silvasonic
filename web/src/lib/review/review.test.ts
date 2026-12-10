import { readFileSync } from "node:fs";
import { render } from "svelte/server";
import { describe, expect, it } from "vitest";
import type { Schemas } from "#lib/api/client.ts";
import type { Problem } from "#lib/api/problem.ts";
import { i18n } from "#lib/i18n/locale.svelte.ts";
import ReviewBadge from "./ReviewBadge.svelte";
import {
  buildReviewPatch,
  bulkFailureText,
  normalizeReviewNote,
  reviewProblemText,
} from "./review.ts";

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

describe("bulkFailureText", () => {
  it("uses singular grammar when exactly 1 detection remains unchanged", () => {
    const previous = i18n.locale;
    try {
      i18n.locale = "en";
      expect(bulkFailureText({ done: 3, total: 4, remaining: 1, reason: "Database busy." })).toBe(
        "Stopped after 3 of 4: Database busy. 1 detection remains unchanged.",
      );
      expect(bulkFailureText({ done: 2, total: 4, remaining: 2, reason: "Database busy." })).toBe(
        "Stopped after 2 of 4: Database busy. The remaining 2 are unchanged.",
      );

      i18n.locale = "de";
      expect(
        bulkFailureText({ done: 3, total: 4, remaining: 1, reason: "Datenbank beschäftigt." }),
      ).toBe("Nach 3 von 4 angehalten: Datenbank beschäftigt. 1 Erkennung blieb unverändert.");
      expect(
        bulkFailureText({ done: 2, total: 4, remaining: 2, reason: "Datenbank beschäftigt." }),
      ).toBe("Nach 2 von 4 angehalten: Datenbank beschäftigt. Die übrigen 2 blieben unverändert.");
    } finally {
      i18n.locale = previous;
    }
  });
});

describe("ReviewBadge", () => {
  function badgeHtml(
    state: string,
    correctedSpeciesId: string | null = null,
    showUnreviewed = false,
  ): string {
    const review: Schemas["DetectionReview"] = {
      state: state as Schemas["ReviewState"],
      corrected_species_id: correctedSpeciesId,
      note: null,
      reviewed_at: null,
      reviewed_by: null,
    };
    return render(ReviewBadge, { props: { review, showUnreviewed } }).body;
  }

  it("renders localized labels for known states and distinguishes corrected rejections", () => {
    const previous = i18n.locale;
    try {
      i18n.locale = "en";
      expect(badgeHtml("confirmed")).toContain(">Confirmed</span>");
      expect(badgeHtml("rejected")).toContain(">Rejected</span>");
      expect(badgeHtml("rejected", "turdus-merula")).toContain(">Corrected</span>");
      expect(badgeHtml("unreviewed")).not.toContain('data-testid="review-badge"');
      expect(badgeHtml("unreviewed", null, true)).toContain(">Not reviewed</span>");
    } finally {
      i18n.locale = previous;
    }
  });

  it("falls back to the raw value for unknown future ReviewState enum values", () => {
    const previous = i18n.locale;
    try {
      i18n.locale = "en";
      const enBody = badgeHtml("uncertain");
      expect(enBody).toContain(">uncertain</span>");
      expect(enBody).not.toContain("Not reviewed");

      i18n.locale = "de";
      const deBody = badgeHtml("uncertain");
      expect(deBody).toContain(">uncertain</span>");
      expect(deBody).not.toContain("Ungeprüft");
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
