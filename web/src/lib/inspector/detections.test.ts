import { describe, expect, it, vi } from "vitest";
import type { ApiResult, Schemas } from "#lib/api/client.ts";
import {
  type FetchDetectionsPage,
  fetchRecordingDetections,
  INSPECTOR_DETECTION_PAGE_SIZE,
  INSPECTOR_MAX_DETECTIONS,
} from "./detections.ts";

const RECORDING_ID = "01a24749-990a-7177-9f28-40a4b03d1dd4";

function makeDetections(count: number, startIndex = 0): Schemas["Detection"][] {
  return Array.from({ length: count }, (_, offset) => {
    const index = startIndex + offset;
    return {
      id: `det-${index}`,
      recording_id: RECORDING_ID,
      microphone_id: "01a24748-a3ed-7e11-8048-b9c8d01814e4",
      analyzer: "bats",
      species_id: "pipistrellus-pipistrellus",
      scientific_name: "Pipistrellus pipistrellus",
      common_name: "Common Pipistrelle",
      started_at: "2026-12-05T17:38:44Z",
      ended_at: "2026-12-05T17:38:45Z",
      offset_s: (index % 100) * 0.1,
      confidence: 0.9,
      review: { state: "unreviewed" },
    };
  });
}

function okPage(
  items: Schemas["Detection"][],
  next_cursor: string | null,
): ApiResult<Schemas["DetectionPage"]> {
  return {
    kind: "ok",
    data: { items, next_cursor },
    response: new Response(null, { status: 200 }),
  };
}

describe("fetchRecordingDetections", () => {
  it("reads a single page without truncation", async () => {
    const calls: Array<{ cursor: string | undefined; limit: number }> = [];
    const fetchPage: FetchDetectionsPage = async (cursor, limit) => {
      calls.push({ cursor, limit });
      return okPage(makeDetections(3), null);
    };

    const result = await fetchRecordingDetections(
      RECORDING_ID,
      fetchPage,
      new AbortController().signal,
    );

    expect(calls).toEqual([{ cursor: undefined, limit: INSPECTOR_DETECTION_PAGE_SIZE }]);
    expect(result.kind).toBe("ok");
    if (result.kind === "ok") {
      expect(result.data.recordingId).toBe(RECORDING_ID);
      expect(result.data.items).toHaveLength(3);
      expect(result.data.truncated).toBe(false);
    }
  });

  it("follows cursors across multiple pages (150 detections in two pages)", async () => {
    const calls: Array<{ cursor: string | undefined; limit: number }> = [];
    const pages: Record<string, ApiResult<Schemas["DetectionPage"]>> = {
      first: okPage(makeDetections(100, 0), "page-2"),
      "page-2": okPage(makeDetections(50, 100), null),
    };
    const fetchPage: FetchDetectionsPage = async (cursor, limit) => {
      calls.push({ cursor, limit });
      return pages[cursor ?? "first"] as ApiResult<Schemas["DetectionPage"]>;
    };

    const result = await fetchRecordingDetections(
      RECORDING_ID,
      fetchPage,
      new AbortController().signal,
    );

    expect(calls).toEqual([
      { cursor: undefined, limit: 500 },
      { cursor: "page-2", limit: 500 },
    ]);
    expect(result.kind).toBe("ok");
    if (result.kind === "ok") {
      expect(result.data.items).toHaveLength(150);
      expect(result.data.items[0]?.id).toBe("det-0");
      expect(result.data.items[149]?.id).toBe("det-149");
      expect(result.data.truncated).toBe(false);
    }
  });

  it("does not report truncation when exactly 1000 detections end with next_cursor null", async () => {
    const fetchPage = vi
      .fn<FetchDetectionsPage>()
      .mockResolvedValueOnce(okPage(makeDetections(500, 0), "page-2"))
      .mockResolvedValueOnce(okPage(makeDetections(500, 500), null));

    const result = await fetchRecordingDetections(
      RECORDING_ID,
      fetchPage,
      new AbortController().signal,
    );

    expect(fetchPage).toHaveBeenCalledTimes(2);
    expect(result.kind).toBe("ok");
    if (result.kind === "ok") {
      expect(result.data.items).toHaveLength(INSPECTOR_MAX_DETECTIONS);
      expect(result.data.truncated).toBe(false);
    }
  });

  it("stops at 1000 detections and reports truncated when next_cursor remains", async () => {
    const calls: Array<{ cursor: string | undefined; limit: number }> = [];
    const fetchPage: FetchDetectionsPage = async (cursor, limit) => {
      calls.push({ cursor, limit });
      if (cursor === undefined) return okPage(makeDetections(500, 0), "c2");
      if (cursor === "c2") return okPage(makeDetections(500, 500), "c3");
      throw new Error("must not fetch past the 1000-detection cap");
    };

    const result = await fetchRecordingDetections(
      RECORDING_ID,
      fetchPage,
      new AbortController().signal,
    );

    expect(calls).toEqual([
      { cursor: undefined, limit: 500 },
      { cursor: "c2", limit: 500 },
    ]);
    expect(result.kind).toBe("ok");
    if (result.kind === "ok") {
      expect(result.data.items).toHaveLength(1000);
      expect(result.data.truncated).toBe(true);
    }
  });

  it("trims an oversized page to maxItems and marks truncated", async () => {
    const fetchPage: FetchDetectionsPage = async () => okPage(makeDetections(60, 0), null);

    const result = await fetchRecordingDetections(
      RECORDING_ID,
      fetchPage,
      new AbortController().signal,
      { maxItems: 50, pageSize: 50 },
    );

    expect(result.kind).toBe("ok");
    if (result.kind === "ok") {
      expect(result.data.items).toHaveLength(50);
      expect(result.data.truncated).toBe(true);
    }
  });

  it("propagates errors and respects abort signals between pages", async () => {
    const controller = new AbortController();
    const fetchPage = vi.fn<FetchDetectionsPage>(async (cursor) => {
      if (cursor === undefined) {
        controller.abort();
        return okPage(makeDetections(100, 0), "c2");
      }
      throw new Error("should not fetch after abort");
    });

    const aborted = await fetchRecordingDetections(RECORDING_ID, fetchPage, controller.signal);
    expect(aborted).toEqual({ kind: "unreachable" });
    expect(fetchPage).toHaveBeenCalledTimes(1);

    const failing = vi
      .fn<FetchDetectionsPage>()
      .mockResolvedValueOnce(okPage(makeDetections(100, 0), "c2"))
      .mockResolvedValueOnce({ kind: "unreachable" });
    const failed = await fetchRecordingDetections(
      RECORDING_ID,
      failing,
      new AbortController().signal,
    );
    expect(failed).toEqual({ kind: "unreachable" });
    expect(failing).toHaveBeenCalledTimes(2);
  });

  it("stops safely if a server repeats a cursor", async () => {
    const fetchPage = vi
      .fn<FetchDetectionsPage>()
      .mockResolvedValueOnce(okPage(makeDetections(10, 0), "same"))
      .mockResolvedValueOnce(okPage(makeDetections(10, 10), "same"));

    const result = await fetchRecordingDetections(
      RECORDING_ID,
      fetchPage,
      new AbortController().signal,
    );

    expect(fetchPage).toHaveBeenCalledTimes(2);
    expect(result.kind).toBe("ok");
    if (result.kind === "ok") {
      expect(result.data.items).toHaveLength(20);
      expect(result.data.truncated).toBe(true);
    }
  });
});
