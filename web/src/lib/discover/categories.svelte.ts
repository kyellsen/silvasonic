// The categories the station has ever heard (`GET /stats/categories` without
// a window), shared across Discover's tabs and species pages so switching tabs
// keeps the group switch and validation marks steady without repeating reads.
import { api, call, type Schemas } from "#lib/api/client.ts";
import { Query } from "#lib/api/query.svelte.ts";

class DiscoverCategories {
  readonly query = new Query<Schemas["CategoryStatsList"]>();

  /** The categories reported by `/stats/categories`, or empty until answered. */
  get items(): readonly Schemas["CategoryStats"][] {
    return this.query.data?.items ?? [];
  }

  /** Reads `GET /stats/categories` without a window; keeps prior data while refreshing. */
  ensure(): void {
    void this.query.refresh((signal) => call(api.GET("/stats/categories", { signal })));
  }
}

export const discoverCategories = new DiscoverCategories();
