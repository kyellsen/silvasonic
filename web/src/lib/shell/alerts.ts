// An alert of `GET /alerts` as the bell shows it: the contract sends a code,
// a subject and parameters; the detail under the title and the page of the
// cause are the app's.
import type { Schemas } from "#lib/api/client.ts";
import { formatNumber, formatPercent } from "#lib/format/number.ts";
import { formatRelative } from "#lib/format/time.ts";
import { analyzerLabel, isKnownAlert } from "#lib/labels.ts";
import { m } from "#lib/paraglide/messages.js";

type Alert = Schemas["Alert"];

/**
 * What helps, where the code alone does not say: a stalled analyzer and a
 * lagging one look alike from outside, but the one needs a restart and the
 * other more resources.
 */
export function alertRemedy(code: string): string | null {
  switch (code) {
    case "analysis.stalled":
      return m.alert_remedy_analysis_stalled();
    case "analysis.lagging":
      return m.alert_remedy_analysis_lagging();
    default:
      return null;
  }
}

/** The page that shows the cause of an alert, or null where none does yet. */
export function alertPath(code: string): string | null {
  switch (code) {
    case "recording.stalled":
      return "/station";
    case "storage.warning":
    case "storage.critical":
    case "sync.failing":
      return "/station/storage";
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

function count(value: unknown, locale: string): string | null {
  return typeof value === "number" ? formatNumber(value, locale) : null;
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
      return subject?.type === "microphone" ? microphoneName(subject.id) : null;
    case "storage.warning":
    case "storage.critical":
      return typeof params.used_percent === "number"
        ? m.alert_detail_used({ percent: formatPercent(params.used_percent, locale) })
        : null;
    case "sync.failing": {
      const pending = count(params.pending_count, locale);
      return pending === null ? null : m.alert_detail_pending({ count: pending });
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
