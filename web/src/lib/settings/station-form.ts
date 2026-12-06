// The station's own identity as the Settings page changes it (PATCH /station):
// its name, where it stands and its time zone. The elevation is not writable
// yet and `language` changes nothing (only `en`), so neither is a field.
//
// The form holds text as typed. A coordinate is read with a point or a comma
// as the decimal mark, so a German keyboard and a pasted "52.52, 13.40" both
// work; a pair pasted into either field fills both. Only what differs from
// the station's values is sent (merge patch), and the time zone is set only
// when someone picks one: never from this device by itself.
import type { Schemas } from "#lib/api/client.ts";
import { type Problem, problemErrors } from "#lib/api/problem.ts";
import { m } from "#lib/paraglide/messages.js";

/** The form's values as typed; `timezone` "" is the deliberate choice of none (UTC). */
export interface Draft {
  name: string;
  latitude: string;
  longitude: string;
  timezone: string;
}

/** A field of the form that a refusal can name. */
export type Field = "name" | "latitude" | "longitude" | "location" | "timezone";

/** Why a field is refused, by the contract's code or the app's own (`not_a_number`, `half_location`). */
export type Issues = Partial<Record<Field, string>>;

/** The longest name the station takes, in characters (contract, `StationUpdate.name`). */
export const NAME_MAX = 100;

const NUMBER = String.raw`[+\-−]?\d+(?:[.,]\d+)?`;
const ONE = new RegExp(String.raw`^\s*(${NUMBER})\s*°?\s*$`);
const PAIR = new RegExp(
  String.raw`^\s*(${NUMBER})\s*°?(?:\s*[,;]\s+|\s*;\s*|\s+)(${NUMBER})\s*°?\s*$`,
);
/** A comma without a space separates only numbers with decimal points: "52,52" is one number. */
const POINTED = String.raw`[+\-\u2212]?\d+\.\d+`;
const PAIR_TIGHT = new RegExp(String.raw`^\s*(${POINTED})\s*°?\s*,\s*(${POINTED})\s*°?\s*$`);
/** Control and invisible characters, which the station refuses in a name (Unicode Cc and Cf). */
const INVISIBLE = /[\p{Cc}\p{Cf}]/u;

function toNumber(text: string): number {
  return Number(text.replace("−", "-").replace(",", "."));
}

/** A coordinate as typed: its number, null when empty, NaN when it is no number. */
export function parseCoordinate(text: string): number | null {
  if (text.trim() === "") return null;
  const match = ONE.exec(text);
  return match?.[1] === undefined ? Number.NaN : toNumber(match[1]);
}

/**
 * A pasted pair of latitude and longitude, as a map or a phone shares it:
 * "52.52, 13.40", "52,52; 13,40" or "52.52 13.40". A single number with a
 * decimal comma ("52,52") is no pair.
 */
export function parsePair(text: string): [number, number] | null {
  const match = PAIR.exec(text) ?? PAIR_TIGHT.exec(text);
  if (match?.[1] === undefined || match[2] === undefined) return null;
  return [toNumber(match[1]), toNumber(match[2])];
}

/** A coordinate as the form shows it, with the decimal mark of the language. */
export function formatCoordinate(value: number, locale: string): string {
  const text = String(value);
  // A tiny value prints as "1e-7", which no field reads back.
  const plain = text.includes("e") ? value.toFixed(10).replace(/\.?0+$/, "") : text;
  const mark =
    new Intl.NumberFormat(locale).formatToParts(1.5).find((part) => part.type === "decimal")
      ?.value ?? ".";
  return mark === "." ? plain : plain.replace(".", mark);
}

/** The form's values for what the station has now. */
export function draftOf(station: Schemas["Station"], locale: string): Draft {
  const location = station.location ?? null;
  return {
    name: station.name,
    latitude: location ? formatCoordinate(location.latitude, locale) : "",
    longitude: location ? formatCoordinate(location.longitude, locale) : "",
    timezone: station.timezone ?? "",
  };
}

/** What the form asks for: the change to send, or the fields it cannot send. */
export type Reading =
  | { kind: "change"; body: Schemas["StationUpdate"] }
  | { kind: "invalid"; issues: Issues };

/**
 * The change the form asks for against what the station has: only the fields
 * that differ (an empty body when none does), or why a field cannot be sent.
 * Both coordinates empty remove the location.
 */
export function changeOf(station: Schemas["Station"], draft: Draft): Reading {
  const issues: Issues = {};
  const body: Schemas["StationUpdate"] = {};

  const name = draft.name.trim();
  if (name === "") issues.name = "too_short";
  else if ([...name].length > NAME_MAX) issues.name = "too_long";
  else if (INVISIBLE.test(name)) issues.name = "invalid_format";
  else if (name !== station.name) body.name = name;

  const latitude = parseCoordinate(draft.latitude);
  const longitude = parseCoordinate(draft.longitude);
  if (Number.isNaN(latitude)) issues.latitude = "not_a_number";
  else if (latitude !== null && Math.abs(latitude) > 90) issues.latitude = "out_of_range";
  if (Number.isNaN(longitude)) issues.longitude = "not_a_number";
  else if (longitude !== null && Math.abs(longitude) > 180) issues.longitude = "out_of_range";
  if (!issues.latitude && !issues.longitude) {
    const stored = station.location ?? null;
    if ((latitude === null) !== (longitude === null)) {
      issues.location = "half_location";
    } else if (latitude === null || longitude === null) {
      if (stored !== null) body.location = null;
    } else if (stored === null || stored.latitude !== latitude || stored.longitude !== longitude) {
      body.location = { latitude, longitude };
    }
  }

  const timezone = draft.timezone === "" ? null : draft.timezone;
  if (timezone !== station.timezone) body.timezone = timezone;

  return Object.keys(issues).length > 0 ? { kind: "invalid", issues } : { kind: "change", body };
}

const POINTERS: Record<string, Field> = {
  "/name": "name",
  "/location": "location",
  "/location/latitude": "latitude",
  "/location/longitude": "longitude",
  "/timezone": "timezone",
};

/**
 * The fields a `422` names, by their codes. A field the form does not have
 * (`/`, `/language`) is left out; the caller says the request was refused.
 * The station's `detail` is never taken: it may repeat what was sent.
 */
export function issuesOf(problem: Problem): Issues {
  const issues: Issues = {};
  for (const issue of problemErrors(problem)) {
    const field = POINTERS[issue.pointer];
    if (field && !issues[field]) issues[field] = issue.code;
  }
  return issues;
}

/**
 * The form after the station changed in the meantime (`412`): a field not
 * changed here takes the station's new value, a field changed here keeps
 * what was typed, so saving again applies only that.
 */
export function rebase(draft: Draft, before: Draft, now: Draft): Draft {
  const keep = <K extends keyof Draft>(key: K): Draft[K] =>
    draft[key] === before[key] ? now[key] : draft[key];
  const location = draft.latitude === before.latitude && draft.longitude === before.longitude;
  return {
    name: keep("name"),
    latitude: location ? now.latitude : draft.latitude,
    longitude: location ? now.longitude : draft.longitude,
    timezone: keep("timezone"),
  };
}

/**
 * The time zones to choose from: those this browser knows, and the station's
 * own where the browser lacks it, so the select never shows another zone than
 * the stored one.
 */
export function zonesFor(current: string | null, known: readonly string[]): string[] {
  const zones = [...known];
  if (current && !zones.includes(current)) zones.push(current);
  return zones.sort((a, b) => a.localeCompare(b, "en"));
}

/** The time zones this browser knows (IANA names), or none where it cannot list them. */
export function browserZones(): string[] {
  try {
    return Intl.supportedValuesOf("timeZone");
  } catch {
    return [];
  }
}

/** What is wrong with a field, in the app's words: by its code, else that the station refused it. */
export function issueText(field: Field, code: string): string {
  switch (`${field}:${code}`) {
    case "name:too_short":
    case "name:required":
      return m.station_issue_name_empty();
    case "name:too_long":
      return m.station_issue_name_long({ max: String(NAME_MAX) });
    case "name:invalid_format":
      return m.station_issue_name_invisible();
    case "latitude:out_of_range":
      return m.station_issue_latitude_range();
    case "longitude:out_of_range":
      return m.station_issue_longitude_range();
    case "latitude:not_a_number":
    case "longitude:not_a_number":
    case "latitude:invalid_type":
    case "longitude:invalid_type":
      return m.station_issue_not_a_number();
    case "location:half_location":
    case "latitude:required":
    case "longitude:required":
      return m.station_issue_half_location();
    case "timezone:unknown_timezone":
      return m.station_issue_unknown_timezone();
    default:
      return m.station_issue_other();
  }
}
