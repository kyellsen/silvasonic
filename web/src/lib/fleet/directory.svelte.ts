// Station lookup directory for the Console's `/stations` page: keeps station
// names, time zones, and microphone lists available to the fleet-wide alerts
// panel even when the stations list itself opens narrowed (`?state=...`).
// An unfiltered read populates the directory with zero extra requests; opening
// or reloading a narrowed view triggers one unfiltered directory read in parallel.
import type { ApiResult } from "#lib/api/client.ts";
import type { FleetSchemas } from "#lib/api/fleet.ts";
import { stationNamesOf, zoneOf } from "./stations.ts";

type FleetStation = FleetSchemas["FleetStation"];
type FleetStationPage = FleetSchemas["FleetStationPage"];

export type DirectoryFetch = (signal: AbortSignal) => Promise<ApiResult<FleetStationPage>>;

export class StationDirectory {
  known = $state.raw<Record<string, FleetStation>>({});
  #loaded = false;
  #controller: AbortController | null = null;

  /** Whether a full unfiltered station list has already populated this directory. */
  get loaded(): boolean {
    return this.#loaded;
  }

  /**
   * Stores stations returned by a list read. When `complete` is true (an
   * unfiltered read), replaces the cached snapshot and marks the directory loaded.
   */
  record(items: readonly FleetStation[], complete = false): void {
    const next: Record<string, FleetStation> = complete ? {} : { ...this.known };
    for (const item of items) next[item.id] = item;
    this.known = next;
    if (complete) this.#loaded = true;
  }

  /**
   * Stores stations from a lifecycle-scoped read (`prepared`, `delivered`, or
   * both). When `complete` is true (`next_cursor === null`), any cached station
   * previously known to be in one of `lifecycles` that is no longer returned
   * has its stale lifecycle cleared immediately (so alerts never stay falsely
   * marked "not sent out") and marks the directory stale so `ensure` re-reads
   * its current row. Returns true when any cached station left `lifecycles`.
   */
  recordLifecycles(
    lifecycles: readonly FleetSchemas["StationLifecycle"][],
    items: readonly FleetStation[],
    complete: boolean,
  ): boolean {
    const scope = new Set<string>(lifecycles);
    const presentIds = new Set<string>();
    const next: Record<string, FleetStation> = { ...this.known };
    for (const item of items) {
      next[item.id] = item;
      if (item.lifecycle && scope.has(item.lifecycle)) {
        presentIds.add(item.id);
      }
    }
    let left = false;
    if (complete) {
      for (const [id, existing] of Object.entries(next)) {
        if (existing.lifecycle && scope.has(existing.lifecycle) && !presentIds.has(id)) {
          const { lifecycle: _stale, ...rest } = existing;
          next[id] = rest;
          left = true;
        }
      }
      if (left) this.#loaded = false;
    }
    this.known = next;
    return left;
  }

  /**
   * Fetches the unfiltered station list once when the page opened already
   * narrowed. No-op once loaded or while a fetch is already in flight.
   */
  async ensure(fetchAll: DirectoryFetch): Promise<void> {
    if (this.#loaded || this.#controller !== null) return;
    const controller = new AbortController();
    this.#controller = controller;
    try {
      const result = await fetchAll(controller.signal);
      if (!controller.signal.aborted && result.kind === "ok") {
        this.record(result.data.items, true);
      }
    } finally {
      if (this.#controller === controller) this.#controller = null;
    }
  }

  /** Cancels any in-flight directory fetch when leaving the page. */
  abort(): void {
    this.#controller?.abort();
    this.#controller = null;
  }

  /** Finds a station by id, preferring the freshly listed rows over the cached directory. */
  find(id: string, listed: readonly FleetStation[]): FleetStation | undefined {
    return listed.find((station) => station.id === id) ?? this.known[id];
  }

  /** Combines cached directory stations with freshly listed rows (fresher entries win). */
  all(listed: readonly FleetStation[]): FleetStation[] {
    const merged = new Map<string, FleetStation>(Object.entries(this.known));
    for (const item of listed) merged.set(item.id, item);
    return [...merged.values()];
  }

  /** Station name for an alert's `station_id`, or null while unknown. */
  nameOf(id: string, listed: readonly FleetStation[]): string | null {
    const found = this.find(id, listed);
    return found ? stationNamesOf(found).primary : null;
  }

  /** Lifecycle of an alert's station when known, else undefined. */
  lifecycleOf(id: string, listed: readonly FleetStation[]): string | undefined {
    return this.find(id, listed)?.lifecycle;
  }

  /** IANA time zone for an alert's station, falling back to `"UTC"`. */
  zoneOf(id: string, listed: readonly FleetStation[]): string {
    const found = this.find(id, listed);
    return found ? (zoneOf(found) ?? "UTC") : "UTC";
  }
}
