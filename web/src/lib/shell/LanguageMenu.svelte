<script lang="ts">
// The language shortcut of the wide shell's header (web_interface_shell.md
// §6). Its home is Settings › Language and appearance.
import Globe from "@lucide/svelte/icons/globe";
import { buttonVariants } from "#lib/components/ui/button/index.ts";
import * as DropdownMenu from "#lib/components/ui/dropdown-menu/index.ts";
import { i18n, LANGUAGE_NAMES } from "#lib/i18n/locale.svelte.ts";
import { m } from "#lib/paraglide/messages.js";
import { isLocale } from "#lib/paraglide/runtime.js";
</script>

<DropdownMenu.Root>
  <DropdownMenu.Trigger
    class={buttonVariants({ variant: "ghost", class: "px-2.5" })}
    aria-label={`${m.shell_language_menu_label()}: ${LANGUAGE_NAMES[i18n.locale]()}`}
  >
    <Globe aria-hidden="true" />
    <span class="uppercase">{i18n.locale}</span>
  </DropdownMenu.Trigger>
  <DropdownMenu.Content align="end" class="w-48">
    <DropdownMenu.Label>{m.shell_language_menu_label()}</DropdownMenu.Label>
    <DropdownMenu.RadioGroup
      value={i18n.locale}
      onValueChange={(value) => {
        if (isLocale(value)) i18n.choose(value);
      }}
    >
      {#each i18n.locales as locale (locale)}
        <DropdownMenu.RadioItem value={locale} lang={locale}>
          {LANGUAGE_NAMES[locale]()}
        </DropdownMenu.RadioItem>
      {/each}
    </DropdownMenu.RadioGroup>
  </DropdownMenu.Content>
</DropdownMenu.Root>
