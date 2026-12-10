// Form state, validation, diffing and RFC 9457 error mapping for writable
// station settings sections (PATCH /settings/{section}). Every field bound
// mirrors the corresponding *SettingsPatch schema in docs/api/openapi.yaml.
import type { Schemas } from "#lib/api/client.ts";
import { type Problem, problemErrors } from "#lib/api/problem.ts";
import { messageByKey } from "#lib/i18n/locale.svelte.ts";
import { m } from "#lib/paraglide/messages.js";
import {
  BIRDNET_MODEL_LABELS,
  type BirdnetModel,
  fieldLabel,
  PROCESSING_ORDER_LABELS,
  type ProcessingOrder,
  type SettingRow,
  settingRows,
} from "./fields.ts";

/** The sections that accept PATCH /settings/{section}. */
export const WRITABLE_SECTIONS = ["recording", "storage", "sync", "birdnet", "bats"] as const;
export type WritableSection = (typeof WRITABLE_SECTIONS)[number];

export function isWritableSection(name: string): name is WritableSection {
  return (WRITABLE_SECTIONS as readonly string[]).includes(name);
}

export type FieldKind = "boolean" | "integer" | "number" | "enum" | "time" | "date";

export interface FieldSpec {
  /** Dot-separated path inside the section (`warning_percent`, `archive.budget_bytes`). */
  key: string;
  kind: FieldKind;
  nullable?: boolean;
  min?: number;
  max?: number;
  exclusiveMax?: number;
  /** Value allowed outside [min, max] (e.g. `0` for `detection_max_age_days`). */
  allowZero?: boolean;
  /** Enum choices (when `kind === "enum"`). */
  options?: readonly string[];
  /** Unit suffix shown beside numeric inputs. */
  unit?: string;
}

const PROCESSING_ORDERS = Object.keys(PROCESSING_ORDER_LABELS) as readonly ProcessingOrder[];
const BIRDNET_MODELS = Object.keys(BIRDNET_MODEL_LABELS) as readonly BirdnetModel[];

export const SECTION_FIELDS: Record<WritableSection, readonly FieldSpec[]> = {
  recording: [
    { key: "auto_enrollment", kind: "boolean" },
    { key: "max_microphones", kind: "integer", min: 1, max: 32 },
  ],
  storage: [
    { key: "warning_percent", kind: "number", min: 50, max: 93, unit: "%" },
    { key: "critical_percent", kind: "number", min: 60, max: 94, unit: "%" },
    { key: "emergency_percent", kind: "number", min: 70, max: 95, unit: "%" },
    {
      key: "detection_max_age_days",
      kind: "integer",
      nullable: true,
      min: 30,
      max: 36500,
      allowZero: true,
    },
  ],
  sync: [
    {
      key: "bandwidth_limit_bytes_per_s",
      kind: "integer",
      nullable: true,
      min: 1024,
      max: 10_737_418_240,
      unit: "B/s",
    },
    { key: "window.start", kind: "time", nullable: true },
    { key: "window.end", kind: "time", nullable: true },
    { key: "archive.analysis_wait_h", kind: "number", min: 0, max: 336, unit: "h" },
    {
      key: "archive.budget_bytes",
      kind: "integer",
      nullable: true,
      min: 1,
      max: 1_000_000_000_000_000,
      unit: "B",
    },
    { key: "archive.budget_start", kind: "date", nullable: true },
    { key: "archive.budget_end", kind: "date", nullable: true },
  ],
  birdnet: [
    { key: "min_confidence", kind: "number", min: 0.01, max: 1.0 },
    { key: "sensitivity", kind: "number", min: 0.5, max: 1.5 },
    { key: "overlap_s", kind: "number", min: 0, exclusiveMax: 3.0, unit: "s" },
    { key: "clip_padding_s", kind: "number", min: 0, max: 10, unit: "s" },
    { key: "model", kind: "enum", options: BIRDNET_MODELS },
    { key: "thread_count", kind: "integer", min: 1, max: 4 },
    { key: "processing_order", kind: "enum", options: PROCESSING_ORDERS },
  ],
  bats: [
    { key: "min_confidence", kind: "number", min: 0.01, max: 0.99 },
    { key: "clip_padding_s", kind: "number", min: 0, max: 5, unit: "s" },
    { key: "thread_count", kind: "integer", min: 1, max: 4 },
    { key: "processing_order", kind: "enum", options: PROCESSING_ORDERS },
    { key: "trigger_threshold_db", kind: "number", min: 3, max: 60, unit: "dB" },
    { key: "trigger_min_frequency_hz", kind: "number", min: 9000, max: 100_000, unit: "Hz" },
  ],
};

/** Flat draft values for a section form, keyed by `FieldSpec.key`. */
export type SectionDraft = Record<string, string | boolean>;

/** Field-level error codes keyed by `FieldSpec.key` or a group key (`window`, `thresholds`). */
export type SectionIssues = Record<string, string>;

export type SectionReading =
  | { kind: "change"; body: Record<string, unknown> }
  | { kind: "invalid"; issues: SectionIssues };

const TIME_RE = /^([01]\d|2[0-3]):[0-5]\d$/;
const DATE_RE = /^\d{4}-\d{2}-\d{2}$/;
const NUMBER_RE = /^[+-]?\d+(?:[.,]\d+)?$/;
const INTEGER_RE = /^[+-]?\d+$/;

function readPath(obj: Record<string, unknown>, path: string): unknown {
  let current: unknown = obj;
  for (const segment of path.split(".")) {
    if (typeof current !== "object" || current === null) return undefined;
    current = (current as Record<string, unknown>)[segment];
  }
  return current;
}

function isValidDate(text: string): boolean {
  if (!DATE_RE.test(text)) return false;
  const parsed = new Date(`${text}T00:00:00Z`);
  return !Number.isNaN(parsed.getTime()) && parsed.toISOString().startsWith(text);
}

/** Label for a field in a section form. */
export function formFieldLabel(section: WritableSection, key: string): string {
  return fieldLabel(section, key.split("."));
}

/** Human-readable label for an enum option value. */
export function enumOptionLabel(value: string): string {
  if (Object.hasOwn(PROCESSING_ORDER_LABELS, value)) {
    return PROCESSING_ORDER_LABELS[value as ProcessingOrder]();
  }
  if (Object.hasOwn(BIRDNET_MODEL_LABELS, value)) {
    return BIRDNET_MODEL_LABELS[value as BirdnetModel]();
  }
  return value;
}

/** Builds the initial flat form draft from a section object returned by the API. */
export function draftOfSection(
  section: WritableSection,
  data: Record<string, unknown>,
): SectionDraft {
  const draft: SectionDraft = {};
  for (const spec of SECTION_FIELDS[section]) {
    const raw = readPath(data, spec.key);
    if (spec.kind === "boolean") {
      draft[spec.key] = Boolean(raw);
    } else if (raw === null || raw === undefined) {
      draft[spec.key] = "";
    } else {
      draft[spec.key] = String(raw);
    }
  }
  return draft;
}

/** Builds an empty draft for repairing a section whose `GET` answered `409 settings_invalid`. */
export function emptyDraftOfSection(section: WritableSection): SectionDraft {
  const draft: SectionDraft = {};
  for (const spec of SECTION_FIELDS[section]) {
    draft[spec.key] = spec.kind === "boolean" ? false : "";
  }
  return draft;
}

/** Whether a problem reports an invalid stored section (`409 settings_invalid`). */
export function isSettingsInvalid(problem: Problem): boolean {
  return problem.status === 409 && problem.code === "settings_invalid";
}

/** Whether any field in the draft differs from the base section values. */
export function isDirtySection(
  section: WritableSection,
  base: Record<string, unknown>,
  draft: SectionDraft,
): boolean {
  const initial = draftOfSection(section, base);
  for (const spec of SECTION_FIELDS[section]) {
    if (draft[spec.key] !== initial[spec.key]) return true;
  }
  return false;
}

function parseField(
  spec: FieldSpec,
  raw: string | boolean | undefined,
): { ok: true; value: unknown } | { ok: false; code: string } {
  if (spec.kind === "boolean") {
    return { ok: true, value: Boolean(raw) };
  }
  const text = typeof raw === "string" ? raw.trim() : "";
  if (text === "") {
    return spec.nullable ? { ok: true, value: null } : { ok: false, code: "required" };
  }
  if (spec.kind === "enum") {
    if (spec.options && !spec.options.includes(text)) return { ok: false, code: "not_allowed" };
    return { ok: true, value: text };
  }
  if (spec.kind === "time") {
    return TIME_RE.test(text) ? { ok: true, value: text } : { ok: false, code: "invalid_time" };
  }
  if (spec.kind === "date") {
    return isValidDate(text) ? { ok: true, value: text } : { ok: false, code: "invalid_date" };
  }
  if (spec.kind === "integer") {
    if (!INTEGER_RE.test(text)) return { ok: false, code: "not_an_integer" };
    const value = Number(text);
    if (!Number.isSafeInteger(value)) return { ok: false, code: "out_of_range" };
    if (spec.allowZero && value === 0) return { ok: true, value };
    if (spec.min !== undefined && value < spec.min) return { ok: false, code: "out_of_range" };
    if (spec.max !== undefined && value > spec.max) return { ok: false, code: "out_of_range" };
    return { ok: true, value };
  }
  // number
  if (!NUMBER_RE.test(text)) return { ok: false, code: "not_a_number" };
  const value = Number(text.replace(",", "."));
  if (!Number.isFinite(value)) return { ok: false, code: "not_a_number" };
  if (spec.min !== undefined && value < spec.min) return { ok: false, code: "out_of_range" };
  if (spec.max !== undefined && value > spec.max) return { ok: false, code: "out_of_range" };
  if (spec.exclusiveMax !== undefined && value >= spec.exclusiveMax) {
    return { ok: false, code: "out_of_range" };
  }
  return { ok: true, value };
}

/**
 * Validates only fields the user changed against the patch bounds and computes
 * the minimal merge-patch body for `PATCH /settings/{section}`. Untouched
 * fields keep their stored values even when those lie outside patch bounds.
 */
export function patchOfSection(
  section: WritableSection,
  base: Record<string, unknown>,
  draft: SectionDraft,
): SectionReading {
  const initial = draftOfSection(section, base);
  const changedKeys = new Set<string>();
  for (const spec of SECTION_FIELDS[section]) {
    if (draft[spec.key] !== initial[spec.key]) changedKeys.add(spec.key);
  }

  const parseKeys = new Set(changedKeys);
  const windowChanged =
    section === "sync" && (changedKeys.has("window.start") || changedKeys.has("window.end"));
  if (windowChanged) {
    parseKeys.add("window.start");
    parseKeys.add("window.end");
  }

  const issues: SectionIssues = {};
  const parsed: Record<string, unknown> = {};
  const effective: Record<string, unknown> = {};

  for (const spec of SECTION_FIELDS[section]) {
    if (!parseKeys.has(spec.key)) {
      effective[spec.key] = readPath(base, spec.key) ?? null;
      continue;
    }
    const result = parseField(spec, draft[spec.key]);
    if (!result.ok) {
      issues[spec.key] = result.code;
    } else {
      parsed[spec.key] = result.value;
      effective[spec.key] = result.value;
    }
  }

  // Cross-field rules (run only when a field in the group was changed)
  if (
    section === "storage" &&
    (changedKeys.has("warning_percent") ||
      changedKeys.has("critical_percent") ||
      changedKeys.has("emergency_percent")) &&
    !issues.warning_percent &&
    !issues.critical_percent &&
    !issues.emergency_percent
  ) {
    const warn = effective.warning_percent;
    const crit = effective.critical_percent;
    const emerg = effective.emergency_percent;
    if (
      typeof warn === "number" &&
      typeof crit === "number" &&
      typeof emerg === "number" &&
      !(warn < crit && crit < emerg)
    ) {
      issues.thresholds = "threshold_order";
    }
  }

  if (section === "sync") {
    if (windowChanged && !issues["window.start"] && !issues["window.end"]) {
      const start = effective["window.start"];
      const end = effective["window.end"];
      if ((start === null) !== (end === null)) {
        issues.window = "window_half";
      } else if (typeof start === "string" && typeof end === "string" && start === end) {
        issues.window = "window_equal";
      }
    }
    const budgetChanged =
      changedKeys.has("archive.budget_bytes") ||
      changedKeys.has("archive.budget_start") ||
      changedKeys.has("archive.budget_end");
    if (
      budgetChanged &&
      !issues["archive.budget_bytes"] &&
      !issues["archive.budget_start"] &&
      !issues["archive.budget_end"]
    ) {
      const budget = effective["archive.budget_bytes"];
      const bStart = effective["archive.budget_start"];
      const bEnd = effective["archive.budget_end"];
      if (budget !== null && (bStart === null || bEnd === null)) {
        issues.budget = "budget_dates";
      } else if (typeof bStart === "string" && typeof bEnd === "string" && bEnd < bStart) {
        issues.budget = "budget_order";
      }
    }
  }

  if (Object.keys(issues).length > 0) {
    return { kind: "invalid", issues };
  }

  // Build minimal merge-patch body
  const body: Record<string, unknown> = {};

  if (section === "sync") {
    if (changedKeys.has("bandwidth_limit_bytes_per_s")) {
      const baseBw = readPath(base, "bandwidth_limit_bytes_per_s") ?? null;
      if (parsed.bandwidth_limit_bytes_per_s !== baseBw) {
        body.bandwidth_limit_bytes_per_s = parsed.bandwidth_limit_bytes_per_s;
      }
    }

    if (windowChanged) {
      const baseWinStart = readPath(base, "window.start") ?? null;
      const baseWinEnd = readPath(base, "window.end") ?? null;
      const nextStart = parsed["window.start"] as string | null;
      const nextEnd = parsed["window.end"] as string | null;
      if (nextStart !== baseWinStart || nextEnd !== baseWinEnd) {
        body.window =
          nextStart === null || nextEnd === null ? null : { start: nextStart, end: nextEnd };
      }
    }

    const archivePatch: Record<string, unknown> = {};
    for (const sub of ["analysis_wait_h", "budget_bytes", "budget_start", "budget_end"] as const) {
      const fullKey = `archive.${sub}`;
      if (!changedKeys.has(fullKey)) continue;
      const baseVal = readPath(base, fullKey) ?? null;
      if (parsed[fullKey] !== baseVal) {
        archivePatch[sub] = parsed[fullKey];
      }
    }
    if (Object.keys(archivePatch).length > 0) {
      body.archive = archivePatch;
    }
    return { kind: "change", body };
  }

  for (const spec of SECTION_FIELDS[section]) {
    if (!changedKeys.has(spec.key)) continue;
    const baseVal = readPath(base, spec.key) ?? null;
    if (parsed[spec.key] !== baseVal) {
      body[spec.key] = parsed[spec.key];
    }
  }

  return { kind: "change", body };
}

function isEmptyNonNullable(spec: FieldSpec, value: string | boolean | undefined): boolean {
  return (
    spec.kind !== "boolean" && !spec.nullable && typeof value === "string" && value.trim() === ""
  );
}

/**
 * Validates and builds a repair merge-patch for a section whose `GET` answered
 * `409 settings_invalid` (so no stored values are known). Only fields in
 * `touched` are validated and included in the patch body; reverting a
 * non-nullable field back to empty (`""` / "Keep stored value") treats it as
 * untouched again.
 */
export function repairPatchOfSection(
  section: WritableSection,
  draft: SectionDraft,
  touched: ReadonlySet<string>,
): SectionReading {
  const effectiveTouched = new Set<string>();
  for (const spec of SECTION_FIELDS[section]) {
    if (touched.has(spec.key) && !isEmptyNonNullable(spec, draft[spec.key])) {
      effectiveTouched.add(spec.key);
    }
  }

  const parseKeys = new Set(effectiveTouched);
  const windowTouched =
    section === "sync" &&
    (effectiveTouched.has("window.start") || effectiveTouched.has("window.end"));
  if (windowTouched) {
    parseKeys.add("window.start");
    parseKeys.add("window.end");
  }

  const issues: SectionIssues = {};
  const parsed: Record<string, unknown> = {};

  for (const spec of SECTION_FIELDS[section]) {
    if (!parseKeys.has(spec.key)) continue;
    const result = parseField(spec, draft[spec.key]);
    if (!result.ok) {
      issues[spec.key] = result.code;
    } else {
      parsed[spec.key] = result.value;
    }
  }

  if (
    section === "storage" &&
    !issues.warning_percent &&
    !issues.critical_percent &&
    !issues.emergency_percent
  ) {
    const warn = parsed.warning_percent;
    const crit = parsed.critical_percent;
    const emerg = parsed.emergency_percent;
    const badOrder =
      (typeof warn === "number" && typeof crit === "number" && !(warn < crit)) ||
      (typeof crit === "number" && typeof emerg === "number" && !(crit < emerg)) ||
      (typeof warn === "number" && typeof emerg === "number" && !(warn < emerg));
    if (badOrder) issues.thresholds = "threshold_order";
  }

  if (section === "sync") {
    if (windowTouched && !issues["window.start"] && !issues["window.end"]) {
      const start = parsed["window.start"];
      const end = parsed["window.end"];
      if ((start === null) !== (end === null)) {
        issues.window = "window_half";
      } else if (typeof start === "string" && typeof end === "string" && start === end) {
        issues.window = "window_equal";
      }
    }
    if (
      !issues["archive.budget_bytes"] &&
      !issues["archive.budget_start"] &&
      !issues["archive.budget_end"]
    ) {
      const bStart = parsed["archive.budget_start"];
      const bEnd = parsed["archive.budget_end"];
      if (typeof bStart === "string" && typeof bEnd === "string" && bEnd < bStart) {
        issues.budget = "budget_order";
      }
    }
  }

  if (Object.keys(issues).length > 0) {
    return { kind: "invalid", issues };
  }

  const body: Record<string, unknown> = {};
  if (section === "sync") {
    if (effectiveTouched.has("bandwidth_limit_bytes_per_s")) {
      body.bandwidth_limit_bytes_per_s = parsed.bandwidth_limit_bytes_per_s;
    }
    if (windowTouched) {
      const nextStart = parsed["window.start"] as string | null;
      const nextEnd = parsed["window.end"] as string | null;
      body.window =
        nextStart === null || nextEnd === null ? null : { start: nextStart, end: nextEnd };
    }
    const archivePatch: Record<string, unknown> = {};
    for (const sub of ["analysis_wait_h", "budget_bytes", "budget_start", "budget_end"] as const) {
      const fullKey = `archive.${sub}`;
      if (effectiveTouched.has(fullKey)) archivePatch[sub] = parsed[fullKey];
    }
    if (Object.keys(archivePatch).length > 0) body.archive = archivePatch;
    return { kind: "change", body };
  }

  for (const spec of SECTION_FIELDS[section]) {
    if (effectiveTouched.has(spec.key)) body[spec.key] = parsed[spec.key];
  }
  return { kind: "change", body };
}

/**
 * Maps a 422 `validation_failed` problem's `errors[]` pointers to section field
 * keys. Never exposes raw server `detail` text.
 */
export function issuesFromProblem(section: WritableSection, problem: Problem): SectionIssues {
  const validKeys = new Set(SECTION_FIELDS[section].map((spec) => spec.key));
  const issues: SectionIssues = {};
  for (const entry of problemErrors(problem)) {
    const key = entry.pointer
      .split("/")
      .slice(1)
      .map((part) => part.replaceAll("~1", "/").replaceAll("~0", "~"))
      .join(".");
    if (validKeys.has(key)) {
      if (!issues[key]) issues[key] = entry.code;
    } else if (key === "window" && section === "sync") {
      if (!issues.window) issues.window = entry.code;
    } else if (key === "archive" && section === "sync") {
      if (!issues.budget) issues.budget = entry.code;
    }
  }
  return issues;
}

/** Localized human-readable text for a field or group validation issue code. */
export function sectionIssueText(code: string): string {
  switch (code) {
    case "not_a_number":
      return m.settings_issue_number();
    case "not_an_integer":
      return m.settings_issue_integer();
    case "invalid_time":
      return m.settings_issue_time();
    case "invalid_date":
      return m.settings_issue_date();
    case "threshold_order":
      return m.settings_issue_threshold_order();
    case "window_half":
      return m.settings_issue_window_half();
    case "window_equal":
      return m.settings_issue_window_equal();
    case "budget_dates":
      return m.settings_issue_budget_dates();
    case "budget_order":
      return m.settings_issue_budget_order();
    default:
      return messageByKey(`settings_error_${code}`) ?? m.station_issue_other();
  }
}

/**
 * Rebases `draft` after a `412 precondition_failed`: fields untouched here
 * adopt the server's new values (`now`), while fields edited here are kept.
 */
export function rebaseSectionDraft(
  section: WritableSection,
  draft: SectionDraft,
  before: SectionDraft,
  now: SectionDraft,
): SectionDraft {
  const next: SectionDraft = {};
  for (const spec of SECTION_FIELDS[section]) {
    const key = spec.key;
    const fallback = spec.kind === "boolean" ? false : "";
    next[key] = (draft[key] === before[key] ? now[key] : draft[key]) ?? fallback;
  }
  return next;
}

/**
 * Returns formatted read-only rows for fields of a writable section that
 * operators cannot edit via PATCH (e.g. operational tuning in `storage`,
 * `poll_interval_s` and `archive.release_silent` in `sync`, or future fields).
 */
export function readOnlyRows(
  section: WritableSection,
  data: Record<string, unknown>,
  locale: string,
  zoneless = false,
): SettingRow[] {
  const editable = new Set(SECTION_FIELDS[section].map((spec) => spec.key));
  if (section === "sync") editable.add("window");
  return settingRows(section, data, locale, [], zoneless).filter((row) => !editable.has(row.key));
}

export type DeletionConfirmKind = "would_delete_recordings" | "would_delete_detections";

/** Returns the deletion confirmation kind for a `409` storage warning, or null. */
export function deletionConfirmKind(problem: Problem): DeletionConfirmKind | null {
  if (problem.status !== 409) return null;
  if (problem.code === "would_delete_recordings" || problem.code === "would_delete_detections") {
    return problem.code;
  }
  return null;
}

/** Casts a validated patch object to the OpenAPI `SettingsPatch` union. */
export function asSettingsPatch(body: Record<string, unknown>): Schemas["SettingsPatch"] {
  return body as Schemas["SettingsPatch"];
}
