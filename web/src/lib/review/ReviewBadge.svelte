<script lang="ts">
// Quiet pill showing a detection's review state using arbo-design semantic tokens.
// On compact list rows unreviewed detections stay quiet (no pill); in the inspector
// `showUnreviewed` shows every state including "Not reviewed".
import ArrowRightLeft from "@lucide/svelte/icons/arrow-right-left";
import Check from "@lucide/svelte/icons/check";
import X from "@lucide/svelte/icons/x";
import type { Schemas } from "#lib/api/client.ts";
import { m } from "#lib/paraglide/messages.js";

let {
  review,
  showUnreviewed = false,
}: {
  review: Schemas["DetectionReview"];
  /** Renders a quiet muted pill for `unreviewed` too (used in the inspector). */
  showUnreviewed?: boolean;
} = $props();

let corrected = $derived(review.state === "rejected" && Boolean(review.corrected_species_id));
let visible = $derived(showUnreviewed || review.state !== "unreviewed");
let toneClass = $derived(
  review.state === "confirmed"
    ? "bg-success-soft text-success-text"
    : corrected
      ? "bg-info-soft text-info-text"
      : review.state === "rejected"
        ? "bg-danger-soft text-danger-text"
        : "bg-muted text-muted-foreground",
);
let label = $derived(
  review.state === "confirmed"
    ? m.review_confirmed()
    : corrected
      ? m.review_corrected()
      : review.state === "rejected"
        ? m.review_rejected()
        : m.review_unreviewed(),
);
</script>

{#if visible}
  <span
    class="inline-flex shrink-0 items-center gap-1 rounded-full px-2 py-0.5 text-xs font-medium {toneClass}"
    data-testid="review-badge"
    data-review-state={review.state}
    data-corrected-species={review.corrected_species_id ?? undefined}
  >
    {#if review.state === "confirmed"}
      <Check class="size-3 shrink-0" aria-hidden="true" />
    {:else if corrected}
      <ArrowRightLeft class="size-3 shrink-0" aria-hidden="true" />
    {:else if review.state === "rejected"}
      <X class="size-3 shrink-0" aria-hidden="true" />
    {/if}
    <span>{label}</span>
  </span>
{/if}
