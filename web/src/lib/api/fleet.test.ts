import { describe, expect, expectTypeOf, it } from "vitest";
import { CSRF_HEADER, type Schemas } from "./client.ts";
import { type FleetSchemas, fleetApi } from "./fleet.ts";

// The types are checked by svelte-check, which reads this file; at run time
// the expectations are empty.
describe("the Fleet API's types", () => {
  it("carry a station's documents in the station's own schemas", () => {
    expectTypeOf<FleetSchemas["Station"]>().toEqualTypeOf<Schemas["Station"]>();
    expectTypeOf<FleetSchemas["StationStatus"]>().toEqualTypeOf<Schemas["StationStatus"]>();
    expectTypeOf<FleetSchemas["Microphone"]>().toEqualTypeOf<Schemas["Microphone"]>();
    expectTypeOf<FleetSchemas["Storage"]>().toEqualTypeOf<Schemas["Storage"]>();
    expectTypeOf<FleetSchemas["DetectionTimeline"]>().toEqualTypeOf<Schemas["DetectionTimeline"]>();
  });

  it("make a fleet alert one of the station's alerts", () => {
    expectTypeOf<FleetSchemas["FleetAlert"]>().toExtend<Schemas["Alert"]>();
  });
});

describe("the Console's client", () => {
  // The fleet server's admin listener refuses a write without it (fleet-openapi.yaml, `CsrfRejected`).
  it("sends the CSRF header with a write and not with a read", async () => {
    // An absolute address, since a test has no page to resolve `/api/v1` against.
    const baseUrl = "http://fleet.test/api/v1";
    const sent: Request[] = [];
    const fetch = async (request: Request) => {
      sent.push(request);
      return new Response(null, { status: 204 });
    };
    await fleetApi.DELETE("/stations/{station_id}", {
      params: { path: { station_id: "01a24760-5b2e-7c41-9e0a-3f6d2c8b1a07" } },
      baseUrl,
      fetch,
    });
    await fleetApi.GET("/stations", { baseUrl, fetch });
    expect(sent.map((request) => [request.method, request.headers.get(CSRF_HEADER)])).toEqual([
      ["DELETE", "1"],
      ["GET", null],
    ]);
  });
});
