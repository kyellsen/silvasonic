// The categories the station has ever heard (`GET /stats/categories` without
// a window), shared across Discover's tabs and species pages so switching tabs
// keeps the group switch and validation marks steady without repeating reads
// while the last good answer is younger than CATEGORIES_FRESH_MS (5 minutes).
// If the read fails without a prior good answer (for instance 422 mixed models
// after a BirdNET upgrade, 500, or unreachable), `failed` stays true and the
// next move asks again at once until a read answers 200; `refused` separates
// permanent 4xx refusals (no retry button) from failures that can pass (5xx,
// unreachable).
import { type ApiResult, api, call, isTransient, type Schemas } from "#lib/api/client.ts";
import { keepsData, Query } from "#lib/api/query.svelte.ts";

/** How long a good `/stats/categories` answer stays fresh before another move re-reads it. */
export const CATEGORIES_FRESH_MS = 5 * 60_000;

export type CategoriesLoader = (
  signal: AbortSignal,
) => Promise<ApiResult<Schemas["CategoryStatsList"]>>;

export type CategoriesFailure = "none" | "transient" | "refused";

function isRefusal(result: ApiResult<unknown>): boolean {
  return (
    result.kind === "problem" &&
    result.problem.status >= 400 &&
    result.problem.status < 500 &&
    !isTransient(result.problem)
  );
}

export class DiscoverCategories {
  readonly query = new Query<Schemas["CategoryStatsList"]>();
  readonly #loader: CategoriesLoader;
  readonly #now: () => number;
  #failure = $state<CategoriesFailure>("none");
  #lastOkAt: number | null = null;

  constructor(
    loader: CategoriesLoader = (signal) => call(api.GET("/stats/categories", { signal })),
    now: () => number = () => Date.now(),
  ) {
    this.#loader = loader;
    this.#now = now;
  }

  /** The categories reported by `/stats/categories`, or empty until answered. */
  get items(): readonly Schemas["CategoryStats"][] {
    return this.query.data?.items ?? [];
  }

  /**
   * True once `/stats/categories` failed without a good answer standing, until
   * a subsequent read succeeds with 200.
   */
  get failed(): boolean {
    return this.#failure !== "none" && this.query.state.kind !== "ok";
  }

  /**
   * True when the failure is a permanent refusal (`4xx` other than transient
   * rate-limiting, such as `422` mixed models), so retrying cannot help.
   */
  get refused(): boolean {
    return this.#failure === "refused" && this.query.state.kind !== "ok";
  }

  /**
   * Reads `GET /stats/categories` without a window; skips while the last good
   * answer is younger than `CATEGORIES_FRESH_MS`, and asks again at once after
   * any failure.
   */
  async ensure(): Promise<void> {
    if (this.query.pending) return;
    if (
      this.query.state.kind === "ok" &&
      this.#lastOkAt !== null &&
      this.#now() - this.#lastOkAt < CATEGORIES_FRESH_MS
    ) {
      return;
    }
    await this.query.refresh(async (signal) => {
      const result = await this.#loader(signal);
      if (result.kind === "ok") {
        this.#lastOkAt = this.#now();
        this.#failure = "none";
      } else if (this.query.state.kind !== "ok" || !keepsData(result)) {
        this.#lastOkAt = null;
        this.#failure = isRefusal(result) ? "refused" : "transient";
      }
      return result;
    });
  }
}

export const discoverCategories = new DiscoverCategories();
