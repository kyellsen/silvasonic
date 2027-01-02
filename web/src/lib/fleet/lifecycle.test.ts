import { afterEach, describe, expect, it, vi } from "vitest";
import type { ApiResult, Schemas } from "#lib/api/client.ts";
import type { FleetSchemas } from "#lib/api/fleet.ts";
import type { Problem } from "#lib/api/problem.ts";
import { i18n } from "#lib/i18n/locale.svelte.ts";
import {
  canCreateStationToken,
  canDeliverStation,
  canRetireStation,
  deliveryWarnings,
  deliveryWarningText,
  lifecycleActionError,
  unreportedDetailNotice,
  updateFleetStationLifecycle,
} from "./lifecycle.ts";

type FleetStation = FleetSchemas["FleetStation"];

function makeInfo(overrides: Partial<Schemas["Info"]> = {}): Schemas["Info"] {
  return {
    api_version: "1.0.0-draft.1",
    software_version: "0.11.0",
    setup_required: false,
    auth_methods: [],
    capabilities: ["fleet"],
    writes_enabled: true,
    ...overrides,
  };
}

function makeSession(role: Schemas["Role"]): Schemas["Session"] {
  return {
    id: "01a24799-0000-7000-8000-000000000001",
    user: {
      id: "01a24799-0000-7000-8000-000000000002",
      username: `fleet-${role}`,
      display_name: null,
      role,
      active: true,
      language: "en",
      totp_enabled: false,
      created_at: "2026-12-01T10:00:00Z",
      last_login_at: "2026-12-05T10:00:00Z",
    },
    auth_method: "password",
    created_at: "2026-12-05T09:00:00Z",
    last_used_at: "2026-12-05T18:00:00Z",
    expires_at: "2026-12-19T09:00:00Z",
    current: true,
    client: { user_agent: null, ip: null },
  };
}

function makeStation(overrides: Partial<FleetStation> = {}): FleetStation {
  return {
    id: "01a24760-5b2e-7c41-9e0a-3f6d2c8b1a07",
    name: "Heide 01",
    state: "ok",
    lifecycle: "prepared",
    first_report_at: "2026-12-05T10:00:00Z",
    last_report_at: "2026-12-05T10:30:00Z",
    silent_since: null,
    clock_offset_s: 0.2,
    alerts: { critical_count: 0, warning_count: 0 },
    report: {
      id: "01a24790-1c3d-7e5f-8a9b-0c1d2e3f4a5b",
      sent_at: "2026-12-05T10:30:00Z",
      dropped_count: 0,
      station: {
        id: "01a24760-5b2e-7c41-9e0a-3f6d2c8b1a07",
        name: "Heide 01",
        timezone: "UTC",
        language: "en",
        software: { version: "0.11.0", api_version: "1.0.0-draft.1" },
        created_at: "2026-12-05T09:00:00Z",
      },
      status: {
        state: "ok",
        time: "2026-12-05T10:30:00Z",
        clock: { synced: true },
        uptime_s: 600,
        recording: {
          recording_count: 2,
          expected_count: 2,
          last_segment_at: "2026-12-05T10:29:50Z",
        },
        alerts: { critical_count: 0, warning_count: 0 },
        components: [],
      },
      microphones: [],
      storage: null,
      detection_timeline: null,
      alerts: [],
    },
    ...overrides,
  } as FleetStation;
}

function problemResult(
  problem: Partial<Problem> & { code: string; status: number },
): ApiResult<unknown> {
  return {
    kind: "problem",
    problem: {
      title: "Error",
      detail: null,
      request_id: null,
      extra: {},
      ...problem,
    },
    response: new Response(null, { status: problem.status }),
  };
}

describe("canDeliverStation and canRetireStation", () => {
  it("gates deliver to prepared stations and retire to non-retired stations for admins only", () => {
    const adminInfo = makeInfo({ auth_methods: ["password"], writes_enabled: true });
    const admin = makeSession("admin");
    const operator = makeSession("operator");
    const prepared = makeStation({ lifecycle: "prepared" });
    const delivered = makeStation({ lifecycle: "delivered" });
    const reporting = makeStation({ lifecycle: "reporting" });
    const retired = makeStation({ lifecycle: "retired" });
    const future = makeStation({ lifecycle: "staging" as FleetStation["lifecycle"] });

    expect(canDeliverStation(prepared, admin, adminInfo)).toBe(true);
    expect(canDeliverStation(prepared, operator, adminInfo)).toBe(false);
    expect(canDeliverStation(delivered, admin, adminInfo)).toBe(false);
    expect(canDeliverStation(reporting, admin, adminInfo)).toBe(false);
    expect(canDeliverStation(retired, admin, adminInfo)).toBe(false);

    expect(canRetireStation(prepared, admin, adminInfo)).toBe(true);
    expect(canRetireStation(delivered, admin, adminInfo)).toBe(true);
    expect(canRetireStation(reporting, admin, adminInfo)).toBe(true);
    expect(canRetireStation(future, admin, adminInfo)).toBe(true);
    expect(canRetireStation(retired, admin, adminInfo)).toBe(false);
    expect(canRetireStation(reporting, operator, adminInfo)).toBe(false);
    expect(canRetireStation(reporting, null, makeInfo({ writes_enabled: false }))).toBe(false);
  });
});

describe("deliveryWarnings", () => {
  it("returns no warnings for a healthy bench station that reported with all expected microphones", () => {
    expect(deliveryWarnings(makeStation())).toEqual([]);
  });

  it("warns when a bench station has never reported", () => {
    const unreported = makeStation({
      state: "pending",
      first_report_at: null,
      last_report_at: null,
      report: null,
    });
    const warnings = deliveryWarnings(unreported);
    expect(warnings).toEqual([{ kind: "never_reported" }]);
    expect(deliveryWarningText(warnings[0] as never)).toContain("never reported");
  });

  it("warns when not all expected microphones record and when critical alerts are open", () => {
    const base = makeStation();
    if (!base.report?.status) throw new Error("expected report and status");
    const troubled = makeStation({
      alerts: { critical_count: 2, warning_count: 0 },
      report: {
        ...base.report,
        status: {
          ...base.report.status,
          recording: {
            recording_count: 1,
            expected_count: 2,
            last_segment_at: "2026-12-05T10:29:50Z",
          },
        },
      },
    });
    const warnings = deliveryWarnings(troubled);
    expect(warnings).toEqual([
      { kind: "microphones_not_recording", recording: 1, expected: 2 },
      { kind: "open_critical_alert", count: 2 },
    ]);
    expect(deliveryWarningText(warnings[0] as never)).toContain("1 of 2");
    expect(deliveryWarningText(warnings[1] as never)).toContain("2");
  });

  it("warns when a bench report carries neither status.recording nor microphones (L6)", () => {
    const base = makeStation();
    if (!base.report) throw new Error("expected report");
    const unknownMics = makeStation({
      report: {
        ...base.report,
        status: null,
        microphones: null,
      },
    });
    const warnings = deliveryWarnings(unknownMics);
    expect(warnings).toEqual([{ kind: "microphones_unknown" }]);
    const first = warnings[0];
    if (!first) throw new Error("expected warning");
    expect(deliveryWarningText(first).toLowerCase()).toContain("microphones");
  });

  it("warns before handover when a bench station is missing a microphone (mic2 R5)", () => {
    const base = makeStation();
    if (!base.report?.status) throw new Error("expected report and status");
    const missingOne = makeStation({
      state: "degraded",
      degraded_reasons: ["microphone_missing"],
      report: {
        ...base.report,
        status: {
          ...base.report.status,
          state: "degraded",
          recording: {
            recording_count: 0,
            expected_count: 0,
            missing_count: 1,
            last_segment_at: null,
          },
        },
      },
    });
    const warnings = deliveryWarnings(missingOne);
    expect(warnings).toEqual([{ kind: "microphone_missing", count: 1 }]);
    const previous = i18n.locale;
    try {
      i18n.locale = "en";
      expect(deliveryWarningText(warnings[0] as never)).toContain("Microphone missing");
      i18n.locale = "de";
      expect(deliveryWarningText(warnings[0] as never)).toContain("Mikrofon fehlt");
      i18n.locale = "en";
      expect(deliveryWarningText({ kind: "microphone_missing", count: 2 })).toContain(
        "2 microphones missing",
      );
    } finally {
      i18n.locale = previous;
    }
  });

  it("warns when a known enrolled microphone is disconnected or listed mics do not record (L4)", () => {
    const base = makeStation();
    if (!base.report?.status) throw new Error("expected report and status");

    const unplugged = makeStation({
      state: "degraded",
      degraded_reasons: ["microphone_not_connected"],
      report: {
        ...base.report,
        status: {
          ...base.report.status,
          state: "degraded",
          recording: {
            recording_count: 0,
            expected_count: 0,
            missing_count: 0,
            last_segment_at: null,
          },
        },
        microphones: [
          {
            id: "01900000-0000-7000-8000-000000000011",
            name: "Bench Mic",
            enabled: true,
            enrollment_state: "enrolled",
            connection_state: "disconnected",
            recording: { state: "stopped", last_segment_at: null },
          } as never,
        ],
      },
    });
    const unpluggedWarnings = deliveryWarnings(unplugged);
    expect(unpluggedWarnings).toEqual([
      { kind: "microphones_not_recording", recording: 0, expected: 1 },
    ]);

    const pendingOnly = makeStation({
      state: "degraded",
      report: {
        ...base.report,
        status: {
          ...base.report.status,
          state: "degraded",
          recording: {
            recording_count: 0,
            expected_count: 0,
            missing_count: 0,
            last_segment_at: null,
          },
        },
        microphones: [
          {
            id: "01900000-0000-7000-8000-000000000012",
            name: "Pending Mic",
            enabled: true,
            enrollment_state: "pending",
            connection_state: "connected",
            recording: { state: "stopped", last_segment_at: null },
          } as never,
        ],
      },
    });
    expect(deliveryWarnings(pendingOnly)).toEqual([{ kind: "none_recording" }]);

    const switchedOffOnly = makeStation({
      state: "degraded",
      report: {
        ...base.report,
        status: {
          ...base.report.status,
          state: "degraded",
          recording: {
            recording_count: 0,
            expected_count: 0,
            missing_count: 0,
            last_segment_at: null,
          },
        },
        microphones: [
          {
            id: "01900000-0000-7000-8000-000000000013",
            name: "Off Mic",
            enabled: false,
            enrollment_state: "enrolled",
            connection_state: "connected",
            recording: { state: "stopped", last_segment_at: null },
          } as never,
        ],
      },
    });
    expect(deliveryWarnings(switchedOffOnly)).toEqual([{ kind: "none_recording" }]);

    const unreportedListZero = makeStation({
      state: "degraded",
      report: {
        ...base.report,
        status: {
          ...base.report.status,
          state: "degraded",
          recording: {
            recording_count: 0,
            expected_count: 0,
            missing_count: 0,
            last_segment_at: null,
          },
        },
        microphones: null,
      },
    });
    expect(deliveryWarnings(unreportedListZero)).toEqual([{ kind: "none_recording" }]);

    const previous = i18n.locale;
    try {
      i18n.locale = "en";
      expect(deliveryWarningText({ kind: "none_recording" })).toBe(
        "No microphone is recording on this station.",
      );
      i18n.locale = "de";
      expect(deliveryWarningText({ kind: "none_recording" })).toBe(
        "Auf dieser Station nimmt kein Mikrofon auf.",
      );
    } finally {
      i18n.locale = previous;
    }
  });

  it("omits none_recording for zero-microphone stations and keeps legacy reports without missing_count as on main", () => {
    const base = makeStation();
    if (!base.report?.status) throw new Error("expected report and status");

    // Meant to run without any microphone: missing_count 0, expected 0, empty list.
    const zeroExpected = makeStation({
      state: "degraded",
      report: {
        ...base.report,
        status: {
          ...base.report.status,
          state: "degraded",
          recording: {
            recording_count: 0,
            expected_count: 0,
            missing_count: 0,
            last_segment_at: null,
          },
        },
        microphones: [],
      },
    });
    expect(deliveryWarnings(zeroExpected)).toEqual([]);

    // Legacy report without missing_count behaves as on main.
    const legacyZero = makeStation({
      state: "degraded",
      report: {
        ...base.report,
        status: {
          ...base.report.status,
          state: "degraded",
          recording: {
            recording_count: 0,
            expected_count: 0,
            last_segment_at: null,
          },
        },
        microphones: [],
      },
    });
    expect(deliveryWarnings(legacyZero)).toEqual([]);

    const legacyDisconnected = makeStation({
      state: "degraded",
      report: {
        ...base.report,
        status: {
          ...base.report.status,
          state: "degraded",
          recording: {
            recording_count: 0,
            expected_count: 0,
            last_segment_at: null,
          },
        },
        microphones: [
          {
            id: "01900000-0000-7000-8000-000000000014",
            name: "Legacy Unplugged",
            enabled: true,
            enrollment_state: "enrolled",
            connection_state: "disconnected",
            recording: { state: "stopped", last_segment_at: null },
          } as never,
        ],
      },
    });
    expect(deliveryWarnings(legacyDisconnected)).toEqual([]);
  });
});

describe("unreportedDetailNotice (L2/R8) and canCreateStationToken (R12)", () => {
  it("never tells a retired unreported station to wait for a first report", () => {
    const retiredUnreported = makeStation({
      lifecycle: "retired",
      state: "pending",
      first_report_at: null,
      last_report_at: null,
      report: null,
    });
    const preparedUnreported = makeStation({
      lifecycle: "prepared",
      state: "pending",
      first_report_at: null,
      last_report_at: null,
      report: null,
    });

    const retiredText = unreportedDetailNotice(retiredUnreported);
    expect(retiredText).toBeTruthy();
    expect(retiredText?.toLowerCase()).toContain("retired");
    expect(retiredText?.toLowerCase()).not.toContain("once the first report arrives");

    const preparedText = unreportedDetailNotice(preparedUnreported);
    expect(preparedText).toContain("once the first report arrives");

    expect(unreportedDetailNotice(makeStation())).toBeNull();
  });

  it("forbids creating tokens for retired stations only", () => {
    expect(canCreateStationToken({ lifecycle: "retired" })).toBe(false);
    expect(canCreateStationToken({ lifecycle: "prepared" })).toBe(true);
    expect(canCreateStationToken({ lifecycle: "delivered" })).toBe(true);
    expect(canCreateStationToken({ lifecycle: "reporting" })).toBe(true);
    expect(canCreateStationToken({ lifecycle: undefined })).toBe(true);
  });
});

describe("lifecycleActionError and updateFleetStationLifecycle", () => {
  const originalLocale = i18n.locale;

  afterEach(() => {
    i18n.locale = originalLocale;
  });

  it("words the five-minute refusal in English and German without leaking server detail", () => {
    const refusal = problemResult({
      status: 409,
      code: "station_recently_reported",
      title: "Conflict",
      detail: "A station that reported within the last five minutes cannot be marked delivered.",
    });

    i18n.locale = "en";
    const en = lifecycleActionError(refusal, "delivered");
    expect(en?.toLowerCase()).toContain("switch the station off");
    expect(en?.toLowerCase()).toContain("five minutes");

    i18n.locale = "de";
    const de = lifecycleActionError(refusal, "delivered");
    expect(de?.toLowerCase()).toContain("ausschalten");
    expect(de?.toLowerCase()).toContain("fünf minuten");
    expect(de).not.toContain("cannot be marked delivered");
  });

  it("maps 403, 404, 409, writes_disabled, and unreachable through the shared refusal wording", () => {
    i18n.locale = "en";
    expect(
      lifecycleActionError(
        { kind: "ok", data: makeStation(), response: new Response(null) },
        "delivered",
      ),
    ).toBeNull();
    expect(lifecycleActionError({ kind: "unreachable" }, "retired")).toBe(
      "The fleet server does not answer.",
    );
    expect(
      lifecycleActionError(
        problemResult({ status: 403, code: "csrf_rejected", title: "Forbidden" }),
        "retired",
      ),
    ).toBe("The fleet server refused the request; reloading the page helps.");
    expect(
      lifecycleActionError(
        problemResult({ status: 403, code: "forbidden", title: "Forbidden" }),
        "delivered",
      ),
    ).toBe("This account may not do that on the fleet server.");
    expect(
      lifecycleActionError(
        problemResult({ status: 403, code: "writes_disabled", title: "Forbidden" }),
        "retired",
      ),
    ).toBe("The fleet server does not accept changes right now.");
    expect(
      lifecycleActionError(
        problemResult({ status: 404, code: "not_found", title: "Not Found" }),
        "delivered",
      ),
    ).toBe("This station is no longer on the fleet server.");
    expect(
      lifecycleActionError(
        problemResult({ status: 409, code: "station_retired", title: "Conflict" }),
        "delivered",
      ),
    ).toContain("already retired");
    expect(
      lifecycleActionError(
        problemResult({ status: 409, code: "invalid_transition", title: "Conflict" }),
        "retired",
      ),
    ).toBeTruthy();
  });

  it("calls PATCH /stations/{station_id} with the target lifecycle", async () => {
    const updated = makeStation({ lifecycle: "delivered" });
    const PATCH = vi.fn().mockResolvedValue({
      data: updated,
      response: new Response(null, { status: 200 }),
    });
    const result = await updateFleetStationLifecycle(updated.id, "delivered", {
      PATCH: PATCH as never,
    });
    expect(PATCH).toHaveBeenCalledWith("/stations/{station_id}", {
      params: { path: { station_id: updated.id } },
      body: { lifecycle: "delivered" },
    });
    expect(result.kind).toBe("ok");
  });
});
