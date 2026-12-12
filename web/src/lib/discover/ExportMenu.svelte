<script lang="ts">
// Shared detection export menu (Discover, species page, recording page): one
// link per file format downloading the detections of the host page's list
// (`lib/discover/export.ts`). The station streams the file and the browser
// saves it as it arrives. A selection larger than the station exports in one
// file is refused, and a link cannot show why: the note under the links says
// so beforehand.
import Download from "@lucide/svelte/icons/download";
import { buttonVariants } from "#lib/components/ui/button/index.ts";
import * as DropdownMenu from "#lib/components/ui/dropdown-menu/index.ts";
import { i18n } from "#lib/i18n/locale.svelte.ts";
import { m } from "#lib/paraglide/messages.js";
import { range } from "#lib/range/range.svelte.ts";
import { discoverCategories } from "./categories.svelte.ts";
import {
  discoverListFilter,
  EXPORT_FORMATS,
  type ExportFormat,
  type ExportScope,
  exportHref,
  exportQueryFor,
} from "./export.ts";
import type { Filters } from "./filters.ts";

type ExportMenuProps = (
  | {
      /** Discover's page filters, combined with the active time range and categories. */
      filters: Filters;
      query?: undefined;
    }
  | {
      /** Pre-built filter query matching the host page's `GET /detections` list. */
      query: ExportScope;
      filters?: undefined;
    }
) & {
  /** Heading inside the menu explaining which detections are exported. */
  note?: string;
  /** Test identifier prefix; format links append `-csv` and `-ndjson`. */
  testid?: string;
};

let menuProps: ExportMenuProps = $props();

const limitId = $props.id();

const FORMAT_LABELS: Record<ExportFormat, () => string> = {
  csv: () => m.discover_export_csv(),
  ndjson: () => m.discover_export_ndjson(),
};

let testid = $derived(menuProps.testid ?? "discover-export");
let heading = $derived(menuProps.note ?? m.discover_export_note());
let scope = $derived<ExportScope>(
  menuProps.query ?? discoverListFilter(menuProps.filters, range.window, discoverCategories.items),
);
</script>

<DropdownMenu.Root>
  <DropdownMenu.Trigger
    class={buttonVariants({ variant: "outline", size: "sm" })}
    data-testid={testid}
  >
    <Download aria-hidden="true" />
    {m.discover_export()}
  </DropdownMenu.Trigger>
  <DropdownMenu.Content align="end" class="w-72">
    <DropdownMenu.Group>
      <DropdownMenu.GroupHeading class="font-normal">
        {heading}
      </DropdownMenu.GroupHeading>
      {#each EXPORT_FORMATS as format (format)}
        <DropdownMenu.Item>
          {#snippet child({ props })}
            <a
              {...props}
              href={exportHref(exportQueryFor(format, scope, i18n.locale))}
              download=""
              aria-describedby={limitId}
              data-testid={`${testid}-${format}`}
            >
              {FORMAT_LABELS[format]()}
            </a>
          {/snippet}
        </DropdownMenu.Item>
      {/each}
    </DropdownMenu.Group>
    <DropdownMenu.Separator />
    <p id={limitId} class="px-1.5 py-1 text-xs text-muted-foreground">
      {m.discover_export_limit()}
    </p>
  </DropdownMenu.Content>
</DropdownMenu.Root>
