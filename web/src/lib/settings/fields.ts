// The station's settings as rows a person reads (GET /settings). No field is
// listed here: every field the station sends is shown, so a field a later
// release adds to a section appears without a change to the app.
//
// - The label is the message `settings_field_<section>_<path>` (a nested
//   field's path joined by `_`); a field without one is shown by its name, as
//   it came (labels.ts does the same for enum values).
// - The value is formatted by the unit its name ends in (contract,
//   Conventions; ADR-0033): `_percent`, `_bytes_per_s`, `_bytes`, `_s`, `_h`,
//   `_days`, `_hz`, `_db`; a `confidence` is 0–1. A daily window `{start,
//   end}` reads as a span on the station's clock, a day (`2026-12-06`) as a
//   date, a nested object as its own rows. Where `null`, `0` or `""` has a
//   meaning of its own, the tables below say it.
import type { Schemas } from "#lib/api/client.ts";
import { type Problem, problemErrors } from "#lib/api/problem.ts";
import { formatBytes } from "#lib/format/bytes.ts";
import { formatDays, formatDuration, formatSampleRate } from "#lib/format/duration.ts";
import { formatConfidence, formatPercent } from "#lib/format/number.ts";
import { formatDate } from "#lib/format/time.ts";
import { messageByKey } from "#lib/i18n/locale.svelte.ts";
import { analyzerLabel } from "#lib/labels.ts";
import { m } from "#lib/paraglide/messages.js";

/** The key of `GET /settings` that is no section. */
export const INVALID_KEY = "invalid_sections";

type Values = Record<string, unknown>;

/** One row of a section: what it is, and its value for a person. */
export interface SettingRow {
  key: string;
  term: string;
  value: string;
}

/** One section as the page shows it: its rows, or the problem that keeps them back. */
export interface SettingsSection {
  name: string;
  title: string;
  rows: SettingRow[];
  problem: Schemas["Problem"] | null;
}

const SECTION_TITLES: Record<string, () => string> = {
  recording: () => m.settings_section_recording(),
  storage: () => m.settings_section_storage(),
  sync: () => m.settings_section_sync(),
};

/** A section's title: the app's words, an analyzer under its maker's name. */
export function sectionTitle(name: string): string {
  return own(SECTION_TITLES, name)?.() ?? analyzerLabel(name);
}

/** A field's label, or its path as it came. */
export function fieldLabel(section: string, path: string[]): string {
  return messageByKey(`settings_field_${section}_${path.join("_")}`) ?? path.join(" › ");
}

/** The entry of `table` for `key`, never one `Object.prototype` lends it (`constructor`). */
function own<T>(table: Record<string, T>, key: string): T | undefined {
  return Object.hasOwn(table, key) ? table[key] : undefined;
}

export type BirdnetModel = Schemas["BirdnetSettings"]["model"];
export type ProcessingOrder = Schemas["BirdnetSettings"]["processing_order"];

/** Exhaustive labels for every `BirdnetSettings.model` in the OpenAPI contract. */
export const BIRDNET_MODEL_LABELS: Record<BirdnetModel, () => string> = {
  auto: () => m.settings_model_auto(),
  "birdnet-2.4": () => m.settings_model_birdnet_2_4(),
  "birdnet-plus-3.0-10k-bnl": () => m.settings_model_birdnet_plus_3_0_10k_bnl(),
  "birdnet-plus-3.0-12k": () => m.settings_model_birdnet_plus_3_0_12k(),
  "birdnet-plus-3.0-12k-fp16": () => m.settings_model_birdnet_plus_3_0_12k_fp16(),
};

/** Exhaustive labels for every `processing_order` in the OpenAPI contract. */
export const PROCESSING_ORDER_LABELS: Record<ProcessingOrder, () => string> = {
  oldest_first: () => m.settings_order_oldest_first(),
  newest_first: () => m.settings_order_newest_first(),
};

const WORDS: Record<string, () => string> = {
  ...PROCESSING_ORDER_LABELS,
  ...BIRDNET_MODEL_LABELS,
};

/** What `null` means for a field, where the station gives it a meaning. */
const NULL_WORDS: Record<string, () => string> = {
  "sync.bandwidth_limit_bytes_per_s": () => m.settings_value_unlimited(),
  "sync.window": () => m.settings_value_always(),
  "storage.detection_max_age_days": () => m.settings_value_keep(),
  "sync.archive.budget_bytes": () => m.settings_value_no_budget(),
};

/** What `0` means for a field, where it is no quantity. */
const ZERO_WORDS: Record<string, () => string> = {
  "storage.wal_checkpoint_interval_s": () => m.settings_value_never(),
  // 0 days keeps every detection, as `null` does (openapi.yaml, `StorageSettings`).
  "storage.detection_max_age_days": () => m.settings_value_keep(),
};

/** A day without a time (`2026-12-06`), as the station stores a date. */
const DAY = /^\d{4}-\d{2}-\d{2}$/;

function isWindow(value: unknown): value is { start: string; end: string } {
  if (typeof value !== "object" || value === null || Array.isArray(value)) return false;
  const keys = Object.keys(value);
  return (
    keys.length === 2 &&
    typeof (value as Values).start === "string" &&
    typeof (value as Values).end === "string"
  );
}

function decimal(value: number, locale: string, digits: number): string {
  return new Intl.NumberFormat(locale, { maximumFractionDigits: digits }).format(value);
}

function unit(value: number, name: string, locale: string, digits: number): string {
  return new Intl.NumberFormat(locale, {
    style: "unit",
    unit: name,
    unitDisplay: "short",
    maximumFractionDigits: digits,
  }).format(value);
}

/** Seconds: below a minute with its fraction (`0.25 s`), above as a duration. */
function seconds(value: number, locale: string): string {
  return value >= 60 ? formatDuration(value, locale) : unit(value, "second", locale, 2);
}

function hertz(value: number, locale: string): string {
  return value >= 1000 ? formatSampleRate(value, locale) : `${decimal(value, locale, 1)}\u00a0Hz`;
}

function number(name: string, value: number, locale: string): string {
  if (name.endsWith("_percent"))
    return formatPercent(value, locale, Number.isInteger(value) ? 0 : 1);
  if (name.endsWith("_bytes_per_s"))
    return m.settings_per_second({ amount: formatBytes(value, locale) });
  if (name.endsWith("_bytes")) return formatBytes(value, locale);
  if (name.endsWith("_s")) return seconds(value, locale);
  if (name.endsWith("_h")) return unit(value, "hour", locale, 1);
  if (name.endsWith("_days")) return formatDays(value, locale);
  if (name.endsWith("_hz")) return hertz(value, locale);
  if (name.endsWith("_db")) return `${decimal(value, locale, 1)}\u00a0dB`;
  if (name.includes("confidence")) return formatConfidence(value, locale);
  return decimal(value, locale, 2);
}

/**
 * Windows a service reads in UTC while the station has no time zone, and on
 * the station's wall clock once it has one (the uploader, `sync.window`).
 */
const UTC_WITHOUT_ZONE = new Set(["sync.window"]);

/**
 * One value for a person; `where` is `section.path`, for the meaning of
 * `null`. `zoneless`: the station has no time zone, so a window that then
 * counts in UTC says so.
 */
export function formatSetting(
  where: string,
  value: unknown,
  locale: string,
  zoneless = false,
): string {
  const name = where.split(".").at(-1) ?? where;
  if (value === null || value === undefined)
    return own(NULL_WORDS, where)?.() ?? m.settings_value_not_set();
  // An empty text is no value either; Facts would drop its row otherwise.
  if (value === "") return m.settings_value_not_set();
  if (typeof value === "boolean") return value ? m.settings_value_yes() : m.settings_value_no();
  if (typeof value === "number") {
    const zero = value === 0 ? own(ZERO_WORDS, where) : undefined;
    return zero?.() ?? number(name, value, locale);
  }
  if (typeof value === "string") {
    const day = DAY.test(value) ? new Date(value) : null;
    // A day that does not exist (`2026-02-30`) rolls over in Date; it stays as it came.
    if (day && !Number.isNaN(day.getTime()) && day.toISOString().startsWith(value))
      return formatDate(day, locale, "UTC");
    return own(WORDS, value)?.() ?? value;
  }
  if (Array.isArray(value)) {
    return value.length === 0
      ? m.settings_value_none()
      : value.map((item) => formatSetting(where, item, locale, zoneless)).join(", ");
  }
  if (isWindow(value)) {
    const span = `${value.start}\u2013${value.end}`;
    return zoneless && UTC_WITHOUT_ZONE.has(where) ? `${span} (UTC)` : span;
  }
  return JSON.stringify(value);
}

/** The rows of one section; a nested object (not a window) gives rows of its own. */
export function settingRows(
  section: string,
  values: Values,
  locale: string,
  path: string[] = [],
  zoneless = false,
): SettingRow[] {
  return Object.entries(values).flatMap(([name, value]) => {
    const here = [...path, name];
    const nested =
      typeof value === "object" && value !== null && !Array.isArray(value) && !isWindow(value);
    if (nested) return settingRows(section, value as Values, locale, here, zoneless);
    return [
      {
        key: here.join("."),
        term: fieldLabel(section, here),
        value: formatSetting([section, ...here].join("."), value, locale, zoneless),
      },
    ];
  });
}

/**
 * The sections of `GET /settings` in the order the station sends them, the
 * ones it cannot read after them with their problem. `zoneless`: the station
 * has no time zone (formatSetting).
 */
export function settingsSections(
  settings: Schemas["Settings"],
  locale: string,
  zoneless = false,
): SettingsSection[] {
  const invalid = settings.invalid_sections ?? {};
  const read = Object.entries(settings as Record<string, unknown>)
    .filter(([name, values]) => name !== INVALID_KEY && typeof values === "object" && values)
    .map(([name, values]) => ({
      name,
      title: sectionTitle(name),
      rows: settingRows(name, values as Values, locale, [], zoneless),
      problem: null,
    }));
  const broken = Object.entries(invalid).map(([name, problem]) => ({
    name,
    title: sectionTitle(name),
    rows: [],
    problem,
  }));
  return [...read, ...broken];
}

/**
 * The rejected fields of an unreadable section, one row per field: what is
 * wrong with it, in the app's words for the code, else the station's detail.
 */
export function problemRows(section: string, problem: Schemas["Problem"] | Problem): SettingRow[] {
  const byField = new Map<string, string[]>();
  const errors = "extra" in problem ? problemErrors(problem) : (problem.errors ?? []);
  for (const error of errors) {
    const reasons = byField.get(error.pointer) ?? [];
    reasons.push(messageByKey(`settings_error_${error.code}`) ?? error.detail ?? error.code);
    byField.set(error.pointer, reasons);
  }
  return [...byField].map(([pointer, reasons]) => ({
    key: pointer,
    term: pointerLabel(section, pointer),
    value: reasons.join("; "),
  }));
}

/** The field a problem's `errors` entry points at (`/archive/budget_bytes`), for a person. */
export function pointerLabel(section: string, pointer: string): string {
  const path = pointer
    .split("/")
    .slice(1)
    .map((part) => part.replaceAll("~1", "/").replaceAll("~0", "~"));
  return path.length === 0 ? m.settings_invalid_whole() : fieldLabel(section, path);
}
