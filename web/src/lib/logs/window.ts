// Pure helpers for log search, past time windows, structured field formatting,
// and shared period controls (`1h`, `24h`, custom `from`/`to`) reused by
// `LogsCard.svelte` and `UploadsCard.svelte`.
import { put } from "#lib/api/address.ts";
import { formatDateTime, formatWindow } from "#lib/format/time.ts";
import { m } from "#lib/paraglide/messages.js";
import type { Params } from "#lib/range/range.ts";
import { offsetMs } from "#lib/range/zone.ts";
import type { LiveState, LogLevel, LogQuery } from "./live.svelte.ts";

/** Longest text search (`q`) accepted by `GET /logs` (`routes/logs.py`). */
export const LOG_SEARCH_MAX = 200;

/** Longest component id accepted by `GET /logs` (`routes/logs.py`). */
const LOG_COMPONENT_MAX = 200;

/** Levels accepted by `GET /logs` and `GET /logs/stream`, lowest first. */
export const LOG_LEVELS = ["debug", "info", "warning", "error", "critical"] as const;

/** Presets shared by logs look-back (R4) and uploads period narrowing (R5). */
export const PERIOD_PRESETS = ["1h", "24h"] as const;
export type PeriodPreset = (typeof PERIOD_PRESETS)[number];

/** A local wall-clock instant to the minute, matching `<input type="datetime-local">`. */
export interface WallMinute {
  year: number;
  /** 1 to 12. */
  month: number;
  day: number;
  hour: number;
  minute: number;
}

/** A period selection: open (`none`), preset (`1h` / `24h`), or custom bounds. */
export type PeriodChoice =
  | { kind: "none" }
  | { kind: "preset"; preset: PeriodPreset }
  | { kind: "custom"; from: WallMinute | null; to: WallMinute | null };

/** URL query parameter names used to store a card's period choice. */
export interface PeriodKeys {
  preset: string;
  from: string;
  to: string;
}

export const LOG_PERIOD_KEYS: PeriodKeys = {
  preset: "log_window",
  from: "log_from",
  to: "log_to",
};

export const UPLOAD_PERIOD_KEYS: PeriodKeys = {
  preset: "uploads_period",
  from: "uploads_from",
  to: "uploads_to",
};

/** Why a custom period's bounds were refused. */
export type CustomPeriodError = "invalid" | "clock_change";

/** Resolved UTC bounds for an API request (`from` inclusive, `to` exclusive). */
export interface ResolvedPeriod {
  from?: string;
  to?: string;
  fromDate?: Date;
  toDate?: Date;
  invalid?: CustomPeriodError;
}

/** Combined filter state of the Logs card, kept in the page URL. */
export interface LogFilters {
  service: string;
  level: LogLevel | "";
  search: string;
  period: PeriodChoice;
}

/** One structured field of a `LogLine`, formatted strictly as plain text. */
export interface LogFieldEntry {
  key: string;
  value: string;
  multiline: boolean;
}

const minuteFormatters = new Map<string, Intl.DateTimeFormat>();

function minuteFormatter(zone: string): Intl.DateTimeFormat {
  let found = minuteFormatters.get(zone);
  if (!found) {
    found = new Intl.DateTimeFormat("en-US", {
      timeZone: zone,
      hourCycle: "h23",
      year: "numeric",
      month: "2-digit",
      day: "2-digit",
      hour: "2-digit",
      minute: "2-digit",
    });
    minuteFormatters.set(zone, found);
  }
  return found;
}

const WALL_MINUTE = /^(\d{4})-(\d{2})-(\d{2})T(\d{2}):(\d{2})(?::\d{2})?$/;

function two(value: number): string {
  return String(value).padStart(2, "0");
}

/** Formats a wall-clock minute as `YYYY-MM-DDTHH:MM` for `datetime-local` and URLs. */
export function formatWallMinute(wall: WallMinute): string {
  return `${String(wall.year).padStart(4, "0")}-${two(wall.month)}-${two(wall.day)}T${two(wall.hour)}:${two(wall.minute)}`;
}

/** Parses `YYYY-MM-DDTHH:MM` (optional `:SS`), validating calendar date and clock bounds. */
export function parseWallMinute(text: string | null | undefined): WallMinute | null {
  const match = WALL_MINUTE.exec((text ?? "").trim());
  if (!match) return null;
  const [year, month, day, hour, minute] = match.slice(1).map(Number) as [
    number,
    number,
    number,
    number,
    number,
  ];
  if (month < 1 || month > 12 || day < 1 || day > 31 || hour > 23 || minute > 59) return null;
  const check = new Date(Date.UTC(year, month - 1, day));
  if (
    check.getUTCFullYear() !== year ||
    check.getUTCMonth() !== month - 1 ||
    check.getUTCDate() !== day
  ) {
    return null;
  }
  return { year, month, day, hour, minute };
}

/** Local wall-clock minute of `instant` in IANA `zone`. */
export function wallMinuteOf(instant: Date, zone: string): WallMinute {
  const parts: Record<string, number> = {};
  for (const part of minuteFormatter(zone).formatToParts(instant)) {
    if (part.type !== "literal") parts[part.type] = Number(part.value);
  }
  return {
    year: parts.year ?? 0,
    month: parts.month ?? 1,
    day: parts.day ?? 1,
    hour: parts.hour ?? 0,
    minute: parts.minute ?? 0,
  };
}

/** Converts a local wall-clock minute in `zone` to its UTC `Date` (DST-aware two-pass). */
export function zonedMinute(wall: WallMinute, zone: string): Date {
  const guess = Date.UTC(wall.year, wall.month - 1, wall.day, wall.hour, wall.minute);
  const first = guess - offsetMs(new Date(guess), zone);
  return new Date(guess - offsetMs(new Date(first), zone));
}

function wallMinuteOrder(wall: WallMinute): number {
  return Date.UTC(wall.year, wall.month - 1, wall.day, wall.hour, wall.minute);
}

function isPeriodPreset(value: string | null): value is PeriodPreset {
  return (PERIOD_PRESETS as readonly string[]).includes(value ?? "");
}

/** Reads a card's period choice from URL params; invalid custom bounds fall back to preset/none. */
export function parsePeriod(params: Params, keys: PeriodKeys): PeriodChoice {
  const rawFrom = params.get(keys.from);
  const rawTo = params.get(keys.to);
  const from = parseWallMinute(rawFrom);
  const to = parseWallMinute(rawTo);
  const fromOk = rawFrom === null || rawFrom === "" || from !== null;
  const toOk = rawTo === null || rawTo === "" || to !== null;
  if (
    fromOk &&
    toOk &&
    (from !== null || to !== null) &&
    (from === null || to === null || wallMinuteOrder(to) > wallMinuteOrder(from))
  ) {
    return { kind: "custom", from, to };
  }
  const preset = params.get(keys.preset);
  if (isPeriodPreset(preset)) return { kind: "preset", preset };
  return { kind: "none" };
}

/** Writes a card's period choice into URL params while keeping every other parameter. */
export function withPeriod(
  params: Params,
  choice: PeriodChoice,
  keys: PeriodKeys,
): URLSearchParams {
  const next = new URLSearchParams(params.toString());
  next.delete(keys.preset);
  next.delete(keys.from);
  next.delete(keys.to);
  if (choice.kind === "preset") {
    next.set(keys.preset, choice.preset);
  } else if (choice.kind === "custom") {
    if (choice.from) next.set(keys.from, formatWallMinute(choice.from));
    if (choice.to) next.set(keys.to, formatWallMinute(choice.to));
  }
  return next;
}

/**
 * Returns why a custom period choice cannot be queried in `zone`, or null when
 * its resolved instants are valid. Detects wall-ordered bounds that invert or
 * collapse across a spring-forward clock change in `zone`.
 */
export function customPeriodError(choice: PeriodChoice, zone: string): CustomPeriodError | null {
  if (choice.kind !== "custom") return null;
  if (choice.from === null && choice.to === null) return "invalid";
  if (choice.from !== null && choice.to !== null) {
    if (wallMinuteOrder(choice.to) <= wallMinuteOrder(choice.from)) return "invalid";
    const fromDate = zonedMinute(choice.from, zone);
    const toDate = zonedMinute(choice.to, zone);
    if (toDate.getTime() <= fromDate.getTime()) return "clock_change";
  }
  return null;
}

/** Localized explanation for a refused custom period (`invalid` or `clock_change`). */
export function periodErrorText(reason: CustomPeriodError, zone: string): string {
  return reason === "clock_change" ? m.fu_period_clock_change({ zone }) : m.sd_period_invalid();
}

/** Validates free `from`/`to` `datetime-local` inputs in `zone`; at least one bound, ordered as instants. */
export function parseCustomInputs(
  fromText: string,
  toText: string,
  zone = "UTC",
):
  | { ok: true; choice: Extract<PeriodChoice, { kind: "custom" }> }
  | { ok: false; reason: CustomPeriodError } {
  const trimmedFrom = fromText.trim();
  const trimmedTo = toText.trim();
  if (trimmedFrom === "" && trimmedTo === "") return { ok: false, reason: "invalid" };
  const from = trimmedFrom === "" ? null : parseWallMinute(trimmedFrom);
  const to = trimmedTo === "" ? null : parseWallMinute(trimmedTo);
  if ((trimmedFrom !== "" && from === null) || (trimmedTo !== "" && to === null)) {
    return { ok: false, reason: "invalid" };
  }
  const choice: Extract<PeriodChoice, { kind: "custom" }> = { kind: "custom", from, to };
  const reason = customPeriodError(choice, zone);
  if (reason !== null) return { ok: false, reason };
  return { ok: true, choice };
}

/** Resolves a period choice into ISO-8601 UTC `from`/`to` parameters at `now` in `zone`. */
export function resolvePeriod(choice: PeriodChoice, now: Date, zone: string): ResolvedPeriod {
  if (choice.kind === "none") return {};
  if (choice.kind === "preset") {
    const spanMs = choice.preset === "1h" ? 3_600_000 : 86_400_000;
    const fromDate = new Date(now.getTime() - spanMs);
    const toDate = new Date(now.getTime());
    return {
      from: fromDate.toISOString(),
      to: toDate.toISOString(),
      fromDate,
      toDate,
    };
  }
  const invalid = customPeriodError(choice, zone);
  if (invalid !== null) return { invalid };
  const fromDate = choice.from ? zonedMinute(choice.from, zone) : undefined;
  const toDate = choice.to ? zonedMinute(choice.to, zone) : undefined;
  return {
    ...(fromDate ? { from: fromDate.toISOString(), fromDate } : {}),
    ...(toDate ? { to: toDate.toISOString(), toDate } : {}),
  };
}

/** Stable key identifying a period choice for reactive effects. */
export function periodKey(choice: PeriodChoice): string {
  if (choice.kind === "none") return "none";
  if (choice.kind === "preset") return `preset:${choice.preset}`;
  return `custom:${choice.from ? formatWallMinute(choice.from) : ""}..${choice.to ? formatWallMinute(choice.to) : ""}`;
}

/** Default initial `datetime-local` values (last hour) when opening the custom period form. */
export function defaultCustomBounds(now: Date, zone: string): { from: string; to: string } {
  return {
    from: formatWallMinute(wallMinuteOf(new Date(now.getTime() - 3_600_000), zone)),
    to: formatWallMinute(wallMinuteOf(now, zone)),
  };
}

/** Editable custom `from`/`to` inputs plus the URL period key they last synced with. */
export interface CustomDraft {
  from: string;
  to: string;
  invalid: boolean;
  syncedKey: string;
}

/**
 * Syncs custom `from`/`to` inputs when the URL's period itself changes
 * (navigation or Apply), while preserving unsaved edits when another filter
 * changes and the URL's period stays identical.
 */
export function syncCustomDraft(draft: CustomDraft, period: PeriodChoice): CustomDraft {
  const nextKey = periodKey(period);
  if (nextKey === draft.syncedKey) return draft;
  if (period.kind === "custom") {
    return {
      from: period.from ? formatWallMinute(period.from) : "",
      to: period.to ? formatWallMinute(period.to) : "",
      invalid: false,
      syncedKey: nextKey,
    };
  }
  return { ...draft, syncedKey: nextKey };
}

/** Human-readable localized label for an active period choice, including resolved preset bounds. */
export function describePeriod(
  choice: PeriodChoice,
  resolved: ResolvedPeriod,
  locale: string,
  zone: string,
): string | null {
  if (choice.kind === "none") return null;
  if (choice.kind === "preset") {
    const preset = choice.preset === "1h" ? m.sd_period_1h() : m.sd_period_24h();
    if (resolved.fromDate && resolved.toDate) {
      return m.sd_period_preset_window({
        preset,
        bounds: formatWindow(resolved.fromDate, resolved.toDate, locale, zone),
      });
    }
    return preset;
  }
  if (resolved.fromDate && resolved.toDate) {
    return formatWindow(resolved.fromDate, resolved.toDate, locale, zone);
  }
  if (resolved.fromDate) {
    return m.sd_period_from_only({ from: formatDateTime(resolved.fromDate, locale, zone) });
  }
  if (resolved.toDate) {
    return m.sd_period_to_only({ to: formatDateTime(resolved.toDate, locale, zone) });
  }
  return null;
}

function parseLogLevel(value: string | null): LogLevel | "" {
  return (LOG_LEVELS as readonly string[]).includes(value ?? "") ? (value as LogLevel) : "";
}

/** Reads the Logs card's combined filters from URL parameters. */
export function parseLogFilters(params: Params): LogFilters {
  const service = (params.get("log_service") ?? "").trim().slice(0, LOG_COMPONENT_MAX);
  const level = parseLogLevel(params.get("log_level"));
  const search = (params.get("log_q") ?? "").trim().slice(0, LOG_SEARCH_MAX);
  const period = parsePeriod(params, LOG_PERIOD_KEYS);
  return { service, level, search, period };
}

/** Writes the Logs card's combined filters into URL parameters, keeping all others. */
export function withLogFilters(params: Params, filters: LogFilters): URLSearchParams {
  const next = withPeriod(params, filters.period, LOG_PERIOD_KEYS);
  const service = filters.service.trim().slice(0, LOG_COMPONENT_MAX);
  const search = filters.search.trim().slice(0, LOG_SEARCH_MAX);
  put(next, "log_service", service === "" ? null : service);
  put(next, "log_level", filters.level === "" ? null : filters.level);
  put(next, "log_q", search === "" ? null : search);
  return next;
}

/** Stable key for the Logs card's filter state. */
export function logFiltersKey(filters: LogFilters): string {
  return `${filters.service}|${filters.level}|${filters.search}|${periodKey(filters.period)}`;
}

/** Whether any filter or past window is active on the Logs card. */
export function hasActiveLogFilters(filters: LogFilters): boolean {
  return (
    filters.service !== "" ||
    filters.level !== "" ||
    filters.search.trim() !== "" ||
    filters.period.kind !== "none"
  );
}

/** Builds the `GET /logs` request query and its resolved period from UI filters. */
export function buildLogQuery(
  filters: LogFilters,
  now: Date,
  zone: string,
): { query: LogQuery; resolved: ResolvedPeriod } {
  const resolved = resolvePeriod(filters.period, now, zone);
  const search = filters.search.trim().slice(0, LOG_SEARCH_MAX);
  const query: LogQuery = {
    ...(filters.service ? { component_id: [filters.service] } : {}),
    ...(filters.level ? { min_level: filters.level } : {}),
    ...(search ? { q: search } : {}),
    ...(resolved.from ? { from: resolved.from } : {}),
    ...(resolved.to ? { to: resolved.to } : {}),
  };
  return { query, resolved };
}

/** Names every active filter on the Logs card for an empty-result explanation. */
export function describeLogFilters(
  filters: LogFilters,
  resolved: ResolvedPeriod,
  labels: {
    serviceLabel: (id: string) => string;
    levelLabel: (level: LogLevel) => string;
  },
  locale: string,
  zone: string,
): string[] {
  const parts: string[] = [];
  if (filters.service) {
    parts.push(m.sd_logs_filter_service({ value: labels.serviceLabel(filters.service) }));
  }
  if (filters.level) {
    parts.push(m.sd_logs_filter_level({ value: labels.levelLabel(filters.level) }));
  }
  const search = filters.search.trim();
  if (search) {
    parts.push(m.sd_logs_filter_search({ value: search }));
  }
  const windowLabel = describePeriod(filters.period, resolved, locale, zone);
  if (windowLabel) {
    parts.push(m.sd_logs_filter_window({ value: windowLabel }));
  }
  return parts;
}

/**
 * Whether the logs card should show its empty-result notice: only when a read
 * has actually completed with zero lines and the card is not loading, waiting
 * to reconnect, errored, or stopped.
 */
export function shouldShowLogEmpty(
  lineCount: number,
  loaded: boolean,
  stateKind: LiveState["kind"],
): boolean {
  if (lineCount > 0 || !loaded) return false;
  return stateKind === "live" || stateKind === "window" || stateKind === "connecting";
}

/** Turns a log line's structured `fields` object into plain-text key/value entries. */
export function logFieldEntries(
  fields: Record<string, unknown> | null | undefined,
): LogFieldEntry[] {
  if (!fields || typeof fields !== "object" || Array.isArray(fields)) return [];
  return Object.entries(fields).map(([key, value]) => {
    if (value === null) return { key, value: "null", multiline: false };
    if (value === undefined) return { key, value: "undefined", multiline: false };
    if (typeof value === "string") {
      return { key, value, multiline: value.includes("\n") };
    }
    if (typeof value === "number" || typeof value === "boolean") {
      return { key, value: String(value), multiline: false };
    }
    const compact = JSON.stringify(value);
    if (compact.length <= 60) return { key, value: compact, multiline: false };
    return { key, value: JSON.stringify(value, null, 2), multiline: true };
  });
}
