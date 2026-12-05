<script lang="ts">
// The not-found page, with a link home. Any other error of a page shows its
// status.

import { Button } from "#lib/components/ui/button/index.ts";
import { m } from "#lib/paraglide/messages.js";
import { range } from "#lib/range/range.svelte.ts";
import { page } from "$app/state";
</script>

<div class="max-w-xl space-y-4">
  <h1 class="text-[1.75rem] font-semibold">
    {page.status === 404 ? m.error_page_not_found() : m.error_page_failed()}
  </h1>
  <p class="num text-muted-foreground">HTTP {page.status}</p>
  <Button href={range.href("/")}>{m.error_page_home()}</Button>
</div>
