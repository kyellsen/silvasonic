import { describe, expectTypeOf, it } from "vitest";
import type { Schemas } from "./client.ts";
import type { FleetSchemas } from "./fleet.ts";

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
