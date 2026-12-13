import { afterEach, describe, expect, it, vi } from "vitest";
import type { ApiResult, Schemas } from "#lib/api/client.ts";
import type { Problem } from "#lib/api/problem.ts";
import { i18n } from "#lib/i18n/locale.svelte.ts";
import {
  canRemoveStation,
  consumeRemovedStation,
  deleteFleetStation,
  matchesStationName,
  recordRemovedStation,
  removeStationError,
} from "./remove.ts";

function makeInfo(overrides: Partial<Schemas["Info"]> = {}): Schemas["Info"] {
  return {
    api_version: "1.0.0-draft.1",
    software_version: "0.11.0",
    setup_required: false,
    auth_methods: [],
    capabilities: ["fleet"],
    writes_enabled: true,
    ...overrides,
  };
}

function makeSession(role: Schemas["Role"]): Schemas["Session"] {
  return {
    id: "01a24799-0000-7000-8000-000000000001",
    user: {
      id: "01a24799-0000-7000-8000-000000000002",
      username: `fleet-${role}`,
      display_name: null,
      role,
      active: true,
      language: "en",
      totp_enabled: false,
      created_at: "2026-12-01T10:00:00Z",
      last_login_at: "2026-12-05T10:00:00Z",
    },
    auth_method: "password",
    created_at: "2026-12-05T10:00:00Z",
    last_used_at: "2026-12-05T18:00:00Z",
    expires_at: "2026-12-19T10:00:00Z",
    current: true,
    client: { user_agent: null, ip: null },
  };
}

function problemResult(
  problem: Partial<Problem> & { code: string; status: number },
): ApiResult<unknown> {
  return {
    kind: "problem",
    problem: {
      title: "Error",
      detail: null,
      request_id: null,
      extra: {},
      ...problem,
    },
    response: new Response(null, { status: problem.status }),
  };
}

describe("canRemoveStation (reuses canPerform admin check)", () => {
  it("allows admin on stage-1 admin listener and hides on read-only servers", () => {
    expect(canRemoveStation(null, makeInfo({ writes_enabled: true, auth_methods: [] }))).toBe(true);
    expect(canRemoveStation(null, makeInfo({ writes_enabled: false, auth_methods: [] }))).toBe(
      false,
    );
    expect(canRemoveStation(null, null)).toBe(false);
  });

  it("requires admin role when authentication is active", () => {
    const authInfo = makeInfo({ auth_methods: ["password"], writes_enabled: true });
    expect(canRemoveStation(null, authInfo)).toBe(false);
    expect(canRemoveStation(makeSession("viewer"), authInfo)).toBe(false);
    expect(canRemoveStation(makeSession("operator"), authInfo)).toBe(false);
    expect(canRemoveStation(makeSession("admin"), authInfo)).toBe(true);
    expect(
      canRemoveStation(
        makeSession("admin"),
        makeInfo({ auth_methods: ["password"], writes_enabled: false }),
      ),
    ).toBe(false);
  });
});

describe("matchesStationName", () => {
  it("requires an exact case-sensitive match after trimming accidental outer spaces", () => {
    expect(matchesStationName("Teich Süd", "Teich Süd")).toBe(true);
    expect(matchesStationName("  Teich Süd  ", "Teich Süd")).toBe(true);
    expect(matchesStationName("teich süd", "Teich Süd")).toBe(false);
    expect(matchesStationName("Teich", "Teich Süd")).toBe(false);
    expect(matchesStationName("", "Teich Süd")).toBe(false);
    expect(matchesStationName("", "")).toBe(false);
  });
});

describe("removeStationError", () => {
  const originalLocale = i18n.locale;

  afterEach(() => {
    i18n.locale = originalLocale;
  });

  it("returns null on success and a non-retrying unreachable message without detail", () => {
    expect(
      removeStationError({
        kind: "ok",
        data: undefined,
        response: new Response(null, { status: 204 }),
      }),
    ).toBeNull();
    expect(removeStationError({ kind: "unreachable" })).toBe("The fleet server does not answer.");
  });

  it("maps 403, 404, 409 and unknown refusals to the Console wording without server detail", () => {
    i18n.locale = "en";
    expect(
      removeStationError(
        problemResult({
          status: 403,
          code: "csrf_rejected",
          title: "Forbidden",
          detail: "Missing CSRF header",
        }),
      ),
    ).toBe("The fleet server refused the request; reloading the page helps.");

    expect(
      removeStationError(
        problemResult({
          status: 403,
          code: "forbidden",
          title: "Forbidden",
          detail: "Admin role required",
        }),
      ),
    ).toBe("This account may not do that on the fleet server.");

    expect(
      removeStationError(
        problemResult({
          status: 403,
          code: "writes_disabled",
          title: "Forbidden",
          detail: "Server is read-only",
        }),
      ),
    ).toBe("The fleet server does not accept changes right now.");

    expect(
      removeStationError(
        problemResult({
          status: 404,
          code: "not_found",
          title: "Not Found",
          detail: "No station with that id",
        }),
      ),
    ).toBe("This station is no longer on the fleet server.");

    expect(
      removeStationError(
        problemResult({
          status: 409,
          code: "conflict",
          title: "Conflict",
          detail: "Station is currently locked",
        }),
      ),
    ).toBe("The fleet server could not remove this station in its current state.");

    expect(
      removeStationError(
        problemResult({
          status: 418,
          code: "something_new",
          title: "Teapot",
          detail: "English server detail that must not appear",
        }),
      ),
    ).toBe("Teapot");

    i18n.locale = "de";
    const german = removeStationError(
      problemResult({
        status: 404,
        code: "not_found",
        title: "Not Found",
        detail: "Station was already deleted.",
      }),
    );
    expect(german).toBe("Diese Station ist nicht mehr auf dem Flottenserver.");
    expect(german).not.toContain("Station was already deleted");
  });
});

describe("deleteFleetStation and one-shot removal notice", () => {
  it("calls DELETE /stations/{station_id} with the station id", async () => {
    const DELETE = vi.fn().mockResolvedValue({
      data: undefined,
      response: new Response(null, { status: 204 }),
    });
    const result = await deleteFleetStation("01a24760-5b2e-7c41-9e0a-3f6d2c8b1a07", {
      DELETE: DELETE as never,
    });
    expect(DELETE).toHaveBeenCalledWith("/stations/{station_id}", {
      params: { path: { station_id: "01a24760-5b2e-7c41-9e0a-3f6d2c8b1a07" } },
    });
    expect(result.kind).toBe("ok");
  });

  it("consumes the removed-station banner name once", () => {
    expect(consumeRemovedStation()).toBeNull();
    recordRemovedStation("Teich Süd");
    expect(consumeRemovedStation()).toBe("Teich Süd");
    expect(consumeRemovedStation()).toBeNull();
  });
});
