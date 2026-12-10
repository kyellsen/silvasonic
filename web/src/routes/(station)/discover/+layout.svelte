<script lang="ts">
// Shared loader for every Discover route (Detections, Species, Statistics,
// Species detail): reads `GET /stats/categories` without a window upon
// entering Discover and refreshes on tab, range, visibility changes, or
// periodically while open so transient errors recover without leaving Discover
// and newly heard groups appear in long-lived sessions.
import { onMount, type Snippet, untrack } from "svelte";
import { discoverCategories } from "#lib/discover/categories.svelte.ts";
import { range } from "#lib/range/range.svelte.ts";
import { page } from "$app/state";

/** Calm background refresh cadence while Discover stays open and visible. */
const REFRESH_MS = 10 * 60_000;

let { children }: { children: Snippet } = $props();

$effect(() => {
  void page.url.pathname;
  void range.key;
  untrack(() => {
    void discoverCategories.ensure();
  });
});

onMount(() => {
  const reread = (): void => {
    if (document.visibilityState === "visible") void discoverCategories.ensure();
  };
  const timer = setInterval(reread, REFRESH_MS);
  document.addEventListener("visibilitychange", reread);
  return () => {
    clearInterval(timer);
    document.removeEventListener("visibilitychange", reread);
  };
});
</script>

{@render children()}
