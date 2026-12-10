<script lang="ts">
// Calm notice shown when `GET /stats/categories` fails: tells the user that
// fallback groups are shown without validation marks. Permanent refusals
// (4xx, such as 422 mixed models) state the refusal without a retry button;
// failures that can pass (5xx, no connection) offer "Try again".
import TriangleAlert from "@lucide/svelte/icons/triangle-exclamation-point";
import { Button } from "#lib/components/ui/button/index.ts";
import { m } from "#lib/paraglide/messages.js";
import { type DiscoverCategories, discoverCategories } from "./categories.svelte.ts";

let {
  categories = discoverCategories,
}: {
  categories?: DiscoverCategories;
} = $props();
</script>

{#if categories.failed}
  <div
    role="status"
    class="mb-3 flex flex-wrap items-center justify-between gap-2 rounded-lg bg-warning-soft px-3.5 py-2 text-sm text-warning-text"
    data-testid="discover-groups-fallback"
  >
    <span class="flex items-start gap-2">
      <TriangleAlert class="mt-0.5 size-4 shrink-0" aria-hidden="true" />
      <span>
        {categories.refused
          ? m.discover_group_load_refused()
          : m.discover_group_load_failed()}
      </span>
    </span>
    {#if !categories.refused}
      <Button
        variant="outline"
        size="sm"
        class="min-h-11"
        onclick={() => void categories.ensure()}
        data-testid="discover-groups-retry"
      >
        {m.discover_group_retry()}
      </Button>
    {/if}
  </div>
{/if}
