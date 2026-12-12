// The selected thing (web_interface_shell.md §4): places open as pages,
// things open in the inspector. A selection always shows; selecting the same
// thing again clears it, `Esc` clears it, leaving the page clears it. The
// phone shell shows the same content as a bottom sheet.
import type { Schemas } from "#lib/api/client.ts";
import type { TimeWindow } from "#lib/range/range.ts";
import type { CoverageCell } from "#lib/timeline/coverage.ts";
import { panels } from "./panels.svelte.ts";

export type Selection =
  | { kind: "detection"; detection: Schemas["Detection"] }
  | { kind: "microphone"; microphone: Schemas["Microphone"]; focusEdit?: number }
  | { kind: "recording"; recording: Schemas["Recording"] }
  /** One attempt to upload a recording. */
  | { kind: "upload"; upload: Schemas["Upload"] }
  /** A service of the station, as its status lists it. */
  | { kind: "component"; component: Schemas["ComponentStatus"] }
  /** An hour or a day of one microphone in the coverage grid. */
  | { kind: "coverage"; cell: CoverageCell }
  /** A bar of the timeline or a cell of the heat map: a stretch of time with its counts. */
  | {
      kind: "period";
      window: TimeWindow;
      detectionCount: number;
      /** Distinct species; the heat map does not count them. */
      speciesCount: number | null;
      /** What the counts cover, where the page narrows them (group, analyzer), worded. */
      scope?: PeriodScope | PeriodScope[];
    };

/** What the counts of a period cover, as a row of the inspector. */
export interface PeriodScope {
  term: string;
  value: string;
}

/** What tells two selections apart. */
export function selectionKey(selection: Selection): string {
  switch (selection.kind) {
    case "detection":
      return `detection:${selection.detection.id}`;
    case "microphone":
      return `microphone:${selection.microphone.id}`;
    case "recording":
      return `recording:${selection.recording.id}`;
    case "upload":
      return `upload:${selection.upload.id}`;
    case "component":
      return `component:${selection.component.id}`;
    case "coverage":
      return `coverage:${selection.cell.microphoneId}/${selection.cell.window.from.toISOString()}`;
    case "period": {
      const scopes = Array.isArray(selection.scope)
        ? selection.scope.map((item) => item.value).join("/")
        : (selection.scope?.value ?? "");
      return `period:${selection.window.from.toISOString()}/${selection.window.to.toISOString()}|${scopes}`;
    }
  }
}

class SelectionState {
  current = $state<Selection | null>(null);

  /** The key of the selection, or null; a row compares its own key with it. */
  get key(): string | null {
    return this.current ? selectionKey(this.current) : null;
  }

  /** Selects a thing and shows it; the same thing again clears the selection. */
  select(selection: Selection): void {
    if (this.key === selectionKey(selection)) {
      this.clear();
      return;
    }
    this.current = selection;
    panels.showInspector();
  }

  /** Selects a thing and ensures the inspector is open, without toggling off when already selected. */
  open(selection: Selection): void {
    this.current = selection;
    panels.showInspector();
  }

  /** Replaces the currently selected detection with the server's answer without toggling it off. */
  updateDetection(detection: Schemas["Detection"]): void {
    if (this.current?.kind === "detection" && this.current.detection.id === detection.id) {
      this.current = { kind: "detection", detection };
    }
  }

  clear(): void {
    this.current = null;
  }
}

/** The app's one selection. */
export const selection = new SelectionState();
