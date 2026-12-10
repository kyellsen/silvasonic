// Pure form state, validation, diffing and error mapping for PATCH /microphones/{id}.
import type { Schemas } from "#lib/api/client.ts";
import { type Problem, problemErrors } from "#lib/api/problem.ts";
import { problemText } from "#lib/i18n/locale.svelte.ts";
import { m } from "#lib/paraglide/messages.js";

export type EnrollmentState = Schemas["EnrollmentState"];
export const ENROLLMENT_STATES: readonly EnrollmentState[] = ["pending", "enrolled", "ignored"];

/** Longest microphone name accepted by the API (same as StationUpdate.name). */
export const MICROPHONE_NAME_MAX = 100;

/** Control and invisible characters refused by the API (Unicode Cc and Cf). */
const INVISIBLE = /[\p{Cc}\p{Cf}]/u;

export interface MicrophoneDraft {
  name: string;
  enabled: boolean;
  enrollment_state: EnrollmentState;
  /** Profile slug, or `""` for no profile (`null`). */
  profile_slug: string;
}

export type MicrophoneField = "name" | "enabled" | "enrollment_state" | "profile_slug";
export type MicrophoneIssues = Partial<Record<MicrophoneField, string>>;

export type MicrophoneReading =
  | { kind: "change"; body: Schemas["MicrophoneUpdate"] }
  | { kind: "invalid"; issues: MicrophoneIssues };

export type MicrophoneConfirmKind = "disable" | "unenroll";

/**
 * Returns which recording-disrupting change `body` applies to an active
 * (enrolled and enabled) microphone, or `null` when saving does not stop or
 * restart capture.
 */
export function microphoneConfirmKind(
  base: Schemas["Microphone"],
  body: Schemas["MicrophoneUpdate"],
): MicrophoneConfirmKind | null {
  if (base.enrollment_state !== "enrolled" || !base.enabled) return null;
  if (body.enrollment_state !== undefined && body.enrollment_state !== "enrolled") {
    return "unenroll";
  }
  if (body.enabled === false) return "disable";
  return null;
}

/** Builds a draft from the API microphone resource. */
export function draftOfMicrophone(mic: Schemas["Microphone"]): MicrophoneDraft {
  return {
    name: mic.name,
    enabled: mic.enabled,
    enrollment_state: mic.enrollment_state,
    profile_slug: mic.profile_slug ?? "",
  };
}

/** Whether any field differs from the base microphone. */
export function isDirtyMicrophone(mic: Schemas["Microphone"], draft: MicrophoneDraft): boolean {
  const initial = draftOfMicrophone(mic);
  return (
    draft.name !== initial.name ||
    draft.enabled !== initial.enabled ||
    draft.enrollment_state !== initial.enrollment_state ||
    draft.profile_slug !== initial.profile_slug
  );
}

/**
 * Validates the draft and returns the minimal merge-patch body for
 * `PATCH /microphones/{id}`, or field-level validation issues.
 */
export function changeOfMicrophone(
  mic: Schemas["Microphone"],
  draft: MicrophoneDraft,
): MicrophoneReading {
  const issues: MicrophoneIssues = {};
  const body: Schemas["MicrophoneUpdate"] = {};

  const name = draft.name.trim();
  if (name === "") issues.name = "too_short";
  else if ([...name].length > MICROPHONE_NAME_MAX) issues.name = "too_long";
  else if (INVISIBLE.test(name)) issues.name = "invalid_format";
  else if (name !== mic.name) body.name = name;

  if (draft.enabled !== mic.enabled) {
    body.enabled = draft.enabled;
  }

  if (draft.enrollment_state !== mic.enrollment_state) {
    body.enrollment_state = draft.enrollment_state;
  }

  const baseProfile = mic.profile_slug ?? null;
  const nextProfile = draft.profile_slug === "" ? null : draft.profile_slug;

  if (draft.enrollment_state === "enrolled" && nextProfile === null) {
    issues.profile_slug = "profile_required";
  } else if (baseProfile !== null && nextProfile === null && draft.enrollment_state !== "ignored") {
    issues.profile_slug = "ignored_required";
  } else if (
    mic.enrollment_state === "enrolled" &&
    mic.enabled &&
    baseProfile !== null &&
    nextProfile !== null &&
    nextProfile !== baseProfile
  ) {
    issues.profile_slug = "microphone_active";
  } else if (nextProfile !== baseProfile) {
    body.profile_slug = nextProfile;
  }

  return Object.keys(issues).length > 0 ? { kind: "invalid", issues } : { kind: "change", body };
}

const POINTERS: Record<string, MicrophoneField> = {
  "/name": "name",
  "/enabled": "enabled",
  "/enrollment_state": "enrollment_state",
  "/profile_slug": "profile_slug",
};

/** Maps a 422 problem's `errors[]` pointers to microphone form fields. */
export function microphoneIssuesOf(problem: Problem): MicrophoneIssues {
  const issues: MicrophoneIssues = {};
  for (const entry of problemErrors(problem)) {
    const field = POINTERS[entry.pointer];
    if (field && !issues[field]) issues[field] = entry.code;
  }
  return issues;
}

/** Localized text for a microphone field validation issue code. */
export function microphoneIssueText(field: MicrophoneField, code: string): string {
  switch (`${field}:${code}`) {
    case "name:too_short":
    case "name:required":
      return m.station_issue_name_empty();
    case "name:too_long":
      return m.station_issue_name_long({ max: String(MICROPHONE_NAME_MAX) });
    case "name:invalid_format":
      return m.station_issue_name_invisible();
    case "profile_slug:profile_required":
      return m.settings_microphone_issue_profile_required();
    case "profile_slug:ignored_required":
      return m.settings_microphone_issue_ignored_required();
    case "profile_slug:microphone_active":
      return m.settings_microphone_error_microphone_active();
    case "profile_slug:unknown_profile":
      return m.settings_microphone_issue_unknown_profile();
    case "profile_slug:invalid_profile":
      return m.settings_microphone_issue_invalid_profile();
    default:
      return m.station_issue_other();
  }
}

/** Localized text for a 409 conflict on microphone updates. */
export function microphoneConflictText(problem: Problem): string {
  if (problem.code === "profile_assigned") return m.settings_microphone_error_profile_assigned();
  if (problem.code === "microphone_active") return m.settings_microphone_error_microphone_active();
  return problemText(problem);
}

/** Rebases untouched fields after a 412 conflict while keeping user edits. */
export function rebaseMicrophoneDraft(
  draft: MicrophoneDraft,
  before: MicrophoneDraft,
  now: MicrophoneDraft,
): MicrophoneDraft {
  return {
    name: draft.name === before.name ? now.name : draft.name,
    enabled: draft.enabled === before.enabled ? now.enabled : draft.enabled,
    enrollment_state:
      draft.enrollment_state === before.enrollment_state
        ? now.enrollment_state
        : draft.enrollment_state,
    profile_slug:
      draft.profile_slug === before.profile_slug ? now.profile_slug : draft.profile_slug,
  };
}

export interface ProfileOption {
  slug: string;
  label: string;
}

/** Builds profile `<select>` options, always preserving `current` if not in `profiles`. */
export function profileOptionsFor(
  current: string | null | undefined,
  profiles: readonly Schemas["MicrophoneProfile"][],
): ProfileOption[] {
  const options: ProfileOption[] = profiles.map((p) => ({
    slug: p.slug,
    label: p.name === p.slug ? p.slug : `${p.name} (${p.slug})`,
  }));
  if (current && !options.some((opt) => opt.slug === current)) {
    options.unshift({ slug: current, label: current });
  }
  return options.sort((a, b) => a.label.localeCompare(b.label, "en"));
}
