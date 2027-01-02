// An alert of `GET /alerts` as the bell shows it: the contract sends a code,
// a subject and parameters; the detail under the title and the page of the
// cause are the app's.
import type { Schemas } from "#lib/api/client.ts";
import { formatBytes } from "#lib/format/bytes.ts";
import { formatNumber, formatPercent } from "#lib/format/number.ts";
import { formatDate, formatRelative } from "#lib/format/time.ts";
import {
  analyzerLabel,
  isKnownAlert,
  missingMicrophoneAction,
  syncReasonLabel,
} from "#lib/labels.ts";
import { m } from "#lib/paraglide/messages.js";

type Alert = Schemas["Alert"];

/** Severity filter choices in the header notifications popover (`GET /alerts?min_severity=…`). */
export const ALERT_SEVERITY_FILTERS = ["all", "warning", "critical"] as const;
export type AlertSeverityFilter = (typeof ALERT_SEVERITY_FILTERS)[number];

/** Maps the UI choice to the API's `min_severity` query parameter, or undefined for all alerts. */
export function minSeverityParam(filter: AlertSeverityFilter): Schemas["Severity"] | undefined {
  return filter === "all" ? undefined : filter;
}

/**
 * What helps, where the code alone does not say: a stalled analyzer and a
 * lagging one look alike from outside, but the one needs a restart and the
 * other more resources.
 */
export function alertRemedy(code: string, params?: Record<string, unknown>): string | null {
  switch (code) {
    case "microphone.missing": {
      const missing =
        typeof params?.missing_count === "number" && Number.isFinite(params.missing_count)
          ? Math.round(params.missing_count)
          : 1;
      return missingMicrophoneAction(missing);
    }
    case "analysis.stalled":
      return m.alert_remedy_analysis_stalled();
    case "analysis.lagging":
      return m.alert_remedy_analysis_lagging();
    case "sync.budget_ahead":
    case "sync.budget_exhausted":
      return m.alert_remedy_sync_budget();
    case "station.duplicate":
      return m.alert_remedy_station_duplicate();
    default:
      return null;
  }
}

/** The page that shows the cause of an alert, or null where none does yet. */
export function alertPath(code: string): string | null {
  switch (code) {
    case "recording.stalled":
    case "microphone.missing":
      return "/station";
    case "storage.warning":
    case "storage.critical":
    case "sync.failing":
    case "sync.budget_ahead":
    case "sync.budget_exhausted":
      return "/station/storage";
    case "clock.unsynced":
      return "/station/diagnostics";
    case "analysis.failing":
    case "analysis.stalled":
    case "analysis.lagging":
      return "/station/modules";
    default:
      return null;
  }
}

function text(value: unknown): string | null {
  return typeof value === "string" && value !== "" ? value : null;
}

function count(value: unknown, locale: string): string | null {
  return typeof value === "number" ? formatNumber(value, locale) : null;
}

function size(value: unknown, locale: string): string | null {
  return typeof value === "number" ? formatBytes(value, locale) : null;
}

/** A day of the budget (`2026-12-06`, UTC), for a person. */
function day(value: unknown, locale: string): string | null {
  if (typeof value !== "string" || !/^\d{4}-\d{2}-\d{2}$/.test(value)) return null;
  return formatDate(new Date(`${value}T00:00:00Z`), locale, "UTC");
}

/** A parameter of an alert the app has no words for, as the API sent it. */
function raw(value: unknown, locale: string): string {
  if (typeof value === "number") return formatNumber(value, locale);
  if (typeof value === "string") return value;
  return JSON.stringify(value);
}

/**
 * The line under an alert's title: which microphone, how full, how many. For
 * a code the app does not know, its subject and parameters as the API sent
 * them. Null where the alert carries nothing to say.
 */
export function alertDetail(
  alert: Alert,
  microphoneName: (id: string) => string | null,
  locale: string,
  now: Date = new Date(),
): string | null {
  const { params, subject } = alert;
  switch (alert.code) {
    case "recording.stalled":
      // A fleet server's alert names the microphone itself (fleet-openapi.yaml, `FleetAlert`).
      return subject?.type === "microphone"
        ? (microphoneName(subject.id) ?? text(params.microphone_name))
        : null;
    case "microphone.missing": {
      const missing =
        typeof params.missing_count === "number" && Number.isFinite(params.missing_count)
          ? Math.round(params.missing_count)
          : null;
      const expected =
        typeof params.expected_count === "number" && Number.isFinite(params.expected_count)
          ? Math.round(params.expected_count)
          : null;
      if (missing === null || expected === null || expected <= 1) return null;
      return missing === 1
        ? m.alert_detail_microphone_missing_one({ expected: formatNumber(expected, locale) })
        : m.alert_detail_microphone_missing({
            missing: formatNumber(missing, locale),
            expected: formatNumber(expected, locale),
          });
    }
    case "station.silent":
      return typeof params.last_report_at === "string"
        ? m.alert_detail_last_report({
            time: formatRelative(new Date(params.last_report_at), now, locale),
          })
        : null;
    case "station.duplicate": {
      const board = text(params.board_serial);
      const previous = text(params.previous_board_serial);
      const boards =
        board && previous
          ? m.alert_detail_duplicate_boards({ board, previous })
          : (board ?? previous);
      const seen =
        typeof params.duplicate_seen_at === "string"
          ? m.alert_detail_duplicate_seen({
              time: formatRelative(new Date(params.duplicate_seen_at), now, locale),
            })
          : null;
      return [boards, seen].filter(Boolean).join(" · ") || null;
    }
    case "storage.warning":
    case "storage.critical":
      return typeof params.used_percent === "number"
        ? m.alert_detail_used({ percent: formatPercent(params.used_percent, locale) })
        : null;
    case "sync.failing": {
      const reason = typeof params.reason === "string" ? syncReasonLabel(params.reason) : null;
      const pending = count(params.pending_count, locale);
      return (
        [reason, pending === null ? null : m.alert_detail_pending({ count: pending })]
          .filter(Boolean)
          .join(" · ") || null
      );
    }
    case "sync.budget_ahead": {
      const used = size(params.used_bytes, locale);
      const allowance = size(params.allowance_bytes, locale);
      const until = day(params.exhausted_on, locale);
      return (
        [
          used === null || allowance === null
            ? null
            : m.alert_detail_budget_ahead({ used, allowance }),
          until === null ? null : m.alert_detail_budget_runs_out({ date: until }),
        ]
          .filter(Boolean)
          .join(" · ") || null
      );
    }
    case "sync.budget_exhausted": {
      const used = size(params.used_bytes, locale);
      if (used === null) return null;
      if (params.phase === "ended") return m.alert_detail_budget_ended({ used });
      const budget = size(params.budget_bytes, locale);
      return budget === null ? null : m.alert_detail_budget_used({ used, budget });
    }
    case "analysis.failing": {
      const failed = count(params.failed_count, locale);
      const text = failed === null ? null : m.alert_detail_failed({ count: failed });
      const analyzer = subject?.type === "module" ? analyzerLabel(subject.id) : null;
      return [analyzer, text].filter(Boolean).join(" · ") || null;
    }
    case "analysis.stalled":
    case "analysis.lagging": {
      const waiting = count(params.lagging_count, locale);
      const since =
        typeof params.oldest_waiting_at === "string"
          ? m.alert_detail_oldest_recorded({
              time: formatRelative(new Date(params.oldest_waiting_at), now, locale),
            })
          : null;
      const analyzer = subject?.type === "module" ? analyzerLabel(subject.id) : null;
      return (
        [analyzer, waiting === null ? null : m.alert_detail_pending({ count: waiting }), since]
          .filter(Boolean)
          .join(" · ") || null
      );
    }
    default: {
      if (isKnownAlert(alert.code)) return null;
      const parts = Object.entries(params).map(([key, value]) => `${key}: ${raw(value, locale)}`);
      if (subject) parts.unshift(`${subject.type} ${subject.id}`);
      return parts.join(" · ") || null;
    }
  }
}
