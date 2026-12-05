<script lang="ts">
// One attempt to upload a recording as a row: when, how much, and whether it
// worked. A row is a thing: it opens in the inspector.
import type { Schemas } from "#lib/api/client.ts";
import StateDot from "#lib/components/StateDot.svelte";
import { formatBytes } from "#lib/format/bytes.ts";
import { formatDateTimeExact } from "#lib/format/time.ts";
import { i18n } from "#lib/i18n/locale.svelte.ts";
import { m } from "#lib/paraglide/messages.js";
import { range } from "#lib/range/range.svelte.ts";
import { selection } from "#lib/shell/selection.svelte.ts";

let { upload }: { upload: Schemas["Upload"] } = $props();

let selected = $derived(selection.key === `upload:${upload.id}`);
/** Where it went, or why it did not. */
let detail = $derived(upload.success ? upload.remote_path : upload.error_message);
</script>

<button
  type="button"
  class="flex min-h-14 w-full items-center gap-3 rounded-lg px-2 py-2 text-left hover:bg-muted aria-pressed:bg-primary-soft"
  aria-pressed={selected}
  data-success={upload.success}
  onclick={() => selection.select({ kind: "upload", upload })}
>
  <StateDot tone={upload.success ? "success" : "danger"} />
  <span class="min-w-0 flex-1">
    <span class="num block truncate text-base font-medium">
      {formatDateTimeExact(new Date(upload.attempted_at), i18n.locale, range.zone)}
      <span class="ml-1.5 text-sm font-normal text-muted-foreground">
        {formatBytes(upload.size_bytes, i18n.locale)}
      </span>
    </span>
    {#if detail}
      <span class="block truncate text-sm text-muted-foreground">{detail}</span>
    {/if}
  </span>
  <span class="shrink-0 text-sm">
    {upload.success ? m.upload_succeeded() : m.upload_failed()}
  </span>
</button>
