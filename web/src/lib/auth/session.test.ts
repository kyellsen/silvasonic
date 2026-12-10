import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { api, type Schemas } from "#lib/api/client.ts";
import { station } from "#lib/shell/station.svelte.ts";
import { AUTH_CHECK_RETRY_DELAYS_MS, auth } from "./session.svelte.ts";

const MAX_ATTEMPTS = AUTH_CHECK_RETRY_DELAYS_MS.length + 1;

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
    auth.checkError = null;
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

    expect(calls).toBe(MAX_ATTEMPTS);
    expect(auth.status).toBe("error");
    expect(auth.checkError?.kind).toBe("problem");
  });

  it("times out hanging GET /auth/session attempts and ends in error", async () => {
    // Bridge AbortSignal.timeout onto fake timers if Node uses native timers
    vi.spyOn(AbortSignal, "timeout").mockImplementation((ms: number) => {
      const controller = new AbortController();
      setTimeout(() => controller.abort(new DOMException("Timed out", "TimeoutError")), ms);
      return controller.signal;
    });
    let calls = 0;
    let sawSignal = 0;
    vi.spyOn(api, "GET").mockImplementation(((_path: unknown, init?: { signal?: AbortSignal }) => {
      calls += 1;
      const signal = init?.signal;
      if (signal) sawSignal += 1;
      return new Promise((_resolve, reject) => {
        if (!signal) return;
        const onAbort = () =>
          reject(signal.reason ?? new DOMException("Timed out", "TimeoutError"));
        if (signal.aborted) onAbort();
        else signal.addEventListener("abort", onAbort, { once: true });
      });
    }) as typeof api.GET);

    const pending = auth.check(true);
    let settled = false;
    void pending.then(() => {
      settled = true;
    });
    await vi.advanceTimersByTimeAsync(25_000);

    expect(settled).toBe(true);
    expect(sawSignal).toBe(MAX_ATTEMPTS);
    expect(calls).toBe(MAX_ATTEMPTS);
    expect(auth.status).toBe("error");
    expect(auth.checkError).toEqual({ kind: "unreachable" });
  });

  it.each([
    ["unreachable", () => Promise.reject(new TypeError("network down")), "unreachable"],
    ["500", () => Promise.resolve(problemResponse(500, "internal_error")), "problem"],
    ["429", () => Promise.resolve(problemResponse(429, "rate_limited")), "problem"],
  ] as const)("retries %s exactly to the cap before entering error", async (_label, make, kind) => {
    let calls = 0;
    vi.spyOn(api, "GET").mockImplementation((() => {
      calls += 1;
      return make();
    }) as typeof api.GET);

    const pending = auth.check(true);
    await vi.runAllTimersAsync();
    await pending;

    expect(calls).toBe(MAX_ATTEMPTS);
    expect(auth.status).toBe("error");
    expect(auth.checkError?.kind).toBe(kind);
  });

  it("does not retry 401 and transitions immediately to unauthenticated", async () => {
    let calls = 0;
    vi.spyOn(api, "GET").mockImplementation((async () => {
      calls += 1;
      return problemResponse(401, "unauthenticated");
    }) as typeof api.GET);

    await auth.check(true);

    expect(calls).toBe(1);
    expect(auth.status).toBe("unauthenticated");
    expect(auth.checkError).toBeNull();
  });

  it("moves to an explicit error state instead of disabled when /auth/session returns 404 or 501", async () => {
    for (const status of [404, 501] as const) {
      let calls = 0;
      vi.spyOn(api, "GET").mockImplementation((async () => {
        calls += 1;
        return problemResponse(status, "not_found");
      }) as typeof api.GET);

      await auth.check(true);

      expect(calls).toBe(1);
      expect(auth.status).toBe("error");
      expect(auth.checkError).toEqual({ kind: "unavailable" });
    }
  });

  it("recovers from error state when auth.retry() succeeds", async () => {
    let calls = 0;
    vi.spyOn(api, "GET").mockImplementation((async () => {
      calls += 1;
      if (calls <= MAX_ATTEMPTS) return problemResponse(503, "database_busy");
      return okResponse(SESSION);
    }) as typeof api.GET);

    const failed = auth.check(true);
    await vi.runAllTimersAsync();
    await failed;
    expect(auth.status).toBe("error");

    await auth.retry();
    expect(calls).toBe(MAX_ATTEMPTS + 1);
    expect(auth.status).toBe("authenticated");
    expect(auth.checkError).toBeNull();
  });
});
