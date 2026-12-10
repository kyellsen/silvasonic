// A list of the API read page by page: the first page as a card holds any
// read (query.svelte.ts), and the next ones added on demand. The contract
// pages every list the same way (`{items, next_cursor}`, `cursor`).
//
// Only one request of a list is ever under way: a new read calls off the one
// before it (and a page still being added), and `abort` calls off whatever
// runs, for a page that is left. The station stops the work of a request it
// no longer has to answer, and no answer of an older read reaches the screen.
import type { ApiResult } from "./client.ts";
import { busyRetry, type QueryState, toQueryState } from "./query.svelte.ts";

/**
 * Asks for a page: the first without a cursor, a later one with the cursor
 * before it. `signal` calls the request off; pass it to the client.
 */
export type Ask<T> = (
  cursor: string | undefined,
  signal: AbortSignal,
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
  #controller: AbortController | null = null;

  /**
   * Reads the list anew; only the answer of the latest read is kept, and the
   * request of an older one is called off. A busy station keeps the rows on
   * screen, and the read asks again by itself.
   */
  async load(ask: Ask<T>): Promise<void> {
    this.#controller?.abort();
    const run = ++this.#run;
    this.busy = true;
    this.adding = "idle";
    await this.#read(ask, run, 0);
  }

  /** Calls off the request under way and any retry; what is on screen stays. */
  abort(): void {
    this.#run += 1;
    this.#controller?.abort();
    this.#controller = null;
    this.busy = false;
    if (this.adding === "loading") this.adding = "idle";
  }

  /** Runs one request of the list with its own signal, the only one under way. */
  async #request(
    ask: Ask<T>,
    cursor: string | undefined,
  ): Promise<ApiResult<{ items: T[]; next_cursor: string | null }>> {
    const controller = new AbortController();
    this.#controller = controller;
    try {
      return await ask(cursor, controller.signal);
    } finally {
      if (this.#controller === controller) this.#controller = null;
    }
  }

  async #read(ask: Ask<T>, run: number, attempt: number): Promise<void> {
    const result = await this.#request(ask, undefined);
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
    this.abort();
    this.adding = "idle";
    this.#ask = null;
    this.state = state;
  }

  /** Reads the rows after those on screen and adds them. */
  async more(): Promise<void> {
    if (this.state.kind !== "ok" || this.state.data.next === null || this.#ask === null) return;
    if (this.adding === "loading") return;
    const run = this.#run;
    const shown = this.state.data;
    this.adding = "loading";
    const result = await this.#request(this.#ask, shown.next ?? undefined);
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

  /** Replaces loaded rows matching `predicate` with the server's updated row. */
  replace(predicate: (item: T) => boolean, next: T): boolean {
    if (this.state.kind !== "ok") return false;
    let changed = false;
    const items = this.state.data.items.map((item) => {
      if (!predicate(item)) return item;
      changed = true;
      return next;
    });
    if (!changed) return false;
    this.state = { kind: "ok", data: { ...this.state.data, items } };
    return true;
  }
}
