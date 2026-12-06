import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { type ApiResult, isCalm, isTransient, retryAfter } from "./client.ts";
import type { Problem } from "./problem.ts";
import { BUSY_RETRIES, busyRetry, Query } from "./query.svelte.ts";

function problem(code: string, status = 503): Problem {
  return { code, title: code, status, detail: null, request_id: null, extra: {} };
}

function answer(code: string, retry?: string): ApiResult<number> {
  const headers = retry === undefined ? undefined : { "Retry-After": retry };
  return { kind: "problem", problem: problem(code), response: new Response(null, { headers }) };
}

function ok(data: number): ApiResult<number> {
  return { kind: "ok", data, response: new Response(null) };
}

describe("a busy station", () => {
  it("is a passing state, not a fault", () => {
    expect(isTransient(problem("database_busy"))).toBe(true);
    expect(isTransient(problem("database_unavailable"))).toBe(true);
    expect(isTransient(problem("not_ready"))).toBe(true);
    expect(isTransient(problem("internal_error", 500))).toBe(false);
    expect(isTransient(problem("writes_disabled", 403))).toBe(false);
  });

  it("with a database of another schema version is calm, but not asked again", () => {
    const mismatch = problem("database_schema_mismatch");
    expect(isCalm(mismatch)).toBe(true);
    expect(isTransient(mismatch)).toBe(false);
    expect(isCalm(problem("database_busy"))).toBe(true);
    expect(isCalm(problem("internal_error", 500))).toBe(false);
  });

  it("is asked again after the wait it names, within 1 to 30 seconds", () => {
    expect(retryAfter(new Response(null, { headers: { "Retry-After": "3" } }))).toBe(3);
    expect(retryAfter(new Response(null, { headers: { "Retry-After": "600" } }))).toBe(30);
    expect(retryAfter(new Response(null, { headers: { "Retry-After": "soon" } }))).toBe(2);
    expect(retryAfter(new Response(null))).toBe(2);
  });

  it("is asked again a limited number of times", () => {
    expect(busyRetry(answer("database_busy", "1"), 0)).toBe(1);
    expect(busyRetry(answer("database_busy", "1"), BUSY_RETRIES)).toBeNull();
    expect(busyRetry(answer("internal_error"), 0)).toBeNull();
    expect(busyRetry(ok(1), 0)).toBeNull();
  });
});

describe("a read while the station is busy", () => {
  beforeEach(() => {
    vi.useFakeTimers();
  });
  afterEach(() => {
    vi.useRealTimers();
  });

  it("shows the busy state, asks again by itself and then shows the data", async () => {
    const answers = [answer("database_busy", "2"), ok(7)];
    const request = vi.fn(async () => answers.shift() ?? ok(0));
    const query = new Query<number>();
    await query.load(request);
    expect(query.state).toMatchObject({ kind: "problem", problem: { code: "database_busy" } });
    await vi.advanceTimersByTimeAsync(2000);
    expect(request).toHaveBeenCalledTimes(2);
    expect(query.state).toEqual({ kind: "ok", data: 7 });
  });

  it("keeps the last good answer on screen", async () => {
    const answers = [ok(5), answer("database_busy", "1"), ok(6)];
    const request = vi.fn(async () => answers.shift() ?? ok(0));
    const query = new Query<number>();
    await query.load(request);
    await query.load(request);
    expect(query.state).toEqual({ kind: "ok", data: 5 });
    await vi.advanceTimersByTimeAsync(1000);
    expect(query.state).toEqual({ kind: "ok", data: 6 });
  });

  it("stops asking once a newer read has started", async () => {
    const busy = vi.fn(async () => answer("database_busy", "1"));
    const query = new Query<number>();
    await query.load(busy);
    await query.load(async () => ok(9));
    await vi.advanceTimersByTimeAsync(5000);
    expect(busy).toHaveBeenCalledTimes(1);
    expect(query.state).toEqual({ kind: "ok", data: 9 });
  });

  it("gives up after the last retry and keeps showing the busy state", async () => {
    const busy = vi.fn(async () => answer("database_busy", "1"));
    const query = new Query<number>();
    await query.load(busy);
    await vi.advanceTimersByTimeAsync(60_000);
    expect(busy).toHaveBeenCalledTimes(BUSY_RETRIES + 1);
    expect(query.state).toMatchObject({ kind: "problem" });
  });
});

describe("a read the clock asks again", () => {
  /** A request that answers only when told to, and says whether it was called off. */
  function held() {
    const calls: { signal: AbortSignal; answer: (value: ApiResult<number>) => void }[] = [];
    const request = vi.fn(
      (signal: AbortSignal) =>
        new Promise<ApiResult<number>>((answer) => {
          calls.push({ signal, answer });
        }),
    );
    return { request, calls };
  }

  it("does not ask again while its last request hangs", async () => {
    const { request, calls } = held();
    const query = new Query<number>();
    void query.load(request);
    expect(query.pending).toBe(true);
    await query.refresh(request);
    await query.refresh(request);
    expect(request).toHaveBeenCalledTimes(1);
    calls[0]?.answer(ok(3));
    await vi.waitFor(() => expect(query.state).toEqual({ kind: "ok", data: 3 }));
    expect(query.pending).toBe(false);
    void query.refresh(request);
    expect(request).toHaveBeenCalledTimes(2);
  });

  it("calls off the hanging request when another window is read", async () => {
    const { request, calls } = held();
    const query = new Query<number>();
    void query.load(request);
    void query.load(request);
    expect(calls[0]?.signal.aborted).toBe(true);
    expect(calls[1]?.signal.aborted).toBe(false);
    // A late answer of the request called off is not shown.
    calls[0]?.answer(ok(1));
    calls[1]?.answer(ok(2));
    await vi.waitFor(() => expect(query.state).toEqual({ kind: "ok", data: 2 }));
  });

  it("calls off its request when its view goes away, and shows nothing late", async () => {
    const { request, calls } = held();
    const query = new Query<number>();
    void query.load(request);
    query.abort();
    expect(calls[0]?.signal.aborted).toBe(true);
    expect(query.pending).toBe(false);
    calls[0]?.answer(ok(1));
    await Promise.resolve();
    expect(query.state).toEqual({ kind: "loading" });
  });
});
