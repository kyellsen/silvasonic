import createClient from "openapi-fetch";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import type { ApiResult } from "#lib/api/client.ts";
import type { Problem } from "#lib/api/problem.ts";
import type { paths } from "#lib/api/schema.d.ts";
import {
  LiveLogs,
  type LogLine,
  type LogQuery,
  type LogSource,
  logsOf,
  matchesLogSearch,
  STEADY_MS,
} from "./live.svelte.ts";

function line(n: number, component_id = "birdnet"): LogLine {
  return {
    time: "2026-12-06T08:00:00Z",
    component_id,
    level: "info",
    message: `line ${n}`,
    fields: {},
  };
}

function sse(...lines: LogLine[]): string {
  return lines.map((item) => `data: ${JSON.stringify(item)}\n\n`).join("");
}

function problem(code: string, status: number, retry?: string): ApiResult<never> {
  const body: Problem = { code, title: code, status, detail: null, request_id: null, extra: {} };
  const headers = retry === undefined ? undefined : { "Retry-After": retry };
  return { kind: "problem", problem: body, response: new Response(null, { status, headers }) };
}

/** One opened stream the test writes into; calling the request off errors it, as fetch does. */
class Pipe {
  readonly body: ReadableStream<Uint8Array>;
  aborted = false;
  #controller!: ReadableStreamDefaultController<Uint8Array>;
  #encoder = new TextEncoder();

  constructor(signal: AbortSignal) {
    this.body = new ReadableStream<Uint8Array>({
      start: (controller) => {
        this.#controller = controller;
      },
    });
    signal.addEventListener("abort", () => {
      this.aborted = true;
      this.#controller.error(new DOMException("aborted", "AbortError"));
    });
  }

  send(text: string): void {
    this.#controller.enqueue(this.#encoder.encode(text));
  }

  end(): void {
    this.#controller.close();
  }
}

type Answer<T> = ApiResult<T> | "open";

/** Answers the two reads from queues; with an empty queue: no recent lines, a stream that stays open. */
class FakeSource implements LogSource {
  recentAnswers: ApiResult<{ items: LogLine[]; next_cursor?: string | null }>[] = [];
  streamAnswers: Answer<ReadableStream<Uint8Array> | null>[] = [];
  recentCalls: LogQuery[] = [];
  streamCalls: LogQuery[] = [];
  pipes: Pipe[] = [];

  async recent(
    query: LogQuery,
  ): Promise<ApiResult<{ items: LogLine[]; next_cursor?: string | null }>> {
    this.recentCalls.push(query);
    return (
      this.recentAnswers.shift() ?? {
        kind: "ok",
        data: { items: [], next_cursor: null },
        response: new Response(null),
      }
    );
  }

  async stream(
    query: LogQuery,
    signal: AbortSignal,
  ): Promise<ApiResult<ReadableStream<Uint8Array> | null>> {
    this.streamCalls.push(query);
    const answer = this.streamAnswers.shift() ?? "open";
    if (answer !== "open") return answer;
    const pipe = new Pipe(signal);
    this.pipes.push(pipe);
    return { kind: "ok", data: pipe.body, response: new Response(null) };
  }

  get pipe(): Pipe {
    const pipe = this.pipes.at(-1);
    if (pipe === undefined) throw new Error("no stream was opened");
    return pipe;
  }
}

/** Lets the promises and stream reads that are ready run; the timers stay fake. */
async function settle(): Promise<void> {
  for (let i = 0; i < 5; i += 1) await new Promise((resolve) => setImmediate(resolve));
}

const messages = (logs: LiveLogs) => logs.lines.map((item) => item.line.message);

/** Shows at once: the tests below are about what is shown, not when. */
const atOnce = (show: () => void) => show();

describe("LiveLogs", () => {
  let source: FakeSource;
  let logs: LiveLogs;

  beforeEach(() => {
    vi.useFakeTimers({ toFake: ["setTimeout", "clearTimeout", "Date"] });
    source = new FakeSource();
    logs = new LiveLogs(source, { capacity: 5, schedule: atOnce });
  });

  afterEach(() => {
    logs.stop();
    vi.useRealTimers();
  });

  it("shows what arrives within one frame in one update, each line with an id of its own", async () => {
    const frames: (() => void)[] = [];
    logs = new LiveLogs(source, { capacity: 5, schedule: (show) => frames.push(show) });
    logs.start({});
    await settle();
    frames.splice(0).forEach((show) => {
      show();
    });
    source.pipe.send(sse(line(1)));
    source.pipe.send(sse(line(2)));
    source.pipe.send(sse(line(3, "recorder:0869-0389-1")));
    await settle();
    expect(frames).toHaveLength(1);
    expect(messages(logs)).toEqual([]);
    frames.splice(0).forEach((show) => {
      show();
    });
    expect(messages(logs)).toEqual(["line 1", "line 2", "line 3"]);
    const before = logs.lines;
    source.pipe.send(sse(line(4), line(5), line(6)));
    await settle();
    frames.splice(0).forEach((show) => {
      show();
    });
    // The rows that stay keep their objects and ids; the oldest one is dropped.
    expect(logs.lines.slice(0, 2)).toEqual(before.slice(1, 3));
    expect(logs.lines[0]).toBe(before[1]);
    expect(new Set(logs.lines.map((item) => item.id)).size).toBe(5);
    expect(logs.services).toEqual(["birdnet", "recorder"]);
  });

  it("shows the recent lines oldest first, then each new line of the stream", async () => {
    source.recentAnswers.push({
      kind: "ok",
      data: { items: [line(2), line(1)] },
      response: new Response(null),
    });
    logs.start({ component_id: ["birdnet"], min_level: "warning" });
    await settle();
    expect(logs.state).toEqual({ kind: "live" });
    expect(source.recentCalls).toEqual([{ component_id: ["birdnet"], min_level: "warning" }]);
    expect(source.streamCalls).toEqual([{ component_id: ["birdnet"], min_level: "warning" }]);
    source.pipe.send(`: stream open\n\n${sse(line(3))}`);
    await settle();
    expect(messages(logs)).toEqual(["line 1", "line 2", "line 3"]);
  });

  it("keeps no more lines than its buffer holds", async () => {
    logs.start({});
    await settle();
    for (let i = 0; i < 12; i += 1) source.pipe.send(sse(line(i)));
    await settle();
    expect(messages(logs)).toEqual(["line 7", "line 8", "line 9", "line 10", "line 11"]);
  });

  it("skips a message that is not a log line", async () => {
    logs.start({});
    await settle();
    source.pipe.send('data: not json\n\ndata: {"time":1}\n\n');
    source.pipe.send(sse(line(1)));
    await settle();
    expect(messages(logs)).toEqual(["line 1"]);
  });

  it("freezes the lines while paused, counts what arrives, and shows it on resume", async () => {
    logs.start({});
    await settle();
    source.pipe.send(sse(line(1)));
    await settle();
    logs.pause();
    source.pipe.send(sse(line(2), line(3)));
    await settle();
    expect(messages(logs)).toEqual(["line 1"]);
    expect(logs.missed).toBe(2);
    // More than the buffer holds counts as a full buffer.
    source.pipe.send(sse(line(4), line(5), line(6), line(7), line(8)));
    await settle();
    expect(logs.missed).toBe(5);
    logs.resume();
    expect(logs.paused).toBe(false);
    expect(logs.missed).toBe(0);
    expect(messages(logs)).toEqual(["line 4", "line 5", "line 6", "line 7", "line 8"]);
  });

  it("connects again with a growing wait while the station cannot be reached", async () => {
    source.recentAnswers.push(
      { kind: "unreachable" },
      { kind: "unreachable" },
      { kind: "unreachable" },
    );
    logs.start({});
    await settle();
    expect(logs.state).toEqual({ kind: "waiting", seconds: 1, problem: null });
    await vi.advanceTimersByTimeAsync(1000);
    await settle();
    expect(source.recentCalls).toHaveLength(2);
    expect(logs.state).toEqual({ kind: "waiting", seconds: 2, problem: null });
    await vi.advanceTimersByTimeAsync(1999);
    await settle();
    expect(source.recentCalls).toHaveLength(2);
    await vi.advanceTimersByTimeAsync(1);
    await settle();
    expect(source.recentCalls).toHaveLength(3);
    expect(logs.state).toEqual({ kind: "waiting", seconds: 5, problem: null });
    await vi.advanceTimersByTimeAsync(5000);
    await settle();
    expect(logs.state).toEqual({ kind: "live" });
  });

  it("connects again when the station ends the stream, and starts the backoff anew after a steady stream", async () => {
    logs.start({});
    await settle();
    source.pipe.end();
    await settle();
    expect(logs.state).toEqual({ kind: "waiting", seconds: 1, problem: null });
    await vi.advanceTimersByTimeAsync(1000);
    await settle();
    expect(logs.state).toEqual({ kind: "live" });
    source.pipe.end();
    await settle();
    expect(logs.state).toEqual({ kind: "waiting", seconds: 2, problem: null });
    await vi.advanceTimersByTimeAsync(2000);
    await settle();
    await vi.advanceTimersByTimeAsync(STEADY_MS);
    source.pipe.end();
    await settle();
    expect(logs.state).toEqual({ kind: "waiting", seconds: 1, problem: null });
  });

  it("waits as long as the station asks when its log source is away", async () => {
    source.streamAnswers.push(problem("log_source_unavailable", 503, "5"));
    logs.start({});
    await settle();
    expect(logs.state).toMatchObject({ kind: "waiting", seconds: 5 });
    if (logs.state.kind === "waiting")
      expect(logs.state.problem?.code).toBe("log_source_unavailable");
    await vi.advanceTimersByTimeAsync(4999);
    await settle();
    expect(source.streamCalls).toHaveLength(1);
    await vi.advanceTimersByTimeAsync(1);
    await settle();
    expect(source.streamCalls).toHaveLength(2);
    expect(logs.state).toEqual({ kind: "live" });
  });

  it("tells once that a station does not offer the logs, and does not ask again", async () => {
    source.recentAnswers.push(problem("not_found", 404));
    logs.start({});
    await settle();
    expect(logs.state).toEqual({ kind: "unavailable" });
    await vi.advanceTimersByTimeAsync(120_000);
    await settle();
    expect(source.recentCalls).toHaveLength(1);
  });

  it("closes the stream when stopped", async () => {
    logs.start({});
    await settle();
    const pipe = source.pipe;
    logs.stop();
    await settle();
    expect(pipe.aborted).toBe(true);
    expect(logs.state).toEqual({ kind: "stopped" });
    await vi.advanceTimersByTimeAsync(120_000);
    await settle();
    expect(source.streamCalls).toHaveLength(1);
  });

  it("calls off the wait for the next attempt when stopped", async () => {
    source.recentAnswers.push({ kind: "unreachable" });
    logs.start({});
    await settle();
    logs.stop();
    await vi.advanceTimersByTimeAsync(120_000);
    await settle();
    expect(source.recentCalls).toHaveLength(1);
    expect(logs.state).toEqual({ kind: "stopped" });
  });

  it("closes the old stream when the filter changes", async () => {
    logs.start({});
    await settle();
    const first = source.pipe;
    logs.start({ min_level: "error" });
    await settle();
    expect(first.aborted).toBe(true);
    expect(source.streamCalls.at(-1)).toEqual({ min_level: "error" });
    expect(source.pipes).toHaveLength(2);
    expect(logs.state).toEqual({ kind: "live" });
  });

  it("stops the live tail and does not open a stream while a past window is set", async () => {
    logs.start({});
    await settle();
    const openPipe = source.pipe;
    expect(source.streamCalls).toHaveLength(1);

    source.recentAnswers.push({
      kind: "ok",
      data: { items: [line(10), line(9)] },
      response: new Response(null),
    });
    const windowQuery: LogQuery = {
      component_id: ["birdnet"],
      min_level: "warning",
      q: "timeout",
      from: "2026-12-05T17:50:00.000Z",
      to: "2026-12-05T18:50:00.000Z",
    };
    logs.start(windowQuery);
    await settle();

    expect(openPipe.aborted).toBe(true);
    expect(logs.state).toEqual({ kind: "window" });
    expect(source.recentCalls.at(-1)).toEqual(windowQuery);
    // Stream must NOT be called again while looking back.
    expect(source.streamCalls).toHaveLength(1);
    expect(messages(logs)).toEqual(["line 9", "line 10"]);

    // Even after timers advance, no reconnect or stream happens in window mode.
    await vi.advanceTimersByTimeAsync(120_000);
    await settle();
    expect(source.streamCalls).toHaveLength(1);

    // Returning to live (no from/to) restarts the stream.
    logs.start({ component_id: ["birdnet"], min_level: "warning" });
    await settle();
    expect(logs.state).toEqual({ kind: "live" });
    expect(source.streamCalls).toHaveLength(2);
    expect(source.streamCalls.at(-1)).toEqual({ component_id: ["birdnet"], min_level: "warning" });
  });

  it("passes q to /logs, omits q from /logs/stream, and filters live SSE lines case-insensitively", async () => {
    const matchLine = { ...line(1), message: "Connection TIMEOUT occurred" };
    const otherLine = { ...line(2), message: "Routine heartbeat" };
    const liveMatch = { ...line(3), message: "another timeout warning" };
    source.recentAnswers.push({
      kind: "ok",
      data: { items: [matchLine] },
      response: new Response(null),
    });
    logs.start({ component_id: ["birdnet"], q: "timeout" });
    await settle();

    expect(source.recentCalls.at(-1)).toEqual({ component_id: ["birdnet"], q: "timeout" });
    expect(source.streamCalls.at(-1)).toEqual({ component_id: ["birdnet"] });
    expect(messages(logs)).toEqual(["Connection TIMEOUT occurred"]);

    source.pipe.send(sse(otherLine, liveMatch));
    await settle();
    expect(messages(logs)).toEqual(["Connection TIMEOUT occurred", "another timeout warning"]);
  });

  it("reports a window read error without opening a stream or reconnecting", async () => {
    source.recentAnswers.push(problem("log_source_unavailable", 503, "5"));
    logs.start({ from: "2026-12-05T17:00:00.000Z", to: "2026-12-05T18:00:00.000Z" });
    await settle();
    expect(logs.state).toMatchObject({ kind: "error" });
    expect(source.streamCalls).toHaveLength(0);
    await vi.advanceTimersByTimeAsync(60_000);
    await settle();
    expect(source.recentCalls).toHaveLength(1);
  });

  it("exposes older pages in a past window via next_cursor and prepends them in chronological order without streaming", async () => {
    const windowQuery: LogQuery = {
      component_id: ["birdnet"],
      q: "timeout",
      from: "2026-12-05T16:00:00.000Z",
      to: "2026-12-05T18:50:00.000Z",
    };
    source.recentAnswers.push(
      {
        kind: "ok",
        data: { items: [line(4), line(3)], next_cursor: "cursor-page-2" },
        response: new Response(null),
      },
      {
        kind: "ok",
        data: { items: [line(2), line(1)], next_cursor: null },
        response: new Response(null),
      },
    );

    logs.start(windowQuery);
    await settle();
    expect(logs.state).toEqual({ kind: "window" });
    expect(messages(logs)).toEqual(["line 3", "line 4"]);
    expect(logs.hasMore).toBe(true);

    await logs.loadMore();
    await settle();
    expect(source.recentCalls.at(-1)).toEqual({ ...windowQuery, cursor: "cursor-page-2" });
    expect(source.streamCalls).toHaveLength(0);
    expect(messages(logs)).toEqual(["line 1", "line 2", "line 3", "line 4"]);
    expect(logs.hasMore).toBe(false);
  });

  it("keeps loaded window lines and allows retrying when loading older lines fails", async () => {
    const windowQuery: LogQuery = {
      from: "2026-12-05T16:00:00.000Z",
      to: "2026-12-05T18:50:00.000Z",
    };
    source.recentAnswers.push(
      {
        kind: "ok",
        data: { items: [line(4), line(3)], next_cursor: "cursor-2" },
        response: new Response(null),
      },
      { kind: "unreachable" },
    );
    logs.start(windowQuery);
    await settle();

    await logs.loadMore();
    await settle();
    expect(messages(logs)).toEqual(["line 3", "line 4"]);
    expect(logs.hasMore).toBe(true);
    expect(logs.moreFailed).toBe(true);
  });

  it("reports loaded as false before the first read succeeds and while unreachable, and resets on a new query", async () => {
    let resolveRecent!: (
      value: ApiResult<{ items: LogLine[]; next_cursor?: string | null }>,
    ) => void;
    const pendingSource: LogSource = {
      recent: () =>
        new Promise((resolve) => {
          resolveRecent = resolve;
        }),
      stream: source.stream.bind(source),
    };
    const pendingLogs = new LiveLogs(pendingSource, { capacity: 5, schedule: atOnce });
    expect(pendingLogs.loaded).toBe(false);

    pendingLogs.start({ q: "timeout" });
    expect(pendingLogs.state).toEqual({ kind: "connecting" });
    expect(pendingLogs.loaded).toBe(false);

    resolveRecent({ kind: "unreachable" });
    await settle();
    expect(pendingLogs.state).toMatchObject({ kind: "waiting" });
    expect(pendingLogs.loaded).toBe(false);

    pendingLogs.start({ q: "timeout" });
    resolveRecent({ kind: "ok", data: { items: [], next_cursor: null }, response: new Response() });
    await settle();
    expect(pendingLogs.loaded).toBe(true);

    pendingLogs.start({ q: "other" });
    expect(pendingLogs.loaded).toBe(false);
    pendingLogs.stop();
  });

  it("folds Unicode case like server casefold() for German sharp-s in live search", async () => {
    expect(matchesLogSearch({ ...line(1), message: "Straße" }, "strasse")).toBe(true);
    expect(matchesLogSearch({ ...line(1), message: "GROẞE Pause" }, "grosse")).toBe(true);
    expect(matchesLogSearch({ ...line(1), message: "STRASSE" }, "straße")).toBe(true);

    logs.start({ q: "strasse" });
    await settle();
    source.pipe.send(sse({ ...line(2), message: "Ahornstraße sensor ready" }));
    await settle();
    expect(messages(logs)).toEqual(["Ahornstraße sensor ready"]);
  });

  it("ignores a frame scheduled by live mode once a past window has replaced the run", async () => {
    const pendingFrames: (() => void)[] = [];
    const raced = new LiveLogs(source, {
      capacity: 10,
      schedule: (show) => pendingFrames.push(show),
    });
    source.recentAnswers.push(
      { kind: "ok", data: { items: [line(1)], next_cursor: null }, response: new Response(null) },
      {
        kind: "ok",
        data: { items: [line(11), line(10)], next_cursor: null },
        response: new Response(null),
      },
    );

    raced.start({});
    await settle();
    pendingFrames.splice(0).forEach((show) => {
      show();
    });

    // A live line arrives and queues a frame; before it paints, the user opens a past window.
    source.pipe.send(sse(line(2)));
    await settle();
    expect(pendingFrames).toHaveLength(1);

    raced.start({ from: "2026-12-06T07:00:00Z", to: "2026-12-06T09:00:00Z" });
    await settle();
    expect(raced.state).toEqual({ kind: "window" });
    expect(messages(raced)).toEqual(["line 10", "line 11"]);

    // When the stale live frame finally fires, it must not overwrite the past window's lines.
    pendingFrames.splice(0).forEach((show) => {
      show();
    });
    expect(messages(raced)).toEqual(["line 10", "line 11"]);
    raced.stop();
  });

  it("ignores a frame scheduled by an earlier live run and still schedules the new run's frame", async () => {
    const pendingFrames: (() => void)[] = [];
    const raced = new LiveLogs(source, {
      capacity: 10,
      schedule: (show) => pendingFrames.push(show),
    });
    source.recentAnswers.push(
      { kind: "ok", data: { items: [line(1)], next_cursor: null }, response: new Response(null) },
      { kind: "ok", data: { items: [line(20)], next_cursor: null }, response: new Response(null) },
    );

    raced.start({ min_level: "info" });
    await settle();
    pendingFrames.splice(0).forEach((show) => {
      show();
    });

    // Queue a live frame from run 1, then switch filters to start run 2 before run 1 paints.
    source.pipe.send(sse(line(2)));
    await settle();
    expect(pendingFrames).toHaveLength(1);
    const staleFrame = pendingFrames.shift();

    raced.start({ min_level: "error" });
    await settle();
    expect(pendingFrames).toHaveLength(1);

    // Run 2's frame paints line 20; run 1's stale frame must not clobber it or break later frames.
    pendingFrames.splice(0).forEach((show) => {
      show();
    });
    expect(messages(raced)).toEqual(["line 20"]);

    staleFrame?.();
    expect(messages(raced)).toEqual(["line 20"]);

    source.pipe.send(sse(line(21)));
    await settle();
    expect(pendingFrames).toHaveLength(1);
    pendingFrames.splice(0).forEach((show) => {
      show();
    });
    expect(messages(raced)).toEqual(["line 20", "line 21"]);
    raced.stop();
  });
});

/** A problem document as the station answers with it. */
function problemAnswer(status: number, code: string, headers: Record<string, string> = {}) {
  return new Response(JSON.stringify({ title: code, status, code }), {
    status,
    headers: { "Content-Type": "application/problem+json", ...headers },
  });
}

describe("LiveLogs through the contract's client", () => {
  let streamAnswer: () => Response;
  let streamRequests: number;
  let logs: LiveLogs;

  beforeEach(() => {
    vi.useFakeTimers({ toFake: ["setTimeout", "clearTimeout", "Date"] });
    streamRequests = 0;
    // The stream is read as a body; its answer here is whatever the test sets.
    const fetch = async (request: Request): Promise<Response> => {
      const path = new URL(request.url).pathname;
      if (path === "/api/v1/logs/stream") {
        streamRequests += 1;
        return streamAnswer();
      }
      return Response.json({ items: [line(1)], next_cursor: null });
    };
    const client = createClient<paths>({ baseUrl: "http://station.test/api/v1", fetch });
    logs = new LiveLogs(logsOf(client), { capacity: 5, schedule: atOnce });
  });

  afterEach(() => {
    logs.stop();
    vi.useRealTimers();
  });

  it("reads the lines of a stream that opens", async () => {
    streamAnswer = () =>
      new Response(sse(line(2)), { headers: { "Content-Type": "text/event-stream" } });
    logs.start({});
    await settle();
    expect(messages(logs)).toEqual(["line 1", "line 2"]);
  });

  it.each([
    [404, "not_found"],
    [501, "not_implemented"],
  ])("takes a %i to the stream as a station that does not offer it", async (status, code) => {
    streamAnswer = () => problemAnswer(status, code);
    logs.start({});
    await settle();
    expect(logs.state).toEqual({ kind: "unavailable" });
    await vi.advanceTimersByTimeAsync(120_000);
    await settle();
    expect(streamRequests).toBe(1);
  });

  it("takes a 503 problem with Retry-After as the station's wait, and asks again after it", async () => {
    streamAnswer = () => problemAnswer(503, "log_source_unavailable", { "Retry-After": "5" });
    logs.start({});
    await settle();
    expect(logs.state).toMatchObject({ kind: "waiting", seconds: 5 });
    if (logs.state.kind === "waiting") {
      expect(logs.state.problem?.code).toBe("log_source_unavailable");
    }
    // The recent lines stay while it waits.
    expect(messages(logs)).toEqual(["line 1"]);
    streamAnswer = () =>
      new Response(sse(line(2)), { headers: { "Content-Type": "text/event-stream" } });
    await vi.advanceTimersByTimeAsync(5000);
    await settle();
    expect(streamRequests).toBe(2);
    expect(messages(logs)).toEqual(["line 1", "line 2"]);
  });

  it("takes a gateway's 503 without a problem as no answer, and waits by its own backoff", async () => {
    streamAnswer = () => new Response("Service Unavailable", { status: 503 });
    logs.start({});
    await settle();
    expect(logs.state).toEqual({ kind: "waiting", seconds: 1, problem: null });
  });

  it("sends q, from, to, component_id and min_level to /logs over HTTP without touching /logs/stream", async () => {
    const requestedUrls: URL[] = [];
    const fetch = async (request: Request): Promise<Response> => {
      requestedUrls.push(new URL(request.url));
      return Response.json({ items: [line(1)], next_cursor: null });
    };
    const client = createClient<paths>({ baseUrl: "http://station.test/api/v1", fetch });
    const windowLogs = new LiveLogs(logsOf(client), { capacity: 5, schedule: atOnce });
    windowLogs.start({
      component_id: ["birdnet"],
      min_level: "warning",
      q: "retry",
      from: "2026-12-05T17:00:00.000Z",
      to: "2026-12-05T18:00:00.000Z",
    });
    await settle();
    expect(requestedUrls).toHaveLength(1);
    const url = requestedUrls[0];
    expect(url?.pathname).toBe("/api/v1/logs");
    expect(url?.searchParams.get("component_id")).toBe("birdnet");
    expect(url?.searchParams.get("min_level")).toBe("warning");
    expect(url?.searchParams.get("q")).toBe("retry");
    expect(url?.searchParams.get("from")).toBe("2026-12-05T17:00:00.000Z");
    expect(url?.searchParams.get("to")).toBe("2026-12-05T18:00:00.000Z");
    expect(windowLogs.state).toEqual({ kind: "window" });
    windowLogs.stop();
  });

  it("forwards cursor over HTTP when loading older pages in a past window", async () => {
    const requestedUrls: URL[] = [];
    const fetch = async (request: Request): Promise<Response> => {
      const url = new URL(request.url);
      requestedUrls.push(url);
      if (url.searchParams.get("cursor") === "page-2") {
        return Response.json({ items: [line(1)], next_cursor: null });
      }
      return Response.json({ items: [line(2)], next_cursor: "page-2" });
    };
    const client = createClient<paths>({ baseUrl: "http://station.test/api/v1", fetch });
    const windowLogs = new LiveLogs(logsOf(client), { capacity: 5, schedule: atOnce });
    windowLogs.start({
      from: "2026-12-05T17:00:00.000Z",
      to: "2026-12-05T18:00:00.000Z",
    });
    await settle();
    expect(windowLogs.hasMore).toBe(true);
    await windowLogs.loadMore();
    await settle();
    expect(requestedUrls).toHaveLength(2);
    expect(requestedUrls[1]?.pathname).toBe("/api/v1/logs");
    expect(requestedUrls[1]?.searchParams.get("cursor")).toBe("page-2");
    expect(messages(windowLogs)).toEqual(["line 1", "line 2"]);
    expect(windowLogs.hasMore).toBe(false);
    windowLogs.stop();
  });
});
