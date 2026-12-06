// The link of an alert in the Station app: the page of its cause (alerts.ts),
// within the time range the person has chosen.
import type { Schemas } from "#lib/api/client.ts";
import { range } from "#lib/range/range.svelte.ts";
import { alertPath } from "./alerts.ts";

/** The Station app's page of an alert's cause, or null where none shows it. */
export function stationAlertHref(alert: Schemas["Alert"]): string | null {
  const path = alertPath(alert.code);
  return path === null ? null : range.href(path);
}
