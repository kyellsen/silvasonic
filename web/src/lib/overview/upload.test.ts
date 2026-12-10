import { describe, expect, it } from "vitest";
import type { Schemas } from "#lib/api/client.ts";
import { uploadTileText } from "./upload.ts";

const NOW = new Date("2026-12-05T18:50:00Z");
const HALF_HOUR_AGO = "2026-12-05T18:20:00Z";

function syncStatus(overrides: Partial<Schemas["SyncStatus"]> = {}): Schemas["SyncStatus"] {
  return {
    enabled: true,
    configured: true,
    target_state: "set",
    state: "idle",
    pending_count: 0,
    pending_bytes: 0,
    last_success_at: HALF_HOUR_AGO,
    last_connection_error_at: null,
    last_error: null,
    target: null,
    archive: {
      phase: "none",
      budget_bytes: null,
      used_bytes: 0,
      allowance_bytes: null,
      budget_start: null,
      budget_end: null,
      exhausted_on: null,
    },
    ...overrides,
  };
}

describe("uploadTileText", () => {
  it("says up to date only when idle with an empty queue", () => {
    const view = uploadTileText(
      syncStatus({ target_state: "set", state: "idle", pending_count: 0 }),
      { locale: "en", now: NOW, stale: false },
    );
    expect(view).toEqual({
      value: "0",
      badge: "Up to date",
      detail: "Up to date",
      lastSuccess: "Last success: 30 min. ago",
    });
  });

  it("never says up to date while files wait in idle state, and reports last success", () => {
    const view = uploadTileText(
      syncStatus({ target_state: "set", state: "idle", pending_count: 12 }),
      { locale: "en", now: NOW, stale: false },
    );
    expect(view).toEqual({
      value: "12",
      badge: "Waiting",
      detail: "In the queue · Waiting",
      lastSuccess: "Last success: 30 min. ago",
    });
    expect(view.badge).not.toContain("Up to date");
    expect(view.detail).not.toContain("Up to date");
  });

  it("describes uploading, waiting_for_window and failing with and without a queue", () => {
    expect(
      uploadTileText(syncStatus({ state: "uploading", pending_count: 12 }), {
        locale: "en",
        now: NOW,
        stale: false,
      }),
    ).toMatchObject({
      value: "12",
      badge: "Uploading",
      detail: "In the queue · Uploading",
    });

    expect(
      uploadTileText(syncStatus({ state: "uploading", pending_count: 0 }), {
        locale: "en",
        now: NOW,
        stale: false,
      }),
    ).toMatchObject({
      value: "0",
      badge: "Uploading",
      detail: "Uploading",
    });

    expect(
      uploadTileText(syncStatus({ state: "waiting_for_window", pending_count: 12 }), {
        locale: "en",
        now: NOW,
        stale: false,
      }),
    ).toMatchObject({
      value: "12",
      badge: "Upload window",
      detail: "In the queue · Waiting for the upload window",
    });

    expect(
      uploadTileText(syncStatus({ state: "waiting_for_window", pending_count: 0 }), {
        locale: "en",
        now: NOW,
        stale: false,
      }),
    ).toMatchObject({
      value: "0",
      badge: "Upload window",
      detail: "Waiting for the upload window",
    });

    expect(
      uploadTileText(syncStatus({ state: "failing", pending_count: 12 }), {
        locale: "en",
        now: NOW,
        stale: false,
      }),
    ).toMatchObject({
      value: "12",
      badge: "Failing",
      detail: "In the queue · Failing",
    });

    expect(
      uploadTileText(syncStatus({ state: "failing", pending_count: 0 }), {
        locale: "en",
        now: NOW,
        stale: false,
      }),
    ).toMatchObject({
      value: "0",
      badge: "Failing",
      detail: "Failing",
    });
  });

  it("handles disabled, unconfigured and failing without a target (pending_count null)", () => {
    expect(
      uploadTileText(
        syncStatus({
          enabled: false,
          configured: false,
          target_state: "off",
          state: "disabled",
          pending_count: null,
          last_success_at: null,
        }),
        { locale: "en", now: NOW, stale: false },
      ),
    ).toEqual({
      value: "Switched off",
      badge: "Switched off",
      detail: null,
      lastSuccess: null,
    });

    expect(
      uploadTileText(
        syncStatus({
          enabled: true,
          configured: false,
          target_state: "no_target",
          state: "unconfigured",
          pending_count: null,
          last_success_at: null,
        }),
        { locale: "en", now: NOW, stale: false },
      ),
    ).toEqual({
      value: "No target set up",
      badge: "No target set up",
      detail: null,
      lastSuccess: null,
    });

    expect(
      uploadTileText(
        syncStatus({
          enabled: true,
          configured: false,
          target_state: "no_target",
          state: "failing",
          pending_count: null,
          last_success_at: null,
        }),
        { locale: "en", now: NOW, stale: false },
      ),
    ).toEqual({
      value: "Failing",
      badge: "Failing",
      detail: null,
      lastSuccess: null,
    });
  });

  it("handles open-enum and defensive combinations without ever falsely claiming up to date", () => {
    const states: string[] = [
      "disabled",
      "unconfigured",
      "idle",
      "uploading",
      "waiting_for_window",
      "failing",
      "throttled",
    ];
    const targetStates: Schemas["SyncStatus"]["target_state"][] = ["off", "no_target", "set"];
    const counts: (number | null)[] = [null, 0, 1, 12];

    for (const target_state of targetStates) {
      for (const state of states) {
        for (const pending_count of counts) {
          const view = uploadTileText(
            syncStatus({
              target_state,
              state: state as Schemas["SyncStatus"]["state"],
              pending_count,
            }),
            { locale: "en", now: NOW, stale: false },
          );
          const isUpToDateCase = target_state === "set" && state === "idle" && pending_count === 0;
          const allText = `${view.value} ${view.badge} ${view.detail ?? ""}`;
          if (isUpToDateCase) {
            expect(allText).toContain("Up to date");
          } else {
            expect(allText).not.toContain("Up to date");
          }
          if (pending_count !== null && pending_count > 0) {
            expect(view.detail).toContain("In the queue");
          }
          if (pending_count === null) {
            expect(view.detail).toBeNull();
          }
        }
      }
    }
  });

  it("marks stale data as last reported and not current", () => {
    const queued = uploadTileText(syncStatus({ state: "idle", pending_count: 5 }), {
      locale: "en",
      now: NOW,
      stale: true,
    });
    expect(queued.badge).toBe("Not current");
    expect(queued.detail).toBe("Last reported: In the queue · Waiting");

    const disabled = uploadTileText(
      syncStatus({ target_state: "off", state: "disabled", pending_count: null }),
      { locale: "en", now: NOW, stale: true },
    );
    expect(disabled.badge).toBe("Not current");
    expect(disabled.detail).toBe("Last reported: Upload");
  });
});
