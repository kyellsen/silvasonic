// One read of the API as a card holds it: loading, the data, that the station
// does not offer the operation, a problem, or no answer. A card renders one
// of these five and nothing else, so a missing endpoint is a state a person
// can read, never a blank.
import { type ApiResult, isTransient, isUnavailable, retryAfter } from "./client.ts";
import type { Problem } from "./problem.ts";

export type QueryState<T> =
  | { kind: "loading" }
  | { kind: "ok"; data: T }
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

/** A request of a read; it passes `signal` on to `fetch` so the read can be called off. */
export type Request<T> = (signal: AbortSignal) => Promise<ApiResult<T>>;

/**
 * A read that can run again. While a later run is under way the last answer
 * stays on screen; only the answer of the latest run is kept. A busy station
 * keeps the last good answer too, and the read asks again by itself after
 * the wait the station names.
 *
 * `load` is a new read (another window): it calls off the one under way.
 * `refresh` is the same read again (the clock ticked): it is skipped while
 * one is under way, so a slow answer never piles up requests on the station.
 * `abort` calls off the read for good, when its view goes away.
 */
export class Query<T> {
  state = $state<QueryState<T>>({ kind: "loading" });
  #run = 0;
  #controller: AbortController | null = null;

  /** The data of the last good answer, or null. */
  get data(): T | null {
    return this.state.kind === "ok" ? this.state.data : null;
  }

  /** Whether a request of this read is on its way. */
  get pending(): boolean {
    return this.#controller !== null;
  }

  async load(request: Request<T>): Promise<void> {
    this.#controller?.abort();
    const run = ++this.#run;
    if (this.state.kind !== "ok") this.state = { kind: "loading" };
    await this.#ask(request, run, 0);
  }

  async refresh(request: Request<T>): Promise<void> {
    if (this.pending) return;
    await this.load(request);
  }

  abort(): void {
    this.#run += 1;
    this.#controller?.abort();
    this.#controller = null;
  }

  async #ask(request: Request<T>, run: number, attempt: number): Promise<void> {
    const controller = new AbortController();
    this.#controller = controller;
    let result: ApiResult<T>;
    try {
      result = await request(controller.signal);
    } finally {
      if (this.#controller === controller) this.#controller = null;
    }
    if (run !== this.#run) return;
    const wait = busyRetry(result, attempt);
    if (wait !== null) {
      setTimeout(() => {
        if (run === this.#run) void this.#ask(request, run, attempt + 1);
      }, wait * 1000);
      if (this.state.kind === "ok") return;
    }
    this.state = toQueryState(result);
  }
}
