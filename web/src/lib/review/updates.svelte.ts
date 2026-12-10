// Keeps every mounted detection list and the inspector synchronized with the
// server's exact answer after a review write, and caches resolved species names
// and categories reactively (keyed by locale) so detections and corrections
// update as soon as `GET /species/{species_id}` answers.
import { untrack } from "svelte";
import { SvelteMap } from "svelte/reactivity";
import { api, call, type Schemas } from "#lib/api/client.ts";
import { player } from "#lib/shell/player.svelte.ts";
import { selection } from "#lib/shell/selection.svelte.ts";

export type DetectionListener = (detection: Schemas["Detection"]) => void;

const listeners = new Set<DetectionListener>();

/** Registers a listener notified whenever a detection review succeeds on the server. */
export function subscribeDetectionUpdates(listener: DetectionListener): () => void {
  listeners.add(listener);
  return () => {
    listeners.delete(listener);
  };
}

/** Publishes the server's returned detection to the inspector, player bar, and all active lists. */
export function publishDetectionUpdate(detection: Schemas["Detection"]): void {
  selection.updateDetection(detection);
  player.updateDetection(detection);
  for (const listener of listeners) {
    listener(detection);
  }
}

export interface SpeciesName {
  id: string;
  common_name: string;
  scientific_name: string;
  category?: Schemas["SpeciesCategory"];
}

interface InFlight {
  promise: Promise<SpeciesName | null>;
  controller: AbortController;
  waiters: number;
}

const speciesCache = new SvelteMap<string, SpeciesName>();
const inflight = new Map<string, InFlight>();

function cacheKey(locale: string, id: string): string {
  return `${locale}:${id}`;
}

/** Remembers localized species names already fetched by a page or picker. */
export function rememberSpecies(items: readonly SpeciesName[], locale: string): void {
  for (const item of items) {
    const key = cacheKey(locale, item.id);
    const existing = untrack(() => speciesCache.get(key));
    speciesCache.set(key, {
      id: item.id,
      common_name: item.common_name,
      scientific_name: item.scientific_name,
      category: item.category ?? existing?.category,
    });
  }
}

/** Reads a cached localized species name reactively, or null if not yet loaded. */
export function cachedSpeciesName(id: string, locale: string): SpeciesName | null {
  return speciesCache.get(cacheKey(locale, id)) ?? null;
}

/** Clears cached species names and aborts any in-flight lookups (tests; a reload does the same). */
export function forgetSpeciesCache(): void {
  for (const entry of inflight.values()) entry.controller.abort();
  inflight.clear();
  speciesCache.clear();
}

/** Resolves one species's localized name and category from cache or `GET /species/{species_id}`. */
export async function resolveSpeciesName(
  id: string,
  locale: string,
  signal?: AbortSignal,
): Promise<SpeciesName | null> {
  const hit = untrack(() => cachedSpeciesName(id, locale));
  if (hit && hit.category !== undefined) return hit;
  if (signal?.aborted) return null;

  const key = cacheKey(locale, id);
  const existing = inflight.get(key);
  let entry: InFlight;
  if (existing && !existing.controller.signal.aborted) {
    entry = existing;
  } else {
    const controller = new AbortController();
    const created: InFlight = {
      controller,
      waiters: 0,
      promise: (async () => {
        try {
          const result = await call(
            api.GET("/species/{species_id}", {
              params: { path: { species_id: id } },
              signal: controller.signal,
            }),
          );
          if (result.kind !== "ok") return null;
          const resolved: SpeciesName = {
            id: result.data.id,
            common_name: result.data.common_name,
            scientific_name: result.data.scientific_name,
            category: result.data.category,
          };
          speciesCache.set(key, resolved);
          return resolved;
        } finally {
          if (inflight.get(key)?.controller === controller) inflight.delete(key);
        }
      })(),
    };
    inflight.set(key, created);
    entry = created;
  }

  entry.waiters += 1;
  if (!signal) return entry.promise;
  return await new Promise<SpeciesName | null>((resolve) => {
    const onAbort = (): void => {
      entry.waiters -= 1;
      if (entry.waiters <= 0) {
        if (inflight.get(key) === entry) inflight.delete(key);
        entry.controller.abort();
      }
      resolve(null);
    };
    signal.addEventListener("abort", onAbort, { once: true });
    void entry.promise.then((resolved) => {
      signal.removeEventListener("abort", onAbort);
      if (!signal.aborted) resolve(resolved);
    });
  });
}
