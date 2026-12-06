import { describe, expect, it } from "vitest";
import { formatBytes } from "./bytes.ts";
import { formatDuration, formatSampleRate } from "./duration.ts";
import { formatConfidence, formatPercent } from "./number.ts";
import { formatRelative, formatTime, knownZone } from "./time.ts";

describe("formats", () => {
  it("writes bytes in decimal units", () => {
    expect(formatBytes(640_000_000_000, "en")).toBe("640 GB");
    expect(formatBytes(12_400_000, "de")).toBe("12,4 MB");
  });

  it("writes a duration in its two largest units", () => {
    expect(formatDuration(3 * 3600 + 12 * 60 + 5, "en")).toBe("3 hr 12 min");
    expect(formatDuration(0, "en")).toBe("0 sec");
    expect(formatDuration(2 * 86_400 + 30, "de")).toBe("2 Tg. 30 Sek.");
  });

  it("writes a sample rate in kilohertz", () => {
    expect(formatSampleRate(384_000, "en")).toBe("384\u00a0kHz");
  });

  it("writes shares and confidences as per cent", () => {
    expect(formatPercent(64.2, "en")).toBe("64%");
    expect(formatConfidence(0.871, "en")).toBe("87%");
  });

  it("writes a time in the zone asked for", () => {
    expect(formatTime(new Date("2026-12-05T13:20:00Z"), "de", "Europe/Berlin")).toBe("14:20");
  });

  it("writes how long ago something was", () => {
    const now = new Date("2026-12-05T13:20:00Z");
    expect(formatRelative(new Date("2026-12-05T13:18:00Z"), now, "en")).toBe("2 min. ago");
    expect(formatRelative(new Date("2026-12-03T13:20:00Z"), now, "en")).toBe("2 days ago");
  });

  it("keeps only a zone the browser knows", () => {
    expect(knownZone("Europe/Berlin")).toBe("Europe/Berlin");
    expect(knownZone("Not/AZone")).toBeNull();
    expect(knownZone(null)).toBeNull();
    expect(knownZone("")).toBeNull();
  });
});
