<script lang="ts" generics="T">
// Under a list read page by page (lib/api/listing.svelte.ts): how many rows
// are on screen, and the button that reads the next ones.
import type { Listing, Shown } from "#lib/api/listing.svelte.ts";
import { Button } from "#lib/components/ui/button/index.ts";
import { formatNumber } from "#lib/format/number.ts";
import { i18n } from "#lib/i18n/locale.svelte.ts";
import { m } from "#lib/paraglide/messages.js";

let {
  listing,
  shown,
  failed,
  visibleCount,
}: {
  listing: Listing<T>;
  shown: Shown<T>;
  /** What to say when the next rows could not be read. */
  failed: string;
  /** Displayed row count when client-side filtering narrows `shown.items`. */
  visibleCount?: number;
} = $props();

let visible = $derived(visibleCount ?? shown.items.length);
let count = $derived(formatNumber(visible, i18n.locale));
let checked = $derived(formatNumber(shown.items.length, i18n.locale));
let narrowed = $derived(visibleCount !== undefined && visibleCount < shown.items.length);
</script>

<div class="mt-4 flex flex-wrap items-center gap-3 text-sm text-muted-foreground">
  <p class="num mr-auto" data-testid="list-shown" aria-live="polite">
    {#if narrowed}
      {shown.next === null
        ? m.list_shown_all_checked({ count, checked })
        : m.list_shown_checked({ count, checked })}
    {:else}
      {shown.next === null ? m.list_shown_all({ count }) : m.list_shown({ count })}
    {/if}
  </p>
  {#if listing.adding === "failed"}<p role="alert">{failed}</p>{/if}
  {#if shown.next !== null}
    <Button
      variant="outline"
      disabled={listing.adding === "loading"}
      onclick={() => void listing.more()}
    >
      {m.list_more()}
    </Button>
  {/if}
</div>
