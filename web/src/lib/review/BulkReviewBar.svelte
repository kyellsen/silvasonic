<script lang="ts">
// Bulk selection and sequential review bar for Discover.
// Shown only when the user may review (`canReview`). Selecting all checks every
// loaded row; rejecting more than one asks first through `ConfirmDialog`.
import Check from "@lucide/svelte/icons/check";
import X from "@lucide/svelte/icons/x";
import { Button } from "#lib/components/ui/button/index.ts";
import { m } from "#lib/paraglide/messages.js";
import type { BulkProgress } from "./bulk.ts";

export interface BulkNotice {
  text: string;
  tone: "done" | "error";
}

let {
  loadedCount,
  selectedCount,
  allSelected,
  someSelected,
  running,
  progress,
  notice,
  ontoggleall,
  onconfirm,
  onreject,
  onclear,
}: {
  loadedCount: number;
  selectedCount: number;
  allSelected: boolean;
  someSelected: boolean;
  running: boolean;
  progress: BulkProgress | null;
  notice: BulkNotice | null;
  ontoggleall: () => void;
  onconfirm: () => void;
  onreject: () => void;
  onclear: () => void;
} = $props();

let selectAllEl = $state<HTMLInputElement | null>(null);

$effect(() => {
  if (selectAllEl) {
    selectAllEl.indeterminate = someSelected && !allSelected;
  }
});
</script>

<div class="mb-3 space-y-2" data-testid="bulk-review-bar">
  <div
    class="flex flex-wrap items-center justify-between gap-2 rounded-lg border border-border bg-muted/30 px-3 py-2"
  >
    <label class="flex min-h-9 cursor-pointer items-center gap-2.5 text-sm">
      <input
        bind:this={selectAllEl}
        type="checkbox"
        class="size-4 accent-primary"
        checked={allSelected}
        disabled={running || loadedCount === 0}
        onchange={ontoggleall}
        data-testid="select-all-detections"
      />
      <span>
        {selectedCount > 0
          ? m.review_bulk_selected_count({
              selected: String(selectedCount),
              total: String(loadedCount),
            })
          : m.review_bulk_select_all({ count: String(loadedCount) })}
      </span>
    </label>

    {#if selectedCount > 0}
      <div class="flex flex-wrap items-center gap-2">
        <Button
          variant="outline"
          size="sm"
          class="min-h-9"
          disabled={running}
          onclick={onconfirm}
          data-testid="bulk-confirm"
        >
          <Check class="size-4" aria-hidden="true" />
          {m.review_bulk_confirm({ count: String(selectedCount) })}
        </Button>
        <Button
          variant="destructive"
          size="sm"
          class="min-h-9"
          disabled={running}
          onclick={onreject}
          data-testid="bulk-reject"
        >
          <X class="size-4" aria-hidden="true" />
          {m.review_bulk_reject({ count: String(selectedCount) })}
        </Button>
        <Button
          variant="ghost"
          size="sm"
          class="min-h-9 text-muted-foreground"
          disabled={running}
          onclick={onclear}
          data-testid="bulk-clear"
        >
          {m.review_bulk_clear()}
        </Button>
      </div>
    {/if}
  </div>

  {#if running && progress}
    <p
      class="num text-sm text-muted-foreground"
      role="status"
      aria-live="polite"
      data-testid="bulk-review-progress"
    >
      {m.review_bulk_progress({ done: String(progress.done), total: String(progress.total) })}
    </p>
  {/if}

  {#if notice}
    <p
      class="text-sm {notice.tone === 'error' ? 'text-danger-text' : 'text-muted-foreground'}"
      role={notice.tone === "error" ? "alert" : "status"}
      data-testid="bulk-review-status"
    >
      {notice.text}
    </p>
  {/if}
</div>
