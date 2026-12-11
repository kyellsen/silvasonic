<script lang="ts">
// A keyboard-accessible media download link: plain same-origin `<a download>`
// for modifier clicks and right-click save, intercepted on primary activation
// to probe availability with HEAD before starting the browser's own download.
import Download from "@lucide/svelte/icons/download";
import LoaderCircle from "@lucide/svelte/icons/loader-circle";
import { type ButtonSize, buttonVariants } from "#lib/components/ui/button/index.ts";
import { cn } from "#lib/utils.ts";
import type { MediaDownloader } from "./download.svelte.ts";

let {
  downloader,
  key,
  url,
  id,
  fallbackName,
  label,
  size = "default",
  class: className,
  testid,
}: {
  downloader: MediaDownloader;
  key: string;
  url: string;
  id: string;
  fallbackName: string;
  label: string;
  size?: ButtonSize;
  class?: string;
  testid?: string;
} = $props();

let busy = $derived(downloader.isBusy(key));
let disabled = $derived(downloader.busy);

function onclick(event: MouseEvent): void {
  if (event.metaKey || event.ctrlKey || event.shiftKey || event.altKey || event.button !== 0) {
    return;
  }
  event.preventDefault();
  void downloader.start(key, url, { id, fallbackName });
}
</script>

<a
  href={url}
  download={fallbackName}
  data-slot="button"
  data-testid={testid}
  aria-busy={busy || undefined}
  aria-disabled={disabled || undefined}
  class={cn(
    buttonVariants({ variant: "outline", size }),
    "h-auto min-h-11 py-2 whitespace-normal text-center aria-disabled:pointer-events-none aria-disabled:opacity-50",
    className,
  )}
  {onclick}
>
  {#if busy}
    <LoaderCircle class="size-4 animate-spin motion-reduce:animate-none" aria-hidden="true" />
  {:else}
    <Download aria-hidden="true" />
  {/if}
  {label}
</a>
