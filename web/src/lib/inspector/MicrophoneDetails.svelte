<script lang="ts">
// A microphone in the inspector (web_interface_shell.md §4): state, level,
// profile, restarts, and what the station read from the device. Its settings
// join once the API takes writes (`PATCH /microphones/{id}`). It shows the
// microphone as the newest list has it, and its state as last reported while
// the list could not be read again (under the list's quiet line), or while
// the list has it no longer (with a note): an old green is never shown.
import ChevronRight from "@lucide/svelte/icons/chevron-right";
import { untrack } from "svelte";
import { api, call, type Schemas } from "#lib/api/client.ts";
import { Query } from "#lib/api/query.svelte.ts";
import { auth } from "#lib/auth/session.svelte.ts";
import Facts from "#lib/components/Facts.svelte";
import SelectField from "#lib/components/SelectField.svelte";
import StaleLine from "#lib/components/StaleLine.svelte";
import StateDot from "#lib/components/StateDot.svelte";
import { formatDuration, formatSampleRate } from "#lib/format/duration.ts";
import { formatNumber } from "#lib/format/number.ts";
import { formatDateTime } from "#lib/format/time.ts";
import { i18n } from "#lib/i18n/locale.svelte.ts";
import {
  connectionLabel,
  enrollmentLabel,
  recordingStateLabel,
  recordingTone,
  reportedLabel,
} from "#lib/labels.ts";
import { m } from "#lib/paraglide/messages.js";
import { range } from "#lib/range/range.svelte.ts";
import { station } from "#lib/shell/station.svelte.ts";
import MicrophoneForm from "#lib/station/MicrophoneForm.svelte";
import ProfileFacts from "#lib/station/ProfileFacts.svelte";
import { findProfile } from "#lib/station/profile-facts.ts";

let {
  microphone: selected,
  focusEdit,
}: {
  microphone: Schemas["Microphone"];
  /** Non-zero token incremented when opened via the card's Edit action; focuses the inspector form. */
  focusEdit?: number;
} = $props();

/** The microphone in the newest list, or null where the list has it no longer. */
let listed = $derived(
  station.microphones.data?.items.find((item) => item.id === selected.id) ?? null,
);
/** The last version of the selected microphone seen in a list. */
let seen: Schemas["Microphone"] | null = null;
/** As the newest list has it; as last seen where it no longer does. */
let microphone = $derived.by(() => {
  if (seen === null || seen.id !== selected.id) seen = selected;
  if (listed) seen = listed;
  return seen;
});
let stale = $derived(station.microphones.stale);
let past = $derived(stale !== null || listed === null);
let activity = $derived(microphone.recording);
let capture = $derived(microphone.capture ?? null);
let writable = $derived(auth.can("operator"));

const profilesQuery = new Query<Schemas["MicrophoneProfilePage"]>();
let browseProfiles = $state(false);
let inspectedSlug = $state("");

// Read the profiles list for the selected microphone, and refresh when its
// assigned profile changes so `in_use` reflects saved edits.
$effect(() => {
  void selected.id;
  untrack(() => {
    browseProfiles = false;
    inspectedSlug = "";
  });
});

$effect(() => {
  void microphone.id;
  void microphone.profile_slug;
  untrack(() => {
    void profilesQuery.load((signal) => call(api.GET("/microphone-profiles", { signal })));
  });
  return () => profilesQuery.abort();
});

let profiles = $derived(profilesQuery.state.kind === "ok" ? profilesQuery.state.data.items : null);
let assignedProfile = $derived(
  profiles !== null && microphone.profile_slug
    ? findProfile(profiles, microphone.profile_slug)
    : null,
);
let profileBrowserOptions = $derived(
  (profiles ?? []).map((p) => ({
    value: p.slug,
    label: p.name === p.slug ? p.slug : `${p.name} (${p.slug})`,
  })),
);

$effect(() => {
  const list = profiles;
  const current = microphone.profile_slug;
  if (!list || list.length === 0) return;
  untrack(() => {
    if (inspectedSlug && list.some((p) => p.slug === inspectedSlug)) return;
    if (current && list.some((p) => p.slug === current)) {
      inspectedSlug = current;
      return;
    }
    inspectedSlug = list[0]?.slug ?? "";
  });
});

let inspectedProfile = $derived(
  profiles !== null && inspectedSlug ? findProfile(profiles, inspectedSlug) : null,
);

function time(value: string | null | undefined): string | null {
  return value ? formatDateTime(new Date(value), i18n.locale, range.zone) : null;
}
</script>

<div class="space-y-4" data-testid="microphone-details">
  {#if stale || listed === null}
    <div>
      {#if stale}<StaleLine {stale} />{/if}
      {#if listed === null}
        <p class="text-xs text-muted-foreground" role="status" data-testid="not-listed">
          {m.state_not_listed()}
        </p>
      {/if}
    </div>
  {/if}
  <div>
    <h3 class="text-xl font-semibold">{microphone.name}</h3>
    <p class="text-muted-foreground">{microphone.model}</p>
  </div>

  <p class="flex items-center gap-2 text-base">
    <StateDot tone={past || activity.state === "unknown" ? "unknown" : recordingTone(activity)} />
    {reportedLabel(recordingStateLabel(activity.state), past)}
  </p>
  {#if activity.failure_reason}
    <p class="rounded-lg bg-danger-soft px-3 py-2 text-sm text-danger-text">
      {activity.failure_reason}
    </p>
  {/if}

  <Facts
    rows={[
      { term: m.microphone_switched(), value: microphone.enabled ? m.switch_on() : m.switch_off() },
      { term: m.microphone_connection(), value: connectionLabel(microphone.connection_state) },
      { term: m.microphone_enrollment(), value: enrollmentLabel(microphone.enrollment_state) },
      { term: m.microphone_last_segment(), value: time(activity.last_segment_at) },
      {
        term: m.microphone_level(),
        value:
          activity.level_dbfs === null || activity.level_dbfs === undefined
            ? null
            : `${formatNumber(activity.level_dbfs, i18n.locale, 1)} dBFS`,
      },
      {
        term: m.microphone_restarts(),
        value:
          activity.restart_count === undefined
            ? null
            : activity.restart_limit === undefined
              ? String(activity.restart_count)
              : m.count_of({
                  count: String(activity.restart_count),
                  total: String(activity.restart_limit),
                }),
      },
    ]}
  />

  {#if writable && listed !== null}
    <MicrophoneForm microphoneId={microphone.id} focusRequest={focusEdit} />
    {#if profiles !== null && profiles.length > 0}
      <div>
        <button
          type="button"
          class="flex min-h-9 w-full items-center gap-1.5 rounded-md px-1 text-left text-sm text-muted-foreground hover:text-foreground"
          aria-expanded={browseProfiles}
          aria-controls="profile-browser-panel"
          onclick={() => (browseProfiles = !browseProfiles)}
          data-testid="profile-browser-toggle"
        >
          <ChevronRight
            class="size-4 shrink-0 transition-transform {browseProfiles ? 'rotate-90' : ''}"
            aria-hidden="true"
          />
          <span>{m.sd_profile_browse_toggle()}</span>
        </button>
        {#if browseProfiles}
          <div
            id="profile-browser-panel"
            class="mt-2 space-y-3 rounded-lg border border-border bg-muted/20 p-3.5"
            data-testid="profile-browser"
          >
            <SelectField
              label={m.sd_profile_browse_label()}
              value={inspectedSlug}
              options={profileBrowserOptions}
              onchange={(value) => (inspectedSlug = value)}
              testid="profile-browser-select"
            />
            {#if inspectedSlug}
              <ProfileFacts slug={inspectedSlug} profile={inspectedProfile} />
            {/if}
          </div>
        {/if}
      </div>
    {/if}
  {/if}

  <section data-testid="microphone-capture-section">
    <h4 class="mb-1 text-sm font-medium">{m.microphone_capture()}</h4>
    {#if microphone.profile_slug && profiles !== null}
      <ProfileFacts slug={microphone.profile_slug} profile={assignedProfile} />
      {#if assignedProfile === null && capture !== null}
        <div class="mt-2">
          <Facts
            rows={[
              {
                term: m.microphone_sample_rate(),
                value: formatSampleRate(capture.sample_rate_hz, i18n.locale),
              },
              { term: m.microphone_channels(), value: String(capture.channels) },
              { term: m.microphone_format(), value: capture.sample_format, mono: true },
              {
                term: m.microphone_segment(),
                value: formatDuration(capture.segment_duration_s, i18n.locale),
              },
              {
                term: m.microphone_gain(),
                value:
                  capture.gain_db === undefined
                    ? null
                    : `${formatNumber(capture.gain_db, i18n.locale, 1)}\u00a0dB`,
              },
            ]}
          />
        </div>
      {/if}
    {:else}
      <Facts
        rows={[
          { term: m.microphone_profile(), value: microphone.profile_slug, mono: true },
          {
            term: m.microphone_sample_rate(),
            value: capture ? formatSampleRate(capture.sample_rate_hz, i18n.locale) : null,
          },
          { term: m.microphone_channels(), value: capture ? String(capture.channels) : null },
          { term: m.microphone_format(), value: capture?.sample_format, mono: true },
          {
            term: m.microphone_segment(),
            value: capture ? formatDuration(capture.segment_duration_s, i18n.locale) : null,
          },
          {
            term: m.microphone_gain(),
            value:
              capture?.gain_db === undefined
                ? null
                : `${formatNumber(capture.gain_db, i18n.locale, 1)}\u00a0dB`,
          },
        ]}
      />
    {/if}
  </section>

  <section>
    <h4 class="mb-1 text-sm font-medium">{m.microphone_device()}</h4>
    <Facts
      rows={[
        { term: m.microphone_hardware_id(), value: microphone.hardware_id, mono: true },
        { term: m.microphone_serial(), value: microphone.serial_number, mono: true },
        { term: m.microphone_first_seen(), value: time(microphone.first_seen_at) },
        { term: m.microphone_last_seen(), value: time(microphone.last_seen_at) },
      ]}
    />
  </section>
</div>
