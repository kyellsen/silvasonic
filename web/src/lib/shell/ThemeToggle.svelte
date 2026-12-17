<script lang="ts">
// The header's theme button (web_interface_shell.md §2, §6): one click flips
// between light and dark; returning to the device's scheme restores automatic.
import Moon from "@lucide/svelte/icons/moon";
import Sun from "@lucide/svelte/icons/sun";
import { Button } from "#lib/components/ui/button/index.ts";
import { m } from "#lib/paraglide/messages.js";
import { theme } from "#lib/theme/theme.svelte.ts";
</script>

<Button
  variant="ghost"
  size="icon"
  aria-label={theme.scheme === "dark" ? m.theme_to_light() : m.theme_to_dark()}
  onclick={() => theme.toggle()}
  data-testid="theme-toggle"
>
  {#if theme.scheme === "dark"}<Sun aria-hidden="true" />{:else}<Moon aria-hidden="true" />{/if}
</Button>
