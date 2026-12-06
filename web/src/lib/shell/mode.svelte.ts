// Which server the app faces (ADR-0047 §2.7): a station, or a fleet server,
// whose Console is this same build. The answer is `GET /info`, which both
// serve: a fleet server lists the capability `fleet`. It is read once at the
// start, before the station's shell starts, because a fleet server serves
// none of the station's reads (`/station`, `/microphones`, …), and a shell
// started against one would show every card as not reported.
//
// The read lands in `station.info`, so the station's shell does not ask a
// second time. Without an answer in time, or with a problem, the app takes
// the server for a station, as it did before it knew of fleets: a station
// that cannot answer still gets its shell and its own states of failure.
import { api, call, type Schemas } from "#lib/api/client.ts";
import { station } from "./station.svelte.ts";

/** The capability by which a fleet server says what it is (fleet-openapi.yaml, `GET /info`). */
export const FLEET_CAPABILITY = "fleet";

/** How long the start waits for `GET /info` before it takes the server for a station. */
export const INFO_WAIT_MS = 5_000;

/**
 * How long the start shows nothing while it waits for `GET /info`; a slower
 * answer gets a quiet loading state, so a slow station does not look broken.
 */
export const SLOW_START_MS = 300;

export type Mode = "station" | "fleet";

/** Where each app starts, and where an address of the other app leads. */
export const HOME: Record<Mode, string> = { station: "/", fleet: "/stations" };

/**
 * The app a route belongs to: the Console's pages are in the layout group
 * `(fleet)`, every other page is the Station app's, its error page included.
 */
export function modeOfRoute(id: string | null): Mode {
  return id?.startsWith("/(fleet)") ? "fleet" : "station";
}

/** The mode an answer of `GET /info` stands for; no answer is a station. */
export function modeOf(info: Schemas["Info"] | null): Mode {
  return info?.capabilities.includes(FLEET_CAPABILITY) ? "fleet" : "station";
}

class ServerMode {
  /** Null until `GET /info` has answered or its wait has passed. */
  current = $state<Mode | null>(null);

  /** Reads `GET /info` into `station.info` and decides the mode. */
  async detect(): Promise<void> {
    await station.info.load((signal) =>
      call(
        api.GET("/info", {
          signal: AbortSignal.any([signal, AbortSignal.timeout(INFO_WAIT_MS)]),
        }),
      ),
    );
    this.current = modeOf(station.info.data);
  }
}

/** The app's one answer to "station or fleet server". */
export const mode = new ServerMode();
