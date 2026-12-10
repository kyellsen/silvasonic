// Role hierarchy, auth activation checks, and form helpers for station
// authentication and authorization (ADR-0034).
import type { Schemas } from "#lib/api/client.ts";
import { m } from "#lib/paraglide/messages.js";

/** The three station roles (ADR-0034 §2). */
export type Role = Schemas["Role"];

/** Roles ordered from lowest to highest privilege. */
export const ROLES: readonly Role[] = ["viewer", "operator", "admin"] as const;

const ROLE_RANK: Record<Role, number> = {
  viewer: 0,
  operator: 1,
  admin: 2,
};

/** Minimum password length enforced by the station contract (ADR-0034 §2). */
export const PASSWORD_MIN_LENGTH = 12;

/** Whether `role` satisfies at least `required`. */
export function hasRole(role: Role | null | undefined, required: Role): boolean {
  if (!role) return false;
  return ROLE_RANK[role] >= ROLE_RANK[required];
}

/** Roles a signed-in user may assign to an API token (never above their own role). */
export function assignableRoles(ownRole: Role): Role[] {
  return ROLES.filter((role) => ROLE_RANK[role] <= ROLE_RANK[ownRole]);
}

/** Localized UI label for a station role (ADR-0034 §2). */
export function roleLabel(role: Role): string {
  switch (role) {
    case "viewer":
      return m.auth_role_viewer();
    case "operator":
      return m.auth_role_operator();
    case "admin":
      return m.auth_role_admin();
  }
}

/** Short localized description for a station role. */
export function roleDescription(role: Role): string {
  switch (role) {
    case "viewer":
      return m.auth_role_viewer_desc();
    case "operator":
      return m.auth_role_operator_desc();
    case "admin":
      return m.auth_role_admin_desc();
  }
}

/** Localized label for a session's strongest authentication method. */
export function authMethodLabel(method: string): string {
  switch (method) {
    case "password":
      return m.auth_method_password();
    case "totp":
      return m.auth_method_totp();
    case "passkey":
      return m.auth_method_passkey();
    case "oidc":
      return m.auth_method_oidc();
    default:
      return method;
  }
}

/** Whether `GET /info` reports that the station still needs first-run setup. */
export function needsSetup(info: Schemas["Info"] | null): boolean {
  return info?.setup_required === true;
}

/** Whether `GET /info` reports that authentication is active on this station. */
export function isAuthActive(info: Schemas["Info"] | null): boolean {
  return Array.isArray(info?.auth_methods) && info.auth_methods.length > 0;
}

/**
 * Whether the current user may perform a write or admin operation:
 * - When signed in: checks the user's role against `required` (and respects
 *   an explicit `writes_enabled: false` kill-switch if present).
 * - When unauthenticated (dev/mock or pre-auth station): preserves the
 *   existing `Info.writes_enabled === true` fallback.
 */
export function canPerform(
  required: "operator" | "admin",
  session: Schemas["Session"] | null,
  info: Schemas["Info"] | null,
): boolean {
  if (session !== null) {
    if (info?.writes_enabled === false) return false;
    return hasRole(session.user.role, required);
  }
  return info?.writes_enabled === true;
}

/** Validates a new password against the station's minimum length rule. */
export function validatePassword(password: string): "required" | "too_short" | null {
  if (password.length === 0) return "required";
  if (password.length < PASSWORD_MIN_LENGTH) return "too_short";
  return null;
}

const CONTROL_CHAR_RE = /\p{Cc}/u;

/**
 * Restricts post-login redirect targets to safe same-origin relative paths
 * and avoids looping back to `/login` or `/setup`. Refuses backslashes and
 * control characters anywhere in the path.
 */
export function sanitizeNextPath(next: string | null | undefined): string {
  if (!next?.startsWith("/") || next.startsWith("//")) return "/";
  if (next.includes("\\") || CONTROL_CHAR_RE.test(next)) return "/";
  const pathOnly = next.split(/[?#]/, 1)[0] ?? "/";
  if (pathOnly === "/login" || pathOnly === "/setup") return "/";
  return next;
}

export type TokenExpiryPreset = "never" | "30d" | "90d" | "365d";

/** Computes an ISO 8601 expiration timestamp for a token preset, or null for no expiry. */
export function tokenExpiryIso(preset: TokenExpiryPreset, now: Date = new Date()): string | null {
  if (preset === "never") return null;
  const days = preset === "30d" ? 30 : preset === "90d" ? 90 : 365;
  return new Date(now.getTime() + days * 24 * 60 * 60 * 1000).toISOString();
}
