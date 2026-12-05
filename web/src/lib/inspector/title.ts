// The heading of the inspector and of the phone's sheet for a selection.
import { m } from "#lib/paraglide/messages.js";
import type { Selection } from "#lib/shell/selection.svelte.ts";

export function inspectorTitle(selection: Selection | null): string {
  switch (selection?.kind) {
    case "detection":
      return m.inspector_title_detection();
    case "microphone":
      return m.inspector_title_microphone();
    case "recording":
      return m.inspector_title_recording();
    case "coverage":
    case "period":
      return m.inspector_title_period();
    default:
      return m.inspector_title();
  }
}
