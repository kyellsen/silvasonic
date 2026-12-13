// The station's log lines as the Diagnostics page follows them: in live mode
// the recent lines from `GET /logs` then each new one from `GET /logs/stream`
// (SSE); when looking back at a past window (`from`/`to`), a single `GET /logs`
// read with no stream opened.
//
// The lines sit in a ring buffer of fixed size, so a tab left open holds as
// many lines after a week as after a minute. Each line gets an id of its own,
// so the list on screen only appends and drops rows, and what arrives within
// one frame is shown at once, so a flood of lines costs one update per frame.
// A pause freezes what is on screen while the buffer keeps filling. When the
// stream ends or cannot be opened the panel connects again after a wait that
// grows with each failed attempt (backoff.ts), and at least as long as the
// station's `Retry-After`. A station that does not offer the logs is told
// once and not asked again.
//
// `stop` ends everything: it calls the request off (which closes the
// connection) and the wait for the next attempt. The page stops live following
// when it is left or its tab is hidden, and starts again when it is shown.
import type { Client } from "openapi-fetch";
import {
  type ApiResult,
  api,
  call,
  isUnavailable,
  retryAfter,
  type Schemas,
} from "#lib/api/client.ts";
import type { Problem } from "#lib/api/problem.ts";
import type { paths } from "#lib/api/schema.d.ts";
import { reconnectDelay } from "./backoff.ts";
import { RingBuffer } from "./ring.ts";
import { SseParser } from "./sse.ts";

export type LogLine = Schemas["LogLine"];
export type LogLevel = Schemas["LogLevel"];

/** A line as the panel holds it: an id that never repeats, and its service. */
export interface LiveLine {
  id: number;
  line: LogLine;
  /** The part of `component_id` before the colon: `recorder` of `recorder:<hardware id>`. */
  service: string;
}

/** The filters of `GET /logs` (live tail forwards `component_id` and `min_level` to `/logs/stream`). */
export interface LogQuery {
  component_id?: string[];
  min_level?: LogLevel;
  q?: string;
  from?: string;
  to?: string;
  cursor?: string;
}

/** Whether `query` asks for a past time window rather than the live tail. */
export function isWindowQuery(query: LogQuery): boolean {
  return Boolean(query.from || query.to);
}

/**
 * Unicode case folding matching Python's `str.casefold()` (used by `GET /logs`):
 * lowering, uppercasing, and lowering again folds `ß` and `ẞ` to `ss` and
 * expands Unicode ligatures; final sigma folds to medial sigma.
 */
function foldCase(text: string): string {
  return text.toLowerCase().toUpperCase().toLowerCase().replaceAll("\u03c2", "\u03c3");
}

/** Case-insensitive substring check matching `GET /logs`'s `q` filter for live stream lines. */
export function matchesLogSearch(line: LogLine, needle: string | undefined): boolean {
  if (!needle) return true;
  return foldCase(line.message).includes(foldCase(needle));
}

/** Lines the panel keeps. */
export const BUFFER_LINES = 500;

/** Recent lines read when the panel connects: as many as it keeps (the contract's largest page). */
export const RECENT_LINES = 500;

/** A stream open this long counts as working: the next failure starts the backoff again. */
export const STEADY_MS = 30_000;

/** Where the panel stands. */
export type LiveState =
  | { kind: "stopped" }
  | { kind: "connecting" }
  | { kind: "live" }
  /** Connects again in `seconds`; `problem` is the station's answer, null when none came. */
  | { kind: "waiting"; seconds: number; problem: Problem | null }
  | { kind: "unavailable" }
  /** Reading a past window (`GET /logs` with `from`/`to`); no stream is open. */
  | { kind: "loading" }
  /** Showing a past window (`GET /logs` with `from`/`to`); live tail is stopped. */
  | { kind: "window" }
  /** Reading a past window failed; `problem` is the station's answer, null when unreachable. */
  | { kind: "error"; problem: Problem | null };

/** The two reads, so a test can answer them. */
export interface LogSource {
  recent(
    query: LogQuery,
    signal: AbortSignal,
  ): Promise<ApiResult<{ items: LogLine[]; next_cursor?: string | null }>>;
  stream(
    query: LogQuery,
    signal: AbortSignal,
  ): Promise<ApiResult<ReadableStream<Uint8Array> | null>>;
}

function streamQueryOf(query: LogQuery): LogQuery {
  return {
    ...(query.component_id ? { component_id: query.component_id } : {}),
    ...(query.min_level ? { min_level: query.min_level } : {}),
  };
}

/**
 * The two reads through a client of the contract. The stream is read as a
 * body (`parseAs: "stream"`); an answer that is no success is read as a
 * problem all the same, so a 404, 501 or 503 reaches `call` as one.
 */
export function logsOf(client: Client<paths>): LogSource {
  return {
    recent: (query, signal) =>
      call(client.GET("/logs", { params: { query: { ...query, limit: RECENT_LINES } }, signal })),
    stream: (query, signal) =>
      call(
        client.GET("/logs/stream", {
          params: { query: streamQueryOf(query) },
          parseAs: "stream",
          signal,
        }),
      ),
  };
}

/** The station's own logs. */
export const stationLogs: LogSource = logsOf(api);

/** Runs a function before the next frame is drawn. */
export type Schedule = (show: () => void) => void;

const nextFrame: Schedule = (show) => {
  if (typeof requestAnimationFrame === "function") requestAnimationFrame(show);
  else setTimeout(show, 16);
};

const LEVELS = new Set(["debug", "info", "warning", "error", "critical"]);

/** Whether a message of the stream is a log line; anything else is skipped. */
export function isLogLine(value: unknown): value is LogLine {
  if (typeof value !== "object" || value === null) return false;
  const line = value as Record<string, unknown>;
  return (
    typeof line.time === "string" &&
    typeof line.component_id === "string" &&
    typeof line.level === "string" &&
    LEVELS.has(line.level) &&
    typeof line.message === "string"
  );
}

function parseLine(data: string): LogLine | null {
  try {
    const value: unknown = JSON.parse(data);
    return isLogLine(value) ? value : null;
  } catch {
    return null;
  }
}

export class LiveLogs {
  state = $state<LiveState>({ kind: "stopped" });
  /** The lines on screen, oldest first: the buffer, or what it held when paused. */
  lines = $state.raw<LiveLine[]>([]);
  /** Every service a line came from since the page opened, in order of appearance. */
  services = $state.raw<string[]>([]);
  paused = $state(false);
  /** Lines that arrived since the pause, at most the size of the buffer. */
  missed = $state(0);
  /** Whether a past window has older matching lines behind `next_cursor`. */
  hasMore = $state(false);
  /** Whether an older page of the current past window is being read. */
  loadingMore = $state(false);
  /** Whether the latest request for older lines failed (lines kept; retryable). */
  moreFailed = $state(false);
  /** Whether at least one `GET /logs` read for the current query has succeeded. */
  loaded = $state(false);

  readonly #source: LogSource;
  readonly #schedule: Schedule;
  readonly #buffer: RingBuffer<LiveLine>;
  #query: LogQuery = {};
  #cursor: string | null = null;
  #run = 0;
  #attempt = 0;
  #nextId = 0;
  #shown = true;
  #controller: AbortController | null = null;
  #moreController: AbortController | null = null;
  #timer: ReturnType<typeof setTimeout> | null = null;

  constructor(
    source: LogSource = stationLogs,
    {
      capacity = BUFFER_LINES,
      schedule = nextFrame,
    }: { capacity?: number; schedule?: Schedule } = {},
  ) {
    this.#source = source;
    this.#schedule = schedule;
    this.#buffer = new RingBuffer<LiveLine>(capacity);
  }

  /**
   * Reads the lines that match `query`; a running follow or read is called off
   * first. When `from` or `to` is set, runs a single `GET /logs` snapshot with
   * no live stream; otherwise reads recent lines and follows `GET /logs/stream`.
   */
  start(query: LogQuery): void {
    this.#end();
    this.#query = query;
    this.#attempt = 0;
    this.loaded = false;
    if (isWindowQuery(query)) {
      this.paused = false;
      this.missed = 0;
      void this.#loadWindow(++this.#run);
    } else {
      void this.#connect(++this.#run);
    }
  }

  /** Calls the request and the next attempt off; the lines stay on screen. */
  stop(): void {
    this.#end();
    this.state = { kind: "stopped" };
  }

  pause(): void {
    this.paused = true;
  }

  resume(): void {
    this.paused = false;
    this.missed = 0;
    this.#show();
  }

  /** Loads the next older page of the current past window and prepends it chronologically. */
  async loadMore(): Promise<void> {
    if (this.state.kind !== "window" || this.#cursor === null || this.loadingMore) return;
    const run = this.#run;
    const cursor = this.#cursor;
    this.loadingMore = true;
    this.moreFailed = false;
    const controller = new AbortController();
    this.#moreController = controller;
    const page = await this.#source.recent({ ...this.#query, cursor }, controller.signal);
    if (run !== this.#run) return;
    this.#moreController = null;
    this.loadingMore = false;
    if (page.kind !== "ok") {
      this.moreFailed = true;
      return;
    }
    const older: LiveLine[] = [];
    for (const line of [...page.data.items].reverse()) {
      if (isLogLine(line)) older.push(this.#makeLine(line));
    }
    this.lines = [...older, ...this.lines];
    const next = page.data.next_cursor ?? null;
    this.#cursor = next && next !== cursor ? next : null;
    this.hasMore = this.#cursor !== null;
  }

  #end(): void {
    this.#run += 1;
    this.#shown = true;
    this.#controller?.abort();
    this.#controller = null;
    this.#moreController?.abort();
    this.#moreController = null;
    this.#cursor = null;
    this.hasMore = false;
    this.loadingMore = false;
    this.moreFailed = false;
    if (this.#timer !== null) clearTimeout(this.#timer);
    this.#timer = null;
  }

  async #loadWindow(run: number): Promise<void> {
    this.state = { kind: "loading" };
    const controller = new AbortController();
    this.#controller = controller;
    const recent = await this.#source.recent(this.#query, controller.signal);
    if (run !== this.#run) return;
    this.#controller = null;
    if (recent.kind !== "ok") {
      if (recent.kind === "problem" && isUnavailable(recent.problem)) {
        this.state = { kind: "unavailable" };
      } else {
        this.state = {
          kind: "error",
          problem: recent.kind === "problem" ? recent.problem : null,
        };
      }
      return;
    }
    this.#buffer.clear();
    const entries: LiveLine[] = [];
    for (const line of [...recent.data.items].reverse()) {
      if (isLogLine(line)) entries.push(this.#makeLine(line));
    }
    this.lines = entries;
    this.#cursor = recent.data.next_cursor ?? null;
    this.hasMore = this.#cursor !== null;
    this.loaded = true;
    this.state = { kind: "window" };
  }

  async #connect(run: number): Promise<void> {
    this.state = { kind: "connecting" };
    const controller = new AbortController();
    this.#controller = controller;
    const recent = await this.#source.recent(this.#query, controller.signal);
    if (run !== this.#run) return;
    if (recent.kind !== "ok") {
      this.#retry(run, recent);
      return;
    }
    // The station keeps what it received; it replaces what the panel held,
    // so a gap while the panel was away is filled. Newest first: reversed.
    this.#buffer.clear();
    for (const line of [...recent.data.items].reverse()) {
      if (isLogLine(line)) this.#push(line);
    }
    this.loaded = true;
    this.#show();
    const opened = await this.#source.stream(streamQueryOf(this.#query), controller.signal);
    if (run !== this.#run) return;
    if (opened.kind !== "ok" || opened.data === null) {
      this.#retry(run, opened.kind === "ok" ? { kind: "unreachable" } : opened);
      return;
    }
    this.state = { kind: "live" };
    const since = Date.now();
    await this.#read(run, opened.data);
    if (run !== this.#run) return;
    // The station ended the stream: its log source went away, or it stops.
    if (Date.now() - since >= STEADY_MS) this.#attempt = 0;
    this.#retry(run, null);
  }

  async #read(run: number, body: ReadableStream<Uint8Array>): Promise<void> {
    const reader = body.getReader();
    const decoder = new TextDecoder();
    const parser = new SseParser();
    try {
      while (run === this.#run) {
        const { done, value } = await reader.read();
        if (done || run !== this.#run) return;
        let added = 0;
        for (const data of parser.push(decoder.decode(value, { stream: true }))) {
          const line = parseLine(data);
          if (line === null || !matchesLogSearch(line, this.#query.q)) continue;
          this.#push(line);
          added += 1;
        }
        if (added > 0) this.#add(added);
      }
    } catch {
      // Called off, or the connection broke: the caller decides.
    } finally {
      reader.cancel().catch(() => undefined);
    }
  }

  #makeLine(line: LogLine): LiveLine {
    const service = line.component_id.split(":", 1)[0] ?? line.component_id;
    this.#nextId += 1;
    if (!this.services.includes(service)) this.services = [...this.services, service];
    return { id: this.#nextId, line, service };
  }

  #push(line: LogLine): void {
    this.#buffer.push(this.#makeLine(line));
  }

  #add(count: number): void {
    if (this.paused) {
      this.missed = Math.min(this.missed + count, this.#buffer.capacity);
      return;
    }
    this.#show();
  }

  /** Shows the buffer before the next frame; more lines until then join the same update. */
  #show(): void {
    if (!this.#shown) return;
    const run = this.#run;
    this.#shown = false;
    this.#schedule(() => {
      if (run !== this.#run) return;
      this.#shown = true;
      if (!this.paused) this.lines = this.#buffer.toArray();
    });
  }

  #retry(run: number, result: ApiResult<unknown> | null): void {
    this.#controller = null;
    let problem: Problem | null = null;
    let minimum = 0;
    if (result !== null && result.kind === "problem") {
      if (isUnavailable(result.problem)) {
        this.state = { kind: "unavailable" };
        return;
      }
      problem = result.problem;
      minimum = retryAfter(result.response);
    }
    const seconds = reconnectDelay(this.#attempt, minimum);
    this.#attempt += 1;
    this.state = { kind: "waiting", seconds, problem };
    this.#timer = setTimeout(() => {
      this.#timer = null;
      if (run === this.#run) void this.#connect(run);
    }, seconds * 1000);
  }
}
