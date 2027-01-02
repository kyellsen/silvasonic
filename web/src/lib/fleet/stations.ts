// The Console's reading of a fleet server's stations (fleet-openapi.yaml,
// `FleetStation`): lifecycle classification, dual naming, ordering, state
// tones, paged reads, lifecycle counts, time zones, and summary formatting.
import type { ApiResult } from "#lib/api/client.ts";
import type { FleetSchemas } from "#lib/api/fleet.ts";
import type { QueryState } from "#lib/api/query.svelte.ts";
import { formatNumber } from "#lib/format/number.ts";
import { knownZone } from "#lib/format/time.ts";
import { degradedReasonLabel, reportedLabel, type Tone } from "#lib/labels.ts";
import { m } from "#lib/paraglide/messages.js";
import type { StationLifecycleView, StationStateFilter } from "./filters.ts";

type FleetStation = FleetSchemas["FleetStation"];
type FleetStationPage = FleetSchemas["FleetStationPage"];

/** Seconds between station clock and server clock from which a station is degraded. */
export const CLOCK_OFFSET_LIMIT_S = 30;

/** Page size asked of `GET /stations` on each paged read. */
export const STATION_PAGE_LIMIT = 100;

/** Upper bound of pages followed per round so a runaway server never causes a request storm. */
export const MAX_STATION_PAGES = 20;

/**
 * Duration (15 min, matching ADR-0047 §2.6 silence) after which a `prepared`
 * bench station's last report counts as historical (switched off on the bench)
 * rather than live.
 */
export const BENCH_IDLE_MS = 15 * 60 * 1000;

const KNOWN_LIFECYCLES = new Set<string>(["prepared", "delivered", "reporting", "retired"]);

/**
 * Whether a station belongs in the everyday field view: `reporting`, omitted
 * (older server), or any unknown future lifecycle value (open enum, ADR-0057).
 */
export function isFieldLifecycle(lifecycle: string | null | undefined): boolean {
  return lifecycle !== "prepared" && lifecycle !== "delivered" && lifecycle !== "retired";
}

/** Whether a station carries a non-empty lifecycle value the Console does not know yet. */
export function isUnknownLifecycle(lifecycle: string | null | undefined): boolean {
  return (
    typeof lifecycle === "string" && lifecycle.trim() !== "" && !KNOWN_LIFECYCLES.has(lifecycle)
  );
}

export interface StationNames {
  primary: string;
  secondary: string | null;
  secondaryKind: "reported" | "registered" | null;
}

/**
 * Resolves a station's displayed names: when reported and registered names
 * differ, shows both with `registered_name` (the device label) first while the
 * station is `prepared` or `delivered`, and the reported `name` first otherwise.
 */
export function stationNamesOf(
  station: Pick<FleetStation, "name" | "registered_name" | "lifecycle">,
): StationNames {
  const reported = station.name.trim();
  const registered = station.registered_name?.trim() || null;
  if (!registered || registered === reported) {
    return { primary: station.name, secondary: null, secondaryKind: null };
  }
  if (station.lifecycle === "prepared" || station.lifecycle === "delivered") {
    return { primary: registered, secondary: reported, secondaryKind: "reported" };
  }
  return { primary: reported, secondary: registered, secondaryKind: "registered" };
}

/** The order of concern: a station out of contact first, one in order last. */
const CONCERN: Record<string, number> = { silent: 0, error: 1, degraded: 2, ok: 3 };

/** Stations by concern, then by name; a state the app does not know comes before `ok`. */
export function byConcern(a: FleetStation, b: FleetStation): number {
  const rank = (station: FleetStation) => CONCERN[station.state] ?? 2.5;
  return rank(a) - rank(b) || stationNamesOf(a).primary.localeCompare(stationNamesOf(b).primary);
}

function timestampMs(value: string | null | undefined): number {
  if (!value) return Number.POSITIVE_INFINITY;
  const parsed = Date.parse(value);
  return Number.isNaN(parsed) ? Number.POSITIVE_INFINITY : parsed;
}

/** Bench order: oldest-registered (`prepared_at`) first, then primary name and id. */
export function byPreparedAge(a: FleetStation, b: FleetStation): number {
  const timeA = timestampMs(a.prepared_at ?? a.first_report_at);
  const timeB = timestampMs(b.prepared_at ?? b.first_report_at);
  return (
    timeA - timeB ||
    stationNamesOf(a).primary.localeCompare(stationNamesOf(b).primary) ||
    a.id.localeCompare(b.id)
  );
}

/** Alphabetical order by primary display name, with id as tie-breaker. */
export function byDisplayName(a: FleetStation, b: FleetStation): number {
  return (
    stationNamesOf(a).primary.localeCompare(stationNamesOf(b).primary) || a.id.localeCompare(b.id)
  );
}

/** The dot of a station's state as the server judges it; out of contact is as bad as a fault. */
export function stateTone(state: string): Tone | "unknown" {
  switch (state) {
    case "ok":
      return "success";
    case "degraded":
      return "warning";
    case "error":
    case "silent":
      return "danger";
    default:
      return "unknown";
  }
}

/**
 * Whether a `prepared` bench station has been quiet longer than `BENCH_IDLE_MS`
 * (switched off on the bench: normal, shown as last reported rather than live).
 */
export function isBenchIdle(
  station: Pick<FleetStation, "lifecycle" | "last_report_at">,
  now: Date,
): boolean {
  if (station.lifecycle !== "prepared" || !station.last_report_at) return false;
  const lastMs = Date.parse(station.last_report_at);
  if (Number.isNaN(lastMs)) return false;
  return now.getTime() - lastMs >= BENCH_IDLE_MS;
}

/**
 * State dot tone for a `prepared` bench station: never shows the alarm colour
 * for silence, and uses a hollow dot once the bench device is switched off
 * (`idle = true`) so weeks-old reports never read as live green.
 */
export function benchStateTone(state: string, past = false, idle = false): Tone | "unknown" {
  if (past || idle || state === "silent" || state === "pending") return "unknown";
  return stateTone(state);
}

/**
 * Header dot tone for any station card or detail page: retired stations are
 * always neutral (never coloured as a present state), delivered stations are
 * hollow unknown, bench stations respect idle/silence rules, and field stations
 * use their live state tone.
 */
export function stationCardTone(
  station: Pick<FleetStation, "lifecycle" | "state" | "last_report_at">,
  now: Date,
  past = false,
): Tone | "unknown" {
  if (station.lifecycle === "retired") return "neutral";
  if (station.lifecycle === "delivered") return "unknown";
  if (station.lifecycle === "prepared") {
    return benchStateTone(station.state, past, isBenchIdle(station, now));
  }
  return past ? "unknown" : stateTone(station.state);
}

/** `data-state` attribute for a station card or detail page (`retired` is never `ok`). */
export function stationCardDataState(station: Pick<FleetStation, "lifecycle" | "state">): string {
  return station.lifecycle === "retired" ? "retired" : station.state;
}

/**
 * Whether a station's last report values represent historical data rather than
 * live state (retired, delivered, switched-off bench device, silent field
 * station, or stale list after a failed refresh).
 */
export function isHistoricalDetail(
  station: Pick<FleetStation, "lifecycle" | "state" | "last_report_at">,
  now: Date,
  past = false,
): boolean {
  if (past || station.lifecycle === "retired" || station.lifecycle === "delivered") return true;
  if (station.lifecycle === "prepared") return isBenchIdle(station, now);
  return station.state === "silent";
}

export interface BenchFacts {
  recording: string | null;
  clock: string | null;
}

/**
 * Microphone recording count and clock summary for a `prepared` bench card,
 * marked as "Last reported" whenever the device is switched off (`isBenchIdle`)
 * or the list is stale (`past`).
 */
export function formatBenchFacts(
  station: FleetStation,
  now: Date,
  locale: string,
  past = false,
): BenchFacts {
  const historical = past || isBenchIdle(station, now);
  const recording = station.report?.status?.recording ?? null;
  const clock = formatClockSummary(station, locale);
  return {
    recording: recording
      ? reportedLabel(
          m.status_recording_count({
            recording: recording.recording_count,
            expected: recording.expected_count,
          }),
          historical,
        )
      : null,
    clock: clock ? reportedLabel(clock, historical) : null,
  };
}

export type StationPageFetcher = (
  cursor: string | undefined,
  signal: AbortSignal,
) => Promise<ApiResult<FleetStationPage>>;

/**
 * Follows `GET /stations` pages via `next_cursor` up to `maxPages`. Deduplicates
 * stations by `id` across pages, stops on a repeated cursor or at `maxPages`
 * while keeping `next_cursor` non-null so callers know the list is truncated,
 * and returns any non-ok page error directly.
 */
export async function fetchStationPages(
  fetchPage: StationPageFetcher,
  signal: AbortSignal,
  maxPages = MAX_STATION_PAGES,
): Promise<ApiResult<FleetStationPage>> {
  const seenIds = new Set<string>();
  const seenCursors = new Set<string>();
  const items: FleetStation[] = [];
  let cursor: string | undefined;
  let pages = 0;

  while (true) {
    if (signal.aborted) return { kind: "unreachable" };
    const result = await fetchPage(cursor, signal);
    if (result.kind !== "ok") return result;
    pages += 1;
    for (const station of result.data.items) {
      if (!seenIds.has(station.id)) {
        seenIds.add(station.id);
        items.push(station);
      }
    }
    const next = result.data.next_cursor;
    if (!next) {
      return { kind: "ok", data: { items, next_cursor: null }, response: result.response };
    }
    if (seenCursors.has(next) || pages >= maxPages) {
      return { kind: "ok", data: { items, next_cursor: next }, response: result.response };
    }
    seenCursors.add(next);
    cursor = next;
  }
}

export interface LifecycleCounts {
  prepared: number | null;
  delivered: number | null;
}

/**
 * Counts `prepared` and `delivered` stations from a combined paged read.
 * Returns nulls whenever the read failed or hit the page cap, so an unread
 * count is omitted rather than shown as 0.
 */
export function countLifecycles(result: ApiResult<FleetStationPage>): LifecycleCounts {
  if (result.kind !== "ok" || result.data.next_cursor !== null) {
    return { prepared: null, delivered: null };
  }
  let prepared = 0;
  let delivered = 0;
  for (const station of result.data.items) {
    if (station.lifecycle === "prepared") prepared += 1;
    else if (station.lifecycle === "delivered") delivered += 1;
  }
  return { prepared, delivered };
}

/**
 * Counts one lifecycle from a dedicated paged read; returns null on error or
 * truncation so an unread count is never shown as 0.
 */
export function countSingleLifecycle(
  result: ApiResult<FleetStationPage>,
  target: "prepared" | "delivered",
): number | null {
  if (result.kind !== "ok" || result.data.next_cursor !== null) return null;
  let count = 0;
  for (const station of result.data.items) {
    if (station.lifecycle === target) count += 1;
  }
  return count;
}

export type LifecycleCountScope = "both" | "prepared" | "delivered";

/**
 * Updates lifecycle counts from one completed or timed-out read. Ignored when
 * `superseded` (a newer view or unmount cancelled the read); otherwise a
 * failure, timeout (`unreachable`), or truncation clears the affected count(s)
 * to null so an unreadable count never keeps an old number or shows 0.
 */
export function nextLifecycleCounts(
  current: LifecycleCounts,
  scope: LifecycleCountScope,
  result: ApiResult<FleetStationPage>,
  superseded: boolean,
): LifecycleCounts {
  if (superseded) return current;
  if (scope === "both") return countLifecycles(result);
  if (scope === "prepared") {
    return { ...current, prepared: countSingleLifecycle(result, "prepared") };
  }
  return { ...current, delivered: countSingleLifecycle(result, "delivered") };
}

export interface StationListSnapshot {
  view: StationLifecycleView;
  state: StationStateFilter;
  page: FleetStationPage;
}

/**
 * Projects `Query<StationListSnapshot>` onto the currently active `(view, state)`.
 * While `Query.load` still holds an `ok` answer from another view or state
 * filter, returns `{ kind: "loading" }` instead of filtering stale rows into a
 * false empty state.
 */
export function viewQueryState(
  queryState: QueryState<StationListSnapshot>,
  view: StationLifecycleView,
  state: StationStateFilter,
): QueryState<FleetStationPage> {
  if (queryState.kind !== "ok") return queryState;
  if (queryState.data.view !== view || queryState.data.state !== state) {
    return { kind: "loading" };
  }
  return queryState.stale
    ? { kind: "ok", data: queryState.data.page, stale: queryState.stale }
    : { kind: "ok", data: queryState.data.page };
}

/**
 * The rows last loaded for this view, whatever state filter they answered. The
 * filter controls are built from them, so that they do not disappear under the
 * user while the answer to another state filter is on its way.
 */
export function heldItemsOf(
  queryState: QueryState<StationListSnapshot>,
  view: StationLifecycleView,
): FleetStation[] {
  return queryState.kind === "ok" && queryState.data.view === view
    ? queryState.data.page.items
    : [];
}

/**
 * Decides which empty state the field view should display when zero field
 * stations are shown: `"none_reported"` only when the fleet holds no stations
 * in any other lifecycle either, and `"none_in_field"` whenever bench,
 * delivered, or retired stations exist.
 */
export function fieldEmptyKind(
  rawItems: readonly FleetStation[],
  counts: LifecycleCounts,
): "none_reported" | "none_in_field" {
  if (rawItems.length > 0 || (counts.prepared ?? 0) > 0 || (counts.delivered ?? 0) > 0) {
    return "none_in_field";
  }
  return "none_reported";
}

/** Localized page-cap notice when `next_cursor` remained non-null after `MAX_STATION_PAGES`. */
export function stationsCutText(shownCount: number, loadedCount: number, locale: string): string {
  if (shownCount > 0) {
    return m.fleet_stations_cut({ count: formatNumber(shownCount, locale) });
  }
  return m.fc_stations_cut_none({ loaded: formatNumber(loadedCount, locale) });
}

/**
 * The zone a station's times are told in, in the server's order: the zone of
 * its detection timeline, then the station's own, each only if the browser
 * knows it. Null when neither is known: the card then tells UTC and says so.
 */
export function zoneOf(station: FleetStation): string | null {
  return (
    knownZone(station.report?.detection_timeline?.timezone) ??
    knownZone(station.report?.station.timezone)
  );
}

/** A microphone's name as the last report of any station names it, or null. */
export function microphoneNameIn(stations: FleetStation[], id: string): string | null {
  for (const station of stations) {
    const found = station.report?.microphones?.find((microphone) => microphone.id === id);
    if (found) return found.name;
  }
  return null;
}

export interface ClockInfo {
  synced: boolean | null;
  offsetS: number | null;
  off: boolean;
}

/** What a station's report and arrival offset say about its clock. */
export function clockInfo(station: FleetStation): ClockInfo {
  const synced = station.report?.status?.clock.synced ?? null;
  const offsetS = station.clock_offset_s;
  const off = offsetS !== null && Math.abs(offsetS) > CLOCK_OFFSET_LIMIT_S;
  return { synced, offsetS, off };
}

/** Short human-readable summary of a station's clock, or null if unknown. */
export function formatClockSummary(station: FleetStation, locale: string): string | null {
  const { synced, offsetS, off } = clockInfo(station);
  if (off && offsetS !== null) {
    return m.fleet_clock_offset({ seconds: formatNumber(Math.round(Math.abs(offsetS)), locale) });
  }
  if (synced === false) return m.fleet_clock_unsynced();
  if (synced === true) return m.fleet_clock_synced();
  return null;
}

/** Summary of the station's booted A/B slot and acceptance state, or null when absent. */
export function formatSlotSummary(station: FleetStation): string | null {
  const slot = station.report?.station.software?.slot;
  if (!slot) return null;
  return slot.accepted
    ? m.fc_slot_accepted({ slot: slot.booted })
    : m.fc_slot_not_accepted({ slot: slot.booted });
}

export interface DayCount {
  detections: number;
  species: number;
}

function calendarDay(date: Date, timeZone: string): string {
  return new Intl.DateTimeFormat("en-CA", {
    timeZone,
    year: "numeric",
    month: "2-digit",
    day: "2-digit",
  }).format(date);
}

/**
 * Today's detections and species from the station's reported daily timeline,
 * matched in the station's time zone. Null if the report carries no timeline.
 */
export function detectionsToday(station: FleetStation, now: Date): DayCount | null {
  const timeline = station.report?.detection_timeline;
  if (!timeline) return null;
  const zone = zoneOf(station) ?? "UTC";
  const today = calendarDay(now, zone);
  const bucket = timeline.items.find((item) => calendarDay(new Date(item.start), zone) === today);
  return {
    detections: bucket?.detection_count ?? 0,
    species: bucket?.species_count ?? 0,
  };
}

/** Software version reported by the station (`report.station.software.version`). */
export function softwareVersionOf(station: FleetStation): string | null {
  const version = station.report?.station.software?.version;
  return typeof version === "string" && version.trim() !== "" ? version : null;
}

/** Count of reports the station could not deliver before its last contact (`report.dropped_count`). */
export function droppedReportsCount(station: FleetStation): number {
  const count = station.report?.dropped_count;
  return typeof count === "number" && Number.isFinite(count) && count > 0 ? Math.round(count) : 0;
}

/**
 * State marking for dropped reports: warning while any report was dropped
 * (or hollow `"unknown"` while the page is showing stale data), null when zero.
 */
export function droppedReportsTone(count: number, past = false): Tone | "unknown" | null {
  if (count <= 0) return null;
  return past ? "unknown" : "warning";
}

/** Count of missing microphones reported by a station (`report.status.recording.missing_count`), or 0. */
export function missingMicrophonesCount(
  station: Pick<FleetStation, "report" | "degraded_reasons">,
): number {
  const reported = station.report?.status?.recording?.missing_count;
  if (typeof reported === "number" && Number.isFinite(reported) && reported > 0) {
    return Math.round(reported);
  }
  return station.degraded_reasons?.includes("microphone_missing") ? 1 : 0;
}

/** Localized degraded reasons for a station, empty unless the station is degraded. */
export function degradedReasonLabels(
  station: Pick<FleetStation, "state" | "degraded_reasons" | "report">,
): string[] {
  if (station.state !== "degraded" || !station.degraded_reasons?.length) return [];
  const missing = missingMicrophonesCount(station);
  return station.degraded_reasons.map((reason) =>
    degradedReasonLabel(reason, reason === "microphone_missing" ? missing : undefined),
  );
}
