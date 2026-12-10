<script lang="ts">
// Shared loader for every Discover route (Detections, Species, Statistics,
// Species detail): ensures `GET /stats/categories` without a window upon
// entering Discover and on tab, range, visibility changes, or periodically
// while open. `discoverCategories.ensure()` skips repeated requests while the
// last good answer is younger than five minutes and asks again at once after
// any failure so transient errors recover without leaving Discover.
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
