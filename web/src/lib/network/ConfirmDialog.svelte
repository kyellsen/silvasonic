<script lang="ts">
// A question before a change that cannot simply be taken back: switching the
// station to another network, cutting its last uplink, forgetting a network.
// It says what will happen in sentences and offers the change and Cancel;
// nothing happens until the change is chosen.
import { AlertDialog } from "bits-ui";
import { buttonVariants } from "#lib/components/ui/button/index.ts";
import { m } from "#lib/paraglide/messages.js";

export interface Question {
  title: string;
  /** What will happen, one paragraph each. */
  text: string[];
  /** The words of the button that goes ahead. */
  action: string;
  /** A change that removes or cuts something. */
  destructive?: boolean;
  run: () => void | Promise<void>;
}

let { question = $bindable(null) }: { question: Question | null } = $props();

let open = $derived(question !== null);
// Kept while the dialog closes, so that its words do not vanish first.
let shown = $state<Question | null>(null);
$effect(() => {
  if (question !== null) shown = question;
});

function close(): void {
  question = null;
}

function go(): void {
  const current = question;
  question = null;
  if (current) void current.run();
}
</script>

<AlertDialog.Root {open} onOpenChange={(next) => !next && close()}>
  <AlertDialog.Portal>
    <AlertDialog.Overlay class="fixed inset-0 z-40 bg-foreground/30" />
    <AlertDialog.Content
      class="fixed top-1/2 left-1/2 z-50 w-[min(32rem,calc(100vw-2rem))] -translate-x-1/2 -translate-y-1/2 rounded-xl bg-card p-5 text-card-foreground shadow-lg ring-1 ring-foreground/10"
      data-testid="confirm"
    >
      {#if shown}
        <AlertDialog.Title class="text-lg font-semibold">{shown.title}</AlertDialog.Title>
        <AlertDialog.Description class="mt-2 space-y-2 text-base text-muted-foreground">
          {#each shown.text as paragraph, index (index)}
            <span class="block">{paragraph}</span>
          {/each}
        </AlertDialog.Description>
        <div class="mt-5 flex flex-wrap justify-end gap-2">
          <AlertDialog.Cancel class={buttonVariants({ variant: "outline" })}>
            {m.action_cancel()}
          </AlertDialog.Cancel>
          <AlertDialog.Action
            class={buttonVariants({ variant: shown.destructive ? "destructive" : "default" })}
            onclick={go}
            data-testid="confirm-action"
          >
            {shown.action}
          </AlertDialog.Action>
        </div>
      {/if}
    </AlertDialog.Content>
  </AlertDialog.Portal>
</AlertDialog.Root>
