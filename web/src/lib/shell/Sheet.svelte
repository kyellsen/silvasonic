<script lang="ts">
// The bottom sheet of the phone shell (web_interface_shell.md §7): the
// counterpart of the inspector and of the header's menus, with two heights.
// The grip changes the height by dragging; the button beside the title does
// the same, so nothing needs a swipe.
import ChevronDown from "@lucide/svelte/icons/chevron-down";
import ChevronUp from "@lucide/svelte/icons/chevron-up";
import X from "@lucide/svelte/icons/x";
import { Dialog } from "bits-ui";
import type { Snippet } from "svelte";
import { buttonVariants } from "#lib/components/ui/button/index.ts";
import { m } from "#lib/paraglide/messages.js";

let {
  open = $bindable(false),
  title,
  children,
  testid,
}: { open: boolean; title: string; children: Snippet; testid?: string } = $props();

let large = $state(false);
let dragFrom: number | null = null;

$effect(() => {
  if (!open) large = false;
});

function ondown(event: PointerEvent): void {
  dragFrom = event.clientY;
  (event.currentTarget as HTMLElement).setPointerCapture(event.pointerId);
}

function onup(event: PointerEvent): void {
  if (dragFrom === null) return;
  const moved = event.clientY - dragFrom;
  dragFrom = null;
  if (moved < -50) large = true;
  else if (moved > 90) {
    if (large) large = false;
    else open = false;
  }
}
</script>

<Dialog.Root bind:open>
  <Dialog.Portal>
    <Dialog.Overlay class="fixed inset-0 z-40 bg-foreground/30" />
    <Dialog.Content
      class="fixed inset-x-0 bottom-0 z-50 mx-auto flex max-w-[720px] flex-col rounded-t-2xl bg-card text-card-foreground shadow-lg ring-1 ring-foreground/10 transition-[height] duration-200 {large
        ? 'h-[calc(100dvh-env(safe-area-inset-top)-10px)]'
        : 'h-[min(64dvh,660px)]'}"
      data-size={large ? "large" : "medium"}
      data-testid={testid}
    >
      <div
        class="flex h-6 shrink-0 touch-none items-center justify-center"
        onpointerdown={ondown}
        onpointerup={onup}
        onpointercancel={() => (dragFrom = null)}
        aria-hidden="true"
      >
        <span class="h-1 w-10 rounded-full bg-input"></span>
      </div>
      <div class="flex shrink-0 items-center gap-1 px-4 pb-2">
        <Dialog.Title class="mr-auto min-w-0 truncate text-lg font-semibold">{title}</Dialog.Title>
        <button
          type="button"
          class={buttonVariants({ variant: "ghost", size: "icon" })}
          aria-label={large ? m.sheet_smaller() : m.sheet_larger()}
          onclick={() => (large = !large)}
        >
          {#if large}<ChevronDown aria-hidden="true" />{:else}<ChevronUp aria-hidden="true" />{/if}
        </button>
        <Dialog.Close
          class={buttonVariants({ variant: "ghost", size: "icon" })}
          aria-label={m.action_close()}
        >
          <X aria-hidden="true" />
        </Dialog.Close>
      </div>
      <div class="min-h-0 flex-1 overflow-y-auto px-4 pb-[max(1.5rem,env(safe-area-inset-bottom))]">
        {@render children()}
      </div>
    </Dialog.Content>
  </Dialog.Portal>
</Dialog.Root>
