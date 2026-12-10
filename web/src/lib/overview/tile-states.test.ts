import { describe, expect, it } from "vitest";
import type { Schemas } from "#lib/api/client.ts";
import type { QueryState, Stale } from "#lib/api/query.svelte.ts";
import {
  recordingTileState,
  storageTileState,
  tileStateTone,
  uploadTileState,
} from "./tile-states.ts";

const STALE: Stale = { asOf: new Date("2026-12-05T18:49:00Z"), reason: { kind: "unreachable" } };
const PROBLEM: QueryState<never> = {
  kind: "problem",
  problem: {
    title: "Internal Server Error",
    status: 500,
    code: "internal_error",
    detail: null,
    request_id: null,
    extra: {},
  },
};

function statusOf(recording: number, expected: number): Schemas["StationStatus"] {
  return {
    recording: { recording_count: recording, expected_count: expected, last_segment_at: null },
  } as unknown as Schemas["StationStatus"];
}

function storageOf(retentionLevel: string): Schemas["Storage"] {
  return { retention_level: retentionLevel } as unknown as Schemas["Storage"];
}

function syncOf(
  state: string,
  pendingCount: number | null,
  targetState: Schemas["SyncStatus"]["target_state"] = pendingCount === null ? "off" : "set",
): Schemas["SyncStatus"] {
  return {
    state,
    pending_count: pendingCount,
    target_state: targetState,
  } as unknown as Schemas["SyncStatus"];
}

describe("tileStateTone", () => {
  it("maps every tile state to its StateDot tone", () => {
    expect(tileStateTone("ok")).toBe("success");
    expect(tileStateTone("warning")).toBe("warning");
    expect(tileStateTone("critical")).toBe("danger");
    expect(tileStateTone("neutral")).toBe("neutral");
    expect(tileStateTone("unknown")).toBe("unknown");
  });
});

describe("recordingTileState", () => {
  it("is ok when every expected microphone records", () => {
    expect(recordingTileState({ kind: "ok", data: statusOf(2, 2) })).toBe("ok");
    expect(recordingTileState({ kind: "ok", data: statusOf(1, 1) })).toBe("ok");
    expect(recordingTileState({ kind: "ok", data: statusOf(3, 2) })).toBe("ok");
    expect(recordingTileState({ kind: "ok", data: statusOf(1, 0) })).toBe("ok");
  });

  it("is warning when fewer microphones record than expected", () => {
    expect(recordingTileState({ kind: "ok", data: statusOf(1, 2) })).toBe("warning");
    expect(recordingTileState({ kind: "ok", data: statusOf(2, 3) })).toBe("warning");
  });

  it("is critical when microphones are expected and none records", () => {
    expect(recordingTileState({ kind: "ok", data: statusOf(0, 2) })).toBe("critical");
    expect(recordingTileState({ kind: "ok", data: statusOf(0, 1) })).toBe("critical");
  });

  it("is neutral when no microphone is expected and none records", () => {
    expect(recordingTileState({ kind: "ok", data: statusOf(0, 0) })).toBe("neutral");
  });

  it("is unknown while loading, unavailable, unreachable, failing or stale", () => {
    expect(recordingTileState({ kind: "loading" })).toBe("unknown");
    expect(recordingTileState({ kind: "unavailable" })).toBe("unknown");
    expect(recordingTileState({ kind: "unreachable" })).toBe("unknown");
    expect(recordingTileState(PROBLEM)).toBe("unknown");
    expect(recordingTileState({ kind: "ok", data: statusOf(2, 2), stale: STALE })).toBe("unknown");
  });
});

describe("storageTileState", () => {
  it("maps the API retention level without inventing thresholds", () => {
    expect(storageTileState({ kind: "ok", data: storageOf("normal") })).toBe("ok");
    expect(storageTileState({ kind: "ok", data: storageOf("warning") })).toBe("warning");
    expect(storageTileState({ kind: "ok", data: storageOf("critical") })).toBe("critical");
    expect(storageTileState({ kind: "ok", data: storageOf("emergency") })).toBe("critical");
  });

  it("treats unknown open-enum retention levels and non-ok or stale queries as unknown", () => {
    expect(storageTileState({ kind: "ok", data: storageOf("custom_future") })).toBe("unknown");
    expect(storageTileState({ kind: "loading" })).toBe("unknown");
    expect(storageTileState({ kind: "unavailable" })).toBe("unknown");
    expect(storageTileState({ kind: "unreachable" })).toBe("unknown");
    expect(storageTileState(PROBLEM)).toBe("unknown");
    expect(storageTileState({ kind: "ok", data: storageOf("normal"), stale: STALE })).toBe(
      "unknown",
    );
  });
});

describe("uploadTileState", () => {
  it("is ok when idle with an empty queue or actively uploading", () => {
    expect(uploadTileState({ kind: "ok", data: syncOf("idle", 0, "set") })).toBe("ok");
    expect(uploadTileState({ kind: "ok", data: syncOf("uploading", 12, "set") })).toBe("ok");
    expect(uploadTileState({ kind: "ok", data: syncOf("uploading", 0, "set") })).toBe("ok");
  });

  it("is neutral when idle with a waiting queue, waiting for window, disabled or unconfigured", () => {
    expect(uploadTileState({ kind: "ok", data: syncOf("idle", 12, "set") })).toBe("neutral");
    expect(uploadTileState({ kind: "ok", data: syncOf("idle", null, "off") })).toBe("neutral");
    expect(uploadTileState({ kind: "ok", data: syncOf("waiting_for_window", 12, "set") })).toBe(
      "neutral",
    );
    expect(uploadTileState({ kind: "ok", data: syncOf("waiting_for_window", 0, "set") })).toBe(
      "neutral",
    );
    expect(uploadTileState({ kind: "ok", data: syncOf("disabled", null, "off") })).toBe("neutral");
    expect(uploadTileState({ kind: "ok", data: syncOf("unconfigured", null, "no_target") })).toBe(
      "neutral",
    );
  });

  it("is critical when the upload state is failing", () => {
    expect(uploadTileState({ kind: "ok", data: syncOf("failing", 12, "set") })).toBe("critical");
    expect(uploadTileState({ kind: "ok", data: syncOf("failing", 0, "set") })).toBe("critical");
    expect(uploadTileState({ kind: "ok", data: syncOf("failing", null, "no_target") })).toBe(
      "critical",
    );
  });

  it("is unknown for unknown open-enum states, missing count on set idle target, and non-ok or stale queries", () => {
    expect(uploadTileState({ kind: "ok", data: syncOf("idle", null, "set") })).toBe("unknown");
    expect(uploadTileState({ kind: "ok", data: syncOf("throttled", 5, "set") })).toBe("unknown");
    expect(uploadTileState({ kind: "loading" })).toBe("unknown");
    expect(uploadTileState({ kind: "unavailable" })).toBe("unknown");
    expect(uploadTileState({ kind: "unreachable" })).toBe("unknown");
    expect(uploadTileState(PROBLEM)).toBe("unknown");
    expect(uploadTileState({ kind: "ok", data: syncOf("idle", 0, "set"), stale: STALE })).toBe(
      "unknown",
    );
  });
});
