// Keeps every mounted detection list and the inspector synchronized with the
// server's exact answer after a review write, and caches resolved species names
// (keyed by locale) so corrected detections display their human-readable name.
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

const speciesCache = new Map<string, SpeciesName>();

function cacheKey(locale: string, id: string): string {
  return `${locale}:${id}`;
}

/** Remembers localized species names already fetched by a page or picker. */
export function rememberSpecies(items: readonly SpeciesName[], locale: string): void {
  for (const item of items) {
    speciesCache.set(cacheKey(locale, item.id), {
      id: item.id,
      common_name: item.common_name,
      scientific_name: item.scientific_name,
      category: item.category,
    });
  }
}

/** Reads a cached localized species name, or null if not yet loaded. */
export function cachedSpeciesName(id: string, locale: string): SpeciesName | null {
  return speciesCache.get(cacheKey(locale, id)) ?? null;
}

/** Resolves one species's localized name from cache or `GET /species/{species_id}`. */
export async function resolveSpeciesName(
  id: string,
  locale: string,
  signal?: AbortSignal,
): Promise<SpeciesName | null> {
  const hit = cachedSpeciesName(id, locale);
  if (hit) return hit;
  const result = await call(
    api.GET("/species/{species_id}", { params: { path: { species_id: id } }, signal }),
  );
  if (result.kind !== "ok") return null;
  const entry: SpeciesName = {
    id: result.data.id,
    common_name: result.data.common_name,
    scientific_name: result.data.scientific_name,
    category: result.data.category,
  };
  speciesCache.set(cacheKey(locale, id), entry);
  return entry;
}
