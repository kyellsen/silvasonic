<script lang="ts">
// A place of the navigation whose page is not built yet: it says so, and in
// which step of the roadmap it comes, instead of showing an empty frame.
import Hammer from "@lucide/svelte/icons/hammer";
import { m } from "#lib/paraglide/messages.js";
import EmptyState from "./EmptyState.svelte";
import PageHead from "./PageHead.svelte";

let { title, text }: { title: string; text: string } = $props();
</script>

<PageHead {title} />
<div class="max-w-xl" data-testid="coming-page">
  <EmptyState kind="unavailable" icon={Hammer} title={m.coming_title()} {text} />
</div>
