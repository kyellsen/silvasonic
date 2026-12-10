import { describe, expect, it } from "vitest";
import type { Schemas } from "#lib/api/client.ts";
import { i18n } from "#lib/i18n/locale.svelte.ts";
import {
  assignableRoles,
  canPerform,
  hasRole,
  isAuthActive,
  needsSetup,
  roleLabel,
  sanitizeNextPath,
  tokenExpiryIso,
  validatePassword,
} from "./roles.ts";

function makeInfo(overrides: Partial<Schemas["Info"]> = {}): Schemas["Info"] {
  return {
    api_version: "1.0.0",
    software_version: "0.11.0",
    setup_required: false,
    auth_methods: ["password"],
    capabilities: [],
    writes_enabled: true,
    ...overrides,
  };
}

function makeSession(role: Schemas["Role"]): Schemas["Session"] {
  return {
    id: "00000000-0000-4000-8000-000000000001",
    user: {
      id: "00000000-0000-4000-8000-000000000002",
      username: "alice",
      role,
      active: true,
      created_at: "2026-12-09T00:00:00Z",
    },
    auth_method: "password",
    created_at: "2026-12-09T00:00:00Z",
    expires_at: "2026-12-23T00:00:00Z",
    current: true,
  };
}

describe("auth roles and permissions (ADR-0034)", () => {
  it("enforces the viewer < operator < admin hierarchy", () => {
    expect(hasRole("viewer", "viewer")).toBe(true);
    expect(hasRole("viewer", "operator")).toBe(false);
    expect(hasRole("viewer", "admin")).toBe(false);

    expect(hasRole("operator", "viewer")).toBe(true);
    expect(hasRole("operator", "operator")).toBe(true);
    expect(hasRole("operator", "admin")).toBe(false);

    expect(hasRole("admin", "viewer")).toBe(true);
    expect(hasRole("admin", "operator")).toBe(true);
    expect(hasRole("admin", "admin")).toBe(true);

    expect(hasRole(null, "viewer")).toBe(false);
    expect(hasRole(undefined, "viewer")).toBe(false);
  });

  it("never lets a user assign a token role above their own", () => {
    expect(assignableRoles("viewer")).toEqual(["viewer"]);
    expect(assignableRoles("operator")).toEqual(["viewer", "operator"]);
    expect(assignableRoles("admin")).toEqual(["viewer", "operator", "admin"]);
  });

  it("renders English and German labels matching ADR-0034", () => {
    const previous = i18n.locale;
    try {
      i18n.locale = "en";
      expect(roleLabel("viewer")).toBe("Read-only");
      expect(roleLabel("operator")).toBe("Read & Write");
      expect(roleLabel("admin")).toBe("Admin");

      i18n.locale = "de";
      expect(roleLabel("viewer")).toBe("Nur Lesen");
      expect(roleLabel("operator")).toBe("Lesen & Schreiben");
      expect(roleLabel("admin")).toBe("Admin");
    } finally {
      i18n.locale = previous;
    }
  });

  it("gates actions by session role when authenticated and falls back to writes_enabled otherwise", () => {
    const activeInfo = makeInfo({ writes_enabled: true });
    expect(canPerform("operator", makeSession("viewer"), activeInfo)).toBe(false);
    expect(canPerform("admin", makeSession("viewer"), activeInfo)).toBe(false);
    expect(canPerform("operator", makeSession("operator"), activeInfo)).toBe(true);
    expect(canPerform("admin", makeSession("operator"), activeInfo)).toBe(false);
    expect(canPerform("operator", makeSession("admin"), activeInfo)).toBe(true);
    expect(canPerform("admin", makeSession("admin"), activeInfo)).toBe(true);

    // Explicit station kill-switch still locks writes even for admin.
    const lockedInfo = makeInfo({ writes_enabled: false });
    expect(canPerform("admin", makeSession("admin"), lockedInfo)).toBe(false);

    // Unauthenticated dev/mock fallback preserves writes_enabled behavior.
    expect(canPerform("admin", null, makeInfo({ auth_methods: [], writes_enabled: true }))).toBe(
      true,
    );
    expect(canPerform("admin", null, makeInfo({ auth_methods: [], writes_enabled: false }))).toBe(
      false,
    );
    expect(canPerform("operator", null, null)).toBe(false);
  });

  it("detects setup_required and active auth from GET /info", () => {
    expect(needsSetup(makeInfo({ setup_required: true }))).toBe(true);
    expect(needsSetup(makeInfo({ setup_required: false }))).toBe(false);
    expect(needsSetup(null)).toBe(false);

    expect(isAuthActive(makeInfo({ auth_methods: ["password"] }))).toBe(true);
    expect(isAuthActive(makeInfo({ auth_methods: [] }))).toBe(false);
    expect(isAuthActive(null)).toBe(false);
  });

  it("validates password minimum length of 12 characters", () => {
    expect(validatePassword("")).toBe("required");
    expect(validatePassword("short-pass")).toBe("too_short");
    expect(validatePassword("twelve-chars")).toBeNull();
  });

  it("sanitizes post-login redirect targets against open redirects and loops", () => {
    expect(sanitizeNextPath("/station/modules")).toBe("/station/modules");
    expect(sanitizeNextPath("/discover?range=season")).toBe("/discover?range=season");
    expect(sanitizeNextPath("https://evil.example/")).toBe("/");
    expect(sanitizeNextPath("//evil.example/path")).toBe("/");
    expect(sanitizeNextPath("/\\evil.example")).toBe("/");
    expect(sanitizeNextPath("/settings\\nested")).toBe("/");
    expect(sanitizeNextPath("/settings\n/other")).toBe("/");
    expect(sanitizeNextPath("/settings\r\nHeader: x")).toBe("/");
    expect(sanitizeNextPath("/settings\t/tab")).toBe("/");
    expect(sanitizeNextPath("/settings\0null")).toBe("/");
    expect(sanitizeNextPath("/settings\u007fdel")).toBe("/");
    expect(sanitizeNextPath("/settings\u0085nel")).toBe("/");
    expect(sanitizeNextPath("/login")).toBe("/");
    expect(sanitizeNextPath("/setup?x=1")).toBe("/");
    expect(sanitizeNextPath(null)).toBe("/");
  });

  it("computes ISO expiration timestamps for token presets", () => {
    const base = new Date("2026-12-01T00:00:00.000Z");
    expect(tokenExpiryIso("never", base)).toBeNull();
    expect(tokenExpiryIso("30d", base)).toBe("2026-12-31T00:00:00.000Z");
    expect(tokenExpiryIso("90d", base)).toBe("2027-03-01T00:00:00.000Z");
    expect(tokenExpiryIso("365d", base)).toBe("2027-12-01T00:00:00.000Z");
  });
});
