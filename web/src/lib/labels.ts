// The words for the enum values of the contract. Enums are open (contract,
// Conventions): a value the app does not know is shown as it came.
import type { Schemas } from "#lib/api/client.ts";
import { m } from "#lib/paraglide/messages.js";

type Words = Record<string, () => string>;

function word(words: Words, value: string): string {
  return words[value]?.() ?? value;
}

const RECORDING: Words = {
  recording: () => m.recording_state_recording(),
  starting: () => m.recording_state_starting(),
  stopped: () => m.recording_state_stopped(),
  failed: () => m.recording_state_failed(),
  unknown: () => m.recording_state_unknown(),
};

/** A microphone's recording state. */
export function recordingStateLabel(state: string): string {
  return word(RECORDING, state);
}

const CONNECTION: Words = {
  connected: () => m.connection_connected(),
  disconnected: () => m.connection_disconnected(),
};

export function connectionLabel(state: string): string {
  return word(CONNECTION, state);
}

const ENROLLMENT: Words = {
  pending: () => m.enrollment_pending(),
  enrolled: () => m.enrollment_enrolled(),
  ignored: () => m.enrollment_ignored(),
};

export function enrollmentLabel(state: string): string {
  return word(ENROLLMENT, state);
}

const REVIEW: Words = {
  unreviewed: () => m.review_unreviewed(),
  confirmed: () => m.review_confirmed(),
  rejected: () => m.review_rejected(),
};

export function reviewLabel(state: string): string {
  return word(REVIEW, state);
}

const RETENTION: Words = {
  normal: () => m.retention_normal(),
  warning: () => m.retention_warning(),
  critical: () => m.retention_critical(),
  emergency: () => m.retention_emergency(),
};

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
};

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
};

export function componentStateLabel(state: string): string {
  return word(COMPONENT, state);
}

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
};

/** How far an analyzer is with a recording. */
export function analysisStateLabel(state: string): string {
  return word(ANALYSIS, state);
}

const ALERT: Words = {
  "recording.stalled": () => m.alert_recording_stalled(),
  "storage.warning": () => m.alert_storage_warning(),
  "storage.critical": () => m.alert_storage_critical(),
  "clock.unsynced": () => m.alert_clock_unsynced(),
  "station.location_missing": () => m.alert_location_missing(),
  "sync.failing": () => m.alert_sync_failing(),
  "analysis.failing": () => m.alert_analysis_failing(),
};

/** What an alert says is wrong; the contract sends a code, the wording is the app's. */
export function alertTitle(code: string): string {
  return word(ALERT, code);
}

/** The analyzers under the names their makers give them; they are not translated. */
const ANALYZERS: Record<string, string> = { birdnet: "BirdNET", bats: "BatDetect" };

export function analyzerLabel(analyzer: string): string {
  return ANALYZERS[analyzer] ?? analyzer;
}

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
