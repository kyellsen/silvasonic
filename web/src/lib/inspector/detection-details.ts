// Turns `Detection.details` into labelled fact rows for the detection
// inspector: BirdNET's analysis settings, BatDetect's pass and clip window,
// and any unknown fields under their raw keys so future analyzer fields appear
// without being dropped.
import type { Schemas } from "#lib/api/client.ts";
import { formatBytes } from "#lib/format/bytes.ts";
import { formatDuration, formatSampleRate } from "#lib/format/duration.ts";
import { formatConfidence, formatNumber, formatPercent } from "#lib/format/number.ts";
import { m } from "#lib/paraglide/messages.js";

/** One fact row for `Facts.svelte`. */
export interface DetectionDetailRow {
  key: string;
  term: string;
  value: string;
  mono?: boolean;
}

const HANDLED_KEYS = new Set([
  "sensitivity",
  "overlap_s",
  "min_confidence",
  "mean_confidence",
  "window_count",
  "clip_start_s",
  "clip_end_s",
  "location_filter_active",
  "geo_model_id",
  "lat",
  "lon",
  "week",
  "model_version",
]);

function isFiniteNumber(value: unknown): value is number {
  return typeof value === "number" && Number.isFinite(value);
}

function formatDecimal(value: number, locale: string, maxDigits: number): string {
  return new Intl.NumberFormat(locale, { maximumFractionDigits: maxDigits }).format(value);
}

/** Seconds with short locale unit (`0 sec`, `1.5 sec`), or duration from 1 min up. */
function formatSeconds(value: number, locale: string): string {
  if (value >= 60) return formatDuration(value, locale);
  return new Intl.NumberFormat(locale, {
    style: "unit",
    unit: "second",
    unitDisplay: "short",
    maximumFractionDigits: 2,
  }).format(value);
}

function formatHertz(value: number, locale: string): string {
  return value >= 1000
    ? formatSampleRate(value, locale)
    : `${formatDecimal(value, locale, 1)}\u00a0Hz`;
}

function formatNumberByKey(key: string, value: number, locale: string): string {
  if (key.endsWith("_percent")) {
    return formatPercent(value, locale, Number.isInteger(value) ? 0 : 1);
  }
  if (key.endsWith("_bytes")) return formatBytes(value, locale);
  if (key.endsWith("_s")) return formatSeconds(value, locale);
  if (key.endsWith("_hz")) return formatHertz(value, locale);
  if (key.endsWith("_db")) return `${formatDecimal(value, locale, 1)}\u00a0dB`;
  if (key.includes("confidence")) return formatConfidence(value, locale);
  return formatDecimal(value, locale, 2);
}

function formatUnknownValue(
  key: string,
  value: unknown,
  locale: string,
): { value: string; mono?: boolean } | null {
  if (value === null || value === undefined || value === "") return null;
  if (typeof value === "boolean") {
    return { value: value ? m.settings_value_yes() : m.settings_value_no() };
  }
  if (isFiniteNumber(value)) {
    return { value: formatNumberByKey(key, value, locale) };
  }
  if (typeof value === "string") return { value };
  if (Array.isArray(value)) {
    if (value.length === 0) return { value: m.settings_value_none() };
    const formatted = value
      .map((item) => formatUnknownValue(key, item, locale)?.value)
      .filter((item): item is string => item !== undefined);
    return formatted.length > 0 ? { value: formatted.join(", ") } : null;
  }
  return { value: JSON.stringify(value), mono: true };
}

function ownValue(details: Record<string, unknown>, key: string): unknown {
  return Object.hasOwn(details, key) ? details[key] : undefined;
}

/**
 * Formats `detection.details` for display in the detection inspector.
 *
 * Known BirdNET (`BirdnetDetectionDetails`) and BatDetect (`BatsDetectionDetails`)
 * fields get localized labels and units; any other non-empty own key is kept under
 * its raw key so nothing is dropped. Returns an empty array when `details` is
 * absent or carries no displayable facts.
 */
export function detectionDetailRows(
  detection: Pick<Schemas["Detection"], "details" | "model_version">,
  locale: string,
): DetectionDetailRow[] {
  const details = detection.details;
  if (!details || typeof details !== "object" || Array.isArray(details)) return [];

  const rows: DetectionDetailRow[] = [];

  const sensitivity = ownValue(details, "sensitivity");
  if (isFiniteNumber(sensitivity)) {
    rows.push({
      key: "sensitivity",
      term: m.sd_detection_detail_sensitivity(),
      value: formatDecimal(sensitivity, locale, 2),
    });
  } else if (sensitivity !== undefined && sensitivity !== null && sensitivity !== "") {
    const fallback = formatUnknownValue("sensitivity", sensitivity, locale);
    if (fallback) {
      rows.push({ key: "sensitivity", term: m.sd_detection_detail_sensitivity(), ...fallback });
    }
  }

  const overlap = ownValue(details, "overlap_s");
  if (isFiniteNumber(overlap)) {
    rows.push({
      key: "overlap_s",
      term: m.sd_detection_detail_overlap_s(),
      value: formatSeconds(overlap, locale),
    });
  } else if (overlap !== undefined && overlap !== null && overlap !== "") {
    const fallback = formatUnknownValue("overlap_s", overlap, locale);
    if (fallback) {
      rows.push({ key: "overlap_s", term: m.sd_detection_detail_overlap_s(), ...fallback });
    }
  }

  const minConfidence = ownValue(details, "min_confidence");
  if (isFiniteNumber(minConfidence)) {
    rows.push({
      key: "min_confidence",
      term: m.sd_detection_detail_min_confidence(),
      value: formatConfidence(minConfidence, locale),
    });
  } else if (minConfidence !== undefined && minConfidence !== null && minConfidence !== "") {
    const fallback = formatUnknownValue("min_confidence", minConfidence, locale);
    if (fallback) {
      rows.push({
        key: "min_confidence",
        term: m.sd_detection_detail_min_confidence(),
        ...fallback,
      });
    }
  }

  const meanConfidence = ownValue(details, "mean_confidence");
  if (isFiniteNumber(meanConfidence)) {
    rows.push({
      key: "mean_confidence",
      term: m.sd_detection_detail_mean_confidence(),
      value: formatConfidence(meanConfidence, locale),
    });
  } else if (meanConfidence !== undefined && meanConfidence !== null && meanConfidence !== "") {
    const fallback = formatUnknownValue("mean_confidence", meanConfidence, locale);
    if (fallback) {
      rows.push({
        key: "mean_confidence",
        term: m.sd_detection_detail_mean_confidence(),
        ...fallback,
      });
    }
  }

  const windowCount = ownValue(details, "window_count");
  if (isFiniteNumber(windowCount)) {
    rows.push({
      key: "window_count",
      term: m.sd_detection_detail_window_count(),
      value: formatNumber(windowCount, locale, 0),
    });
  } else if (windowCount !== undefined && windowCount !== null && windowCount !== "") {
    const fallback = formatUnknownValue("window_count", windowCount, locale);
    if (fallback) {
      rows.push({ key: "window_count", term: m.sd_detection_detail_window_count(), ...fallback });
    }
  }

  const clipStart = ownValue(details, "clip_start_s");
  const clipEnd = ownValue(details, "clip_end_s");
  if (isFiniteNumber(clipStart) && isFiniteNumber(clipEnd)) {
    rows.push({
      key: "clip_window",
      term: m.sd_detection_detail_clip_window(),
      value: `${formatSeconds(clipStart, locale)} \u2013 ${formatSeconds(clipEnd, locale)}`,
    });
  } else {
    if (isFiniteNumber(clipStart)) {
      rows.push({
        key: "clip_start_s",
        term: m.sd_detection_detail_clip_start_s(),
        value: formatSeconds(clipStart, locale),
      });
    } else if (clipStart !== undefined && clipStart !== null && clipStart !== "") {
      const fallback = formatUnknownValue("clip_start_s", clipStart, locale);
      if (fallback) {
        rows.push({ key: "clip_start_s", term: m.sd_detection_detail_clip_start_s(), ...fallback });
      }
    }
    if (isFiniteNumber(clipEnd)) {
      rows.push({
        key: "clip_end_s",
        term: m.sd_detection_detail_clip_end_s(),
        value: formatSeconds(clipEnd, locale),
      });
    } else if (clipEnd !== undefined && clipEnd !== null && clipEnd !== "") {
      const fallback = formatUnknownValue("clip_end_s", clipEnd, locale);
      if (fallback) {
        rows.push({ key: "clip_end_s", term: m.sd_detection_detail_clip_end_s(), ...fallback });
      }
    }
  }

  const locationFilter = ownValue(details, "location_filter_active");
  if (typeof locationFilter === "boolean") {
    rows.push({
      key: "location_filter_active",
      term: m.sd_detection_detail_location_filter_active(),
      value: locationFilter ? m.switch_on() : m.switch_off(),
    });
  } else if (locationFilter !== undefined && locationFilter !== null && locationFilter !== "") {
    const fallback = formatUnknownValue("location_filter_active", locationFilter, locale);
    if (fallback) {
      rows.push({
        key: "location_filter_active",
        term: m.sd_detection_detail_location_filter_active(),
        ...fallback,
      });
    }
  }

  const geoModelId = ownValue(details, "geo_model_id");
  if (typeof geoModelId === "string" && geoModelId !== "") {
    rows.push({
      key: "geo_model_id",
      term: m.sd_detection_detail_geo_model_id(),
      value: geoModelId,
      mono: true,
    });
  } else if (geoModelId !== undefined && geoModelId !== null && geoModelId !== "") {
    const fallback = formatUnknownValue("geo_model_id", geoModelId, locale);
    if (fallback) {
      rows.push({ key: "geo_model_id", term: m.sd_detection_detail_geo_model_id(), ...fallback });
    }
  }

  const lat = ownValue(details, "lat");
  if (isFiniteNumber(lat)) {
    rows.push({
      key: "lat",
      term: m.sd_detection_detail_lat(),
      value: `${formatDecimal(lat, locale, 4)}\u00b0`,
    });
  } else if (lat !== undefined && lat !== null && lat !== "") {
    const fallback = formatUnknownValue("lat", lat, locale);
    if (fallback) {
      rows.push({ key: "lat", term: m.sd_detection_detail_lat(), ...fallback });
    }
  }

  const lon = ownValue(details, "lon");
  if (isFiniteNumber(lon)) {
    rows.push({
      key: "lon",
      term: m.sd_detection_detail_lon(),
      value: `${formatDecimal(lon, locale, 4)}\u00b0`,
    });
  } else if (lon !== undefined && lon !== null && lon !== "") {
    const fallback = formatUnknownValue("lon", lon, locale);
    if (fallback) {
      rows.push({ key: "lon", term: m.sd_detection_detail_lon(), ...fallback });
    }
  }

  const week = ownValue(details, "week");
  if (isFiniteNumber(week)) {
    rows.push({
      key: "week",
      term: m.sd_detection_detail_week(),
      value: formatNumber(week, locale, 0),
    });
  } else if (week !== undefined && week !== null && week !== "") {
    const fallback = formatUnknownValue("week", week, locale);
    if (fallback) {
      rows.push({ key: "week", term: m.sd_detection_detail_week(), ...fallback });
    }
  }

  // Recorded rows written before ADR-0046 repeat `model_version` inside `details`;
  // skip it when already shown on the Analyzer row, otherwise label it cleanly.
  const modelVersion = ownValue(details, "model_version");
  if (typeof modelVersion === "string" && modelVersion !== "") {
    if (modelVersion !== detection.model_version) {
      rows.push({
        key: "model_version",
        term: m.sd_detection_detail_model_version(),
        value: modelVersion,
        mono: true,
      });
    }
  } else if (modelVersion !== undefined && modelVersion !== null && modelVersion !== "") {
    const fallback = formatUnknownValue("model_version", modelVersion, locale);
    if (fallback) {
      rows.push({ key: "model_version", term: m.sd_detection_detail_model_version(), ...fallback });
    }
  }

  for (const [key, value] of Object.entries(details)) {
    if (HANDLED_KEYS.has(key)) continue;
    const formatted = formatUnknownValue(key, value, locale);
    if (formatted) {
      rows.push({ key, term: key, ...formatted });
    }
  }

  return rows;
}
