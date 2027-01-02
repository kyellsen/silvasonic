import { render } from "svelte/server";
import { describe, expect, it } from "vitest";
import type { ApiResult } from "#lib/api/client.ts";
import type { FleetSchemas } from "#lib/api/fleet.ts";
import type { QueryState } from "#lib/api/query.svelte.ts";
import { i18n } from "#lib/i18n/locale.svelte.ts";
import StationCard from "./StationCard.svelte";
import {
  BENCH_IDLE_MS,
  benchStateTone,
  byConcern,
  byDisplayName,
  byPreparedAge,
  clockInfo,
  countLifecycles,
  countSingleLifecycle,
  degradedReasonLabels,
  detectionsToday,
  droppedReportsCount,
  droppedReportsTone,
  fetchStationPages,
  fieldEmptyKind,
  formatBenchFacts,
  formatClockSummary,
  formatSlotSummary,
  heldItemsOf,
  isBenchIdle,
  isFieldLifecycle,
  isHistoricalDetail,
  isUnknownLifecycle,
  microphoneNameIn,
  missingMicrophonesCount,
  nextLifecycleCounts,
  type StationListSnapshot,
  softwareVersionOf,
  stateTone,
  stationCardDataState,
  stationCardTone,
  stationNamesOf,
  stationsCutText,
  viewQueryState,
  zoneOf,
} from "./stations.ts";

type FleetStation = FleetSchemas["FleetStation"];

function station(
  name: string,
  state: string,
  report: Partial<NonNullable<FleetStation["report"]>> = {},
  extra: Partial<FleetStation> = {},
) {
  return {
    name,
    state,
    clock_offset_s: 0.4,
    ...extra,
    report: {
      station: { timezone: "Europe/Berlin" },
      status: { clock: { synced: true } },
      microphones: null,
      detection_timeline: null,
      ...report,
    },
  } as unknown as FleetStation;
}

describe("the Console's stations", () => {
  it("list the one out of contact first and the ones in order last", () => {
    const sorted = [
      station("Wiese", "ok"),
      station("Garten", "ok"),
      station("Hecke", "degraded"),
      station("Teich", "silent"),
      station("Wald", "error"),
    ].toSorted(byConcern);
    expect(sorted.map((item) => item.name)).toEqual(["Teich", "Wald", "Hecke", "Garten", "Wiese"]);
  });

  it("show being out of contact as gravely as a fault", () => {
    expect(stateTone("ok")).toBe("success");
    expect(stateTone("degraded")).toBe("warning");
    expect(stateTone("error")).toBe("danger");
    expect(stateTone("silent")).toBe("danger");
    expect(stateTone("rebooting")).toBe("unknown");
  });

  it("tell times in the timeline's zone, then the station's, else in none", () => {
    const timeline = { bucket: "day", timezone: "Europe/Vienna", items: [] };
    expect(zoneOf(station("A", "ok", { detection_timeline: timeline } as never))).toBe(
      "Europe/Vienna",
    );
    expect(zoneOf(station("B", "ok"))).toBe("Europe/Berlin");
    expect(zoneOf(station("C", "ok", { station: { timezone: null } } as never))).toBeNull();
  });

  it("pass over a zone the browser does not know instead of failing on it", () => {
    const timeline = { bucket: "day", timezone: "Not/AZone", items: [] };
    expect(zoneOf(station("A", "ok", { detection_timeline: timeline } as never))).toBe(
      "Europe/Berlin",
    );
    expect(zoneOf(station("B", "ok", { station: { timezone: "Not/AZone" } } as never))).toBeNull();
  });

  it("find a microphone's name in any station's last report", () => {
    const microphones = [{ id: "m1", name: "UltraMic" }];
    const stations = [station("A", "ok"), station("B", "ok", { microphones } as never)];
    expect(microphoneNameIn(stations, "m1")).toBe("UltraMic");
    expect(microphoneNameIn(stations, "m2")).toBeNull();
  });

  it("summarises the station clock from sync status and arrival offset", () => {
    expect(clockInfo(station("A", "ok"))).toEqual({ synced: true, offsetS: 0.4, off: false });
    expect(formatClockSummary(station("A", "ok"), "en")).toBe("Synchronised");

    const unsynced = station("B", "degraded", { status: { clock: { synced: false } } } as never);
    expect(formatClockSummary(unsynced, "en")).toBe("Not synchronised");

    const drifted = station("C", "degraded", {}, { clock_offset_s: -95.4 });
    expect(clockInfo(drifted).off).toBe(true);
    expect(formatClockSummary(drifted, "en")).toBe("Off by 95 s");

    const atLimit = station("C2", "ok", {}, { clock_offset_s: 30 });
    expect(clockInfo(atLimit).off).toBe(false);
    expect(formatClockSummary(atLimit, "en")).toBe("Synchronised");

    const unknownSyncWithinLimit = station("D1", "degraded", { status: null } as never, {
      clock_offset_s: 0.4,
    });
    expect(formatClockSummary(unknownSyncWithinLimit, "en")).toBeNull();

    const unknownSyncDrifted = station("D2", "degraded", { status: null } as never, {
      clock_offset_s: 45,
    });
    expect(formatClockSummary(unknownSyncDrifted, "en")).toBe("Off by 45 s");

    const unknown = station("D", "degraded", { status: null } as never, { clock_offset_s: null });
    expect(formatClockSummary(unknown, "en")).toBeNull();
  });

  it("reads today's detections in the station's time zone", () => {
    const now = new Date("2027-01-01T23:30:00Z"); // 2027-01-02 00:30 in Europe/Berlin
    const timeline = {
      bucket: "day",
      timezone: "Europe/Berlin",
      items: [
        { start: "2026-12-31T23:00:00Z", detection_count: 120, species_count: 11 }, // Jan 1 Berlin
        { start: "2027-01-01T23:00:00Z", detection_count: 42, species_count: 7 }, // Jan 2 Berlin
      ],
    };
    const s = station("A", "ok", { detection_timeline: timeline } as never);
    expect(detectionsToday(s, now)).toEqual({ detections: 42, species: 7 });
    expect(detectionsToday(station("B", "ok"), now)).toBeNull();
    expect(
      detectionsToday(
        station("C", "ok", {
          detection_timeline: { bucket: "day", timezone: "Europe/Berlin", items: [] },
        } as never),
        now,
      ),
    ).toEqual({ detections: 0, species: 0 });
  });

  it("reads the station software version and dropped report count with warning tone on trouble", () => {
    const clean = station("A", "ok", {
      station: { timezone: "Europe/Berlin", software: { version: "0.11.0", api_version: "1.0.0" } },
      dropped_count: 0,
    } as never);
    expect(softwareVersionOf(clean)).toBe("0.11.0");
    expect(droppedReportsCount(clean)).toBe(0);
    expect(droppedReportsTone(0)).toBeNull();
    expect(droppedReportsTone(0, true)).toBeNull();

    const troubled = station("B", "degraded", {
      station: { timezone: "Europe/Berlin", software: { version: "0.10.2", api_version: "1.0.0" } },
      dropped_count: 4,
    } as never);
    expect(softwareVersionOf(troubled)).toBe("0.10.2");
    expect(droppedReportsCount(troubled)).toBe(4);
    expect(droppedReportsTone(4)).toBe("warning");
    expect(droppedReportsTone(4, true)).toBe("unknown");

    const missing = station("C", "ok", {
      station: { timezone: "Europe/Berlin", software: { version: "", api_version: "1.0.0" } },
      dropped_count: -2,
    } as never);
    expect(softwareVersionOf(missing)).toBeNull();
    expect(droppedReportsCount(missing)).toBe(0);
  });

  it("classifies field and unknown lifecycles cleanly", () => {
    expect(isFieldLifecycle("reporting")).toBe(true);
    expect(isFieldLifecycle(undefined)).toBe(true);
    expect(isFieldLifecycle(null)).toBe(true);
    expect(isFieldLifecycle("staging")).toBe(true);
    expect(isFieldLifecycle("prepared")).toBe(false);
    expect(isFieldLifecycle("delivered")).toBe(false);
    expect(isFieldLifecycle("retired")).toBe(false);

    expect(isUnknownLifecycle("staging")).toBe(true);
    expect(isUnknownLifecycle("reporting")).toBe(false);
    expect(isUnknownLifecycle("prepared")).toBe(false);
    expect(isUnknownLifecycle("delivered")).toBe(false);
    expect(isUnknownLifecycle("retired")).toBe(false);
    expect(isUnknownLifecycle(undefined)).toBe(false);
  });

  it("orders bench stations oldest-registered first and delivered/retired by display name", () => {
    const oldest = station(
      "B",
      "pending",
      {},
      {
        id: "id-1",
        lifecycle: "prepared",
        prepared_at: "2026-12-01T08:00:00Z",
      },
    );
    const middle = station(
      "A",
      "ok",
      {},
      {
        id: "id-2",
        lifecycle: "prepared",
        prepared_at: "2026-12-03T08:00:00Z",
      },
    );
    const unrecorded = station(
      "C",
      "ok",
      {},
      {
        id: "id-3",
        lifecycle: "prepared",
        prepared_at: null,
        first_report_at: null,
      },
    );
    expect([middle, unrecorded, oldest].toSorted(byPreparedAge).map((s) => s.id)).toEqual([
      "id-1",
      "id-2",
      "id-3",
    ]);

    const d1 = station(
      "Silvasonic Station",
      "ok",
      {},
      {
        id: "d-1",
        lifecycle: "delivered",
        registered_name: "Moor 02",
      },
    );
    const d2 = station(
      "Silvasonic Station",
      "ok",
      {},
      {
        id: "d-2",
        lifecycle: "delivered",
        registered_name: "Heide 01",
      },
    );
    expect([d1, d2].toSorted(byDisplayName).map((s) => s.id)).toEqual(["d-2", "d-1"]);
  });

  it("shows registered name first on prepared and delivered stations when names differ", () => {
    expect(
      stationNamesOf({
        name: "Silvasonic Station",
        registered_name: "Heide 04",
        lifecycle: "prepared",
      }),
    ).toEqual({ primary: "Heide 04", secondary: "Silvasonic Station", secondaryKind: "reported" });

    expect(
      stationNamesOf({
        name: "Silvasonic Station",
        registered_name: "Heide 04",
        lifecycle: "delivered",
      }),
    ).toEqual({ primary: "Heide 04", secondary: "Silvasonic Station", secondaryKind: "reported" });

    expect(
      stationNamesOf({
        name: "Heide 04 Nord",
        registered_name: "Heide 04",
        lifecycle: "reporting",
      }),
    ).toEqual({ primary: "Heide 04 Nord", secondary: "Heide 04", secondaryKind: "registered" });

    expect(
      stationNamesOf({
        name: "Heide 04",
        registered_name: "Heide 04",
        lifecycle: "prepared",
      }),
    ).toEqual({ primary: "Heide 04", secondary: null, secondaryKind: null });

    expect(
      stationNamesOf({
        name: "Garten Nord",
        registered_name: null,
        lifecycle: "reporting",
      }),
    ).toEqual({ primary: "Garten Nord", secondary: null, secondaryKind: null });
  });

  it("never gives a bench station the alarm colour for silence and marks switched-off bench devices idle (L4)", () => {
    const now = new Date("2026-12-05T18:50:00Z");
    const activeBench = station(
      "A",
      "ok",
      {},
      {
        lifecycle: "prepared",
        last_report_at: "2026-12-05T18:48:00Z",
      },
    );
    const switchedOffBench = station(
      "B",
      "ok",
      {},
      {
        lifecycle: "prepared",
        last_report_at: "2026-11-14T18:50:00Z",
      },
    );
    const unreportedBench = station(
      "C",
      "pending",
      {},
      {
        lifecycle: "prepared",
        last_report_at: null,
        report: null,
      },
    );
    const fieldOld = station(
      "D",
      "silent",
      {},
      {
        lifecycle: "reporting",
        last_report_at: "2026-11-14T18:50:00Z",
      },
    );

    expect(BENCH_IDLE_MS).toBe(15 * 60 * 1000);
    expect(isBenchIdle(activeBench, now)).toBe(false);
    expect(isBenchIdle(switchedOffBench, now)).toBe(true);
    expect(isBenchIdle(unreportedBench, now)).toBe(false);
    expect(isBenchIdle(fieldOld, now)).toBe(false);

    expect(benchStateTone("silent")).toBe("unknown");
    expect(benchStateTone("pending")).toBe("unknown");
    expect(benchStateTone("ok")).toBe("success");
    expect(benchStateTone("ok", false, true)).toBe("unknown");
    expect(benchStateTone("error", false, true)).toBe("unknown");
    expect(benchStateTone("degraded")).toBe("warning");
    expect(benchStateTone("error")).toBe("danger");
    expect(benchStateTone("ok", true)).toBe("unknown");
  });

  it("formats an A/B slot summary when present on the report", () => {
    const accepted = station("A", "ok", {
      station: {
        timezone: "UTC",
        software: {
          version: "0.11.0",
          api_version: "1.0.0",
          slot: { booted: "b", accepted: true },
        },
      },
    } as never);
    const pending = station("B", "ok", {
      station: {
        timezone: "UTC",
        software: {
          version: "0.11.0",
          api_version: "1.0.0",
          slot: { booted: "a", accepted: false },
        },
      },
    } as never);
    expect(formatSlotSummary(accepted)).toBe("b · Accepted");
    expect(formatSlotSummary(pending)).toBe("a · Not accepted");
    expect(formatSlotSummary(station("C", "ok"))).toBeNull();
  });

  it("follows next_cursor across pages up to a fixed cap and flags truncation via next_cursor", async () => {
    const mkPage = (
      items: FleetStation[],
      next_cursor: string | null,
    ): ApiResult<FleetSchemas["FleetStationPage"]> => ({
      kind: "ok",
      data: { items, next_cursor },
      response: new Response(null),
    });

    const s1 = station("A", "ok", {}, { id: "s1", lifecycle: "reporting" });
    const s2 = station("B", "ok", {}, { id: "s2", lifecycle: "retired" });
    const s3 = station("C", "ok", {}, { id: "s3", lifecycle: "reporting" });
    const cursors: Array<string | undefined> = [];

    const all = await fetchStationPages(
      async (cursor) => {
        cursors.push(cursor);
        if (!cursor) return mkPage([s1, s2], "p2");
        return mkPage([s2, s3], null);
      },
      new AbortController().signal,
      5,
    );
    expect(cursors).toEqual([undefined, "p2"]);
    expect(all.kind).toBe("ok");
    if (all.kind === "ok") {
      expect(all.data.items.map((s) => s.id)).toEqual(["s1", "s2", "s3"]);
      expect(all.data.next_cursor).toBeNull();
    }

    // Hits upper page bound -> stops and keeps non-null next_cursor so the cut note appears.
    let calls = 0;
    const capped = await fetchStationPages(
      async () => {
        calls += 1;
        return mkPage([station(`S${calls}`, "ok", {}, { id: `id-${calls}` })], `c-${calls}`);
      },
      new AbortController().signal,
      2,
    );
    expect(calls).toBe(2);
    expect(capped.kind).toBe("ok");
    if (capped.kind === "ok") {
      expect(capped.data.items).toHaveLength(2);
      expect(capped.data.next_cursor).toBe("c-2");
    }

    // Repeated cursor stops immediately and keeps non-null next_cursor.
    let repeatCalls = 0;
    const repeated = await fetchStationPages(
      async () => {
        repeatCalls += 1;
        return mkPage([s1], "same");
      },
      new AbortController().signal,
      5,
    );
    expect(repeatCalls).toBe(2);
    expect(repeated.kind).toBe("ok");
    if (repeated.kind === "ok") {
      expect(repeated.data.next_cursor).toBe("same");
    }

    // Later page error fails the whole read instead of returning partial items.
    const failed = await fetchStationPages(
      async (cursor) => {
        if (!cursor) return mkPage([s1], "p2");
        return { kind: "unreachable" };
      },
      new AbortController().signal,
      5,
    );
    expect(failed).toEqual({ kind: "unreachable" });
  });

  it("counts prepared and delivered stations and returns null (never 0) on error or truncation", () => {
    const p1 = station("P1", "pending", {}, { id: "p1", lifecycle: "prepared" });
    const p2 = station("P2", "ok", {}, { id: "p2", lifecycle: "prepared" });
    const d1 = station("D1", "ok", {}, { id: "d1", lifecycle: "delivered" });
    const r1 = station("R1", "ok", {}, { id: "r1", lifecycle: "reporting" });

    expect(
      countLifecycles({
        kind: "ok",
        data: { items: [p1, p2, d1, r1], next_cursor: null },
        response: new Response(null),
      }),
    ).toEqual({ prepared: 2, delivered: 1 });

    expect(
      countLifecycles({
        kind: "ok",
        data: { items: [], next_cursor: null },
        response: new Response(null),
      }),
    ).toEqual({ prepared: 0, delivered: 0 });

    // Truncated or failed -> null, never 0!
    expect(
      countLifecycles({
        kind: "ok",
        data: { items: [p1], next_cursor: "more" },
        response: new Response(null),
      }),
    ).toEqual({ prepared: null, delivered: null });

    expect(countLifecycles({ kind: "unreachable" })).toEqual({ prepared: null, delivered: null });

    expect(
      countSingleLifecycle(
        { kind: "ok", data: { items: [d1, r1], next_cursor: null }, response: new Response(null) },
        "delivered",
      ),
    ).toBe(1);
    expect(
      countSingleLifecycle(
        { kind: "ok", data: { items: [d1], next_cursor: "more" }, response: new Response(null) },
        "delivered",
      ),
    ).toBeNull();
    expect(countSingleLifecycle({ kind: "unreachable" }, "delivered")).toBeNull();
  });

  it("distinguishes an empty fleet from an empty field view when stations exist in other lifecycles (M2)", () => {
    const bench = station("Heide 01", "ok", {}, { id: "b1", lifecycle: "prepared" });
    const retired = station("Wald Alt", "ok", {}, { id: "r1", lifecycle: "retired" });

    expect(fieldEmptyKind([], { prepared: 0, delivered: 0 })).toBe("none_reported");
    expect(fieldEmptyKind([], { prepared: null, delivered: null })).toBe("none_reported");
    expect(fieldEmptyKind([bench], { prepared: 1, delivered: 0 })).toBe("none_in_field");
    expect(fieldEmptyKind([], { prepared: 1, delivered: 0 })).toBe("none_in_field");
    expect(fieldEmptyKind([], { prepared: 0, delivered: 2 })).toBe("none_in_field");
    expect(fieldEmptyKind([retired], { prepared: 0, delivered: 0 })).toBe("none_in_field");
  });

  it("formats the station page-cap notice both when cards are shown and when zero loaded stations match (L3)", () => {
    expect(stationsCutText(2, 2, "en")).toBe("The server has more stations than the 2 shown here.");
    const emptyCut = stationsCutText(0, 2000, "en");
    expect(emptyCut).toContain("2,000");
    expect(emptyCut).toContain("more stations");
    expect(emptyCut).not.toContain("0 shown");
  });

  it("shows loading instead of a previous view's data while switching lifecycle or state filter (M1-r2)", () => {
    const bench = station("Heide 01", "pending", {}, { id: "b1", lifecycle: "prepared" });
    const benchState: QueryState<StationListSnapshot> = {
      kind: "ok",
      data: { view: "prepared", state: "all", page: { items: [bench], next_cursor: null } },
    };

    // Same view & state -> returns ok with page data.
    expect(viewQueryState(benchState, "prepared", "all")).toEqual({
      kind: "ok",
      data: { items: [bench], next_cursor: null },
    });

    // Switched to field view before field response arrives -> loading (never false empty state!).
    expect(viewQueryState(benchState, "reporting", "all")).toEqual({ kind: "loading" });

    // Switched state filter within field view -> loading until narrowed response arrives.
    const fieldState: QueryState<StationListSnapshot> = {
      kind: "ok",
      data: { view: "reporting", state: "all", page: { items: [], next_cursor: null } },
    };
    expect(viewQueryState(fieldState, "reporting", "silent")).toEqual({ kind: "loading" });

    // Non-ok states pass through unchanged.
    expect(viewQueryState({ kind: "unreachable" }, "reporting", "all")).toEqual({
      kind: "unreachable",
    });
  });

  it("keeps the last rows of the same view for the filters while a state filter loads", () => {
    const quiet = station("Teich", "silent");
    const held: QueryState<StationListSnapshot> = {
      kind: "ok",
      data: { view: "reporting", state: "silent", page: { items: [quiet], next_cursor: null } },
    };
    expect(heldItemsOf(held, "reporting")).toEqual([quiet]);
    // Rows of another lifecycle view never feed this view's filters.
    expect(heldItemsOf(held, "prepared")).toEqual([]);
    expect(heldItemsOf({ kind: "loading" }, "reporting")).toEqual([]);
  });

  it("clears old counts to null when a read times out or fails, and ignores superseded runs (L1-r2)", () => {
    const previous = { prepared: 3, delivered: 1 };

    // Timed-out combined read (not superseded) clears both counts to null — never keeps 3!
    expect(nextLifecycleCounts(previous, "both", { kind: "unreachable" }, false)).toEqual({
      prepared: null,
      delivered: null,
    });

    // Timed-out single-lifecycle read clears only that lifecycle's count.
    expect(nextLifecycleCounts(previous, "prepared", { kind: "unreachable" }, false)).toEqual({
      prepared: null,
      delivered: 1,
    });
    expect(nextLifecycleCounts(previous, "delivered", { kind: "unreachable" }, false)).toEqual({
      prepared: 3,
      delivered: null,
    });

    // Superseded run (view switched or unmounted) does not touch current counts.
    expect(nextLifecycleCounts(previous, "both", { kind: "unreachable" }, true)).toEqual(previous);
  });

  it("keeps retired cards neutral/retired and delivered cards unknown regardless of last report state (R6)", () => {
    const now = new Date("2026-12-05T18:50:00Z");
    const retiredOk = station("Wald Alt", "ok", {}, { lifecycle: "retired" });
    const retiredErr = station("Wald Alt 2", "error", {}, { lifecycle: "retired" });
    const deliveredOk = station("Moor 01", "ok", {}, { lifecycle: "delivered" });
    const fieldOk = station("Garten", "ok", {}, { lifecycle: "reporting" });

    expect(stationCardTone(retiredOk, now, false)).toBe("neutral");
    expect(stationCardTone(retiredErr, now, false)).toBe("neutral");
    expect(stationCardDataState(retiredOk)).toBe("retired");
    expect(stationCardDataState(retiredErr)).toBe("retired");

    expect(stationCardTone(deliveredOk, now, false)).toBe("unknown");
    expect(stationCardTone(fieldOk, now, false)).toBe("success");
    expect(stationCardTone(fieldOk, now, true)).toBe("unknown");
    expect(stationCardDataState(fieldOk)).toBe("ok");
  });

  it("marks bench card microphone and clock facts as last reported when idle or stale (L2-r2)", () => {
    const now = new Date("2026-12-05T18:50:00Z");
    const activeBench = station(
      "Heide 02",
      "ok",
      {
        status: {
          clock: { synced: true },
          recording: { recording_count: 1, expected_count: 1, last_segment_at: null },
        } as never,
      },
      { lifecycle: "prepared", last_report_at: "2026-12-05T18:48:00Z" },
    );
    const switchedOffBench = {
      ...activeBench,
      last_report_at: "2026-11-14T18:50:00Z",
    };

    expect(formatBenchFacts(activeBench, now, "en", false)).toEqual({
      recording: "1 of 1 microphones",
      clock: "Synchronised",
    });
    expect(formatBenchFacts(switchedOffBench, now, "en", false)).toEqual({
      recording: "Last reported: 1 of 1 microphones",
      clock: "Last reported: Synchronised",
    });
    expect(formatBenchFacts(activeBench, now, "en", true)).toEqual({
      recording: "Last reported: 1 of 1 microphones",
      clock: "Last reported: Synchronised",
    });
  });

  it("treats retired, delivered, idle bench, silent, and stale stations as historical on detail page (L3-r2)", () => {
    const now = new Date("2026-12-05T18:50:00Z");
    expect(isHistoricalDetail(station("R", "ok", {}, { lifecycle: "retired" }), now, false)).toBe(
      true,
    );
    expect(isHistoricalDetail(station("D", "ok", {}, { lifecycle: "delivered" }), now, false)).toBe(
      true,
    );
    expect(
      isHistoricalDetail(
        station("B", "ok", {}, { lifecycle: "prepared", last_report_at: "2026-11-14T18:50:00Z" }),
        now,
        false,
      ),
    ).toBe(true);
    expect(
      isHistoricalDetail(
        station("B2", "ok", {}, { lifecycle: "prepared", last_report_at: "2026-12-05T18:48:00Z" }),
        now,
        false,
      ),
    ).toBe(false);
    expect(isHistoricalDetail(station("F", "ok", {}, { lifecycle: "reporting" }), now, false)).toBe(
      false,
    );
    expect(isHistoricalDetail(station("F", "ok", {}, { lifecycle: "reporting" }), now, true)).toBe(
      true,
    );
  });

  it("names degraded reasons and missing microphones on StationCard in English and German (mic2 R5)", () => {
    const now = new Date("2026-12-05T18:50:00Z");
    const degraded = station(
      "Bench 01",
      "degraded",
      {
        status: {
          state: "degraded",
          time: "2026-12-05T18:49:00Z",
          clock: { synced: true },
          uptime_s: 600,
          recording: {
            recording_count: 0,
            expected_count: 0,
            missing_count: 1,
            last_segment_at: null,
          },
          alerts: { critical_count: 0, warning_count: 1 },
          components: [],
        },
        microphones: [],
      } as never,
      {
        lifecycle: "reporting",
        last_report_at: "2026-12-05T18:49:00Z",
        degraded_reasons: ["microphone_missing"],
        alerts: { critical_count: 0, warning_count: 1 },
      },
    );
    expect(missingMicrophonesCount(degraded)).toBe(1);
    const previous = i18n.locale;
    try {
      i18n.locale = "en";
      expect(degradedReasonLabels(degraded)).toEqual(["Microphone missing"]);
      const enCard = render(StationCard, { props: { station: degraded, now } }).body;
      expect(enCard).toContain('data-testid="fleet-station-degraded-reasons"');
      expect(enCard).toContain("Microphone missing");
      expect(enCard).toContain("Connect the microphone. Recording then starts by itself.");

      i18n.locale = "de";
      expect(degradedReasonLabels(degraded)).toEqual(["Mikrofon fehlt"]);
      const deCard = render(StationCard, { props: { station: degraded, now } }).body;
      expect(deCard).toContain("Mikrofon fehlt");
      expect(deCard).toContain("Schließe das Mikrofon an. Die Aufnahme startet dann von selbst.");
    } finally {
      i18n.locale = previous;
    }
  });
});
