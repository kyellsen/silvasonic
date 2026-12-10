import { describe, expect, it } from "vitest";
import type { ApiResult, Schemas } from "#lib/api/client.ts";
import { type BulkProgress, bulkNeedsConfirmation, runBulkReview } from "./bulk.ts";

function fakeDetection(id: string, state: Schemas["ReviewState"]): Schemas["Detection"] {
  return {
    id,
    recording_id: "00000000-0000-4000-8000-000000000001",
    microphone_id: "00000000-0000-4000-8000-000000000002",
    analyzer: "birdnet",
    species_id: "turdus-merula",
    scientific_name: "Turdus merula",
    common_name: "Common Blackbird",
    started_at: "2026-12-05T10:00:00Z",
    ended_at: "2026-12-05T10:00:03Z",
    offset_s: 0,
    confidence: 0.85,
    review: {
      state,
      corrected_species_id: null,
      note: null,
      reviewed_at: "2026-12-05T12:00:00Z",
      reviewed_by: null,
    },
  };
}

describe("bulkNeedsConfirmation", () => {
  it("asks only when rejecting more than one detection", () => {
    expect(bulkNeedsConfirmation("reject", 0)).toBe(false);
    expect(bulkNeedsConfirmation("reject", 1)).toBe(false);
    expect(bulkNeedsConfirmation("reject", 2)).toBe(true);
    expect(bulkNeedsConfirmation("reject", 10)).toBe(true);
    expect(bulkNeedsConfirmation("confirm", 1)).toBe(false);
    expect(bulkNeedsConfirmation("confirm", 5)).toBe(false);
  });
});

describe("runBulkReview", () => {
  it("sends requests strictly one after another and reports progress", async () => {
    const events: string[] = [];
    const progress: BulkProgress[] = [];
    const updated: string[] = [];

    const outcome = await runBulkReview(
      ["d1", "d2", "d3"],
      async (id): Promise<ApiResult<Schemas["Detection"]>> => {
        events.push(`start:${id}`);
        await Promise.resolve();
        events.push(`end:${id}`);
        return { kind: "ok", data: fakeDetection(id, "confirmed"), response: new Response() };
      },
      {
        onProgress: (p) => progress.push({ ...p }),
        onUpdated: (d) => updated.push(d.id),
      },
    );

    expect(outcome).toEqual({ kind: "completed", done: 3, total: 3 });
    expect(events).toEqual(["start:d1", "end:d1", "start:d2", "end:d2", "start:d3", "end:d3"]);
    expect(progress).toEqual([
      { done: 0, total: 3 },
      { done: 1, total: 3 },
      { done: 2, total: 3 },
      { done: 3, total: 3 },
    ]);
    expect(updated).toEqual(["d1", "d2", "d3"]);
  });

  it("stops on the first problem and leaves subsequent detections unsent", async () => {
    const sent: string[] = [];
    const updated: string[] = [];

    const outcome = await runBulkReview(
      ["d1", "d2", "d3", "d4"],
      async (id): Promise<ApiResult<Schemas["Detection"]>> => {
        sent.push(id);
        if (id === "d3") {
          return {
            kind: "problem",
            problem: {
              code: "database_busy",
              title: "Service Unavailable",
              status: 503,
              detail: null,
              request_id: null,
              extra: {},
            },
            response: new Response(null, { status: 503 }),
          };
        }
        return { kind: "ok", data: fakeDetection(id, "rejected"), response: new Response() };
      },
      { onUpdated: (d) => updated.push(d.id) },
    );

    expect(sent).toEqual(["d1", "d2", "d3"]);
    expect(updated).toEqual(["d1", "d2"]);
    expect(outcome).toEqual({
      kind: "failed",
      done: 2,
      remaining: 2,
      total: 4,
      failedId: "d3",
      reason: {
        kind: "problem",
        problem: {
          code: "database_busy",
          title: "Service Unavailable",
          status: 503,
          detail: null,
          request_id: null,
          extra: {},
        },
      },
    });
  });

  it("stops on unreachable and reports zero done when the first item fails", async () => {
    const sent: string[] = [];
    const outcome = await runBulkReview(["d1", "d2"], async (id) => {
      sent.push(id);
      return { kind: "unreachable" as const };
    });

    expect(sent).toEqual(["d1"]);
    expect(outcome).toEqual({
      kind: "failed",
      done: 0,
      remaining: 2,
      total: 2,
      failedId: "d1",
      reason: { kind: "unreachable" },
    });
  });

  it("stops cleanly when aborted between items", async () => {
    const controller = new AbortController();
    const sent: string[] = [];

    const outcome = await runBulkReview(
      ["d1", "d2", "d3"],
      async (id) => {
        sent.push(id);
        if (id === "d1") controller.abort();
        return { kind: "ok", data: fakeDetection(id, "confirmed"), response: new Response() };
      },
      {},
      controller.signal,
    );

    expect(sent).toEqual(["d1"]);
    expect(outcome).toEqual({ kind: "aborted", done: 0, remaining: 3, total: 3 });
  });
});
