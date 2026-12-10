<script lang="ts">
// The command palette (web_interface_shell.md §2, `Ctrl+K`): pages,
// microphones and actions, found by typing. Species join it with Discover.
import Search from "@lucide/svelte/icons/search";
import { Command, Dialog } from "bits-ui";
import { auth } from "#lib/auth/session.svelte.ts";
import { i18n, LANGUAGE_NAMES } from "#lib/i18n/locale.svelte.ts";
import { m } from "#lib/paraglide/messages.js";
import { range } from "#lib/range/range.svelte.ts";
import { theme } from "#lib/theme/theme.svelte.ts";
import { goto } from "$app/navigation";
import { MORE_ENTRIES, NAV_GROUPS, visible } from "./nav.ts";
import { overlays } from "./overlays.svelte.ts";
import { selection } from "./selection.svelte.ts";
import { station } from "./station.svelte.ts";

let pages = $derived(
  visible(
    NAV_GROUPS.flatMap((group) => group.entries),
    (capability) => station.has(capability),
    auth.role,
  ),
);
let microphones = $derived(station.microphones.data?.items ?? []);

function run(action: () => void): void {
  overlays.palette = false;
  action();
}

const ITEM =
  "flex min-h-11 cursor-default items-center gap-3 rounded-md px-3 text-base outline-hidden select-none data-selected:bg-accent [&_svg]:size-4 [&_svg]:shrink-0 [&_svg]:text-muted-foreground";
const HEADING = "px-3 pt-3 pb-1 text-xs font-medium text-muted-foreground";
</script>

<Dialog.Root bind:open={overlays.palette}>
  <Dialog.Portal>
    <Dialog.Overlay class="fixed inset-0 z-40 bg-foreground/30" />
    <Dialog.Content
      class="fixed top-[12vh] left-1/2 z-50 w-[min(36rem,calc(100vw-2rem))] -translate-x-1/2 overflow-hidden rounded-xl bg-popover text-popover-foreground shadow-lg ring-1 ring-foreground/10"
      data-testid="command-palette"
    >
      <Dialog.Title class="sr-only">{m.search_title()}</Dialog.Title>
      <Command.Root label={m.search_title()} loop>
        <div class="flex items-center gap-3 border-b px-4">
          <Search class="size-4 shrink-0 text-muted-foreground" aria-hidden="true" />
          <Command.Input
            placeholder={m.search_placeholder()}
            class="h-12 w-full bg-transparent text-base outline-hidden placeholder:text-muted-foreground"
          />
        </div>
        <Command.List class="max-h-[60vh] overflow-y-auto p-1">
          <Command.Empty class="px-3 py-6 text-center text-sm text-muted-foreground">
            {m.search_nothing()}
          </Command.Empty>
          <Command.Group>
            <Command.GroupHeading class={HEADING}>{m.search_pages()}</Command.GroupHeading>
            <Command.GroupItems>
              {#each [...pages, ...visible(MORE_ENTRIES.filter((e) => !pages.includes(e)), (capability) => station.has(capability), auth.role)] as entry (entry.id)}
                <Command.Item
                  value={entry.label()}
                  class={ITEM}
                  onSelect={() => run(() => void goto(range.href(entry.path)))}
                >
                  <entry.icon aria-hidden="true" />{entry.label()}
                </Command.Item>
              {/each}
            </Command.GroupItems>
          </Command.Group>
          {#if microphones.length > 0}
            <Command.Group>
              <Command.GroupHeading class={HEADING}>{m.search_microphones()}</Command.GroupHeading>
              <Command.GroupItems>
                {#each microphones as microphone (microphone.id)}
                  <Command.Item
                    value={`${microphone.name} ${microphone.model}`}
                    class={ITEM}
                    onSelect={() =>
                      run(() => {
                        void goto(range.href("/station")).then(() => {
                          if (selection.key !== `microphone:${microphone.id}`) {
                            selection.select({ kind: "microphone", microphone });
                          }
                        });
                      })}
                  >
                    {microphone.name}
                    <span class="text-sm text-muted-foreground">{microphone.model}</span>
                  </Command.Item>
                {/each}
              </Command.GroupItems>
            </Command.Group>
          {/if}
          <Command.Group>
            <Command.GroupHeading class={HEADING}>{m.search_actions()}</Command.GroupHeading>
            <Command.GroupItems>
              <Command.Item
                value={theme.scheme === "dark" ? m.theme_to_light() : m.theme_to_dark()}
                class={ITEM}
                onSelect={() => run(() => theme.toggle())}
              >
                {theme.scheme === "dark" ? m.theme_to_light() : m.theme_to_dark()}
              </Command.Item>
              {#each i18n.locales.filter((locale) => locale !== i18n.locale) as locale (locale)}
                <Command.Item
                  value={`${m.shell_language_menu_label()} ${LANGUAGE_NAMES[locale]()}`}
                  class={ITEM}
                  onSelect={() => run(() => i18n.choose(locale))}
                >
                  {m.shell_language_menu_label()}: <span lang={locale}>{LANGUAGE_NAMES[locale]()}</span>
                </Command.Item>
              {/each}
            </Command.GroupItems>
          </Command.Group>
        </Command.List>
      </Command.Root>
    </Dialog.Content>
  </Dialog.Portal>
</Dialog.Root>
