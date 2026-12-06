import { describe, expect, it } from "vitest";
import type { Schemas } from "#lib/api/client.ts";
import {
  fieldLabel,
  formatSetting,
  pointerLabel,
  problemRows,
  settingRows,
  settingsSections,
} from "./fields.ts";

function problem(errors: Schemas["Problem"]["errors"]): Schemas["Problem"] {
  return {
    type: "https://docs.silvasonic.de/api/problems#settings_invalid",
    title: "Conflict",
    status: 409,
    code: "settings_invalid",
    errors,
  };
}

describe("settings fields", () => {
  it("labels a known field in the app's words and an unknown one by its name", () => {
    expect(fieldLabel("storage", ["warning_percent"])).toBe("Clean-up starts at");
    expect(fieldLabel("storage", ["clip_max_percent"])).toBe("clip_max_percent");
    expect(fieldLabel("sync", ["archive", "budget_bytes"])).toBe("Upload budget");
  });

  it("formats a value by the unit its name ends in", () => {
    expect(formatSetting("storage.warning_percent", 70, "en")).toBe("70%");
    expect(formatSetting("storage.clip_max_percent", 2.5, "en")).toBe("2.5%");
    expect(formatSetting("sync.bandwidth_limit_bytes_per_s", 1_048_576, "en")).toBe(
      "1.0\u00a0MB/s",
    );
    expect(formatSetting("sync.archive.budget_bytes", 2_000_000_000_000, "de")).toBe("2,0\u00a0TB");
    expect(formatSetting("bats.clip_padding_s", 0.25, "en")).toBe("0.25 sec");
    expect(formatSetting("storage.wal_checkpoint_interval_s", 300, "en")).toBe("5 min");
    expect(formatSetting("sync.poll_interval_s", 30, "en")).toBe("30 sec");
    expect(formatSetting("sync.archive.analysis_wait_h", 24, "en")).toBe("24 hr");
    expect(formatSetting("bats.trigger_min_frequency_hz", 9000, "en")).toBe("9\u00a0kHz");
    expect(formatSetting("bats.trigger_threshold_db", 16, "de")).toBe("16\u00a0dB");
    expect(formatSetting("birdnet.min_confidence", 0.65, "en")).toBe("65%");
    expect(formatSetting("birdnet.thread_count", 2, "en")).toBe("2");
  });

  it("words booleans, enum values, windows, lists and null", () => {
    expect(formatSetting("recording.auto_enrollment", true, "en")).toBe("Yes");
    expect(formatSetting("birdnet.processing_order", "newest_first", "en")).toBe("Newest first");
    expect(formatSetting("birdnet.model", "birdnet-2.4", "en")).toBe("BirdNET 2.4");
    expect(formatSetting("birdnet.model", "birdnet-plus-3.0-10k-bnl", "en")).toBe(
      "BirdNET+ 3.0 Global 10K BNL",
    );
    expect(formatSetting("birdnet.model", "a-later-model", "en")).toBe("a-later-model");
    expect(formatSetting("sync.window", { start: "22:00", end: "06:00" }, "en")).toBe(
      "22:00\u201306:00",
    );
    expect(formatSetting("sync.window", null, "en")).toBe("Always");
    // On the station's clock; in UTC while the station has no time zone.
    expect(formatSetting("sync.window", { start: "22:00", end: "06:00" }, "en", true)).toBe(
      "22:00\u201306:00 (UTC)",
    );
    expect(formatSetting("sync.window", null, "en", true)).toBe("Always");
    expect(formatSetting("sync.bandwidth_limit_bytes_per_s", null, "en")).toBe("Unlimited");
    expect(formatSetting("storage.something_new", null, "en")).toBe("Not set");
    expect(formatSetting("sync.archive.release_silent", [], "en")).toBe("None");
    expect(formatSetting("sync.archive.release_silent", ["a", "b"], "en")).toBe("a, b");
  });

  it("words an empty text, a zero that means never, and a day", () => {
    expect(formatSetting("station.name", "", "en")).toBe("Not set");
    expect(formatSetting("storage.wal_checkpoint_interval_s", 0, "en")).toBe("Never");
    expect(formatSetting("storage.detection_max_age_days", 0, "en")).toBe(
      formatSetting("storage.detection_max_age_days", null, "en"),
    );
    expect(formatSetting("storage.detection_max_age_days", 30, "en")).not.toBe(
      formatSetting("storage.detection_max_age_days", null, "en"),
    );
    expect(formatSetting("storage.cleanup_interval_s", 0, "en")).toBe("0 sec");
    expect(formatSetting("sync.archive.budget_start", "2026-12-06", "en")).toBe("Dec 6, 2026");
    expect(formatSetting("sync.archive.budget_end", "2026-02-30", "en")).toBe("2026-02-30");
  });

  it("takes no word from Object.prototype", () => {
    expect(formatSetting("birdnet.model", "constructor", "en")).toBe("constructor");
    expect(formatSetting("storage.toString", null, "en")).toBe("Not set");
  });

  it("gives a nested object rows of its own and keeps a window whole", () => {
    const rows = settingRows(
      "sync",
      { window: { start: "01:00", end: "05:00" }, archive: { budget_bytes: null } },
      "en",
    );
    expect(rows.map((row) => [row.key, row.term, row.value])).toEqual([
      ["window", "Upload window", "01:00\u201305:00"],
      ["archive.budget_bytes", "Upload budget", "No budget"],
    ]);
  });

  it("shows every section in the station's order, unreadable ones last with their problem", () => {
    const settings = {
      recording: { auto_enrollment: true, max_microphones: 5 },
      // A field the contract does not list yet, as a later release sends it.
      bats: { thread_count: 1, a_field_from_a_later_release: 3 },
      invalid_sections: { storage: problem([{ pointer: "", code: "invalid" }]) },
    } as unknown as Schemas["Settings"];
    const sections = settingsSections(settings, "en");
    expect(sections.map((section) => [section.name, section.title])).toEqual([
      ["recording", "Recording"],
      ["bats", "BatDetect"],
      ["storage", "Storage"],
    ]);
    expect(sections[1]?.rows.map((row) => row.term)).toEqual([
      "Threads",
      "a_field_from_a_later_release",
    ]);
    expect(sections[2]?.problem?.code).toBe("settings_invalid");
    expect(sections[2]?.rows).toEqual([]);
  });

  it("names the rejected fields of an unreadable section, one row each", () => {
    const rows = problemRows(
      "birdnet",
      problem([
        { pointer: "/overlap_s", code: "out_of_range", detail: "Input should be less than 3" },
        { pointer: "/overlap_s", code: "invalid" },
        { pointer: "", code: "invalid" },
        { pointer: "/sensitivity", code: "a_later_code", detail: "Words of the station" },
        { pointer: "/thread_count", code: "a_later_code" },
      ]),
    );
    expect(rows.map((row) => [row.term, row.value])).toEqual([
      ["Window overlap", "Out of the allowed range; Not accepted"],
      ["The section as a whole", "Not accepted"],
      ["Sensitivity", "Words of the station"],
      ["Threads", "a_later_code"],
    ]);
    expect(pointerLabel("sync", "/archive/budget_bytes")).toBe("Upload budget");
  });
});
