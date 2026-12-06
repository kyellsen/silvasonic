<script lang="ts">
// The export of Discover: a menu with one link per file format. Each link
// downloads the detections of the time range with the page's filters
// (lib/discover/export.ts); the station streams the file and the browser
// saves it as it arrives.
import Download from "@lucide/svelte/icons/download";
import { buttonVariants } from "#lib/components/ui/button/index.ts";
import * as DropdownMenu from "#lib/components/ui/dropdown-menu/index.ts";
import { i18n } from "#lib/i18n/locale.svelte.ts";
import { m } from "#lib/paraglide/messages.js";
import { range } from "#lib/range/range.svelte.ts";
import { EXPORT_FORMATS, type ExportFormat, exportHref, exportQuery } from "./export.ts";
import type { Filters } from "./filters.ts";

let { filters }: { filters: Filters } = $props();

const FORMAT_LABELS: Record<ExportFormat, () => string> = {
  csv: () => m.discover_export_csv(),
  ndjson: () => m.discover_export_ndjson(),
};
</script>

<DropdownMenu.Root>
  <DropdownMenu.Trigger
    class={buttonVariants({ variant: "outline", size: "sm" })}
    data-testid="discover-export"
  >
    <Download aria-hidden="true" />
    {m.discover_export()}
  </DropdownMenu.Trigger>
  <DropdownMenu.Content align="end" class="w-72">
    <DropdownMenu.Label class="text-xs font-normal text-muted-foreground">
      {m.discover_export_note()}
    </DropdownMenu.Label>
    {#each EXPORT_FORMATS as format (format)}
      <DropdownMenu.Item>
        {#snippet child({ props })}
          <a
            {...props}
            href={exportHref(exportQuery(format, filters, range.window, i18n.locale))}
            download
            data-testid={`discover-export-${format}`}
          >
            {FORMAT_LABELS[format]()}
          </a>
        {/snippet}
      </DropdownMenu.Item>
    {/each}
  </DropdownMenu.Content>
</DropdownMenu.Root>
