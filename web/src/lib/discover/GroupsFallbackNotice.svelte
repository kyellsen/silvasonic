<script lang="ts">
// Calm notice shown when `GET /stats/categories` fails (for instance 422 mixed
// models after a BirdNET upgrade, or a temporary server/network error): tells
// the user that fallback groups are shown without validation marks and lets
// them ask again right away.
import TriangleAlert from "@lucide/svelte/icons/triangle-exclamation-point";
import { Button } from "#lib/components/ui/button/index.ts";
import { m } from "#lib/paraglide/messages.js";
import { discoverCategories } from "./categories.svelte.ts";
</script>

{#if discoverCategories.failed}
  <div
    role="status"
    class="mb-3 flex flex-wrap items-center justify-between gap-2 rounded-lg bg-warning-soft px-3.5 py-2 text-sm text-warning-text"
    data-testid="discover-groups-fallback"
  >
    <span class="flex items-start gap-2">
      <TriangleAlert class="mt-0.5 size-4 shrink-0" aria-hidden="true" />
      <span>{m.discover_group_load_failed()}</span>
    </span>
    <Button
      variant="outline"
      size="sm"
      class="min-h-11"
      onclick={() => void discoverCategories.ensure()}
      data-testid="discover-groups-retry"
    >
      {m.discover_group_retry()}
    </Button>
  </div>
{/if}
