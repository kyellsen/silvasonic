// The Console's way to a fleet server (ADR-0047 §2.7): a client of the Fleet
// API, typed by `fleet-schema.d.ts`, which `pnpm run gen:api` generates from
// docs/api/fleet-openapi.yaml and nobody edits. Same origin, base path and
// middleware as the station's client (client.ts), and answers are sorted
// with the same `call`.
//
//   const result = await call(fleetApi.GET("/stations"));
//
// A reported document has the station's schema: `FleetSchemas["Microphone"]`
// is `Schemas["Microphone"]`, so a card that draws a local microphone draws a
// reported one (fleet.test.ts holds the types to that).
import { makeClient } from "./client.ts";
import type { components, paths } from "./fleet-schema.d.ts";

/** The resources of the Fleet API by their schema name. */
export type FleetSchemas = components["schemas"];

/** The page's client of a fleet server's /api/v1. */
export const fleetApi = makeClient<paths>();
