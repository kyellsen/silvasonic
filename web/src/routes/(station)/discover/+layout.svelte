<script lang="ts">
// Shared loader for every Discover route (Detections, Species, Statistics,
// Species detail): reads `GET /stats/categories` without a window once upon
// entering Discover so the group switch and validation hints stay steady
// across tab switches.
import { onMount, type Snippet } from "svelte";
import { discoverCategories } from "#lib/discover/categories.svelte.ts";

let { children }: { children: Snippet } = $props();

onMount(() => {
  discoverCategories.ensure();
});
</script>

{@render children()}
