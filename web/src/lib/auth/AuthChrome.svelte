<script lang="ts">
// Shared centered chrome for standalone authentication pages (`/setup`, `/login`):
// Silvasonic mark, language switcher and theme toggle, without starting the
// station shell or polling protected endpoints.
import AudioLines from "@lucide/svelte/icons/audio-lines";
import Moon from "@lucide/svelte/icons/moon";
import Sun from "@lucide/svelte/icons/sun";
import type { Snippet } from "svelte";
import { Button } from "#lib/components/ui/button/index.ts";
import { i18n } from "#lib/i18n/locale.svelte.ts";
import { m } from "#lib/paraglide/messages.js";
import LanguageMenu from "#lib/shell/LanguageMenu.svelte";
import { theme } from "#lib/theme/theme.svelte.ts";

let {
  title,
  heading,
  subtitle,
  children,
}: {
  title: string;
  heading: string;
  subtitle: string;
  children: Snippet;
} = $props();
</script>

<svelte:head>
  <title>{title} · Silvasonic</title>
</svelte:head>

{#key i18n.locale}
  <div class="flex min-h-dvh flex-col bg-background" data-area="silvasonic-station">
    <header class="flex h-14 items-center justify-between border-b bg-card px-4">
      <div class="flex items-center gap-2">
        <span class="flex size-9 items-center justify-center rounded-lg bg-area-soft text-area-text">
          <AudioLines class="size-5" aria-hidden="true" />
        </span>
        <span class="text-base font-semibold">Silvasonic</span>
      </div>
      <div class="flex items-center gap-1">
        <LanguageMenu />
        <Button
          variant="ghost"
          size="icon"
          aria-label={theme.scheme === "dark" ? m.theme_to_light() : m.theme_to_dark()}
          onclick={() => theme.toggle()}
          data-testid="theme-toggle"
        >
          {#if theme.scheme === "dark"}<Sun aria-hidden="true" />{:else}<Moon aria-hidden="true" />{/if}
        </Button>
      </div>
    </header>

    <main class="flex flex-1 items-center justify-center px-4 py-10">
      <div class="w-full max-w-md rounded-xl border bg-card p-6 shadow-sm">
        <h1 class="text-xl font-semibold tracking-tight">{heading}</h1>
        <p class="mt-1.5 text-sm text-muted-foreground">{subtitle}</p>
        <div class="mt-6">
          {@render children()}
        </div>
      </div>
    </main>
  </div>
{/key}
