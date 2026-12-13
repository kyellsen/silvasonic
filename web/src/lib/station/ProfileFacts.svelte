<script lang="ts">
// Renders a microphone profile's facts from `GET /microphone-profiles`:
// description, origin (built-in vs. custom), usage, and audio, processing
// and stream settings with units. When the profile is no longer in the list,
// displays its slug and states that the profile is unknown.
import type { Schemas } from "#lib/api/client.ts";
import Facts from "#lib/components/Facts.svelte";
import { i18n } from "#lib/i18n/locale.svelte.ts";
import { m } from "#lib/paraglide/messages.js";
import { profileFactSections } from "./profile-facts.ts";

let {
  slug,
  profile,
}: {
  /** Profile slug, always shown even when the profile is no longer in the list. */
  slug: string;
  /** Profile object from `GET /microphone-profiles`, or null when missing. */
  profile: Schemas["MicrophoneProfile"] | null;
} = $props();

let sections = $derived(profile ? profileFactSections(profile, i18n.locale) : null);
</script>

{#if profile === null || sections === null}
  <div class="space-y-2" data-testid="profile-facts" data-profile-state="unknown">
    <Facts rows={[{ key: "slug", term: m.microphone_profile(), value: slug, mono: true }]} />
    <p
      class="rounded-lg bg-warning-soft px-3 py-2 text-sm text-warning-text"
      role="status"
      data-testid="profile-unknown"
    >
      {m.sd_profile_unknown()}
    </p>
  </div>
{:else}
  <div class="space-y-3" data-testid="profile-facts" data-profile-state="known">
    <div>
      <p class="text-sm font-medium" data-testid="profile-name">{profile.name}</p>
      {#if profile.description}
        <p class="mt-0.5 text-sm text-muted-foreground" data-testid="profile-description">
          {profile.description}
        </p>
      {/if}
    </div>

    <Facts rows={sections.summary} />

    <div>
      <h5 class="mb-0.5 text-xs font-medium text-muted-foreground">{m.sd_profile_audio()}</h5>
      <Facts rows={sections.audio} />
    </div>

    {#if sections.processing.length > 0}
      <div>
        <h5 class="mb-0.5 text-xs font-medium text-muted-foreground">
          {m.sd_profile_processing()}
        </h5>
        <Facts rows={sections.processing} />
      </div>
    {/if}

    {#if sections.stream.length > 0}
      <div>
        <h5 class="mb-0.5 text-xs font-medium text-muted-foreground">{m.sd_profile_stream()}</h5>
        <Facts rows={sections.stream} />
      </div>
    {/if}
  </div>
{/if}
