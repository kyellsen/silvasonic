// Every field the station serves has a label in every language of the app.
// The served fields are those of the recorded GET /settings (e2e/recorded/,
// written by e2e/record.mjs from a running Station API), so a field a model
// gains shows up here once the recording is renewed.
import { readFileSync } from "node:fs";
import { describe, expect, it } from "vitest";
import type { Schemas } from "#lib/api/client.ts";
import { INVALID_KEY, settingRows } from "./fields.ts";

function read<T>(path: string): T {
  return JSON.parse(readFileSync(new URL(path, import.meta.url), "utf8")) as T;
}

const settings = read<Schemas["Settings"]>("../../../e2e/recorded/settings.json");
const LANGUAGES = {
  en: read<Record<string, string>>("../../../messages/en.json"),
  de: read<Record<string, string>>("../../../messages/de.json"),
};

/** The message key of every field the recording serves, `settings_field_<section>_<path>`. */
function fieldKeys(): string[] {
  return Object.entries(settings as Record<string, unknown>)
    .filter(([name]) => name !== INVALID_KEY)
    .flatMap(([name, values]) =>
      settingRows(name, values as Record<string, unknown>, "en").map(
        (row) => `settings_field_${name}_${row.key.replaceAll(".", "_")}`,
      ),
    );
}

describe("settings messages", () => {
  it("the recording serves every section and no invalid one", () => {
    expect(Object.keys(settings)).toEqual([
      "recording",
      "storage",
      "sync",
      "birdnet",
      "bats",
      INVALID_KEY,
    ]);
    expect(settings.invalid_sections).toEqual({});
  });

  it.each(Object.entries(LANGUAGES))("every served field has a label in %s", (_, messages) => {
    const keys = fieldKeys();
    expect(keys.length).toBeGreaterThan(20);
    expect(keys.filter((key) => !messages[key])).toEqual([]);
  });

  // The per-field codes the API gives a rejected field (problems.py, field_error_code).
  const CODES = [
    "required",
    "out_of_range",
    "not_allowed",
    "invalid_type",
    "invalid_format",
    "too_long",
    "too_short",
    "invalid",
  ];

  it.each(Object.entries(LANGUAGES))("every field error code has words in %s", (_, messages) => {
    expect(CODES.filter((code) => !messages[`settings_error_${code}`])).toEqual([]);
  });
});
