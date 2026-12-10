// Sorting and urgency helpers for the Overview's open-alerts strip: most severe
// first, then newest, capped at three so operational tiles stay on the first screen.
import type { Schemas } from "#lib/api/client.ts";

/** Maximum number of alerts shown inline on the Overview. */
export const MAX_OVERVIEW_ALERTS = 3;

const SEVERITY_RANK: Record<string, number> = {
  critical: 0,
  warning: 1,
  info: 2,
};

function severityRank(severity: string): number {
  return SEVERITY_RANK[severity] ?? 3;
}

function raisedMs(timestamp: string): number {
  const value = Date.parse(timestamp);
  return Number.isNaN(value) ? Number.NEGATIVE_INFINITY : value;
}

/**
 * Returns at most `limit` alerts ordered most severe first, then newest.
 * Does not mutate the input array.
 */
export function topOpenAlerts<A extends Schemas["Alert"]>(
  alerts: readonly A[],
  limit = MAX_OVERVIEW_ALERTS,
): A[] {
  if (alerts.length === 0 || limit <= 0) return [];
  return [...alerts]
    .sort((a, b) => {
      const rankDiff = severityRank(a.severity) - severityRank(b.severity);
      if (rankDiff !== 0) return rankDiff;
      const aMs = raisedMs(a.raised_at);
      const bMs = raisedMs(b.raised_at);
      if (aMs !== bMs) return bMs > aMs ? 1 : -1;
      return a.id.localeCompare(b.id);
    })
    .slice(0, limit);
}

/** Highest severity across a set of open alerts, or null when none are open. */
export function highestAlertSeverity(
  alerts: readonly Schemas["Alert"][],
): "critical" | "warning" | "info" | null {
  if (alerts.length === 0) return null;
  let hasWarning = false;
  for (const alert of alerts) {
    if (alert.severity === "critical") return "critical";
    if (alert.severity === "warning") hasWarning = true;
  }
  return hasWarning ? "warning" : "info";
}

type RecoveryListener = () => void;

const recoveryListeners = new Set<RecoveryListener>();

/**
 * Registers a listener called when Overview clears its whole-page unreachable
 * notice so independent shell chrome (the header notifications bell) can
 * refresh immediately instead of waiting for its own 30 s timer.
 */
export function subscribeOverviewRecovered(listener: RecoveryListener): () => void {
  recoveryListeners.add(listener);
  return () => {
    recoveryListeners.delete(listener);
  };
}

/** Notifies listeners that Overview has recovered from its unreachable state. */
export function notifyOverviewRecovered(): void {
  for (const listener of recoveryListeners) listener();
}
