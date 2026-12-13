import { afterEach, describe, expect, it, vi } from "vitest";
import type { Schemas } from "#lib/api/client.ts";

const mockGet = vi.hoisted(() => vi.fn());

vi.mock("#lib/api/client.ts", async () => {
  const actual = await vi.importActual<typeof import("#lib/api/client.ts")>("#lib/api/client.ts");
  return {
    ...actual,
    api: { ...actual.api, GET: mockGet },
  };
});

import { station } from "./station.svelte.ts";

const ACTIVE_ALERT: Schemas["Alert"] = {
  id: "00000000-0000-4000-8000-000000000099",
  code: "analysis.lagging",
  severity: "warning",
  state: "active",
  subject: { type: "module", id: "birdnet" },
  params: {},
  raised_at: "2026-12-05T18:20:00Z",
};

function okResponse(data: unknown) {
  return { data, response: new Response(null, { status: 200 }) };
}

function notFoundResponse() {
  return {
    error: {
      type: "https://docs.silvasonic.de/api/problems#not_found",
      title: "Not Found",
      status: 404,
      code: "not_found",
    },
    response: new Response(null, { status: 404 }),
  };
}

afterEach(() => {
  mockGet.mockReset();
  station.microphones.state = { kind: "loading" };
  station.status.state = { kind: "loading" };
  station.sync.state = { kind: "loading" };
  const withAlerts = station as unknown as { alerts?: { state: unknown } };
  if (withAlerts.alerts) withAlerts.alerts.state = { kind: "loading" };
});

describe("station shared active alerts refresh", () => {
  it("reads GET /alerts?state=active exactly once per refresh and caches it on station.alerts", async () => {
    let alertCalls = 0;
    mockGet.mockImplementation(async (path: string) => {
      if (path === "/microphones") return okResponse({ items: [], next_cursor: null });
      if (path === "/station/status" || path === "/sync") return notFoundResponse();
      if (path === "/alerts") {
        alertCalls += 1;
        return okResponse({ items: [ACTIVE_ALERT], next_cursor: null });
      }
      return notFoundResponse();
    });

    await station.refresh();
    expect(alertCalls).toBe(1);
    expect(mockGet).toHaveBeenCalledWith("/alerts", {
      params: { query: { state: ["active"] } },
      signal: expect.any(AbortSignal),
    });

    const withAlerts = station as unknown as {
      alerts?: { state: { kind: string; data?: Schemas["AlertPage"] } };
    };
    expect(withAlerts.alerts?.state).toEqual({
      kind: "ok",
      data: { items: [ACTIVE_ALERT], next_cursor: null },
    });

    await station.refresh();
    expect(alertCalls).toBe(2);
  });

  it("stops asking GET /alerts once the station answers 404 unavailable", async () => {
    let alertCalls = 0;
    mockGet.mockImplementation(async (path: string) => {
      if (path === "/microphones") return okResponse({ items: [], next_cursor: null });
      if (path === "/alerts") alertCalls += 1;
      return notFoundResponse();
    });

    await station.refresh();
    expect(alertCalls).toBe(1);
    const withAlerts = station as unknown as { alerts?: { state: { kind: string } } };
    expect(withAlerts.alerts?.state).toEqual({ kind: "unavailable" });

    await station.refresh();
    expect(alertCalls).toBe(1);
  });
});
