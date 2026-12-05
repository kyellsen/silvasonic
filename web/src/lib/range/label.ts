// The words for a range: a preset's name, or the span of a range of its own.
import { formatWindow } from "#lib/format/time.ts";
import { m } from "#lib/paraglide/messages.js";
import { type Preset, type RangeChoice, resolveRange, seasonYear } from "./range.ts";

/** A preset's short name, as the header's segments show it. */
export function presetLabel(preset: Preset): string {
  switch (preset) {
    case "today":
      return m.range_today();
    case "24h":
      return m.range_24h();
    case "7d":
      return m.range_7d();
    case "30d":
      return m.range_30d();
    case "season":
      return m.range_season();
  }
}

/** A preset's name in a list, where the season says which one it is. */
export function presetLongLabel(preset: Preset, now: Date, zone: string): string {
  if (preset !== "season") return presetLabel(preset);
  return m.range_season_since({ year: String(seasonYear(now, zone)) });
}

/** What a chip or the header shows for the range. */
export function rangeLabel(choice: RangeChoice, now: Date, locale: string, zone: string): string {
  if (choice.kind === "preset") return presetLabel(choice.preset);
  const window = resolveRange(choice, now, zone);
  return formatWindow(window.from, window.to, locale, zone);
}
