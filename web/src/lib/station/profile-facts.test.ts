import { render } from "svelte/server";
import { afterEach, describe, expect, it } from "vitest";
import type { Schemas } from "#lib/api/client.ts";
import { i18n } from "#lib/i18n/locale.svelte.ts";
import ProfileFacts from "./ProfileFacts.svelte";
import { findProfile, inspectedProfileChoice, profileFactSections } from "./profile-facts.ts";

const ULTRASONIC_PROFILE: Schemas["MicrophoneProfile"] = {
  slug: "ultramic_384_evo",
  name: "UltraMic 384K EVO",
  description: "Full-spectrum ultrasonic USB microphone for bats and birds.",
  manufacturer: "Dodotronic",
  model: "UltraMic 384K EVO",
  built_in: true,
  in_use: true,
  audio: {
    sample_rate_hz: 384_000,
    channels: 1,
    capture_channels: 2,
    sample_format: "S16LE",
    match: {
      usb_vendor_id: "0869",
      usb_product_id: "0389",
      alsa_name_contains: "UltraMic384K",
    },
  },
  processing: {
    gain_db: 6,
    chunk_frames: 4096,
    highpass_filter_hz: 200,
  },
  stream: {
    raw_enabled: true,
    processed_enabled: true,
    live_stream_enabled: false,
    segment_duration_s: 15,
    format: "flac",
  },
};

const CUSTOM_PROFILE: Schemas["MicrophoneProfile"] = {
  slug: "meadow_custom",
  name: "Meadow Custom",
  description: null,
  built_in: false,
  in_use: false,
  audio: {
    sample_rate_hz: 48_000,
    channels: 1,
    capture_channels: null,
    sample_format: "S24LE",
    match: null,
  },
  processing: {
    gain_db: 0,
    chunk_frames: 2048,
    highpass_filter_hz: null,
  },
  stream: {
    raw_enabled: true,
    processed_enabled: false,
    live_stream_enabled: true,
    segment_duration_s: 60,
    format: "wav",
  },
};

describe("microphone profile facts", () => {
  const originalLocale = i18n.locale;

  afterEach(() => {
    i18n.locale = originalLocale;
  });

  it("finds a profile by slug and returns null when missing or deleted", () => {
    const list = [ULTRASONIC_PROFILE, CUSTOM_PROFILE];
    expect(findProfile(list, "ultramic_384_evo")).toBe(ULTRASONIC_PROFILE);
    expect(findProfile(list, "deleted_profile")).toBeNull();
    expect(findProfile(list, null)).toBeNull();
    expect(findProfile(list, undefined)).toBeNull();
  });

  it("formats built-in and in-use profile sections with units in English", () => {
    i18n.locale = "en";
    const sections = profileFactSections(ULTRASONIC_PROFILE, "en");
    expect(sections.summary).toEqual([
      { key: "slug", term: "Slug", value: "ultramic_384_evo", mono: true },
      { key: "hardware", term: "Hardware", value: "Dodotronic UltraMic 384K EVO" },
      { key: "origin", term: "Origin", value: "Built-in" },
      { key: "usage", term: "Usage", value: "In use" },
    ]);
    expect(sections.audio).toEqual([
      { key: "sample_rate_hz", term: "Sample rate", value: "384\u00a0kHz" },
      { key: "channels", term: "Channels", value: "1" },
      { key: "capture_channels", term: "Capture channels", value: "2" },
      { key: "sample_format", term: "Sample format", value: "S16LE", mono: true },
      { key: "usb_match", term: "USB match", value: "0869:0389", mono: true },
      { key: "alsa_match", term: "ALSA match", value: "UltraMic384K", mono: true },
    ]);
    expect(sections.processing).toEqual([
      { key: "gain_db", term: "Gain", value: "6.0\u00a0dB" },
      { key: "chunk_frames", term: "Buffer size", value: "4,096 frames" },
      { key: "highpass_filter_hz", term: "High-pass filter", value: "200\u00a0Hz" },
    ]);
    expect(sections.stream).toEqual([
      { key: "segment_duration_s", term: "Segment length", value: "15 sec" },
      { key: "format", term: "File format", value: "FLAC", mono: true },
      { key: "raw_enabled", term: "Raw stream", value: "On" },
      { key: "processed_enabled", term: "Processed stream (48 kHz)", value: "On" },
      { key: "live_stream_enabled", term: "Live stream", value: "Off" },
    ]);
  });

  it("formats custom unused profile with off high-pass filter and German labels", () => {
    i18n.locale = "de";
    const sections = profileFactSections(CUSTOM_PROFILE, "de");
    expect(sections.summary).toEqual([
      { key: "slug", term: "Kennung", value: "meadow_custom", mono: true },
      { key: "origin", term: "Herkunft", value: "Eigenes Profil" },
      { key: "usage", term: "Verwendung", value: "Nicht verwendet" },
    ]);
    expect(sections.audio).toEqual([
      { key: "sample_rate_hz", term: "Abtastrate", value: "48\u00a0kHz" },
      { key: "channels", term: "Kanäle", value: "1" },
      { key: "sample_format", term: "Sample-Format", value: "S24LE", mono: true },
    ]);
    expect(sections.processing).toEqual([
      { key: "gain_db", term: "Verstärkung", value: "0,0\u00a0dB" },
      { key: "chunk_frames", term: "Puffergröße", value: "2.048 Frames" },
      { key: "highpass_filter_hz", term: "Hochpassfilter", value: "Aus" },
    ]);
    expect(sections.stream).toEqual([
      { key: "segment_duration_s", term: "Segmentlänge", value: "1 Min." },
      { key: "format", term: "Dateiformat", value: "WAV", mono: true },
      { key: "raw_enabled", term: "Rohstream", value: "Ein" },
      { key: "processed_enabled", term: "Aufbereiteter Stream (48 kHz)", value: "Aus" },
      { key: "live_stream_enabled", term: "Livestream", value: "Ein" },
    ]);
  });

  it("renders a missing profile's slug and unknown-profile notice in English and German", () => {
    i18n.locale = "en";
    const enHtml = render(ProfileFacts, {
      props: { slug: "removed_profile", profile: null },
    }).body;
    expect(enHtml).toContain('data-testid="profile-facts"');
    expect(enHtml).toContain('data-profile-state="unknown"');
    expect(enHtml).toContain("removed_profile");
    expect(enHtml).toContain('data-testid="profile-unknown"');
    expect(enHtml).toContain('role="status"');
    expect(enHtml).toContain("Unknown profile");

    i18n.locale = "de";
    const deHtml = render(ProfileFacts, {
      props: { slug: "removed_profile", profile: null },
    }).body;
    expect(deHtml).toContain('data-profile-state="unknown"');
    expect(deHtml).toContain("removed_profile");
    expect(deHtml).toContain("Unbekanntes Profil");
  });

  it("renders a known profile's name, description and fact sections", () => {
    i18n.locale = "en";
    const html = render(ProfileFacts, {
      props: { slug: ULTRASONIC_PROFILE.slug, profile: ULTRASONIC_PROFILE },
    }).body;
    expect(html).toContain('data-profile-state="known"');
    expect(html).toContain("UltraMic 384K EVO");
    expect(html).toContain("Full-spectrum ultrasonic USB microphone");
    expect(html).toContain("384\u00a0kHz");
    expect(html).toContain("FLAC");
  });

  it("follows the form's chosen profile when editable and marks unsaved previews", () => {
    expect(inspectedProfileChoice("ultramic_384_evo", null, true)).toEqual({
      slug: "ultramic_384_evo",
      previewing: false,
    });
    expect(inspectedProfileChoice("ultramic_384_evo", "ultramic_384_evo", true)).toEqual({
      slug: "ultramic_384_evo",
      previewing: false,
    });
    expect(inspectedProfileChoice("ultramic_384_evo", "meadow_custom", true)).toEqual({
      slug: "meadow_custom",
      previewing: true,
    });
    expect(inspectedProfileChoice("ultramic_384_evo", "", true)).toEqual({
      slug: "",
      previewing: true,
    });
    expect(inspectedProfileChoice("ultramic_384_evo", "meadow_custom", false)).toEqual({
      slug: "ultramic_384_evo",
      previewing: false,
    });
    expect(inspectedProfileChoice(null, "meadow_custom", true)).toEqual({
      slug: "meadow_custom",
      previewing: true,
    });
  });
});
