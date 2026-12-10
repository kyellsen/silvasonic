import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { api, call, isWriteResponse, type Schemas } from "#lib/api/client.ts";
import { Query } from "#lib/api/query.svelte.ts";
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
    auth.expiredOnWrite = false;
    auth.checkError = null;
    auth.logoutError = null;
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

  it("keeps the session mounted on write 401 until beginReauth(), while read 401 redirects", () => {
    auth.setSession(SESSION);
    expect(auth.status).toBe("authenticated");

    auth.handleUnauthenticated(true);
    expect(auth.status).toBe("authenticated");
    expect(auth.session?.id).toBe(SESSION.id);
    expect(auth.expired).toBe(true);
    expect(auth.expiredOnWrite).toBe(true);

    // A later read 401 while the draft is still on screen must not unmount it.
    auth.handleUnauthenticated(false);
    expect(auth.status).toBe("authenticated");
    expect(auth.session?.id).toBe(SESSION.id);

    auth.beginReauth();
    expect(auth.status).toBe("unauthenticated");
    expect(auth.session).toBeNull();
    expect(auth.expired).toBe(true);
    expect(auth.expiredOnWrite).toBe(false);

    // Without a write-expired draft, a read 401 flips to unauthenticated immediately.
    auth.setSession(SESSION);
    auth.handleUnauthenticated(false);
    expect(auth.status).toBe("unauthenticated");
    expect(auth.session).toBeNull();
    expect(auth.expired).toBe(true);
    expect(auth.expiredOnWrite).toBe(false);
  });

  it("distinguishes write 401 from read 401 through the API client middleware", async () => {
    const baseUrl = "http://station.test/api/v1";
    const fetch = async () =>
      new Response(
        JSON.stringify({ title: "Unauthenticated", status: 401, code: "unauthenticated" }),
        { status: 401, headers: { "Content-Type": "application/problem+json" } },
      );

    auth.setSession(SESSION);
    const writeRes = await call(
      api.PATCH("/station", {
        params: { header: { "If-Match": '"1"' } },
        body: { name: "Test" },
        baseUrl,
        fetch,
      }),
    );
    expect(writeRes.kind).toBe("problem");
    if (writeRes.kind === "problem") expect(isWriteResponse(writeRes.response)).toBe(true);
    expect(auth.status).toBe("authenticated");
    expect(auth.expiredOnWrite).toBe(true);

    auth.setSession(SESSION);
    const readRes = await call(api.GET("/station", { baseUrl, fetch }));
    expect(readRes.kind).toBe("problem");
    if (readRes.kind === "problem") expect(isWriteResponse(readRes.response)).toBe(false);
    expect(auth.status).toBe("unauthenticated");
    expect(auth.expiredOnWrite).toBe(false);
  });

  it("keeps the session when logout fails with 5xx or unreachable, and clears it on success", async () => {
    auth.setSession(SESSION);
    vi.spyOn(api, "POST").mockResolvedValueOnce(problemResponse(500, "internal_error") as never);
    expect(await auth.logout()).toBe(false);
    expect(auth.status).toBe("authenticated");
    expect(auth.session?.id).toBe(SESSION.id);
    expect(auth.logoutError?.kind).toBe("problem");

    vi.spyOn(api, "POST").mockRejectedValueOnce(new TypeError("network down"));
    expect(await auth.logout()).toBe(false);
    expect(auth.status).toBe("authenticated");
    expect(auth.session?.id).toBe(SESSION.id);
    expect(auth.logoutError).toEqual({ kind: "unreachable" });

    vi.spyOn(api, "POST").mockResolvedValueOnce({
      data: undefined,
      error: undefined,
      response: new Response(null, { status: 204 }),
    } as never);
    expect(await auth.logout()).toBe(true);
    expect(auth.status).toBe("unauthenticated");
    expect(auth.session).toBeNull();
    expect(auth.logoutError).toBeNull();
  });

  it("pauses Query.refresh and preserves cached data on in-flight 401 while holding a write draft", async () => {
    const query = new Query<{ name: string }>();
    await query.load(async () => ({
      kind: "ok",
      data: { name: "Mic 1" },
      response: new Response(null, { status: 200 }),
    }));
    expect(query.data).toEqual({ name: "Mic 1" });

    // Start an in-flight refresh BEFORE the write 401 arrives.
    let resolveInFlight!: (res: Awaited<ReturnType<typeof call<{ name: string }>>>) => void;
    const inFlight = query.refresh(
      () =>
        new Promise((resolve) => {
          resolveInFlight = resolve;
        }),
    );

    auth.setSession(SESSION);
    auth.handleUnauthenticated(true);
    expect(auth.expiredOnWrite).toBe(true);

    // The in-flight refresh completes with 401: data must stay mounted instead of unmounting the form.
    resolveInFlight({
      kind: "problem",
      problem: { title: "Unauthenticated", status: 401, code: "unauthenticated" },
      response: new Response(null, { status: 401 }),
    });
    await inFlight;
    expect(query.state.kind).toBe("ok");
    expect(query.data).toEqual({ name: "Mic 1" });

    // Subsequent periodic refreshes are skipped while the write draft is held.
    let refreshCalls = 0;
    await query.refresh(async () => {
      refreshCalls += 1;
      return {
        kind: "problem",
        problem: { title: "Unauthenticated", status: 401, code: "unauthenticated" },
        response: new Response(null, { status: 401 }),
      };
    });
    expect(refreshCalls).toBe(0);
    expect(query.data).toEqual({ name: "Mic 1" });

    // Once the user chooses to sign in, Query.refresh resumes normal 401 handling.
    auth.beginReauth();
    await query.refresh(async () => {
      refreshCalls += 1;
      return {
        kind: "problem",
        problem: { title: "Unauthenticated", status: 401, code: "unauthenticated" },
        response: new Response(null, { status: 401 }),
      };
    });
    expect(refreshCalls).toBe(1);
    expect(query.state.kind).toBe("problem");
    expect(query.data).toBeNull();
  });
});
