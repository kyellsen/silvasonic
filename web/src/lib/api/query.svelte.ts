// One read of the API as a card holds it: loading, the data, that the station
// does not offer the operation, a problem, or no answer. A card renders one
// of these five and nothing else, so a missing endpoint is a state a person
// can read, never a blank. Data a read again could not renew is kept, marked
// `stale` with the time of the last good answer and why the renewal failed.
import {
  type ApiResult,
  isHoldingWriteDraft,
  isSessionEnded,
  isTransient,
  isUnavailable,
  retryAfter,
} from "./client.ts";
import type { Problem } from "./problem.ts";

/**
 * Why kept data is no longer current: since `asOf`, the time of the last good
 * answer, the same read again found the server unreachable, busy beyond its
 * retries, or failing (5xx).
 */
export interface Stale {
  asOf: Date;
  reason: { kind: "unreachable" } | { kind: "problem"; problem: Problem };
}

export type QueryState<T> =
  | { kind: "loading" }
  | { kind: "ok"; data: T; stale?: Stale }
  | { kind: "unavailable" }
  | { kind: "problem"; problem: Problem }
  | { kind: "unreachable" };

/** How often a read asks again while the station says it is busy for a moment. */
export const BUSY_RETRIES = 5;

/** Sorts a call's result into the state a card shows. */
export function toQueryState<T>(result: ApiResult<T>): QueryState<T> {
  if (result.kind === "ok") return { kind: "ok", data: result.data };
  if (result.kind === "unreachable") return { kind: "unreachable" };
  if (isUnavailable(result.problem)) return { kind: "unavailable" };
  return { kind: "problem", problem: result.problem };
}

/**
 * The seconds to wait before asking again when an answer says the station is
 * busy for a moment (`database_busy`, `not_ready` ...), or null for any other
 * answer and once the retries are spent.
 */
export function busyRetry(result: ApiResult<unknown>, attempt: number): number | null {
  if (result.kind !== "problem" || !isTransient(result.problem)) return null;
  return attempt < BUSY_RETRIES ? retryAfter(result.response) : null;
}

/**
 * Whether a failed renewal leaves the last data standing: no answer, a busy
 * server past its retries, or a fault of the server (5xx). Any other answer
 * (401, 403, 404, 400 …) is the server's word on this request and replaces
 * the data, so a list that no longer exists, or may no longer be seen, goes.
 */
export function keepsData(result: ApiResult<unknown>): boolean {
  if (result.kind === "ok") return false;
  if (result.kind === "unreachable") return true;
  const { problem } = result;
  if (isUnavailable(problem)) return false;
  return isTransient(problem) || problem.status >= 500;
}

/** A request of a read; it passes `signal` on to `fetch` so the read can be called off. */
export type Request<T> = (signal: AbortSignal) => Promise<ApiResult<T>>;

/**
 * A read that can run again. While a later run is under way the last answer
 * stays on screen; only the answer of the latest run is kept. A busy station
 * keeps the last good answer too, and the read asks again by itself after
 * the wait the station names.
 *
 * `load` is a new read (another window): it calls off the one under way,
 * and its answer, good or bad, replaces what is shown.
 * `refresh` is the same read again (the clock ticked): it is skipped while
 * one is under way, so a slow answer never piles up requests on the station.
 * When it fails as `keepsData` says, the last data stays, marked `stale`;
 * the next good answer clears the mark. Only data of the read under way is
 * kept: until a new read has had a good answer, the data of the one before
 * it is never kept as its own.
 * `abort` calls off the read for good, when its view goes away.
 *
 * A read of a live view passes `within`: a request without an answer by then
 * is called off and counts as no answer, so that a hanging request never
 * keeps an old state on screen as the present. A function gives the limit
 * when each request starts, for a view that asks more often for a while.
 */
export class Query<T> {
  state = $state<QueryState<T>>({ kind: "loading" });
  #run = 0;
  #controller: AbortController | null = null;
  /** The time of the last good answer of the current read, for the mark of data kept after it. */
  #okAt: Date | null = null;
  /** How long a request may go without an answer, in milliseconds; none if null. */
  readonly #within: number | (() => number) | null;

  constructor({ within = null }: { within?: number | (() => number) | null } = {}) {
    this.#within = within;
  }

  /** The data of the last good answer, or null. */
  get data(): T | null {
    return this.state.kind === "ok" ? this.state.data : null;
  }

  /** Why the data shown is no longer current, or null while it is. */
  get stale(): Stale | null {
    return this.state.kind === "ok" ? (this.state.stale ?? null) : null;
  }

  /** Whether a request of this read is on its way. */
  get pending(): boolean {
    return this.#controller !== null;
  }

  async load(request: Request<T>): Promise<void> {
    await this.#start(request, false);
  }

  async refresh(request: Request<T>): Promise<void> {
    if (this.pending) return;
    if (this.state.kind === "ok" && isHoldingWriteDraft()) return;
    await this.#start(request, true);
  }

  abort(): void {
    this.#run += 1;
    this.#controller?.abort();
    this.#controller = null;
  }

  /** Updates loaded data in place (for instance with a server answer to a write). */
  patch(transform: (data: T) => T): void {
    if (this.state.kind !== "ok") return;
    this.state = { ...this.state, data: transform(this.state.data) };
  }

  async #start(request: Request<T>, again: boolean): Promise<void> {
    this.#controller?.abort();
    const run = ++this.#run;
    // What is on screen is the answer to another read: never kept as this one's.
    if (!again) this.#okAt = null;
    if (this.state.kind !== "ok") this.state = { kind: "loading" };
    await this.#ask(request, run, 0, again);
  }

  async #ask(request: Request<T>, run: number, attempt: number, again: boolean): Promise<void> {
    const controller = new AbortController();
    this.#controller = controller;
    // Called off for want of an answer, not by a later run: the request then
    // ends as no answer (`call` sorts the abort so), and the run goes on.
    const within = typeof this.#within === "function" ? this.#within() : this.#within;
    const limit = within === null ? null : setTimeout(() => controller.abort(), within);
    let result: ApiResult<T>;
    try {
      result = await request(controller.signal);
    } finally {
      if (limit !== null) clearTimeout(limit);
      if (this.#controller === controller) this.#controller = null;
    }
    if (run !== this.#run) return;
    const wait = busyRetry(result, attempt);
    if (wait !== null) {
      setTimeout(() => {
        if (run === this.#run) void this.#ask(request, run, attempt + 1, again);
      }, wait * 1000);
      if (this.state.kind === "ok") return;
    }
    if (
      again &&
      this.state.kind === "ok" &&
      this.#okAt &&
      (keepsData(result) ||
        (result.kind === "problem" && isSessionEnded(result.problem) && isHoldingWriteDraft()))
    ) {
      const reason =
        result.kind === "problem"
          ? { kind: "problem" as const, problem: result.problem }
          : { kind: "unreachable" as const };
      this.state = { kind: "ok", data: this.state.data, stale: { asOf: this.#okAt, reason } };
      return;
    }
    if (result.kind === "ok") this.#okAt = new Date();
    this.state = toQueryState(result);
  }
}
