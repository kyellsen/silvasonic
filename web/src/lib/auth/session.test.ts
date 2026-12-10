import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { api, type Schemas } from "#lib/api/client.ts";
import { station } from "#lib/shell/station.svelte.ts";
import { auth } from "./session.svelte.ts";

const INFO_WITH_AUTH: Schemas["Info"] = {
  software_version: "0.11.0",
  api_version: "1",
  capabilities: [],
  writes_enabled: true,
  setup_required: false,
  auth_methods: ["password"],
};

const SESSION: Schemas["Session"] = {
  id: "00000000-0000-4000-8000-000000000100",
  user: {
    id: "00000000-0000-4000-8000-000000000010",
    username: "alice",
    display_name: "Alice Admin",
    role: "admin",
    active: true,
    language: "en",
    totp_enabled: false,
    created_at: "2026-12-01T10:00:00Z",
    last_login_at: "2026-12-09T09:00:00Z",
  },
  auth_method: "password",
  created_at: "2026-12-09T09:00:00Z",
  last_used_at: "2026-12-09T11:30:00Z",
  expires_at: "2026-12-23T09:00:00Z",
  current: true,
  client: { user_agent: "Test Browser", ip: "198.51.100.10" },
};

function problemResponse(status: number, code: string) {
  return {
    data: undefined,
    error: { title: code, status, code },
    response: new Response(JSON.stringify({ title: code, status, code }), {
      status,
      headers: { "Content-Type": "application/problem+json" },
    }),
  };
}

function okResponse<T>(data: T) {
  return {
    data,
    error: undefined,
    response: new Response(JSON.stringify(data), {
      status: 200,
      headers: { "Content-Type": "application/json" },
    }),
  };
}

describe("auth session check recovery", () => {
  beforeEach(async () => {
    vi.useFakeTimers();
    await station.info.load(() =>
      Promise.resolve({ kind: "ok", data: INFO_WITH_AUTH, response: new Response() }),
    );
    auth.session = null;
    auth.status = "unknown";
    auth.expired = false;
  });

  afterEach(() => {
    vi.restoreAllMocks();
    vi.useRealTimers();
  });

  it("retries transient 503 database_busy and authenticates when a retry succeeds", async () => {
    let calls = 0;
    vi.spyOn(api, "GET").mockImplementation((async () => {
      calls += 1;
      if (calls === 1) return problemResponse(503, "database_busy");
      return okResponse(SESSION);
    }) as typeof api.GET);

    const pending = auth.check(true);
    await vi.runAllTimersAsync();
    await pending;

    expect(calls).toBe(2);
    expect(auth.status).toBe("authenticated");
    expect(auth.session?.id).toBe(SESSION.id);
  });

  it("moves to an explicit error state when transient failures exhaust retries", async () => {
    let calls = 0;
    vi.spyOn(api, "GET").mockImplementation((async () => {
      calls += 1;
      return problemResponse(503, "database_busy");
    }) as typeof api.GET);

    const pending = auth.check(true);
    await vi.runAllTimersAsync();
    await pending;

    expect(calls).toBeGreaterThan(1);
    expect(auth.status).toBe("error");
  });

  it("moves to an explicit error state instead of disabled when /auth/session returns 404 while /info advertises auth", async () => {
    vi.spyOn(api, "GET").mockImplementation((async () =>
      problemResponse(404, "not_found")) as typeof api.GET);

    const pending = auth.check(true);
    await vi.runAllTimersAsync();
    await pending;

    expect(auth.status).toBe("error");
  });
});
