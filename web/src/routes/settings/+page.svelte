<script lang="ts">
// Settings. Every setting has one home here (web_interface_shell.md §6):
// language and appearance are the first two; the header of the wide shell
// only offers shortcuts to them, and the phone shell has them here alone.
// The station's own settings join once the API takes writes.
import SlidersHorizontal from "@lucide/svelte/icons/sliders-horizontal";
import EmptyState from "#lib/components/EmptyState.svelte";
import PageHead from "#lib/components/PageHead.svelte";
import Panel from "#lib/components/Panel.svelte";
import { i18n, LANGUAGE_NAMES } from "#lib/i18n/locale.svelte.ts";
import { m } from "#lib/paraglide/messages.js";
import { theme } from "#lib/theme/theme.svelte.ts";
import type { ThemeChoice } from "#lib/theme/theme.ts";

const THEMES: { value: ThemeChoice; label: () => string }[] = [
  { value: "auto", label: () => m.theme_auto() },
  { value: "light", label: () => m.theme_light() },
  { value: "dark", label: () => m.theme_dark() },
];

const OPTION =
  "flex min-h-11 flex-1 items-center justify-center rounded-md px-3 text-base text-muted-foreground has-checked:bg-card has-checked:font-medium has-checked:text-foreground has-checked:shadow-sm has-focus-visible:outline-(length:--arbo-focus-width) has-focus-visible:outline-ring";
</script>

<PageHead title={m.nav_settings()} />

<div class="grid max-w-3xl gap-3.5">
  <Panel title={m.settings_appearance()}>
    <div class="space-y-4">
      <fieldset>
        <legend class="mb-1.5 text-sm text-muted-foreground">{m.shell_language_menu_label()}</legend>
        <div class="flex gap-1 rounded-lg bg-muted p-1">
          {#each i18n.locales as locale (locale)}
            <label class={OPTION} lang={locale}>
              <input
                type="radio"
                name="language"
                class="sr-only"
                value={locale}
                checked={i18n.locale === locale}
                onchange={() => i18n.choose(locale)}
              />
              {LANGUAGE_NAMES[locale]()}
            </label>
          {/each}
        </div>
      </fieldset>
      <fieldset>
        <legend class="mb-1.5 text-sm text-muted-foreground">{m.settings_theme()}</legend>
        <div class="flex gap-1 rounded-lg bg-muted p-1">
          {#each THEMES as option (option.value)}
            <label class={OPTION}>
              <input
                type="radio"
                name="theme"
                class="sr-only"
                value={option.value}
                checked={theme.choice === option.value}
                onchange={() => theme.choose(option.value)}
              />
              {option.label()}
            </label>
          {/each}
        </div>
        <p class="mt-1.5 text-sm text-muted-foreground">{m.settings_theme_note()}</p>
      </fieldset>
    </div>
  </Panel>
  <EmptyState
    kind="unavailable"
    icon={SlidersHorizontal}
    title={m.settings_station_title()}
    text={m.settings_station_text()}
  />
</div>
