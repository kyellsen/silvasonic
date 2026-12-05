// A list of the API read page by page: the first page as a card holds any
// read (query.svelte.ts), and the next ones added on demand. The contract
// pages every list the same way (`{items, next_cursor}`, `cursor`).
import type { ApiResult } from "./client.ts";
import { busyRetry, type QueryState, toQueryState } from "./query.svelte.ts";

/** Asks for a page: the first without a cursor, a later one with the cursor before it. */
export type Ask<T> = (
  cursor?: string,
) => Promise<ApiResult<{ items: T[]; next_cursor: string | null }>>;

/** The rows on screen, and the cursor of those after them (null at the end). */
export interface Shown<T> {
  items: T[];
  next: string | null;
}

export class Listing<T> {
  state = $state.raw<QueryState<Shown<T>>>({ kind: "loading" });
  /** A later read is under way; the last answer stays on screen meanwhile. */
  busy = $state(false);
  adding = $state<"idle" | "loading" | "failed">("idle");
  #run = 0;
  #ask: Ask<T> | null = null;

  /**
   * Reads the list anew; only the answer of the latest read is kept. A busy
   * station keeps the rows on screen, and the read asks again by itself.
   */
  async load(ask: Ask<T>): Promise<void> {
    const run = ++this.#run;
    this.busy = true;
    this.adding = "idle";
    await this.#read(ask, run, 0);
  }

  async #read(ask: Ask<T>, run: number, attempt: number): Promise<void> {
    const result = await ask();
    if (run !== this.#run) return;
    const wait = busyRetry(result, attempt);
    if (wait !== null) {
      setTimeout(() => {
        if (run === this.#run) void this.#read(ask, run, attempt + 1);
      }, wait * 1000);
      if (this.state.kind === "ok") return;
    }
    const state = toQueryState(result);
    this.busy = false;
    this.#ask = ask;
    this.state =
      state.kind === "ok"
        ? { kind: "ok", data: { items: state.data.items, next: state.data.next_cursor } }
        : state;
  }

  /** Shows a state without asking: nothing to ask for, or a read before it failed. */
  show(state: QueryState<Shown<T>>): void {
    this.#run += 1;
    this.busy = false;
    this.adding = "idle";
    this.#ask = null;
    this.state = state;
  }

  /** Reads the rows after those on screen and adds them. */
  async more(): Promise<void> {
    if (this.state.kind !== "ok" || this.state.data.next === null || this.#ask === null) return;
    const run = this.#run;
    const shown = this.state.data;
    this.adding = "loading";
    const result = await this.#ask(shown.next ?? undefined);
    if (run !== this.#run) return;
    if (result.kind !== "ok") {
      this.adding = "failed";
      return;
    }
    this.adding = "idle";
    this.state = {
      kind: "ok",
      data: { items: [...shown.items, ...result.data.items], next: result.data.next_cursor },
    };
  }
}
