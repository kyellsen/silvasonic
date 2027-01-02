// A service of the station as a person names it. The status lists services
// by a stable id (`capture:<microphone id>`, `birdnet`, `indexing`) and a
// kind; the words are the app's.
import { analyzerLabel, componentKindLabel, type Tone } from "#lib/labels.ts";

/**
 * The name of a service: a capture service by its microphone, an analyzer by
 * its maker's name, everything else by its kind.
 */
export function componentName(
  // The kind is an open enum of the contract: a new one may appear.
  component: { id: string; kind: string; microphone_id?: string | null },
  microphoneName: (id: string) => string | null,
): string {
  const kind = componentKindLabel(component.kind);
  if (component.kind === "analysis") return analyzerLabel(component.id);
  if (component.microphone_id) {
    return `${kind} · ${microphoneName(component.microphone_id) ?? component.microphone_id}`;
  }
  return kind;
}

const TONES: Record<string, Tone | "unknown"> = {
  running: "success",
  idle: "neutral",
  starting: "warning",
  stopped: "neutral",
  failed: "danger",
  unknown: "unknown",
};

/**
 * The tone of a service's state. `stopped` is a choice, not a fault — except
 * when the station reports a missing or disconnected microphone.
 */
export function componentTone(state: string, message?: string | null): Tone | "unknown" {
  if (
    state === "stopped" &&
    (message === "microphone_missing" || message === "microphone_not_connected")
  ) {
    return "warning";
  }
  return TONES[state] ?? "unknown";
}
