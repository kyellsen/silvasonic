// Turns a `MicrophoneProfile` from `GET /microphone-profiles` into labelled
// fact rows with units for `ProfileFacts.svelte`.
import type { Schemas } from "#lib/api/client.ts";
import { formatDuration, formatSampleRate } from "#lib/format/duration.ts";
import { formatNumber } from "#lib/format/number.ts";
import { m } from "#lib/paraglide/messages.js";

/** One fact row for `Facts.svelte`. */
export interface ProfileFactRow {
  key: string;
  term: string;
  value: string;
  mono?: boolean;
}

/** Grouped fact rows for one microphone profile. */
export interface ProfileFactSections {
  summary: ProfileFactRow[];
  audio: ProfileFactRow[];
  processing: ProfileFactRow[];
  stream: ProfileFactRow[];
}

/** Which profile slug the microphone inspector currently displays. */
export interface InspectedProfileChoice {
  /** Active profile slug to display, or empty string when none is chosen. */
  slug: string;
  /** True when the form's current selection differs from the microphone's saved profile. */
  previewing: boolean;
}

/**
 * Resolves which profile slug the microphone inspector displays: when the form
 * is shown and has reported a selection, follow it; otherwise show the
 * microphone's saved `profile_slug`.
 */
export function inspectedProfileChoice(
  assignedSlug: string | null | undefined,
  formSlug: string | null,
  editable: boolean,
): InspectedProfileChoice {
  const saved = assignedSlug ?? "";
  if (!editable || formSlug === null) {
    return { slug: saved, previewing: false };
  }
  return { slug: formSlug, previewing: formSlug !== saved };
}

/** Finds a profile by slug in the list returned by `GET /microphone-profiles`. */
export function findProfile(
  profiles: readonly Schemas["MicrophoneProfile"][],
  slug: string | null | undefined,
): Schemas["MicrophoneProfile"] | null {
  if (!slug) return null;
  return profiles.find((profile) => profile.slug === slug) ?? null;
}

function formatFrequency(hz: number, locale: string): string {
  if (hz >= 1000) return formatSampleRate(hz, locale);
  const digits = Number.isInteger(hz) ? 0 : 1;
  return `${formatNumber(hz, locale, digits)}\u00a0Hz`;
}

function formatUsbMatch(
  match: NonNullable<Schemas["MicrophoneProfile"]["audio"]["match"]>,
): string | null {
  const vendor = match.usb_vendor_id?.trim() || null;
  const product = match.usb_product_id?.trim() || null;
  if (vendor && product) return `${vendor}:${product}`;
  return vendor ?? product;
}

/** Builds grouped, localized fact rows with units for one microphone profile. */
export function profileFactSections(
  profile: Schemas["MicrophoneProfile"],
  locale: string,
): ProfileFactSections {
  const summary: ProfileFactRow[] = [
    { key: "slug", term: m.sd_profile_slug(), value: profile.slug, mono: true },
  ];

  const hardware = [profile.manufacturer, profile.model].filter(Boolean).join(" ").trim();
  if (hardware) {
    summary.push({ key: "hardware", term: m.sd_profile_hardware(), value: hardware });
  }
  if (profile.built_in !== undefined) {
    summary.push({
      key: "origin",
      term: m.sd_profile_origin(),
      value: profile.built_in ? m.sd_profile_built_in() : m.sd_profile_custom(),
    });
  }
  if (profile.in_use !== undefined) {
    summary.push({
      key: "usage",
      term: m.sd_profile_usage(),
      value: profile.in_use ? m.sd_profile_in_use() : m.sd_profile_not_in_use(),
    });
  }

  const audio: ProfileFactRow[] = [
    {
      key: "sample_rate_hz",
      term: m.microphone_sample_rate(),
      value: formatFrequency(profile.audio.sample_rate_hz, locale),
    },
    {
      key: "channels",
      term: m.microphone_channels(),
      value: formatNumber(profile.audio.channels, locale),
    },
  ];
  if (profile.audio.capture_channels !== null && profile.audio.capture_channels !== undefined) {
    audio.push({
      key: "capture_channels",
      term: m.sd_profile_capture_channels(),
      value: formatNumber(profile.audio.capture_channels, locale),
    });
  }
  audio.push({
    key: "sample_format",
    term: m.microphone_format(),
    value: profile.audio.sample_format,
    mono: true,
  });
  if (profile.audio.match) {
    const usb = formatUsbMatch(profile.audio.match);
    if (usb) {
      audio.push({
        key: "usb_match",
        term: m.sd_profile_usb_match(),
        value: usb,
        mono: true,
      });
    }
    const alsa = profile.audio.match.alsa_name_contains?.trim();
    if (alsa) {
      audio.push({
        key: "alsa_match",
        term: m.sd_profile_alsa_match(),
        value: alsa,
        mono: true,
      });
    }
  }

  const processing: ProfileFactRow[] = [];
  if (profile.processing) {
    processing.push(
      {
        key: "gain_db",
        term: m.microphone_gain(),
        value: `${formatNumber(profile.processing.gain_db, locale, 1)}\u00a0dB`,
      },
      {
        key: "chunk_frames",
        term: m.sd_profile_chunk_frames(),
        value: m.sd_profile_frames({
          count: formatNumber(profile.processing.chunk_frames, locale),
        }),
      },
      {
        key: "highpass_filter_hz",
        term: m.sd_profile_highpass(),
        value:
          profile.processing.highpass_filter_hz === null ||
          profile.processing.highpass_filter_hz === undefined
            ? m.switch_off()
            : formatFrequency(profile.processing.highpass_filter_hz, locale),
      },
    );
  }

  const stream: ProfileFactRow[] = [];
  if (profile.stream) {
    stream.push(
      {
        key: "segment_duration_s",
        term: m.microphone_segment(),
        value: formatDuration(profile.stream.segment_duration_s, locale),
      },
      {
        key: "format",
        term: m.sd_profile_stream_format(),
        value: profile.stream.format.toUpperCase(),
        mono: true,
      },
      {
        key: "raw_enabled",
        term: m.sd_profile_stream_raw(),
        value: profile.stream.raw_enabled ? m.switch_on() : m.switch_off(),
      },
      {
        key: "processed_enabled",
        term: m.sd_profile_stream_processed(),
        value: profile.stream.processed_enabled ? m.switch_on() : m.switch_off(),
      },
      {
        key: "live_stream_enabled",
        term: m.sd_profile_stream_live(),
        value: profile.stream.live_stream_enabled ? m.switch_on() : m.switch_off(),
      },
    );
  }

  return { summary, audio, processing, stream };
}
