// Text mapping for the Overview's Analysis tile (`GET /station/status`,
// optionally enriched with `GET /modules` and active `analysis.*` alerts):
// shows the station total, per-analyzer waiting counts by display name,
// "Nothing waiting" in words when 0 wait, and switched-off analyzers as off
// (never as "0 waiting").
import type { Schemas } from "#lib/api/client.ts";
import { formatNumber } from "#lib/format/number.ts";
import { analyzerLabel, moduleStateLabel, reportedLabel } from "#lib/labels.ts";
import { m } from "#lib/paraglide/messages.js";
import type { TileState } from "./tile-states.ts";

export interface AnalyzerBacklogLine {
  id: string;
  text: string;
}

export interface AnalysisTileText {
  /** Large value: pending count, or "Switched off" when every analyzer is off and none wait. */
  value: string;
  /** Short state word paired with `StateDot` in the tile badge. */
  badge: string;
  /** Subtitle line describing the total queue, or null when switched off and current. */
  detail: string | null;
  /** Per-analyzer lines from `GET /modules` (`category === "analysis"`), empty when unavailable. */
  analyzers: AnalyzerBacklogLine[];
}

function isModuleOff(module: Schemas["Module"]): boolean {
  return !module.enabled || module.state === "disabled";
}

function isModuleUnavailable(module: Schemas["Module"]): boolean {
  return !module.available || module.state === "unavailable";
}

/** Whether every known analyzer on the station is switched off or unavailable. */
export function isAllAnalysisOff(
  status: Schemas["StationStatus"],
  modules: readonly Schemas["Module"][] | null,
): boolean {
  const analysisModules = modules?.filter((module) => module.category === "analysis") ?? null;
  if (analysisModules && analysisModules.length > 0) {
    return analysisModules.every((module) => isModuleUnavailable(module) || isModuleOff(module));
  }
  const components = status.components.filter((component) => component.kind === "analysis");
  return components.length > 0 && components.every((component) => component.state === "stopped");
}

/** Formats per-analyzer lines from `GET /modules`, showing switched-off analyzers as off. */
export function formatAnalyzerLines(
  modules: readonly Schemas["Module"][] | null | undefined,
  locale: string,
): AnalyzerBacklogLine[] {
  if (!modules) return [];
  const lines: AnalyzerBacklogLine[] = [];
  for (const module of modules) {
    if (module.category !== "analysis") continue;
    const name = analyzerLabel(module.id);
    if (isModuleUnavailable(module)) {
      lines.push({ id: module.id, text: m.ov_analysis_analyzer_unavailable({ name }) });
    } else if (isModuleOff(module)) {
      lines.push({ id: module.id, text: m.ov_analysis_analyzer_off({ name }) });
    } else if (typeof module.activity?.pending_count === "number") {
      lines.push({
        id: module.id,
        text: m.ov_analysis_analyzer_waiting({
          name,
          count: formatNumber(module.activity.pending_count, locale),
        }),
      });
    } else {
      lines.push({
        id: module.id,
        text: m.ov_analysis_analyzer_state({ name, state: moduleStateLabel(module.state) }),
      });
    }
  }
  return lines;
}

/** Short badge word for the Analysis tile, derived strictly from API state and alerts. */
export function analysisBadgeLabel(
  state: TileState,
  {
    stale,
    status,
    alerts = [],
  }: {
    stale: boolean;
    status?: Schemas["StationStatus"] | null;
    alerts?: readonly Schemas["Alert"][];
  },
): string {
  if (stale) return m.overview_state_stale();
  switch (state) {
    case "ok":
      return m.overview_state_ok();
    case "critical":
      return m.component_failed();
    case "warning": {
      if (alerts.some((alert) => alert.code === "analysis.stalled")) {
        return m.ov_analysis_state_stalled();
      }
      if (alerts.some((alert) => alert.code === "analysis.failing")) {
        return m.ov_analysis_state_failing();
      }
      if (alerts.some((alert) => alert.code === "analysis.lagging")) {
        return m.ov_analysis_state_lagging();
      }
      if (
        status?.components.some(
          (component) => component.kind === "analysis" && component.state === "starting",
        )
      ) {
        return m.component_starting();
      }
      return m.overview_state_warning();
    }
    case "neutral":
      return m.module_state_disabled();
    case "unknown":
      return m.overview_state_unknown();
  }
}

/** Maps `StationStatus` (plus optional `Module[]` and analysis alerts) into the Analysis tile's lines. */
export function analysisTileText(
  status: Schemas["StationStatus"],
  modules: readonly Schemas["Module"][] | null,
  {
    locale,
    stale,
    state,
    alerts = [],
  }: {
    locale: string;
    stale: boolean;
    state: TileState;
    alerts?: readonly Schemas["Alert"][];
  },
): AnalysisTileText {
  const badge = analysisBadgeLabel(state, { stale, status, alerts });
  const analyzers = formatAnalyzerLines(modules, locale);
  const pending = status.analysis.pending_count;

  if (isAllAnalysisOff(status, modules) && pending === 0) {
    return {
      value: m.module_state_disabled(),
      badge,
      detail: stale ? reportedLabel(m.ov_analysis_title(), true) : null,
      analyzers,
    };
  }

  const detailWord =
    pending === 0
      ? m.ov_analysis_nothing_waiting()
      : pending === 1
        ? m.ov_analysis_waiting_one()
        : m.ov_analysis_waiting_many();

  return {
    value: formatNumber(pending, locale),
    badge,
    detail: reportedLabel(detailWord, stale),
    analyzers,
  };
}
