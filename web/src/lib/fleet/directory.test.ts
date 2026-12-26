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
});
