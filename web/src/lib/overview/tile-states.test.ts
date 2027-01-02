import { describe, expect, it } from "vitest";
import type { Schemas } from "#lib/api/client.ts";
import type { QueryState, Stale } from "#lib/api/query.svelte.ts";
import {
  activeAnalysisAlerts,
  analysisTileState,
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

function statusOf(recording: number, expected: number, missing?: number): Schemas["StationStatus"] {
  return {
    recording: {
      recording_count: recording,
      expected_count: expected,
      ...(missing !== undefined ? { missing_count: missing } : {}),
      last_segment_at: null,
    },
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
    expect(recordingTileState({ kind: "ok", data: statusOf(0, 0, 0) })).toBe("neutral");
  });

  it("is warning when a microphone is missing, and critical when an expected one stops (mic2 R5)", () => {
    expect(recordingTileState({ kind: "ok", data: statusOf(0, 0, 1) })).toBe("warning");
    expect(recordingTileState({ kind: "ok", data: statusOf(1, 1, 1) })).toBe("warning");
    expect(recordingTileState({ kind: "ok", data: statusOf(0, 1, 1) })).toBe("critical");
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

function analysisStatusOf(
  pendingCount: number,
  components: { id: string; kind: string; state: string }[],
): Schemas["StationStatus"] {
  return {
    analysis: { pending_count: pendingCount },
    components: components.map((component) => ({
      ...component,
      updated_at: "2026-12-05T18:49:50Z",
    })),
  } as unknown as Schemas["StationStatus"];
}

function alertOf(
  code: string,
  severity: Schemas["Alert"]["severity"],
  state: Schemas["Alert"]["state"] = "active",
): Schemas["Alert"] {
  return {
    id: `00000000-0000-4000-8000-000000000001`,
    code,
    severity,
    state,
    subject: { type: "module", id: "birdnet" },
    params: {},
    raised_at: "2026-12-05T18:20:00Z",
  };
}

function moduleOf(id: string, overrides: Partial<Schemas["Module"]> = {}): Schemas["Module"] {
  return {
    id,
    category: "analysis",
    available: true,
    enabled: true,
    state: "running",
    message: null,
    activity: { pending_count: 0 },
    updated_at: "2026-12-05T18:00:00Z",
    ...overrides,
  } as Schemas["Module"];
}

describe("activeAnalysisAlerts", () => {
  it("returns only fresh active alerts with an analysis.* code", () => {
    const items = [
      alertOf("analysis.lagging", "warning", "active"),
      alertOf("analysis.stalled", "warning", "resolved"),
      alertOf("storage.warning", "warning", "active"),
      alertOf("station.location_missing", "warning", "active"),
    ];
    expect(activeAnalysisAlerts({ kind: "ok", data: { items, next_cursor: null } })).toEqual([
      items[0],
    ]);
    expect(
      activeAnalysisAlerts({ kind: "ok", data: { items, next_cursor: null }, stale: STALE }),
    ).toEqual([]);
    expect(activeAnalysisAlerts({ kind: "unavailable" })).toEqual([]);
  });
});

describe("analysisTileState", () => {
  it("is ok when at least one analyzer runs or idles and invents no pending_count threshold", () => {
    const running = analysisStatusOf(0, [
      { id: "birdnet", kind: "analysis", state: "running" },
      { id: "bats", kind: "analysis", state: "stopped" },
    ]);
    expect(analysisTileState({ kind: "ok", data: running })).toBe("ok");

    // High pending_count alone never degrades the tile without an API alert or failed component.
    const busy = analysisStatusOf(5000, [
      { id: "birdnet", kind: "analysis", state: "running" },
      { id: "bats", kind: "analysis", state: "idle" },
    ]);
    expect(
      analysisTileState(
        { kind: "ok", data: busy },
        {
          kind: "ok",
          data: { items: [alertOf("storage.critical", "critical")], next_cursor: null },
        },
      ),
    ).toBe("ok");
  });

  it("is warning on active warning analysis alerts or a starting analyzer component", () => {
    const running = analysisStatusOf(12, [{ id: "birdnet", kind: "analysis", state: "running" }]);
    for (const code of ["analysis.lagging", "analysis.stalled", "analysis.failing"]) {
      expect(
        analysisTileState(
          { kind: "ok", data: running },
          { kind: "ok", data: { items: [alertOf(code, "warning")], next_cursor: null } },
        ),
      ).toBe("warning");
    }

    const starting = analysisStatusOf(4, [{ id: "birdnet", kind: "analysis", state: "starting" }]);
    expect(analysisTileState({ kind: "ok", data: starting })).toBe("warning");
  });

  it("is critical when an analysis component failed or an active analysis alert is critical", () => {
    const failed = analysisStatusOf(5, [
      { id: "birdnet", kind: "analysis", state: "running" },
      { id: "bats", kind: "analysis", state: "failed" },
    ]);
    expect(analysisTileState({ kind: "ok", data: failed })).toBe("critical");

    // Non-analysis component failures do not turn the Analysis tile critical.
    const otherFailed = analysisStatusOf(0, [
      { id: "capture:mic-1", kind: "capture", state: "failed" },
      { id: "birdnet", kind: "analysis", state: "running" },
    ]);
    expect(analysisTileState({ kind: "ok", data: otherFailed })).toBe("ok");

    const running = analysisStatusOf(2, [{ id: "birdnet", kind: "analysis", state: "running" }]);
    expect(
      analysisTileState(
        { kind: "ok", data: running },
        {
          kind: "ok",
          data: { items: [alertOf("analysis.future", "critical")], next_cursor: null },
        },
      ),
    ).toBe("critical");
  });

  it("is neutral when every analyzer is switched off", () => {
    const allStopped = analysisStatusOf(0, [
      { id: "birdnet", kind: "analysis", state: "stopped" },
      { id: "bats", kind: "analysis", state: "stopped" },
    ]);
    expect(analysisTileState({ kind: "ok", data: allStopped })).toBe("neutral");

    // Falls back to /modules when status.components lists no analysis components.
    const noComponents = analysisStatusOf(0, [
      { id: "indexing", kind: "indexing", state: "running" },
    ]);
    expect(
      analysisTileState({ kind: "ok", data: noComponents }, undefined, {
        kind: "ok",
        data: {
          items: [moduleOf("birdnet", { enabled: false, state: "disabled", activity: {} })],
          next_cursor: null,
        },
      }),
    ).toBe("neutral");
  });

  it("is unknown for non-ok/stale status, unknown/unrecognized component states, or missing components", () => {
    const running = analysisStatusOf(0, [{ id: "birdnet", kind: "analysis", state: "running" }]);
    expect(analysisTileState({ kind: "loading" })).toBe("unknown");
    expect(analysisTileState({ kind: "unavailable" })).toBe("unknown");
    expect(analysisTileState({ kind: "unreachable" })).toBe("unknown");
    expect(analysisTileState(PROBLEM)).toBe("unknown");
    expect(analysisTileState({ kind: "ok", data: running, stale: STALE })).toBe("unknown");

    const unknownComp = analysisStatusOf(0, [
      { id: "birdnet", kind: "analysis", state: "unknown" },
    ]);
    expect(analysisTileState({ kind: "ok", data: unknownComp })).toBe("unknown");

    const futureState = analysisStatusOf(0, [{ id: "birdnet", kind: "analysis", state: "paused" }]);
    expect(analysisTileState({ kind: "ok", data: futureState })).toBe("unknown");

    const noComponents = analysisStatusOf(0, [{ id: "api", kind: "api", state: "running" }]);
    expect(analysisTileState({ kind: "ok", data: noComponents })).toBe("unknown");
  });
});
