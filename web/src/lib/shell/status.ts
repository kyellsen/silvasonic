// The words of the station's live state, as the station menu and the
// accessible name of the status dot say them (web_interface_shell.md §2).
import { m } from "#lib/paraglide/messages.js";
import type { Dot } from "./dot.ts";

export function dotLabel(dot: Dot): string {
  switch (dot) {
    case "ok":
      return m.status_dot_ok();
    case "degraded":
      return m.status_dot_degraded();
    case "error":
      return m.status_dot_error();
    case "unknown":
      return m.status_dot_unknown();
    case "stale":
      return m.status_dot_stale();
  }
}

export function dotTone(dot: Dot): "success" | "warning" | "danger" | "unknown" {
  switch (dot) {
    case "ok":
      return "success";
    case "degraded":
      return "warning";
    case "error":
      return "danger";
    case "unknown":
    case "stale":
      return "unknown";
  }
}
