// The categories the station has ever heard (`GET /stats/categories` without
// a window), shared across Discover's tabs and species pages so switching tabs
// keeps the group switch and validation marks steady without repeating reads.
// If the read fails without a prior good answer (for instance 422 mixed models
// after a BirdNET upgrade, 500, or unreachable), `failed` stays true until a
// later read answers 200 so the UI offers fallback groups and a calm notice.
import { type ApiResult, api, call, type Schemas } from "#lib/api/client.ts";
import { Query } from "#lib/api/query.svelte.ts";

export type CategoriesLoader = (
  signal: AbortSignal,
) => Promise<ApiResult<Schemas["CategoryStatsList"]>>;

export class DiscoverCategories {
  readonly query = new Query<Schemas["CategoryStatsList"]>();
  readonly #loader: CategoriesLoader;
  #failed = $state(false);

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
    return this.#failed && this.query.state.kind !== "ok";
  }

  /** Reads `GET /stats/categories` without a window; keeps prior data while refreshing. */
  async ensure(): Promise<void> {
    await this.query.refresh(this.#loader);
    if (this.query.state.kind === "ok") {
      this.#failed = false;
    } else if (this.query.state.kind !== "loading") {
      this.#failed = true;
    }
  }
}

export const discoverCategories = new DiscoverCategories();
