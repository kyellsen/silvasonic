// Microphone and minimum-confidence filters for Discover › Statistics and
// species pages (`/discover/statistics`, `/discover/species/[id]`).
//
// URL parameters match Discover's detections list (`microphone=<uuid>`,
// `confidence=<0.1..0.9>`, omitted for "all"). Unlike `/detections`, the
// statistics endpoints (`/stats/*`) count per tenth of confidence
// (`detection_rollups`, ADR-0037) and refuse any non-tenth `min_confidence`
// with `422 not_supported`, so the statistics confidence threshold moves in
// steps of 0.1 (10 %) up to 0.9 (90 %).
import { put, uuidOf } from "#lib/api/address.ts";
import type { Schemas } from "#lib/api/client.ts";
import type { QueryState } from "#lib/api/query.svelte.ts";
import { isSpeciesCategory } from "#lib/labels.ts";
import type { Params } from "#lib/range/range.ts";
import type { PeriodScope } from "#lib/shell/selection.svelte.ts";
import type { ExportScope } from "./export.ts";
import { confidenceFloor, type Group } from "./filters.ts";

/** Whole-tenth step accepted by `/stats/*` (`detection_rollups` bands 0..9). */
export const STATS_CONFIDENCE_STEP = 0.1;

/** Highest `min_confidence` accepted by `/stats/*`: band 9 covers 0.9..1.0. */
export const STATS_CONFIDENCE_MAX = 0.9;

const TENTHS = 10;

export type MicrophoneChoice =
  /** No microphone filter in the URL (all microphones). */
  | { kind: "all" }
  /** Valid UUID in the URL while the station's microphone list is still loading. */
  | { kind: "pending"; id: string }
  /** Known microphone on this station: safe to send as `microphone_id`. */
  | { kind: "known"; id: string; name: string }
  /** Removed or unreadable microphone id in the URL: never sent to the API. */
  | { kind: "unknown"; raw: string };

export interface StatsFilterValues {
  microphone: MicrophoneChoice;
  confidence: number | null;
}

/** Rounds a confidence to whole tenths between 0 and `STATS_CONFIDENCE_MAX` (0.9). */
export function roundStatsConfidence(value: number): number {
  const steps = Math.round(value * TENTHS);
  return Math.min(Math.max(steps, 0), Math.round(STATS_CONFIDENCE_MAX * TENTHS)) / TENTHS;
}

/**
 * Reads the minimum confidence from the URL (`?confidence=0.7`): a whole tenth
 * above 0 up to 0.9, else null (all detections). Values between tenths (such
 * as 0.65 or 0.95) return null so `/stats/*` is never sent a 422 value.
 */
export function statsConfidenceOf(params: Params): number | null {
  const text = params.get("confidence");
  if (text === null || text.trim() === "") return null;
  const value = Number(text);
  if (!Number.isFinite(value) || value <= 0 || value > STATS_CONFIDENCE_MAX + 1e-9) return null;
  const rounded = roundStatsConfidence(value);
  return Math.abs(rounded - value) < 1e-9 ? rounded : null;
}

/**
 * Where the statistics confidence slider starts: the station's analyzer floor
 * for `group` and `analyzer` rounded down to a whole tenth (capped at 0.9),
 * or 0 without settings.
 */
export function statsConfidenceFloor(
  settings: Schemas["Settings"] | null,
  group: Group,
  analyzer: Schemas["Analyzer"] | null = null,
): number {
  const lowest = confidenceFloor(settings, group, analyzer);
  const steps = Math.floor(lowest * TENTHS + 1e-9);
  return Math.min(Math.max(steps, 0) / TENTHS, STATS_CONFIDENCE_MAX);
}

/**
 * The slider's left end, which stands for all detections: the floor, or one
 * tenth below a chosen value at or beneath it so an older link keeps its value.
 */
export function statsConfidenceStart(floor: number, chosen: number | null): number {
  if (chosen === null || chosen > floor + 1e-9) return floor;
  return roundStatsConfidence(chosen - STATS_CONFIDENCE_STEP);
}

/** Writes or removes `confidence` while keeping every other URL parameter. */
export function withStatsConfidence(params: Params, confidence: number | null): URLSearchParams {
  const next = new URLSearchParams(params.toString());
  put(next, "confidence", confidence === null ? null : String(roundStatsConfidence(confidence)));
  return next;
}

/** Maps a species category from `GET /species/{id}` to a `Group`, or `"all"` when unknown. */
export function speciesGroupOf(category: string | null | undefined): Group {
  return category && isSpeciesCategory(category) ? category : "all";
}

/** Raw non-empty microphone parameter from the URL, treating absent/empty/`all` as null. */
export function rawMicrophoneOf(params: Params): string | null {
  const raw = params.get("microphone");
  if (raw === null) return null;
  const trimmed = raw.trim();
  return trimmed === "" || trimmed === "all" ? null : trimmed;
}

/**
 * Resolves `?microphone=...` against the station's loaded microphone list:
 * - absent / empty / `all` → `all`
 * - non-UUID string → `unknown` immediately (never sent to the API)
 * - valid UUID while `/microphones` is loading → `pending` (wait before fetching)
 * - valid UUID present in `/microphones` → `known` (with id and name)
 * - valid UUID absent from `/microphones` (removed) or unreadable list → `unknown`
 */
export function resolveMicrophone(
  params: Params,
  microphones: QueryState<Schemas["MicrophonePage"]>,
): MicrophoneChoice {
  const raw = rawMicrophoneOf(params);
  if (raw === null) return { kind: "all" };
  const validId = uuidOf(raw);
  if (validId === null) return { kind: "unknown", raw };
  if (microphones.kind === "loading") return { kind: "pending", id: validId };
  if (microphones.kind === "ok") {
    const match = microphones.data.items.find((item) => item.id === validId);
    if (match) return { kind: "known", id: match.id, name: match.name };
  }
  return { kind: "unknown", raw };
}

/** Writes or removes `microphone` while keeping every other URL parameter. */
export function withStatsMicrophone(params: Params, microphone: string | null): URLSearchParams {
  const next = new URLSearchParams(params.toString());
  put(next, "microphone", microphone);
  return next;
}

/** The `microphone_id` query list for microphone-aware endpoints, or undefined for all/unknown. */
export function microphoneParam(choice: MicrophoneChoice): string[] | undefined {
  return choice.kind === "known" ? [choice.id] : undefined;
}

/**
 * Whether the microphone picker should be rendered:
 * hidden on a station with at most one microphone unless the URL names a
 * microphone (e.g. a removed microphone from a shared link that must be shown
 * and clearable).
 */
export function showMicrophonePicker(
  microphones: readonly Schemas["Microphone"][],
  choice: MicrophoneChoice,
): boolean {
  return microphones.length > 1 || choice.kind === "unknown" || choice.kind === "known";
}

/** Select options for the microphone picker, prepending an "Unknown microphone" entry when needed. */
export function microphoneFilterOptions(
  microphones: readonly Schemas["Microphone"][],
  choice: MicrophoneChoice,
  unknownLabel: string,
): { value: string; label: string }[] {
  const base = microphones.map((microphone) => ({ value: microphone.id, label: microphone.name }));
  if (choice.kind === "unknown") {
    return [{ value: choice.raw, label: unknownLabel }, ...base];
  }
  return base;
}

/** Selected value for the microphone `<select>`: id for known, raw for unknown, `""` for all. */
export function microphoneSelectValue(choice: MicrophoneChoice): string {
  if (choice.kind === "known") return choice.id;
  if (choice.kind === "unknown") return choice.raw;
  return "";
}

/** Query parameters for `GET /stats/summary` (accepts `min_confidence`, not `microphone_id`). */
export function summaryQuery(base: {
  from: string;
  to: string;
  category: Schemas["SpeciesCategory"][];
  analyzer?: Schemas["Analyzer"][];
  confidence: number | null;
}) {
  return {
    from: base.from,
    to: base.to,
    category: base.category,
    analyzer: base.analyzer,
    min_confidence: base.confidence ?? undefined,
  };
}

/** Query parameters for `GET /species` on Statistics (accepts `min_confidence`, not `microphone_id`). */
export function statsSpeciesQuery(base: {
  from: string;
  to: string;
  category: Schemas["SpeciesCategory"][];
  analyzer?: Schemas["Analyzer"][];
  confidence: number | null;
  sort: "-detection_count" | "detection_count";
  limit: number;
}) {
  return {
    from: base.from,
    to: base.to,
    category: base.category,
    analyzer: base.analyzer,
    min_confidence: base.confidence ?? undefined,
    sort: base.sort,
    limit: base.limit,
  };
}

/** Query parameters for `GET /stats/detections/timeline` (accepts both `microphone_id` and `min_confidence`). */
export function timelineQuery(base: {
  bucket: "hour" | "day" | "week" | "month";
  from: string;
  to: string;
  timezone: string;
  category?: Schemas["SpeciesCategory"][];
  species_id?: string[];
  analyzer?: Schemas["Analyzer"][];
  microphone: MicrophoneChoice;
  confidence: number | null;
}) {
  return {
    bucket: base.bucket,
    from: base.from,
    to: base.to,
    timezone: base.timezone,
    category: base.category,
    species_id: base.species_id,
    analyzer: base.analyzer,
    microphone_id: microphoneParam(base.microphone),
    min_confidence: base.confidence ?? undefined,
  };
}

/** Query parameters for `GET /stats/detections/heatmap` (accepts both `microphone_id` and `min_confidence`). */
export function heatmapQuery(base: {
  from: string;
  to: string;
  timezone: string;
  category?: Schemas["SpeciesCategory"][];
  species_id?: string[];
  analyzer?: Schemas["Analyzer"][];
  microphone: MicrophoneChoice;
  confidence: number | null;
}) {
  return {
    from: base.from,
    to: base.to,
    timezone: base.timezone,
    category: base.category,
    species_id: base.species_id,
    analyzer: base.analyzer,
    microphone_id: microphoneParam(base.microphone),
    min_confidence: base.confidence ?? undefined,
  };
}

/** Query parameters for `GET /stats/detections/confidence` (accepts `microphone_id`, not `min_confidence`). */
export function confidenceQuery(base: {
  from: string;
  to: string;
  category?: Schemas["SpeciesCategory"][];
  species_id?: string[];
  analyzer?: Schemas["Analyzer"][];
  microphone: MicrophoneChoice;
}) {
  return {
    from: base.from,
    to: base.to,
    category: base.category,
    species_id: base.species_id,
    analyzer: base.analyzer,
    microphone_id: microphoneParam(base.microphone),
  };
}

/** Narrows a species page's `GET /detections` and export filter by microphone and confidence. */
export function narrowSpeciesListFilter(
  base: ExportScope,
  filters: StatsFilterValues,
): ExportScope {
  const microphone_id = microphoneParam(filters.microphone);
  return {
    ...base,
    ...(microphone_id ? { microphone_id } : {}),
    ...(filters.confidence !== null ? { min_confidence: filters.confidence } : {}),
  };
}

export interface StatisticsUnfilteredNotes {
  /** True while a known microphone is active: summary tiles and species lists still count all microphones. */
  allMicrophones: boolean;
  /** True while a minimum confidence is active: the confidence histogram still shows all confidence levels. */
  allConfidence: boolean;
}

/** Determines which unfiltered-scope notices must show on `/discover/statistics` (R3). */
export function statisticsUnfilteredNotes(filters: StatsFilterValues): StatisticsUnfilteredNotes {
  return {
    allMicrophones: filters.microphone.kind === "known",
    allConfidence: filters.confidence !== null,
  };
}

export type SpeciesAllTimeScopeNote = "none" | "microphones" | "confidence" | "both";

/** Determines the unfiltered-scope notice on a species page's all-time stats panel (R3). */
export function speciesAllTimeScopeNote(filters: StatsFilterValues): SpeciesAllTimeScopeNote {
  const mic = filters.microphone.kind === "known";
  const conf = filters.confidence !== null;
  if (mic && conf) return "both";
  if (mic) return "microphones";
  if (conf) return "confidence";
  return "none";
}

/** Builds the scope rows shown in the Period inspector when opening a timeline bar or heatmap cell. */
export function statsPeriodScopes(input: {
  group?: PeriodScope;
  analyzer?: PeriodScope | null;
  microphone: MicrophoneChoice;
  microphoneTerm: string;
  confidence: number | null;
  confidenceTerm: string;
  confidenceValue: (value: number) => string;
}): PeriodScope[] {
  const scopes: PeriodScope[] = [];
  if (input.group) scopes.push(input.group);
  if (input.analyzer) scopes.push(input.analyzer);
  if (input.microphone.kind === "known") {
    scopes.push({ term: input.microphoneTerm, value: input.microphone.name });
  }
  if (input.confidence !== null) {
    scopes.push({
      term: input.confidenceTerm,
      value: input.confidenceValue(input.confidence),
    });
  }
  return scopes;
}
