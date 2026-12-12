// The analyzers this station can run, read from `GET /modules` once on demand
// and kept for five minutes, falling back to `GET /info`'s `capabilities` when
// `/modules` is unavailable or has not answered yet. Never polled on a timer
// and never surfaces an error alert of its own.
import { type ApiResult, api, call, type Schemas } from "#lib/api/client.ts";
import { Query } from "#lib/api/query.svelte.ts";
import { availableAnalyzers } from "./filters.ts";

/** How long a good `/modules` answer stays fresh before another visit re-reads it. */
export const ANALYZERS_FRESH_MS = 5 * 60_000;

export type ModulesLoader = (signal: AbortSignal) => Promise<ApiResult<Schemas["ModulePage"]>>;

export class StationAnalyzers {
  readonly query = new Query<Schemas["ModulePage"]>();
  readonly #loader: ModulesLoader;
  readonly #now: () => number;
  #lastOkAt: number | null = null;

  constructor(
    loader: ModulesLoader = (signal) => call(api.GET("/modules", { signal })),
    now: () => number = () => Date.now(),
  ) {
    this.#loader = loader;
    this.#now = now;
  }

  /** Analyzers available on this station, using `/modules` when ok else `capabilities`. */
  list(capabilities: readonly string[] | null | undefined): Schemas["Analyzer"][] {
    const modules = this.query.state.kind === "ok" ? this.query.state.data.items : null;
    return availableAnalyzers(modules, capabilities);
  }

  /** Reads `GET /modules` unless a fresh good answer stands or the endpoint is unavailable. */
  async ensure(): Promise<void> {
    if (this.query.pending || this.query.state.kind === "unavailable") return;
    if (
      this.query.state.kind === "ok" &&
      this.#lastOkAt !== null &&
      this.#now() - this.#lastOkAt < ANALYZERS_FRESH_MS
    ) {
      return;
    }
    await this.query.refresh(async (signal) => {
      const result = await this.#loader(signal);
      if (result.kind === "ok") {
        this.#lastOkAt = this.#now();
      } else {
        this.#lastOkAt = null;
      }
      return result;
    });
  }
}

export const stationAnalyzers = new StationAnalyzers();
