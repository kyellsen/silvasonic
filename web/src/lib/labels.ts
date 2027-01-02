// The words for the enum values of the contract. Enums are open (contract,
// Conventions): a value the app does not know is shown as it came. Each table
// of a contract enum `satisfies WordsFor<…>` of the generated type, so a value
// the contract gains, or a key it does not know, fails the build
// (`pnpm run check`) instead of reaching a page raw.
import type { Schemas } from "#lib/api/client.ts";
import type { FleetSchemas } from "#lib/api/fleet.ts";
import { m } from "#lib/paraglide/messages.js";

type Words = Record<string, () => string>;

/** Words for every value of one enum of the contract, and for nothing else. */
type WordsFor<Value extends string> = Record<Value, () => string>;

function word(words: Words, value: string): string {
  return Object.hasOwn(words, value) ? (words[value]?.() ?? value) : value;
}

const RECORDING: Words = {
  recording: () => m.recording_state_recording(),
  starting: () => m.recording_state_starting(),
  stopped: () => m.recording_state_stopped(),
  failed: () => m.recording_state_failed(),
  unknown: () => m.recording_state_unknown(),
} satisfies WordsFor<Schemas["RecordingActivity"]["state"]>;

/** A microphone's recording state. */
export function recordingStateLabel(state: string): string {
  return word(RECORDING, state);
}

const CONNECTION: Words = {
  connected: () => m.connection_connected(),
  disconnected: () => m.connection_disconnected(),
} satisfies WordsFor<Schemas["ConnectionState"]>;

export function connectionLabel(state: string): string {
  return word(CONNECTION, state);
}

const ENROLLMENT: Words = {
  pending: () => m.enrollment_pending(),
  enrolled: () => m.enrollment_enrolled(),
  ignored: () => m.enrollment_ignored(),
} satisfies WordsFor<Schemas["EnrollmentState"]>;

export function enrollmentLabel(state: string): string {
  return word(ENROLLMENT, state);
}

const REVIEW: Words = {
  unreviewed: () => m.review_unreviewed(),
  confirmed: () => m.review_confirmed(),
  rejected: () => m.review_rejected(),
} satisfies WordsFor<Schemas["ReviewState"]>;

export function reviewLabel(state: string): string {
  return word(REVIEW, state);
}

const RETENTION: Words = {
  normal: () => m.retention_normal(),
  warning: () => m.retention_warning(),
  critical: () => m.retention_critical(),
  emergency: () => m.retention_emergency(),
} satisfies WordsFor<Schemas["RetentionLevel"]>;

export function retentionLabel(level: string): string {
  return word(RETENTION, level);
}

const SYNC: Words = {
  disabled: () => m.sync_state_disabled(),
  unconfigured: () => m.sync_state_unconfigured(),
  idle: () => m.sync_state_idle(),
  uploading: () => m.sync_state_uploading(),
  waiting_for_window: () => m.sync_state_waiting(),
  failing: () => m.sync_state_failing(),
} satisfies WordsFor<Schemas["SyncStatus"]["state"]>;

export function syncStateLabel(state: string): string {
  return word(SYNC, state);
}

const COMPONENT: Words = {
  running: () => m.component_running(),
  idle: () => m.component_idle(),
  starting: () => m.component_starting(),
  stopped: () => m.component_stopped(),
  failed: () => m.component_failed(),
  unknown: () => m.component_unknown(),
} satisfies WordsFor<Schemas["ComponentStatus"]["state"]>;

export function componentStateLabel(state: string): string {
  return word(COMPONENT, state);
}

const MODULE_STATE: Words = {
  disabled: () => m.module_state_disabled(),
  unavailable: () => m.module_state_unavailable(),
} satisfies WordsFor<Exclude<Schemas["Module"]["state"], Schemas["ComponentStatus"]["state"]>>;

/** What a module is doing; a state the app does not know shows as it is. */
export function moduleStateLabel(state: string): string {
  return Object.hasOwn(MODULE_STATE, state)
    ? (MODULE_STATE[state]?.() ?? state)
    : componentStateLabel(state);
}

const MODULE_CATEGORY: Words = {
  analysis: () => m.module_category_analysis(),
  sync: () => m.module_category_sync(),
  environment: () => m.module_category_environment(),
  audio: () => m.module_category_audio(),
  network: () => m.module_category_network(),
} satisfies WordsFor<Schemas["Module"]["category"]>;

export function moduleCategoryLabel(category: string): string {
  return word(MODULE_CATEGORY, category);
}

const MODULE_NAME: Words = {
  cloud_sync: () => m.component_kind_sync(),
  weather: () => m.component_kind_weather(),
  live_audio: () => m.component_kind_live_audio(),
  remote_access: () => m.module_remote_access(),
} satisfies WordsFor<Exclude<Schemas["ModuleId"], Schemas["Analyzer"]>>;

/** A module by name: an analyzer under its maker's name, the others in the app's words. */
export function moduleLabel(id: string): string {
  return Object.hasOwn(MODULE_NAME, id) ? (MODULE_NAME[id]?.() ?? id) : analyzerLabel(id);
}

const COMPONENT_KIND: Words = {
  capture: () => m.component_kind_capture(),
  indexing: () => m.component_kind_indexing(),
  retention: () => m.component_kind_retention(),
  sync: () => m.component_kind_sync(),
  analysis: () => m.component_kind_analysis(),
  orchestration: () => m.component_kind_orchestration(),
  database: () => m.component_kind_database(),
  api: () => m.component_kind_api(),
  weather: () => m.component_kind_weather(),
  live_audio: () => m.component_kind_live_audio(),
} satisfies WordsFor<Schemas["ComponentStatus"]["kind"]>;

export function componentKindLabel(kind: string): string {
  return word(COMPONENT_KIND, kind);
}

const COMPONENT_MESSAGE: Words = {
  no_heartbeat: () => m.component_message_no_heartbeat(),
  no_location: () => m.component_message_no_location(),
  microphone_missing: () => m.component_message_microphone_missing(),
  microphone_not_connected: () => m.component_message_microphone_not_connected(),
};

/** What a service reports: the words for a code the app knows, else the service's own text. */
export function componentMessage(message: string): string {
  return word(COMPONENT_MESSAGE, message);
}

/** Plain words for a missing microphone count (1 vs 2+). */
export function missingMicrophoneLabel(count: number): string {
  return count > 1
    ? m.microphone_missing_count({ count: String(count) })
    : m.microphone_missing_one();
}

/** What to do when one or more microphones are missing. */
export function missingMicrophoneAction(count: number): string {
  return count > 1 ? m.microphone_missing_action_many() : m.microphone_missing_action();
}

const DEGRADED_REASON: Words = {
  microphone_missing: () => m.degraded_reason_microphone_missing(),
  microphone_not_connected: () => m.degraded_reason_microphone_not_connected(),
  report_incomplete: () => m.degraded_reason_report_incomplete(),
  clock_unsynced: () => m.degraded_reason_clock_unsynced(),
  clock_offset: () => m.degraded_reason_clock_offset(),
  disk_pressure: () => m.degraded_reason_disk_pressure(),
  station_degraded: () => m.degraded_reason_station_degraded(),
};

/** Human-readable label for a `FleetStation.degraded_reasons` open-enum code. */
export function degradedReasonLabel(reason: string, missingCount?: number): string {
  if (reason === "microphone_missing" && missingCount !== undefined && missingCount > 1) {
    return missingMicrophoneLabel(missingCount);
  }
  return word(DEGRADED_REASON, reason);
}

const STATION_STATE: Words = {
  ok: () => m.station_state_ok(),
  degraded: () => m.station_state_degraded(),
  error: () => m.station_state_error(),
  // Only a fleet server says it of a station (fleet-openapi.yaml, `FleetStationState`).
  silent: () => m.station_state_silent(),
  pending: () => m.station_state_pending(),
} satisfies WordsFor<Schemas["StationStatus"]["state"] | FleetSchemas["FleetStationState"]>;

export function stationStateLabel(state: string): string {
  return word(STATION_STATE, state);
}

const STATION_LIFECYCLE: Words = {
  prepared: () => m.station_lifecycle_prepared(),
  delivered: () => m.station_lifecycle_delivered(),
  reporting: () => m.station_lifecycle_reporting(),
  retired: () => m.station_lifecycle_retired(),
} satisfies WordsFor<FleetSchemas["StationLifecycle"]>;

/** Where a station stands in its life on the fleet server; an unknown value stays raw. */
export function stationLifecycleLabel(lifecycle: string): string {
  return word(STATION_LIFECYCLE, lifecycle);
}

const DELETION: Words = {
  retention: () => m.deletion_retention(),
  manual: () => m.deletion_manual(),
  missing: () => m.deletion_missing(),
} satisfies WordsFor<NonNullable<Schemas["Recording"]["deletion_reason"]>>;

/** What deleted the audio of a recording. */
export function deletionLabel(reason: string): string {
  return word(DELETION, reason);
}

/** The kinds of upload target under the names of their protocols or services; they are not translated. */
const SYNC_TARGETS: Record<string, string> = {
  webdav: "WebDAV",
  s3: "S3",
  sftp: "SFTP",
  drive: "Google Drive",
} satisfies Record<Schemas["SyncTarget"]["type"], string>;

export function syncTargetLabel(type: string): string {
  return Object.hasOwn(SYNC_TARGETS, type) ? (SYNC_TARGETS[type] ?? type) : type;
}

const SPECIES_CATEGORY: Words = {
  bird: () => m.species_category_bird(),
  bat: () => m.species_category_bat(),
  mammal: () => m.species_category_mammal(),
  amphibian: () => m.species_category_amphibian(),
  reptile: () => m.species_category_reptile(),
  fish: () => m.species_category_fish(),
  insect: () => m.species_category_insect(),
  arachnid: () => m.species_category_arachnid(),
  human: () => m.species_category_human(),
  environment: () => m.species_category_environment(),
  other: () => m.species_category_other(),
} satisfies WordsFor<Schemas["SpeciesCategory"]>;

/** The group a species belongs to; `human` and `environment` are sound classes, not species. */
export function speciesCategoryLabel(category: string): string {
  return word(SPECIES_CATEGORY, category);
}

const SPECIES_GROUP: Words = {
  bird: () => m.discover_group_bird(),
  bat: () => m.discover_group_bat(),
  mammal: () => m.discover_group_mammal(),
  amphibian: () => m.discover_group_amphibian(),
  reptile: () => m.discover_group_reptile(),
  fish: () => m.discover_group_fish(),
  insect: () => m.discover_group_insect(),
  arachnid: () => m.discover_group_arachnid(),
  human: () => m.discover_group_human(),
  environment: () => m.discover_group_environment(),
  other: () => m.discover_group_other(),
} satisfies WordsFor<Schemas["SpeciesCategory"]>;

/** Plural label of a species category for the group switch; an unknown open-enum value stays raw. */
export function speciesGroupLabel(category: string): string {
  return word(SPECIES_GROUP, category);
}

/** Whether a string is one of the contract's known `SpeciesCategory` values. */
export function isSpeciesCategory(value: string): value is Schemas["SpeciesCategory"] {
  return Object.hasOwn(SPECIES_CATEGORY, value);
}

/** Every species category declared by the contract, in contract order. */
export const CONTRACT_CATEGORIES: readonly Schemas["SpeciesCategory"][] = Object.keys(
  SPECIES_CATEGORY,
) as Schemas["SpeciesCategory"][];

/**
 * The categories that are animal species. An analyzer also reports sound
 * classes (`human`, `environment`, and what it files as `other`, such as an
 * engine); a count or a list of species leaves those out.
 */
export const ANIMAL_CATEGORIES = [
  "bird",
  "bat",
  "mammal",
  "amphibian",
  "reptile",
  "fish",
  "insect",
  "arachnid",
] as const satisfies readonly Schemas["SpeciesCategory"][];

const COVERAGE: Words = {
  complete: () => m.coverage_state_complete(),
  gaps: () => m.coverage_state_gaps(),
  none: () => m.coverage_state_none(),
  idle: () => m.coverage_state_idle(),
};

/** What a microphone recorded of an hour or a day (lib/timeline/coverage.ts). */
export function coverageStateLabel(state: string): string {
  return word(COVERAGE, state);
}

const ANALYSIS: Words = {
  pending: () => m.analysis_pending(),
  done: () => m.analysis_done(),
  failed: () => m.analysis_failed(),
  skipped: () => m.analysis_skipped(),
} satisfies WordsFor<Schemas["AnalysisState"]["state"]>;

/** How far an analyzer is with a recording. */
export function analysisStateLabel(state: string): string {
  return word(ANALYSIS, state);
}

const ALERT: Words = {
  "recording.stalled": () => m.alert_recording_stalled(),
  "microphone.missing": () => m.alert_microphone_missing(),
  "storage.warning": () => m.alert_storage_warning(),
  "storage.critical": () => m.alert_storage_critical(),
  "clock.unsynced": () => m.alert_clock_unsynced(),
  "station.location_missing": () => m.alert_location_missing(),
  "station.silent": () => m.alert_station_silent(),
  "station.duplicate": () => m.alert_station_duplicate(),
  "sync.failing": () => m.alert_sync_failing(),
  "analysis.failing": () => m.alert_analysis_failing(),
  "analysis.stalled": () => m.alert_analysis_stalled(),
  "analysis.lagging": () => m.alert_analysis_lagging(),
  "sync.budget_ahead": () => m.alert_sync_budget_ahead(),
  "sync.budget_exhausted": () => m.alert_sync_budget_exhausted(),
};

/**
 * What an alert says is wrong; the contract sends a code, the wording is the
 * app's. A code the app does not know yet is shown as it is.
 */
export function alertTitle(code: string): string {
  return word(ALERT, code);
}

/** Whether the app has its own words for an alert code. */
export function isKnownAlert(code: string): boolean {
  return Object.hasOwn(ALERT, code);
}

const SYNC_REASON: Words = {
  connection_error: () => m.sync_reason_connection_error(),
  target_full: () => m.sync_reason_target_full(),
  target_failing: () => m.sync_reason_target_failing(),
  upload_failed: () => m.sync_reason_upload_failed(),
  config_invalid: () => m.sync_reason_config_invalid(),
  worker_failed: () => m.sync_reason_worker_failed(),
};

/**
 * Why the upload fails (`sync.failing`'s `params.reason`, an open enum). A
 * reason the app does not know yet reads as another cause, not as the code.
 */
export function syncReasonLabel(reason: string): string {
  return Object.hasOwn(SYNC_REASON, reason)
    ? (SYNC_REASON[reason]?.() ?? m.sync_reason_other())
    : m.sync_reason_other();
}

const BUDGET_PHASE: Words = {
  none: () => m.sync_budget_phase_none(),
  not_started: () => m.sync_budget_phase_not_started(),
  running: () => m.sync_budget_phase_running(),
  ahead_of_pace: () => m.sync_budget_phase_ahead_of_pace(),
  exhausted: () => m.sync_budget_phase_exhausted(),
  ended: () => m.sync_budget_phase_ended(),
} satisfies WordsFor<Schemas["SyncArchive"]["phase"]>;

/** Where the archive's budget stands (`SyncArchive.phase`, an open enum). */
export function budgetPhaseLabel(phase: string): string {
  return word(BUDGET_PHASE, phase);
}

/** The analyzers under the names their makers give them; they are not translated. */
const ANALYZERS: Record<string, string> = {
  birdnet: "BirdNET",
  bats: "BatDetect",
} satisfies Record<Schemas["Analyzer"], string>;

export function analyzerLabel(analyzer: string): string {
  return Object.hasOwn(ANALYZERS, analyzer) ? (ANALYZERS[analyzer] ?? analyzer) : analyzer;
}

/** Whether a string is one of the contract's known `Analyzer` values. */
export function isAnalyzer(value: string): value is Schemas["Analyzer"] {
  return Object.hasOwn(ANALYZERS, value);
}

/** Every analyzer declared by the contract, in contract order. */
export const CONTRACT_ANALYZERS: readonly Schemas["Analyzer"][] = Object.keys(
  ANALYZERS,
) as Schemas["Analyzer"][];

/** How a state is coloured: the state colours of the tokens, only where there is a state. */
export type Tone = "success" | "warning" | "danger" | "neutral";

/** The tone of a microphone's recording state. `stopped` is a choice, not a fault. */
export function recordingTone(activity: Schemas["RecordingActivity"]): Tone {
  switch (activity.state) {
    case "recording":
      return "success";
    case "starting":
      return "warning";
    case "failed":
      return "danger";
    default:
      return "neutral";
  }
}

/**
 * A state that no longer holds for sure, as what was last reported: a silent
 * station's, or one the app could not read again (`Query.stale`).
 */
export function reportedLabel(text: string, past: boolean): string {
  return past ? m.state_reported({ state: text }) : text;
}
