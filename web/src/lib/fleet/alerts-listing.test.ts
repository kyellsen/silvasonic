import { describe, expect, it, vi } from "vitest";
import type { ApiResult } from "#lib/api/client.ts";
import type { FleetSchemas } from "#lib/api/fleet.ts";
import { FleetAlertListing } from "./alerts-listing.svelte.ts";

type FleetAlert = FleetSchemas["FleetAlert"];
type FleetAlertPage = FleetSchemas["FleetAlertPage"];

function makeAlert(id: string): FleetAlert {
  return {
    id,
    station_id: "01a24760-5b2e-7c41-9e0a-3f6d2c8b1a07",
    code: "station.silent",
    severity: "critical",
    state: "active",
    subject: null,
    params: { last_report_at: "2026-12-05T15:50:00Z" },
    raised_at: "2026-12-05T16:00:00Z",
    resolved_at: null,
  };
}

function okPage(items: FleetAlert[], next_cursor: string | null = null): ApiResult<FleetAlertPage> {
  return { kind: "ok", data: { items, next_cursor }, response: new Response(null) };
}

describe("FleetAlertListing", () => {
  it("keeps loaded active alerts marked stale when a refresh fails and clears stale on recovery", async () => {
    const a1 = makeAlert("a1");
    const a2 = makeAlert("a2");
    const answers: ApiResult<FleetAlertPage>[] = [
      okPage([a1]),
      { kind: "unreachable" },
      okPage([a2]),
    ];
    const ask = vi.fn(async () => answers.shift() ?? okPage([]));

    const listing = new FleetAlertListing();
    await listing.load(ask);
    expect(listing.state).toEqual({ kind: "ok", data: { items: [a1], next: null } });

    await listing.refresh();
    expect(listing.state.kind).toBe("ok");
    if (listing.state.kind === "ok") {
      expect(listing.state.data.items).toEqual([a1]);
      expect(listing.state.stale?.reason).toEqual({ kind: "unreachable" });
    }

    await listing.refresh();
    expect(listing.state).toEqual({ kind: "ok", data: { items: [a2], next: null } });
  });

  it("replaces stale data on a hard 403/404 refusal during refresh", async () => {
    const a1 = makeAlert("a1");
    const answers: ApiResult<FleetAlertPage>[] = [
      okPage([a1]),
      {
        kind: "problem",
        problem: {
          code: "forbidden",
          title: "Forbidden",
          status: 403,
          detail: null,
          request_id: null,
          extra: {},
        },
        response: new Response(null, { status: 403 }),
      },
    ];
    const listing = new FleetAlertListing();
    await listing.load(async () => answers.shift() ?? okPage([]));
    await listing.refresh();
    expect(listing.state).toMatchObject({ kind: "problem", problem: { code: "forbidden" } });
  });

  it("marks paged after loading a second page, skips refresh while paged, and resets on fresh load", async () => {
    const a1 = makeAlert("a1");
    const a2 = makeAlert("a2");
    const ask = vi.fn(async (cursor?: string) =>
      cursor ? okPage([a2], null) : okPage([a1], "c2"),
    );

    const listing = new FleetAlertListing();
    await listing.load(ask);
    expect(listing.paged).toBe(false);

    await listing.more();
    expect(listing.paged).toBe(true);
    expect(listing.state).toEqual({ kind: "ok", data: { items: [a1, a2], next: null } });
    expect(ask).toHaveBeenCalledTimes(2);

    // Refresh is a no-op once paged so loaded history does not collapse.
    await listing.refresh();
    expect(ask).toHaveBeenCalledTimes(2);

    // Starting a new load resets paged back to false.
    await listing.load(ask);
    expect(listing.paged).toBe(false);
  });

  it("cancels an in-flight refresh when load or abort runs", async () => {
    const a1 = makeAlert("a1");
    const a2 = makeAlert("a2");
    let resolveRefresh!: (result: ApiResult<FleetAlertPage>) => void;
    let refreshSignal!: AbortSignal;
    let calls = 0;

    const listing = new FleetAlertListing();
    await listing.load(async (_cursor, signal) => {
      calls += 1;
      if (calls === 1) return okPage([a1]);
      refreshSignal = signal;
      return new Promise((resolve) => {
        resolveRefresh = resolve;
      });
    });

    const pendingRefresh = listing.refresh();
    listing.abort();
    expect(refreshSignal.aborted).toBe(true);
    resolveRefresh(okPage([a2]));
    await pendingRefresh;
    expect(listing.state).toEqual({ kind: "ok", data: { items: [a1], next: null } });
  });

  it("recovers via refresh after an initial unreachable load", async () => {
    const a1 = makeAlert("a1");
    const answers: ApiResult<FleetAlertPage>[] = [{ kind: "unreachable" }, okPage([a1])];
    const ask = vi.fn(async () => answers.shift() ?? okPage([]));

    const listing = new FleetAlertListing();
    await listing.load(ask);
    expect(listing.state).toEqual({ kind: "unreachable" });

    await listing.refresh();
    expect(listing.state).toEqual({ kind: "ok", data: { items: [a1], next: null } });
    expect(ask).toHaveBeenCalledTimes(2);
  });
});
