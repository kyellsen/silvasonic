// Detection review request builders, validation helpers and API calls
// (`PATCH /detections/{detection_id}`, JSON Merge Patch RFC 7396).
import { type ApiResult, api, call, type Schemas } from "#lib/api/client.ts";
import { type Problem, problemErrors } from "#lib/api/problem.ts";
import { problemText } from "#lib/i18n/locale.svelte.ts";
import { m } from "#lib/paraglide/messages.js";

/** Maximum length of `DetectionReview.note` in the contract. */
export const REVIEW_NOTE_MAX = 1000;

export type ReviewAction =
  | { kind: "confirm"; note?: string | null }
  | { kind: "reject"; note?: string | null; clearCorrection?: boolean }
  | { kind: "correct"; speciesId: string; note?: string | null }
  | {
      kind: "save_note";
      state: Exclude<Schemas["ReviewState"], "unreviewed">;
      correctedSpeciesId: string | null;
      note: string | null;
    }
  | { kind: "reset" };

/** Trims a review note; an empty or blank note becomes `null` so it clears on the server. */
export function normalizeReviewNote(text: string): string | null {
  const trimmed = text.trim();
  return trimmed === "" ? null : trimmed;
}

/** Builds the RFC 7396 merge patch body for one review action. */
export function buildReviewPatch(action: ReviewAction): Schemas["DetectionUpdate"] {
  switch (action.kind) {
    case "confirm": {
      const review: Schemas["DetectionReview"] = {
        state: "confirmed",
        corrected_species_id: null,
        ...(action.note !== undefined ? { note: action.note } : {}),
      };
      return { review };
    }
    case "reject": {
      const review: Schemas["DetectionReview"] = {
        state: "rejected",
        ...(action.clearCorrection ? { corrected_species_id: null } : {}),
        ...(action.note !== undefined ? { note: action.note } : {}),
      };
      return { review };
    }
    case "correct":
      return {
        review: {
          state: "rejected",
          corrected_species_id: action.speciesId,
          ...(action.note !== undefined ? { note: action.note } : {}),
        },
      };
    case "save_note":
      return {
        review: {
          state: action.state,
          corrected_species_id: action.correctedSpeciesId,
          note: action.note,
        },
      };
    case "reset":
      return { review: { state: "unreviewed" } };
  }
}

/** Localized text for a problem answered by `PATCH /detections/{detection_id}`. */
export function reviewProblemText(problem: Problem): string {
  if (problem.status === 422) {
    for (const issue of problemErrors(problem)) {
      if (issue.code === "unknown_species") return m.review_error_unknown_species();
    }
  }
  return problemText(problem);
}

/** Localized summary when a sequential bulk review stops on a failure. */
export function bulkFailureText(params: {
  done: number;
  total: number;
  remaining: number;
  reason: string;
}): string {
  if (params.remaining === 1) {
    return m.review_bulk_failed_one({
      done: String(params.done),
      total: String(params.total),
      reason: params.reason,
    });
  }
  return m.review_bulk_failed({
    done: String(params.done),
    total: String(params.total),
    remaining: String(params.remaining),
    reason: params.reason,
  });
}

/** Sends one review patch to the Station API and returns the typed outcome. */
export function submitDetectionReview(
  detectionId: string,
  body: Schemas["DetectionUpdate"],
  signal?: AbortSignal,
): Promise<ApiResult<Schemas["Detection"]>> {
  return call(
    api.PATCH("/detections/{detection_id}", {
      params: { path: { detection_id: detectionId } },
      body,
      headers: { "Content-Type": "application/merge-patch+json" },
      signal,
    }),
  );
}
