import { describe, expect, it, vi } from "vitest";
import type { ApiResult } from "#lib/api/client.ts";
import type { FleetSchemas } from "#lib/api/fleet.ts";
import { StationDirectory } from "./directory.svelte.ts";

type FleetStation = FleetSchemas["FleetStation"];
type FleetStationPage = FleetSchemas["FleetStationPage"];

function makeStation(id: string, name: string, state: string, timezone = "Europe/Berlin") {
  return {
    id,
    name,
    state,
    report: {
      station: { timezone },
      microphones: [{ id: `mic-${id}`, name: `Mic ${name}` }],
      detection_timeline: null,
    },
  } as unknown as FleetStation;
}

function okPage(items: FleetStation[]): ApiResult<FleetStationPage> {
  return { kind: "ok", data: { items, next_cursor: null }, response: new Response(null) };
}

describe("StationDirectory", () => {
  it("loads unfiltered stations once when opened narrowed so alert rows keep station names and zones", async () => {
    const okStation = makeStation("s1", "Garten Nord", "ok", "UTC");
    const silentStation = makeStation("s2", "Teich Süd", "silent", "Europe/Berlin");
    const directory = new StationDirectory();
    directory.record([okStation], false);
    expect(directory.loaded).toBe(false);
    expect(directory.nameOf("s2", [okStation])).toBeNull();
    expect(directory.zoneOf("s2", [okStation])).toBe("UTC");

    const fetchAll = vi.fn(async () => okPage([okStation, silentStation]));
    await directory.ensure(fetchAll);

    expect(fetchAll).toHaveBeenCalledTimes(1);
    expect(directory.loaded).toBe(true);
    expect(directory.nameOf("s2", [okStation])).toBe("Teich Süd");
    expect(directory.zoneOf("s2", [okStation])).toBe("Europe/Berlin");
    expect(directory.all([okStation]).map((s) => s.id)).toEqual(["s1", "s2"]);

    // Subsequent ensure calls do not issue extra requests once loaded.
    await directory.ensure(fetchAll);
    expect(fetchAll).toHaveBeenCalledTimes(1);
  });

  it("issues zero extra requests when an unfiltered read already populated the directory", async () => {
    const okStation = makeStation("s1", "Garten Nord", "ok");
    const silentStation = makeStation("s2", "Teich Süd", "silent");
    const directory = new StationDirectory();
    directory.record([okStation, silentStation], true);

    const fetchAll = vi.fn(async () => okPage([]));
    await directory.ensure(fetchAll);

    expect(fetchAll).not.toHaveBeenCalled();
    expect(directory.nameOf("s2", [okStation])).toBe("Teich Süd");
  });

  it("retries after a transient failure and ignores aborted results", async () => {
    const silentStation = makeStation("s2", "Teich Süd", "silent");
    const directory = new StationDirectory();
    const failThenOk = vi
      .fn<() => Promise<ApiResult<FleetStationPage>>>()
      .mockResolvedValueOnce({ kind: "unreachable" })
      .mockResolvedValueOnce(okPage([silentStation]));

    await directory.ensure(failThenOk);
    expect(directory.loaded).toBe(false);
    await directory.ensure(failThenOk);
    expect(directory.loaded).toBe(true);
    expect(directory.nameOf("s2", [])).toBe("Teich Süd");

    const dir2 = new StationDirectory();
    let resolveFetch!: (value: ApiResult<FleetStationPage>) => void;
    let capturedSignal!: AbortSignal;
    const pending = dir2.ensure((signal) => {
      capturedSignal = signal;
      return new Promise((resolve) => {
        resolveFetch = resolve;
      });
    });
    dir2.abort();
    expect(capturedSignal.aborted).toBe(true);
    resolveFetch(okPage([silentStation]));
    await pending;
    expect(dir2.loaded).toBe(false);
  });

  it("uses the registered name first for bench stations and exposes their lifecycle", () => {
    const bench = {
      ...makeStation("b1", "Silvasonic Station", "ok"),
      lifecycle: "prepared",
      registered_name: "Heide 04",
    } as unknown as FleetStation;
    const directory = new StationDirectory();
    directory.record([bench], false);
    expect(directory.nameOf("b1", [])).toBe("Heide 04");
    expect(directory.lifecycleOf("b1", [])).toBe("prepared");
  });

  it("clears stale prepared/delivered lifecycle once a complete lifecycle read no longer includes the station (M1)", async () => {
    const delivered = {
      ...makeStation("s-del", "Silvasonic Station", "ok", "Europe/Berlin"),
      lifecycle: "delivered",
      registered_name: "Moor 01",
    } as unknown as FleetStation;
    const reporting = {
      ...makeStation("s-del", "Moor 01 Feld", "error", "Europe/Berlin"),
      lifecycle: "reporting",
      registered_name: "Moor 01",
    } as unknown as FleetStation;

    const directory = new StationDirectory();
    const fetchAll = vi
      .fn<() => Promise<ApiResult<FleetStationPage>>>()
      .mockResolvedValueOnce(okPage([delivered]))
      .mockResolvedValueOnce(okPage([reporting]));

    // Initial load on "On the way" view populates directory once and records delivered station.
    directory.recordLifecycles(["delivered"], [delivered], true);
    await directory.ensure(fetchAll);
    expect(directory.lifecycleOf("s-del", [delivered])).toBe("delivered");
    expect(directory.loaded).toBe(true);

    // Station reports from the field -> leaves `delivered`. Complete read of `delivered` now returns [].
    const left = directory.recordLifecycles(["delivered"], [], true);
    expect(left).toBe(true);
    // Immediately stops claiming the station is still `delivered` while keeping a name & zone for alerts.
    expect(directory.lifecycleOf("s-del", [])).toBeUndefined();
    expect(directory.nameOf("s-del", [])).toBeTruthy();
    expect(directory.zoneOf("s-del", [])).toBe("Europe/Berlin");
    // Marks directory stale so the next ensure() fetches the updated `reporting` row.
    expect(directory.loaded).toBe(false);
    await directory.ensure(fetchAll);
    expect(fetchAll).toHaveBeenCalledTimes(2);
    expect(directory.lifecycleOf("s-del", [])).toBe("reporting");
    expect(directory.nameOf("s-del", [])).toBe("Moor 01 Feld");
  });

  it("does not evict prepared/delivered lifecycles when a lifecycle read is truncated", () => {
    const bench = {
      ...makeStation("s-b", "Heide 01", "ok"),
      lifecycle: "prepared",
    } as unknown as FleetStation;
    const directory = new StationDirectory();
    directory.recordLifecycles(["prepared", "delivered"], [bench], true);
    expect(directory.lifecycleOf("s-b", [])).toBe("prepared");

    const changed = directory.recordLifecycles(["prepared", "delivered"], [], false);
    expect(changed).toBe(false);
    expect(directory.lifecycleOf("s-b", [])).toBe("prepared");
  });
});
