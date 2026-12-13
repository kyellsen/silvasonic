// URL state and API query mapping for Station › Storage and Sync › Upload attempts
// (`GET /sync/uploads?success=...&from=...&to=...`), reusing the shared period
// presets (`1h`, `24h`, custom `from`/`to`) from `#lib/logs/window.ts`.
import { oneOf, put } from "#lib/api/address.ts";
import {
  type PeriodChoice,
  parsePeriod,
  periodKey,
  resolvePeriod,
  UPLOAD_PERIOD_KEYS,
  withPeriod,
} from "#lib/logs/window.ts";
import type { Params } from "#lib/range/range.ts";

export const UPLOAD_SHOWN = ["all", "failed", "succeeded"] as const;
export type UploadShown = (typeof UPLOAD_SHOWN)[number];

export interface UploadFilters {
  shown: UploadShown;
  period: PeriodChoice;
}

export interface UploadQueryParams {
  success?: boolean;
  from?: string;
  to?: string;
}

/** Reads the uploads status and period filters from URL search params. */
export function parseUploadFilters(params: Params): UploadFilters {
  return {
    shown: oneOf(UPLOAD_SHOWN, params.get("uploads"), "all"),
    period: parsePeriod(params, UPLOAD_PERIOD_KEYS),
  };
}

/** Writes the uploads status and period filters into URL params while keeping all others. */
export function withUploadFilters(params: Params, filters: UploadFilters): URLSearchParams {
  const next = withPeriod(params, filters.period, UPLOAD_PERIOD_KEYS);
  put(next, "uploads", filters.shown === "all" ? null : filters.shown);
  return next;
}

/** Stable key identifying the active uploads filter state. */
export function uploadFiltersKey(filters: UploadFilters): string {
  return `${filters.shown}|${periodKey(filters.period)}`;
}

/** Whether any status or period filter narrows the upload attempts list. */
export function hasActiveUploadFilters(filters: UploadFilters): boolean {
  return filters.shown !== "all" || filters.period.kind !== "none";
}

/** Resolves UI filters into `GET /sync/uploads` query parameters (`success`, `from`, `to`). */
export function buildUploadQuery(
  filters: UploadFilters,
  now: Date,
  zone: string,
): UploadQueryParams {
  const resolved = resolvePeriod(filters.period, now, zone);
  return {
    ...(filters.shown === "all" ? {} : { success: filters.shown === "succeeded" }),
    ...(resolved.from ? { from: resolved.from } : {}),
    ...(resolved.to ? { to: resolved.to } : {}),
  };
}
