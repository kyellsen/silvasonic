// The categories the station has ever heard (`GET /stats/categories` without
// a window), shared across Discover's tabs and species pages so switching tabs
// keeps the group switch and validation marks steady without repeating reads.
// If the read fails without a prior good answer (for instance 422 mixed models
// after a BirdNET upgrade, 500, or unreachable), `failed` stays true until a
// later read answers 200 so the UI offers fallback groups and a calm notice;
// `refused` separates permanent 4xx refusals (no retry button) from failures
// that can pass (5xx, unreachable).
import { type ApiResult, api, call, isTransient, type Schemas } from "#lib/api/client.ts";
import { keepsData, Query } from "#lib/api/query.svelte.ts";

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
  #failure = $state<CategoriesFailure>("none");

  constructor(
    loader: CategoriesLoader = (signal) => call(api.GET("/stats/categories", { signal })),
  ) {
    this.#loader = loader;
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

  /** Reads `GET /stats/categories` without a window; keeps prior data while refreshing. */
  async ensure(): Promise<void> {
    if (this.query.pending) return;
    await this.query.refresh(async (signal) => {
      const result = await this.#loader(signal);
      if (result.kind === "ok") {
        this.#failure = "none";
      } else if (this.query.state.kind !== "ok" || !keepsData(result)) {
        this.#failure = isRefusal(result) ? "refused" : "transient";
      }
      return result;
    });
  }
}

export const discoverCategories = new DiscoverCategories();
