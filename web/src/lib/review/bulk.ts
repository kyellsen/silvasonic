// Sequential bulk detection review runner.
// Sends PATCH requests strictly one after another, reports progress after each
// completed item, passes every server answer to `onUpdated`, and stops at the
// first failure so the caller can state how many succeeded and that the rest
// remain unchanged.
import type { ApiResult, Schemas } from "#lib/api/client.ts";
import type { Problem } from "#lib/api/problem.ts";

export type BulkAction = "confirm" | "reject";

export interface BulkProgress {
  done: number;
  total: number;
}

export type BulkFailureReason = { kind: "problem"; problem: Problem } | { kind: "unreachable" };

export type BulkOutcome =
  | { kind: "completed"; done: number; total: number }
  | {
      kind: "failed";
      done: number;
      remaining: number;
      total: number;
      failedId: string;
      reason: BulkFailureReason;
    }
  | { kind: "aborted"; done: number; remaining: number; total: number };

export type BulkSender = (
  detectionId: string,
  signal: AbortSignal,
) => Promise<ApiResult<Schemas["Detection"]>>;

export interface BulkCallbacks {
  onProgress?: (progress: BulkProgress) => void;
  onUpdated?: (detection: Schemas["Detection"]) => void;
}

/** Whether a bulk action must ask for confirmation via `ConfirmDialog` first. */
export function bulkNeedsConfirmation(action: BulkAction, count: number): boolean {
  return action === "reject" && count > 1;
}

/**
 * Runs `sendOne` for each id in `ids`, strictly one after another.
 * Stops immediately on the first non-`ok` result or an aborted signal.
 */
export async function runBulkReview(
  ids: readonly string[],
  sendOne: BulkSender,
  callbacks: BulkCallbacks = {},
  signal?: AbortSignal,
): Promise<BulkOutcome> {
  const total = ids.length;
  const controller = new AbortController();
  const effectiveSignal = signal ?? controller.signal;
  let done = 0;

  callbacks.onProgress?.({ done: 0, total });

  for (const id of ids) {
    if (effectiveSignal.aborted) {
      return { kind: "aborted", done, remaining: total - done, total };
    }
    const result = await sendOne(id, effectiveSignal);
    if (effectiveSignal.aborted) {
      return { kind: "aborted", done, remaining: total - done, total };
    }
    if (result.kind !== "ok") {
      return {
        kind: "failed",
        done,
        remaining: total - done,
        total,
        failedId: id,
        reason:
          result.kind === "problem"
            ? { kind: "problem", problem: result.problem }
            : { kind: "unreachable" },
      };
    }
    done += 1;
    callbacks.onUpdated?.(result.data);
    callbacks.onProgress?.({ done, total });
  }

  return { kind: "completed", done, total };
}
