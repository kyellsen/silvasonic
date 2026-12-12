<script lang="ts">
// Settings. Every setting has one home here (web_interface_shell.md §6).
// This station comes first: its name, location and time zone
// (lib/settings/StationPanel.svelte, PATCH /station with If-Match).
// Language and appearance follow; the header of the wide shell only offers
// shortcuts to them, and the phone shell has them here alone. The network has
// a page of its own (/settings/network): NetworkManager keeps it, not
// GET /settings (ADR-0048). The station's own settings follow section by
// section (GET /settings, lib/settings/fields.ts): each writable section
// (`recording`, `storage`, `sync`, `birdnet`, `bats`, lib/settings/section-form.ts)
// can be edited inline via SettingsSectionForm (`PATCH /settings/{section}`)
// when the user has admin access (`auth.can("admin")`), and is shown read-only
// otherwise; invalid sections show their field problems and can be repaired
// through the same form.
import TriangleAlert from "@lucide/svelte/icons/triangle-exclamation-point";
import { onMount } from "svelte";
import { api, call, type Schemas } from "#lib/api/client.ts";
import { Query } from "#lib/api/query.svelte.ts";
import { auth } from "#lib/auth/session.svelte.ts";
import Facts from "#lib/components/Facts.svelte";
import PageHead from "#lib/components/PageHead.svelte";
import Panel from "#lib/components/Panel.svelte";
import QueryView from "#lib/components/QueryView.svelte";
import { buttonVariants } from "#lib/components/ui/button/index.ts";
import { i18n, LANGUAGE_NAMES, problemText } from "#lib/i18n/locale.svelte.ts";
import { m } from "#lib/paraglide/messages.js";
import { range } from "#lib/range/range.svelte.ts";
import { problemRows, settingsSections } from "#lib/settings/fields.ts";
import SettingsSectionForm from "#lib/settings/SettingsSectionForm.svelte";
import StationPanel from "#lib/settings/StationPanel.svelte";
import { isWritableSection, type WritableSection } from "#lib/settings/section-form.ts";
import { station } from "#lib/shell/station.svelte.ts";
import { theme } from "#lib/theme/theme.svelte.ts";
import type { ThemeChoice } from "#lib/theme/theme.ts";

const THEMES: { value: ThemeChoice; label: () => string }[] = [
  { value: "auto", label: () => m.theme_auto() },
  { value: "light", label: () => m.theme_light() },
  { value: "dark", label: () => m.theme_dark() },
];

const OPTION =
  "flex min-h-11 flex-1 items-center justify-center rounded-md px-3 text-base text-muted-foreground has-checked:bg-card has-checked:font-medium has-checked:text-foreground has-checked:shadow-sm has-focus-visible:outline-(length:--arbo-focus-width) has-focus-visible:outline-ring";

const settings = new Query<Schemas["Settings"]>();
let editing = $state<WritableSection | null>(null);

let writable = $derived(auth.can("admin"));

// A station known to have no time zone: the upload window counts in UTC then.
let zoneless = $derived(
  station.identity.state.kind === "ok" && station.identity.state.data.timezone === null,
);

function updateSection(name: WritableSection, next: Record<string, unknown>): void {
  const current = settings.data;
  if (!current) return;
  const { [name]: _fixed, ...remainingInvalid } = current.invalid_sections ?? {};
  const updated: Schemas["Settings"] = {
    ...current,
    [name]: next,
    invalid_sections: Object.keys(remainingInvalid).length > 0 ? remainingInvalid : undefined,
  };
  void settings.load(() =>
    Promise.resolve({
      kind: "ok" as const,
      data: updated,
      response: new Response(),
    }),
  );
}

// Read once on opening; individual sections fetch their own ETag when edited.
onMount(() => {
  void settings.load((signal) => call(api.GET("/settings", { signal })));
  return () => settings.abort();
});
</script>

<PageHead title={m.nav_settings()} />

<div class="grid max-w-3xl gap-3.5">
  <StationPanel />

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

  <Panel title={m.network_title()}>
    <p class="text-sm text-muted-foreground">{m.settings_network_text()}</p>
    <a
      href={range.href("/settings/network")}
      class="{buttonVariants({ variant: 'outline' })} mt-3"
      data-testid="settings-network"
    >
      {m.settings_network_link()}
    </a>
  </Panel>

  <Panel title={m.settings_station()}>
    {#if !writable}
      <p class="mb-4 text-sm text-muted-foreground" data-testid="settings-read-only">
        {m.settings_station_read_only()}
      </p>
    {/if}
    <QueryView state={settings.state} lines={8}>
      {#snippet children(data)}
        <div class="space-y-5" data-testid="station-settings">
          {#each settingsSections(data, i18n.locale, zoneless) as section (section.name)}
            <section data-section={section.name}>
              <div class="mb-1 flex items-center justify-between gap-2">
                <h3 class="text-sm font-medium">{section.title}</h3>
                {#if writable && isWritableSection(section.name) && editing !== section.name}
                  {@const sectionName = section.name}
                  <button
                    type="button"
                    class={buttonVariants({ variant: "outline", size: "sm" })}
                    onclick={() => (editing = sectionName)}
                    data-testid="settings-edit-{section.name}"
                  >
                    {m.settings_action_edit()}
                  </button>
                {/if}
              </div>
              {#if writable && isWritableSection(section.name) && editing === section.name}
                {@const sectionName = section.name}
                <SettingsSectionForm
                  section={sectionName}
                  {zoneless}
                  onupdated={(next) => updateSection(sectionName, next)}
                  onclose={() => (editing = null)}
                />
              {:else if section.problem}
                <!-- No live region: the page reads this once, nothing arrives later. -->
                <div class="flex items-start gap-3 rounded-lg bg-danger-soft px-3 py-2 text-sm" data-testid="settings-invalid">
                  <TriangleAlert class="mt-0.5 size-4 shrink-0 text-danger-text" aria-hidden="true" />
                  <div class="min-w-0">
                    <p class="text-danger-text">{problemText(section.problem)}</p>
                    <p class="text-muted-foreground">{m.settings_invalid_text()}</p>
                    <Facts rows={problemRows(section.name, section.problem)} />
                  </div>
                </div>
              {:else}
                <Facts rows={section.rows} />
              {/if}
            </section>
          {/each}
        </div>
      {/snippet}
    </QueryView>
  </Panel>
</div>
