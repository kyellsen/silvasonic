// One read of the API as a card holds it: loading, the data, that the station
// does not offer the operation, a problem, or no answer. A card renders one
// of these five and nothing else, so a missing endpoint is a state a person
// can read, never a blank.
import { type ApiResult, isUnavailable } from "./client.ts";
import type { Problem } from "./problem.ts";

export type QueryState<T> =
  | { kind: "loading" }
  | { kind: "ok"; data: T }
  | { kind: "unavailable" }
  | { kind: "problem"; problem: Problem }
  | { kind: "unreachable" };

/** Sorts a call's result into the state a card shows. */
export function toQueryState<T>(result: ApiResult<T>): QueryState<T> {
  if (result.kind === "ok") return { kind: "ok", data: result.data };
  if (result.kind === "unreachable") return { kind: "unreachable" };
  if (isUnavailable(result.problem)) return { kind: "unavailable" };
  return { kind: "problem", problem: result.problem };
}

/**
 * A read that can run again. While a later run is under way the last answer
 * stays on screen; only the answer of the latest run is kept.
 */
export class Query<T> {
  state = $state<QueryState<T>>({ kind: "loading" });
  #run = 0;

  /** The data of the last good answer, or null. */
  get data(): T | null {
    return this.state.kind === "ok" ? this.state.data : null;
  }

  async load(request: () => Promise<ApiResult<T>>): Promise<void> {
    const run = ++this.#run;
    if (this.state.kind !== "ok") this.state = { kind: "loading" };
    const result = await request();
    if (run === this.#run) this.state = toQueryState(result);
  }
}
